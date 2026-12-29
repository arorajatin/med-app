import json
from dataclasses import asdict
from datetime import UTC, date, datetime
from hashlib import sha256

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models
from app.ai.base import DocumentPart, Extractor, SourceReferenceData
from app.ai.condition_safety import enforce_condition_safety
from app.ai.mock_provider import MockExtractor
from app.ai.normalization import validate_extraction
from app.ai.production_provider import ProductionExtractor
from app.ai.source_layout import ExtractionValidationError, native_layout
from app.services.common import recalculate_review_state
from app.services.ingestions import automatic_assignment, latest_successful_attempt
from app.services.queue_worker import (
    ALLOWED_WEB_SOURCE_CHANNELS,
    ManifestValidationError,
    create_successor_job_generation,
    enqueue_logical_document_job,
)
from app.services.retention import record_safe_failure_envelope
from app.services.rls import WORKER_EXTRACTION_ROLE, apply_worker_rls_context
from app.storage import PrivateStorage


def create_extraction_job(
    db: Session,
    *,
    ingestion: models.Ingestion,
) -> models.ExtractionJob:
    if ingestion.upload_state != "complete":
        raise ValueError("Extraction requires a complete logical document.")
    if ingestion.source_channel in ALLOWED_WEB_SOURCE_CHANNELS:
        try:
            job, _outbox = enqueue_logical_document_job(
                db,
                ingestion=ingestion,
                commit=False,
            )
            return job
        except ManifestValidationError:
            pass
    job = models.ExtractionJob(
        account_id=ingestion.account_id,
        ingestion_id=ingestion.id,
        status="queued",
    )
    ingestion.extraction_state = "queued"
    db.add(job)
    # Receipt and its job must commit together; a worker cannot see half an upload.
    db.flush()
    return job


