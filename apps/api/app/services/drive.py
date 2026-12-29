from collections import defaultdict
from datetime import UTC, datetime
from typing import Literal

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.schemas import DriveGroupRead, DriveItemRead, DriveRead, ProfileRead, ReportDeleteRead
from app.services.common import require_ingestion, require_profile
from app.services.memory import filter_permitted_memory_facts
from app.services.queue_worker import cancel_extraction_work_for_deletion
from app.services.retention import create_deletion_cleanup_job, execute_deletion_cleanup_job
from app.storage import PrivateStorage, PrivateStorageError

DriveGroupBy = Literal["month", "condition"]
DriveSourceChannel = Literal["direct_file", "camera", "telegram", "abha"]
DriveSourceLabel = Literal["File upload", "Camera capture", "Telegram", "ABHA"]

SOURCE_LABELS: dict[DriveSourceChannel, DriveSourceLabel] = {
    "direct_file": "File upload",
    "camera": "Camera capture",
    "telegram": "Telegram",
    "abha": "ABHA",
}


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def list_drive(
    db: Session,
    *,
    account_id: str,
    group_by: DriveGroupBy = "month",
    profile_id: str | None = None,
) -> DriveRead:
    """Project completed, assigned reports into virtual month or trusted-condition groups."""

    if profile_id is not None:
        require_profile(db, account_id=account_id, profile_id=profile_id)

    query = (
        db.query(models.Ingestion, models.MedicalRecord, models.Profile)
        .join(models.MedicalRecord, models.MedicalRecord.ingestion_id == models.Ingestion.id)
        .join(models.Profile, models.Profile.id == models.MedicalRecord.profile_id)
        .filter(
            models.Ingestion.account_id == account_id,
            models.Ingestion.upload_state == "complete",
            models.Ingestion.assignment_state == "resolved",
            models.Ingestion.tombstoned_at.is_(None),
            models.Ingestion.completed_at.is_not(None),
        )
    )
    if profile_id is not None:
        query = query.filter(models.MedicalRecord.profile_id == profile_id)

    rows = query.all()
    if not rows:
        return DriveRead(group_by=group_by, profile_id=profile_id, groups=[])

    items_by_record: dict[str, DriveItemRead] = {}
    for ingestion, record, profile in rows:
        assert ingestion.completed_at is not None
        channel: DriveSourceChannel = (
            "camera"
            if ingestion.source_channel == "camera"
            else "telegram"
            if ingestion.source_channel == "telegram"
            else "abha"
            if ingestion.source_channel == "abha"
            else "direct_file"
        )
        items_by_record[record.id] = DriveItemRead(
            ingestion_id=ingestion.id,
            record_id=record.id,
            profile=ProfileRead.model_validate(profile),
            display_filename=record.display_filename,
            source_channel=channel,
            source_label=SOURCE_LABELS[channel],
            completed_at=_utc(ingestion.completed_at),
            report_date=record.record_date,
            record_type=record.record_type,
            issuer_name=record.issuer_name,
        )

    if group_by == "month":
        groups = _group_by_month(list(items_by_record.values()))
    else:
        groups = _group_by_condition(db, account_id=account_id, items_by_record=items_by_record)

    return DriveRead(group_by=group_by, profile_id=profile_id, groups=groups)


def _group_by_month(items: list[DriveItemRead]) -> list[DriveGroupRead]:
    dated: dict[str, list[DriveItemRead]] = defaultdict(list)
    undated: list[DriveItemRead] = []
    for item in items:
        if item.report_date is not None:
            key = f"{item.report_date.year:04d}-{item.report_date.month:02d}"
            dated[key].append(item)
        else:
            undated.append(item)

    groups: list[DriveGroupRead] = []
    for key in sorted(dated.keys(), reverse=True):
        group_items = sorted(
            dated[key],
            key=lambda item: (
                item.report_date.toordinal() if item.report_date else 0,
                _utc(item.completed_at).timestamp(),
                item.ingestion_id,
            ),
            reverse=True,
        )
        first_date = group_items[0].report_date
        label = first_date.strftime("%B %Y") if first_date else key
        groups.append(DriveGroupRead(key=key, label=label, items=group_items))

    if undated:
        undated.sort(
            key=lambda item: (_utc(item.completed_at).timestamp(), item.ingestion_id),
            reverse=True,
        )
        groups.append(DriveGroupRead(key="undated", label="Undated", items=undated))

    return groups