def run_extraction_job(
    db: Session,
    *,
    job_id: str,
    storage: PrivateStorage,
    extractor: Extractor,
    use_worker_rls: bool = False,
) -> models.ExtractionJob:
    if use_worker_rls:
        apply_worker_rls_context(db, role=WORKER_EXTRACTION_ROLE, work_id=job_id)
    job = db.query(models.ExtractionJob).filter(models.ExtractionJob.id == job_id).one_or_none()
    if job is None:
        raise ValueError(f"Extraction job not found: {job_id}")

    ingestion = db.query(models.Ingestion).filter(models.Ingestion.id == job.ingestion_id).one()
    if ingestion.tombstoned_at is not None or job.status == "cancelled":
        return job
    parts = (
        db.query(models.IngestionPart)
        .filter(models.IngestionPart.ingestion_id == ingestion.id)
        .order_by(models.IngestionPart.ordinal.asc())
        .all()
    )
    if not parts:
        raise ValueError(f"Ingestion has no source parts: {ingestion.id}")

    attempt_number = (
        db.query(func.max(models.ExtractionAttempt.attempt_number))
        .filter(models.ExtractionAttempt.job_id == job.id)
        .scalar()
        or 0
    ) + 1
    now = datetime.now(UTC)
    attempt = models.ExtractionAttempt(
        account_id=job.account_id,
        job_id=job.id,
        attempt_number=attempt_number,
        status="extracting",
        internal_phase="native_parsing",
        provider=extractor.provider_name,
        provider_components={"extractor": extractor.provider_name},
        started_at=now,
    )
    job.status = "extracting"
    job.current_phase = "native_parsing"
    job.started_at = job.started_at or now
    job.failure_code = None
    ingestion.extraction_state = "extracting"
    db.add(attempt)
    db.commit()
    db.refresh(attempt)

    raw_key: str | None = None
    captured_processing_method: str | None = None
    captured_routing_reason: str | None = None
    captured_provider_components: dict | None = None
    production_pipeline_completed = False
    try:
        if (
            ingestion.upload_state != "complete"
            or ingestion.tombstoned_at is not None
            or ingestion.account_id != job.account_id
        ):
            raise ExtractionValidationError("invalid_document_input")
        document_parts = tuple(
            DocumentPart(
                ordinal=part.ordinal,
                part_id=part.id,
                file_bytes=storage.read_bytes(part.object_key),
                filename=part.original_filename,
                mime_type=part.detected_mime_type,
            )
            for part in parts
        )
        if [part.ordinal for part in parts] != list(range(len(parts))) or any(
            part.account_id != job.account_id
            or len(source.file_bytes) != part.size_bytes
            or sha256(source.file_bytes).hexdigest() != part.sha256
            for part, source in zip(parts, document_parts, strict=True)
        ):
            raise ExtractionValidationError("invalid_document_input")
        raw_provider_payload: dict | None = None
        if type(extractor) is ProductionExtractor:
            if ingestion.source_channel not in {"direct_file", "camera"} or any(
                part.authorization_basis != "authenticated_web_upload" for part in parts
            ):
                raise ExtractionValidationError("invalid_document_input")
            extraction, layout, provider_components = extractor.run_pipeline(
                parts=document_parts,
                source_channel=ingestion.source_channel,
                attempt_id=attempt.id,
                ingestion_id=ingestion.id,
            )
            production_pipeline_completed = True
            captured_processing_method = extraction.processing_method
            captured_routing_reason = extraction.routing_reason
            captured_provider_components = provider_components
            attempt.provider_components = provider_components
            extraction = validate_extraction(
                extraction,
                layout,
                allow_documented_conditions=True,
            )
            raw_provider_payload = dict(extraction.raw_output)
            extraction = enforce_condition_safety(
                extraction,
                allow_baseline_items=True,
                allow_documented_conditions=True,
                provider_output_persisted=True,
            )
        elif type(extractor) is MockExtractor:
            layout = native_layout(document_parts)
            extraction = extractor.extract_with_layout(parts=document_parts, layout=layout)
            captured_processing_method = extraction.processing_method
            captured_routing_reason = extraction.routing_reason
            extraction = validate_extraction(
                extraction,
                layout,
                allow_documented_conditions=False,
            )
            extraction = enforce_condition_safety(
                extraction,
                allow_baseline_items=True,
                allow_documented_conditions=False,
            )
        else:
            layout = native_layout(document_parts)
            extraction = extractor.extract_with_layout(parts=document_parts, layout=layout)
            captured_processing_method = extraction.processing_method
            captured_routing_reason = extraction.routing_reason
            extraction = enforce_condition_safety(
                extraction,
                allow_baseline_items=False,
                allow_documented_conditions=False,
            )

        ingestion = (
            db.query(models.Ingestion)
            .filter(models.Ingestion.id == job.ingestion_id)
            .populate_existing()
            .with_for_update()
            .one()
        )
        job = (
            db.query(models.ExtractionJob)
            .filter(models.ExtractionJob.id == job_id)
            .populate_existing()
            .one()
        )
        if ingestion.tombstoned_at is not None or job.status == "cancelled":
            db.rollback()
            return job

        raw_audit_payload = {
            **extraction.raw_output,
            "source_layout": asdict(layout),
        }
        if raw_provider_payload is not None:
            raw_audit_payload["provider_raw_output"] = raw_provider_payload
        raw_bucket, raw_key = storage.save_raw_output(
            account_id=job.account_id,
            ingestion_id=ingestion.id,
            attempt_id=attempt.id,
            payload=json.dumps(raw_audit_payload, sort_keys=True).encode(),
        )
        attempt.raw_output_bucket = raw_bucket
        attempt.raw_output_object_key = raw_key
        attempt.processing_method = extraction.processing_method
        attempt.routing_reason = extraction.routing_reason
        attempt.internal_phase = "normalization"
        job.current_phase = "normalization"

        record = (
            db.query(models.MedicalRecord)
            .filter(models.MedicalRecord.ingestion_id == ingestion.id)
            .one_or_none()
        )
        part_by_ordinal = {part.ordinal: part for part in parts}
        _persist_result(
            db,
            job=job,
            attempt=attempt,
            ingestion=ingestion,
            record=record,
            part_by_ordinal=part_by_ordinal,
            extraction=extraction,
        )
        db.flush()
        automatic_assignment(db, ingestion=ingestion, attempt_id=attempt.id)

        finished_at = datetime.now(UTC)
        prior_ready_jobs = (
            db.query(models.ExtractionJob)
            .filter(
                models.ExtractionJob.ingestion_id == ingestion.id,
                models.ExtractionJob.id != job.id,
                models.ExtractionJob.status == "ready",
            )
            .all()
        )
        for prior in prior_ready_jobs:
            prior.status = "superseded"
        attempt.status = "ready"
        attempt.internal_phase = "succeeded"
        attempt.finished_at = finished_at
        job.status = "ready"
        job.current_phase = None
        job.active_attempt_id = None
        job.finished_at = finished_at
        ingestion.extraction_state = "ready"
        (
            db.query(models.ExtractionOutboxEvent)
            .filter(
                models.ExtractionOutboxEvent.job_id == job.id,
                models.ExtractionOutboxEvent.status == "dispatched",
            )
            .update(
                {models.ExtractionOutboxEvent.status: "acknowledged"}, synchronize_session=False
            )
        )
        recalculate_review_state(db, ingestion=ingestion)
        if ingestion.resolved_profile_id is None:
            ingestion.assignment_state = "needs_assignment"
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        if raw_key is not None:
            storage.delete_object(raw_key)
        job = db.query(models.ExtractionJob).filter(models.ExtractionJob.id == job_id).one()
        attempt = (
            db.query(models.ExtractionAttempt)
            .filter(
                models.ExtractionAttempt.job_id == job.id,
                models.ExtractionAttempt.attempt_number == attempt_number,
            )
            .one()
        )
        ingestion = db.query(models.Ingestion).filter(models.Ingestion.id == job.ingestion_id).one()
        if ingestion.tombstoned_at is not None or job.status == "cancelled":
            db.refresh(job)
            return job
        finished_at = datetime.now(UTC)
        attempt.status = "failed"
        failure_code = (
            exc.code if isinstance(exc, ExtractionValidationError) else "extraction_failed"
        )
        if type(extractor) is ProductionExtractor:
            last_prov = extractor.last_attempt_provenance
            if captured_processing_method is None:
                captured_processing_method = last_prov.get("processing_method")
            if captured_routing_reason is None:
                captured_routing_reason = last_prov.get("routing_reason")
            if captured_provider_components is None:
                captured_provider_components = last_prov.get("provider_components")
            if production_pipeline_completed:
                extractor.emit_failure_telemetry(
                    attempt_id=attempt.id,
                    ingestion_id=ingestion.id,
                    failure_code=failure_code,
                    processing_method=captured_processing_method,
                    routing_reason=captured_routing_reason,
                    provider_components=captured_provider_components,
                )
        if captured_processing_method is not None:
            attempt.processing_method = captured_processing_method
        if captured_routing_reason is not None:
            attempt.routing_reason = captured_routing_reason
        if captured_provider_components is not None:
            attempt.provider_components = captured_provider_components
        attempt.failure_code = failure_code
        attempt.finished_at = finished_at
        job.status = "failed"
        job.current_phase = None
        job.failure_code = failure_code
        job.finished_at = finished_at
        # A failed retry rejects the attempt, not the document. If an earlier attempt
        # already succeeded and committed output, the rollback leaves that output in place
        # so the ingestion keeps reporting "ready".
        has_prior_success = latest_successful_attempt(db, ingestion_id=ingestion.id) is not None
        ingestion.extraction_state = "ready" if has_prior_success else "failed"
        record_safe_failure_envelope(
            db,
            account_id=job.account_id,
            stage="extraction",
            failure_code=failure_code,
            ingestion_id=ingestion.id,
            job_id=job.id,
            source_channel=ingestion.source_channel,
            now=finished_at,
            commit=False,
        )
        db.commit()

    db.refresh(job)
    return job


def retry_extraction_job(
    db: Session,
    *,
    job: models.ExtractionJob,
    storage: PrivateStorage,
    extractor: Extractor,
    run_inline: bool = True,
) -> models.ExtractionJob:
    ingestion = db.query(models.Ingestion).filter(models.Ingestion.id == job.ingestion_id).one()
    if (
        job.status in {"failed", "ready"}
        and job.is_active_generation
        and job.manifest_sha256 is not None
        and ingestion.source_channel in ALLOWED_WEB_SOURCE_CHANNELS
    ):
        successor, _outbox = create_successor_job_generation(
            db,
            parent_job_id=job.id,
            account_id=job.account_id,
        )
        if run_inline:
            return run_extraction_job(db, job_id=successor.id, storage=storage, extractor=extractor)
        return successor

    job.status = "queued"
    job.current_phase = None
    job.failure_code = None
    job.finished_at = None
    if latest_successful_attempt(db, ingestion_id=ingestion.id) is None:
        ingestion.extraction_state = "queued"
    db.commit()
    if run_inline:
        return run_extraction_job(db, job_id=job.id, storage=storage, extractor=extractor)
    return job


def parse_iso_date(value: dict | None) -> date | None:
    if not value:
        return None
    raw = value.get("date")
    if not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _persist_result(
    db: Session,
    *,
    job: models.ExtractionJob,
    attempt: models.ExtractionAttempt,
    ingestion: models.Ingestion,
    record: models.MedicalRecord | None,
    part_by_ordinal: dict[int, models.IngestionPart],
    extraction,
) -> None:
    reviewed_metadata_types, reviewed_memory_keys = _discard_unreviewed_prior_items(
        db, ingestion=ingestion, attempt_id=attempt.id
    )

    for datum in extraction.patient_evidence:
        patient_item = models.PatientEvidence(
            account_id=job.account_id,
            ingestion_id=ingestion.id,
            attempt_id=attempt.id,
            extracted_name=datum.extracted_name,
            normalized_name=datum.normalized_name,
            date_of_birth=datum.date_of_birth,
            patient_identifier=datum.patient_identifier,
            confidence=datum.confidence,
        )
        db.add(patient_item)
        db.flush()
        _add_references(
            db,
            account_id=job.account_id,
            part_by_ordinal=part_by_ordinal,
            references=datum.source_references,
            patient_evidence_id=patient_item.id,
        )

    for datum in extraction.metadata_candidates:
        if datum.metadata_type in reviewed_metadata_types:
            continue
        metadata_item = models.DocumentMetadataCandidate(
            account_id=job.account_id,
            ingestion_id=ingestion.id,
            record_id=record.id if record else None,
            profile_id=ingestion.resolved_profile_id,
            attempt_id=attempt.id,
            metadata_type=datum.metadata_type,
            original_value=datum.value,
            confidence=datum.confidence,
        )
        db.add(metadata_item)
        db.flush()
        _add_references(
            db,
            account_id=job.account_id,
            part_by_ordinal=part_by_ordinal,
            references=datum.source_references,
            metadata_candidate_id=metadata_item.id,
        )

    seen_identities: set[str] = set()
    for datum in extraction.observations:
        seen_identities.add(datum.metric_identity)
        prior_active = (
            db.query(models.MetricObservation)
            .filter(
                models.MetricObservation.ingestion_id == ingestion.id,
                models.MetricObservation.attempt_id != attempt.id,
                models.MetricObservation.metric_identity == datum.metric_identity,
                models.MetricObservation.is_active.is_(True),
            )
            .all()
        )
        if any(prior.quality_state != "unreviewed_extracted" for prior in prior_active):
            continue
        observation_item = models.MetricObservation(
            account_id=job.account_id,
            ingestion_id=ingestion.id,
            record_id=record.id if record else None,
            profile_id=ingestion.resolved_profile_id,
            attempt_id=attempt.id,
            metric_identity=datum.metric_identity,
            label=datum.label,
            original_value=datum.original_value,
            original_unit=datum.original_unit,
            normalized_value=datum.normalized_value,
            normalized_unit=datum.normalized_unit,
            reference_range=datum.reference_range,
            flag=datum.flag,
            observed_on=datum.observed_on,
            body_system=datum.body_system,
            confidence=datum.confidence,
        )
        db.add(observation_item)
        db.flush()
        for prior in prior_active:
            prior.is_active = False
            prior.superseded_by_id = observation_item.id
        _add_references(
            db,
            account_id=job.account_id,
            part_by_ordinal=part_by_ordinal,
            references=datum.source_references,
            metric_observation_id=observation_item.id,
        )

    stale_observations = (
        db.query(models.MetricObservation)
        .filter(
            models.MetricObservation.ingestion_id == ingestion.id,
            models.MetricObservation.attempt_id != attempt.id,
            models.MetricObservation.is_active.is_(True),
            models.MetricObservation.quality_state == "unreviewed_extracted",
        )
        .all()
    )
    for stale in stale_observations:
        if stale.metric_identity not in seen_identities:
            stale.is_active = False

    for datum in extraction.memory_candidates:
        if (datum.subtype, datum.label) in reviewed_memory_keys:
            continue
        memory_item = models.MemoryCandidate(
            account_id=job.account_id,
            ingestion_id=ingestion.id,
            record_id=record.id if record else None,
            profile_id=ingestion.resolved_profile_id,
            attempt_id=attempt.id,
            subtype=datum.subtype,
            label=datum.label,
            original_value=datum.value,
            exact_condition_text=datum.exact_condition_text,
            confidence=datum.confidence,
        )
        db.add(memory_item)
        db.flush()
        _add_references(
            db,
            account_id=job.account_id,
            part_by_ordinal=part_by_ordinal,
            references=datum.source_references,
            memory_candidate_id=memory_item.id,
        )