def _group_by_condition(
    db: Session,
    *,
    account_id: str,
    items_by_record: dict[str, DriveItemRead],
) -> list[DriveGroupRead]:
    record_ids = list(items_by_record.keys())
    raw_facts = (
        db.query(models.MemoryFact)
        .filter(
            models.MemoryFact.account_id == account_id,
            models.MemoryFact.source_record_id.in_(record_ids),
            models.MemoryFact.category == "condition",
            models.MemoryFact.is_active.is_(True),
        )
        .all()
    )
    trusted_facts = filter_permitted_memory_facts(db, raw_facts)

    by_condition: dict[str, tuple[str, list[DriveItemRead]]] = {}
    linked_record_ids: set[str] = set()
    for fact in trusted_facts:
        if fact.source_record_id is None or fact.source_record_id not in items_by_record:
            continue
        label = fact.title.strip()
        if not label:
            continue
        norm_key = label.casefold()
        if norm_key not in by_condition:
            by_condition[norm_key] = (label, [])
        existing_ids = {item.record_id for item in by_condition[norm_key][1]}
        if fact.source_record_id not in existing_ids:
            by_condition[norm_key][1].append(items_by_record[fact.source_record_id])
        linked_record_ids.add(fact.source_record_id)

    def _sort_items(group_items: list[DriveItemRead]) -> list[DriveItemRead]:
        return sorted(
            group_items,
            key=lambda item: (
                1 if item.report_date is not None else 0,
                item.report_date.toordinal() if item.report_date else 0,
                _utc(item.completed_at).timestamp(),
                item.ingestion_id,
            ),
            reverse=True,
        )

    groups: list[DriveGroupRead] = []
    for norm_key in sorted(by_condition.keys()):
        label, group_items = by_condition[norm_key]
        groups.append(
            DriveGroupRead(
                key=f"condition:{norm_key}",
                label=label,
                items=_sort_items(group_items),
            )
        )

    uncategorized = [
        item for record_id, item in items_by_record.items() if record_id not in linked_record_ids
    ]
    if uncategorized:
        groups.append(
            DriveGroupRead(
                key="uncategorized",
                label="Uncategorized",
                items=_sort_items(uncategorized),
            )
        )
    return groups


def rename_ingestion(
    db: Session,
    *,
    account_id: str,
    ingestion_id: str,
    display_filename: str,
) -> models.Ingestion:
    """Update the display filename while preserving original filename and object identity."""

    ingestion = require_ingestion(db, account_id=account_id, ingestion_id=ingestion_id)
    if ingestion.upload_state != "complete":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only completed reports can be renamed.",
        )
    cleaned = display_filename.strip()
    if not cleaned or len(cleaned) > 260 or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Use a report name between 1 and 260 characters without control characters.",
        )

    ingestion.display_filename = cleaned
    ingestion.user_renamed = True
    record = (
        db.query(models.MedicalRecord)
        .filter(
            models.MedicalRecord.ingestion_id == ingestion.id,
            models.MedicalRecord.account_id == account_id,
        )
        .one_or_none()
    )
    if record is not None:
        record.display_filename = cleaned

    db.commit()
    db.refresh(ingestion)
    return ingestion


def get_download_part(
    db: Session,
    *,
    account_id: str,
    ingestion_id: str,
    part_id: str,
    storage: PrivateStorage,
) -> tuple[models.IngestionPart, bytes]:
    """Authorize and read private bytes for one source part without exposing storage paths."""

    ingestion = require_ingestion(db, account_id=account_id, ingestion_id=ingestion_id)
    if ingestion.upload_state != "complete":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Report is not available for download.",
        )
    part = (
        db.query(models.IngestionPart)
        .filter(
            models.IngestionPart.id == part_id,
            models.IngestionPart.ingestion_id == ingestion.id,
            models.IngestionPart.account_id == account_id,
        )
        .one_or_none()
    )
    if part is None or not part.object_key:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report file not found.")
    try:
        content = storage.read_bytes(part.object_key)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Report file is no longer available."
        ) from exc
    return part, content


def purge_tombstoned_objects(
    db: Session,
    *,
    account_id: str,
    ingestion_id: str,
    storage: PrivateStorage,
) -> int:
    """Idempotently purge remaining private storage objects for a tombstoned ingestion."""

    ingestion = (
        db.query(models.Ingestion)
        .filter(
            models.Ingestion.id == ingestion_id,
            models.Ingestion.account_id == account_id,
            models.Ingestion.tombstoned_at.is_not(None),
        )
        .one_or_none()
    )
    if ingestion is None:
        return 0

    parts = (
        db.query(models.IngestionPart)
        .filter(
            models.IngestionPart.ingestion_id == ingestion.id,
            models.IngestionPart.account_id == account_id,
        )
        .all()
    )
    jobs = (
        db.query(models.ExtractionJob)
        .filter(
            models.ExtractionJob.ingestion_id == ingestion.id,
            models.ExtractionJob.account_id == account_id,
        )
        .all()
    )
    job_ids = [job.id for job in jobs]
    attempts = (
        db.query(models.ExtractionAttempt)
        .filter(
            models.ExtractionAttempt.job_id.in_(job_ids),
            models.ExtractionAttempt.account_id == account_id,
        )
        .all()
        if job_ids
        else []
    )

    purged_count = 0
    for part in parts:
        if not part.object_key:
            continue
        try:
            storage.delete_object(part.object_key)
        except (OSError, PrivateStorageError):
            continue
        part.object_key = ""
        part.storage_bucket = ""
        purged_count += 1

    for attempt in attempts:
        if not attempt.raw_output_object_key:
            continue
        try:
            storage.delete_object(attempt.raw_output_object_key)
        except (OSError, PrivateStorageError):
            continue
        attempt.raw_output_object_key = None
        attempt.raw_output_bucket = None
        purged_count += 1

    db.commit()
    return purged_count