def _discard_unreviewed_prior_items(
    db: Session, *, ingestion: models.Ingestion, attempt_id: str
) -> tuple[set[str], set[tuple[str, str]]]:
    """Clear an earlier attempt's unreviewed items so a retry cannot duplicate them.

    Patient evidence is retained for assignment audit. Candidates the owner already decided
    on are kept, and this attempt skips re-proposing them, so a retry never replaces a review
    decision with a pending copy.
    """

    prior_metadata = (
        db.query(models.DocumentMetadataCandidate)
        .filter(
            models.DocumentMetadataCandidate.ingestion_id == ingestion.id,
            models.DocumentMetadataCandidate.attempt_id != attempt_id,
        )
        .all()
    )
    prior_memory = (
        db.query(models.MemoryCandidate)
        .filter(
            models.MemoryCandidate.ingestion_id == ingestion.id,
            models.MemoryCandidate.attempt_id != attempt_id,
        )
        .all()
    )

    stale_metadata = [item for item in prior_metadata if item.review_status == "pending"]
    stale_memory = [item for item in prior_memory if item.review_status == "pending"]

    _delete_source_references(
        db,
        patient_evidence_ids=[],
        metadata_candidate_ids=[item.id for item in stale_metadata],
        memory_candidate_ids=[item.id for item in stale_memory],
    )
    for item in (*stale_metadata, *stale_memory):
        db.delete(item)
    db.flush()

    reviewed_metadata_types = {
        item.metadata_type for item in prior_metadata if item.review_status != "pending"
    }
    reviewed_memory_keys = {
        (item.subtype, item.label) for item in prior_memory if item.review_status != "pending"
    }
    return reviewed_metadata_types, reviewed_memory_keys


def _delete_source_references(
    db: Session,
    *,
    patient_evidence_ids: list[str],
    metadata_candidate_ids: list[str],
    memory_candidate_ids: list[str],
) -> None:
    for column, item_ids in (
        (models.SourceReference.patient_evidence_id, patient_evidence_ids),
        (models.SourceReference.metadata_candidate_id, metadata_candidate_ids),
        (models.SourceReference.memory_candidate_id, memory_candidate_ids),
    ):
        if not item_ids:
            continue
        for reference in db.query(models.SourceReference).filter(column.in_(item_ids)).all():
            db.delete(reference)


def _add_references(
    db: Session,
    *,
    account_id: str,
    part_by_ordinal: dict[int, models.IngestionPart],
    references: list[SourceReferenceData],
    patient_evidence_id: str | None = None,
    metadata_candidate_id: str | None = None,
    metric_observation_id: str | None = None,
    memory_candidate_id: str | None = None,
) -> None:
    for reference in references:
        part = part_by_ordinal.get(reference.part_ordinal)
        if part is None:
            raise ValueError("Extraction source reference points to an unavailable source part.")
        db.add(
            models.SourceReference(
                account_id=account_id,
                part_id=part.id,
                patient_evidence_id=patient_evidence_id,
                metadata_candidate_id=metadata_candidate_id,
                metric_observation_id=metric_observation_id,
                memory_candidate_id=memory_candidate_id,
                logical_page=reference.logical_page,
                native_word_ids=reference.native_word_ids,
                textract_block_ids=reference.textract_block_ids,
                text_span=reference.text_span,
                bounding_polygon=reference.bounding_polygon,
            )
        )