def delete_ingestion(
    db: Session,
    *,
    account_id: str,
    ingestion_id: str,
    storage: PrivateStorage,
) -> ReportDeleteRead:
    """Tombstone an owned report immediately, scrub PHI/derived rows, and purge private files."""

    ingestion = (
        db.query(models.Ingestion)
        .filter(
            models.Ingestion.id == ingestion_id,
            models.Ingestion.account_id == account_id,
            models.Ingestion.tombstoned_at.is_(None),
        )
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
    if ingestion is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ingestion not found.")
    now = datetime.now(UTC)

    parts = (
        db.query(models.IngestionPart)
        .filter(
            models.IngestionPart.ingestion_id == ingestion.id,
            models.IngestionPart.account_id == account_id,
        )
        .all()
    )
    jobs = (
        db.query(models.ExtractionJob)
        .filter(
            models.ExtractionJob.ingestion_id == ingestion.id,
            models.ExtractionJob.account_id == account_id,
        )
        .all()
    )
    job_ids = [job.id for job in jobs]
    attempts = (
        db.query(models.ExtractionAttempt)
        .filter(
            models.ExtractionAttempt.job_id.in_(job_ids),
            models.ExtractionAttempt.account_id == account_id,
        )
        .all()
        if job_ids
        else []
    )

    cancel_extraction_work_for_deletion(
        db,
        account_id=account_id,
        ingestion_id=ingestion.id,
        now=now,
    )

    # Scrub and tombstone report-derived memory facts while preserving non-PHI citation IDs.
    record = (
        db.query(models.MedicalRecord)
        .filter(
            models.MedicalRecord.ingestion_id == ingestion.id,
            models.MedicalRecord.account_id == account_id,
        )
        .one_or_none()
    )
    if record is not None:
        facts = (
            db.query(models.MemoryFact)
            .filter(
                models.MemoryFact.source_record_id == record.id,
                models.MemoryFact.account_id == account_id,
            )
            .all()
        )
        fact_ids = [fact.id for fact in facts]
        if fact_ids:
            (
                db.query(models.AppointmentChecklistItem)
                .filter(
                    models.AppointmentChecklistItem.account_id == account_id,
                    models.AppointmentChecklistItem.source_fact_id.in_(fact_ids),
                )
                .delete(synchronize_session=False)
            )
        # Tombstone Chat personal citations pointing to this deleted report (non-PHI).
        (
            db.query(models.ChatPersonalCitation)
            .filter(
                models.ChatPersonalCitation.account_id == account_id,
                models.ChatPersonalCitation.source_record_id == record.id,
            )
            .update(
                {
                    models.ChatPersonalCitation.is_tombstoned: True,
                    models.ChatPersonalCitation.source_reference_id: None,
                    models.ChatPersonalCitation.label: "Source report is no longer available",
                    models.ChatPersonalCitation.excerpt: None,
                },
                synchronize_session=False,
            )
        )
        if fact_ids:
            (
                db.query(models.ChatPersonalCitation)
                .filter(
                    models.ChatPersonalCitation.account_id == account_id,
                    models.ChatPersonalCitation.memory_fact_id.in_(fact_ids),
                )
                .update(
                    {
                        models.ChatPersonalCitation.is_tombstoned: True,
                        models.ChatPersonalCitation.source_reference_id: None,
                        models.ChatPersonalCitation.label: "Source report is no longer available",
                        models.ChatPersonalCitation.excerpt: None,
                    },
                    synchronize_session=False,
                )
            )
        for fact in facts:
            fact.is_active = False
            fact.superseded_at = fact.superseded_at or now
            fact.source_candidate_id = None
            fact.source_reference_id = None
            fact.title = "Deleted report"
            fact.details = {"tombstoned": True}
        record.display_filename = "Deleted report"
        record.record_type = None
        record.record_date = None
        record.issuer_name = None

    # Delete source references, review histories, candidates, evidence, and observations.
    part_ids = [part.id for part in parts]
    if part_ids:
        (
            db.query(models.SourceReference)
            .filter(
                models.SourceReference.account_id == account_id,
                models.SourceReference.part_id.in_(part_ids),
            )
            .delete(synchronize_session=False)
        )

    meta_ids = [
        row_id
        for (row_id,) in db.query(models.DocumentMetadataCandidate.id).filter(
            models.DocumentMetadataCandidate.ingestion_id == ingestion.id,
            models.DocumentMetadataCandidate.account_id == account_id,
        )
    ]
    if meta_ids:
        (
            db.query(models.DocumentMetadataReview)
            .filter(
                models.DocumentMetadataReview.account_id == account_id,
                models.DocumentMetadataReview.candidate_id.in_(meta_ids),
            )
            .delete(synchronize_session=False)
        )
        (
            db.query(models.DocumentMetadataCandidate)
            .filter(models.DocumentMetadataCandidate.id.in_(meta_ids))
            .delete(synchronize_session=False)
        )

    mem_ids = [
        row_id
        for (row_id,) in db.query(models.MemoryCandidate.id).filter(
            models.MemoryCandidate.ingestion_id == ingestion.id,
            models.MemoryCandidate.account_id == account_id,
        )
    ]
    if mem_ids:
        (
            db.query(models.MemoryCandidateReview)
            .filter(
                models.MemoryCandidateReview.account_id == account_id,
                models.MemoryCandidateReview.candidate_id.in_(mem_ids),
            )
            .delete(synchronize_session=False)
        )
        (
            db.query(models.MemoryCandidate)
            .filter(models.MemoryCandidate.id.in_(mem_ids))
            .delete(synchronize_session=False)
        )

    (
        db.query(models.PatientEvidence)
        .filter(
            models.PatientEvidence.ingestion_id == ingestion.id,
            models.PatientEvidence.account_id == account_id,
        )
        .delete(synchronize_session=False)
    )
    (
        db.query(models.IngestionAssignment)
        .filter(
            models.IngestionAssignment.ingestion_id == ingestion.id,
            models.IngestionAssignment.account_id == account_id,
        )
        .delete(synchronize_session=False)
    )
    # Break self-referential superseded_by_id links before deleting MetricObservation rows.
    (
        db.query(models.MetricObservation)
        .filter(
            models.MetricObservation.ingestion_id == ingestion.id,
            models.MetricObservation.account_id == account_id,
        )
        .update({models.MetricObservation.superseded_by_id: None}, synchronize_session=False)
    )
    (
        db.query(models.MetricObservation)
        .filter(
            models.MetricObservation.ingestion_id == ingestion.id,
            models.MetricObservation.account_id == account_id,
        )
        .delete(synchronize_session=False)
    )
    (
        db.query(models.TelegramMediaGroupPart)
        .filter(
            models.TelegramMediaGroupPart.finalized_ingestion_id == ingestion.id,
            models.TelegramMediaGroupPart.account_id == account_id,
        )
        .delete(synchronize_session=False)
    )
    # Tombstone ABHA external document references without PHI so late/replayed callbacks
    # never resurrect a deleted report.
    (
        db.query(models.AbhaExternalDocument)
        .filter(
            models.AbhaExternalDocument.ingestion_id == ingestion.id,
            models.AbhaExternalDocument.account_id == account_id,
        )
        .update(
            {
                models.AbhaExternalDocument.deleted_at: now,
                models.AbhaExternalDocument.care_context_ref: "deleted",
                models.AbhaExternalDocument.consent_artefact_id: None,
            },
            synchronize_session=False,
        )
    )

    # Scrub sensitive source provenance filenames/hashes while keeping keys until storage purge succeeds.
    pending_object_keys: list[str] = []
    for part in parts:
        part.original_filename = "deleted"
        part.sha256 = "0" * 64
        if part.object_key:
            pending_object_keys.append(part.object_key)

    for attempt in attempts:
        if attempt.raw_output_object_key:
            pending_object_keys.append(attempt.raw_output_object_key)

    ingestion.tombstoned_at = now
    ingestion.display_filename = "Deleted report"
    ingestion.user_context = None
    if ingestion.extraction_state in {"queued", "extracting", "retrying"}:
        ingestion.extraction_state = "cancelled"

    cleanup_job = create_deletion_cleanup_job(
        db,
        account_id=account_id,
        ingestion_id=ingestion.id,
        pending_object_keys=pending_object_keys,
    )

    db.commit()

    purged_count = execute_deletion_cleanup_job(
        db,
        job=cleanup_job,
        storage=storage,
        apply_worker_rls=False,
    )

    return ReportDeleteRead(
        ingestion_id=ingestion.id,
        tombstoned_at=now,
        purged_objects=purged_count,
    )
