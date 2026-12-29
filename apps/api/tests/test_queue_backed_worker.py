"""Tests for queue-backed extraction worker orchestration, leases, retries, callbacks, and privacy."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models
from app.config import REQUIRED_BEDROCK_MODEL_ID, REQUIRED_PRODUCTION_REGION, Settings
from app.services.drive import delete_ingestion
from app.services.queue_worker import (
    LOST_DISPATCH_STALE_SECONDS,
    OUTBOX_RETENTION_DAYS,
    PHASE_LEASE_SECONDS,
    PROHIBITED_PHI_KEYS,
    RETRYABLE_FAILURE_CODES,
    TERMINAL_FAILURE_CODES,
    TEXTRACT_WAIT_TIMEOUT_SECONDS,
    TEXTRACT_WAIT_WARNING_SECONDS,
    TOMBSTONE_RETENTION_DAYS,
    InMemoryQueueDispatcher,
    ManifestValidationError,
    QueueConfigurationError,
    SqsQueueDispatcher,
    build_queue_dispatcher,
    claim_job_phase,
    classify_failure,
    complete_attempt_publication,
    compute_retry_delay_seconds,
    create_successor_job_generation,
    derive_textract_client_token,
    dispatch_pending_outbox_events,
    emit_worker_telemetry,
    enqueue_logical_document_job,
    handle_textract_callback,
    public_job_status_payload,
    purge_expired_queue_records,
    reconcile_lost_dispatches,
    reconcile_textract_waits,
    record_attempt_failure,
    recover_expired_leases,
    renew_phase_lease,
    serialize_callback_message,
    serialize_dispatch_message,
    submit_textract_phase,
    transition_attempt_phase,
    verify_logical_document_manifest,
)
from app.storage import LocalPrivateStorage

PROJECT_ROOT = Path(__file__).resolve().parents[1]

MINIMAL_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
    b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
    b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >> endobj\n"
    b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n"
    b"0000000058 00000 n \n0000000115 00000 n \n"
    b"trailer << /Size 4 /Root 1 0 R >>\nstartxref\n183\n%%EOF\n"
)


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 8, 10, 10, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: int) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _migrated_session(tmp_path: Path, name: str = "queue.db") -> tuple[object, Session]:
    db_url = f"sqlite:///{tmp_path / name}"
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_url"] = db_url
    command.upgrade(config, "head")
    engine = create_engine(db_url)
    return engine, Session(engine)


def _seed_web_ingestion(
    db: Session,
    *,
    account_id: str = "acc-1",
    source_channel: str = "direct_file",
    upload_state: str = "complete",
    authorization_basis: str = "authenticated_web_upload",
    part_specs: list[tuple[int, str, bytes]] | None = None,
    storage: LocalPrivateStorage | None = None,
) -> models.Ingestion:
    account = db.query(models.Account).filter(models.Account.id == account_id).one_or_none()
    if account is None:
        account = models.Account(id=account_id)
        db.add(account)
        db.flush()

    identity_id = f"id-{account_id}"
    identity = (
        db.query(models.AuthIdentity).filter(models.AuthIdentity.id == identity_id).one_or_none()
    )
    if identity is None:
        identity = models.AuthIdentity(
            id=identity_id,
            account_id=account.id,
            provider="test",
            provider_subject=f"sub-{account_id}",
            verified_at=models.utcnow(),
        )
        db.add(identity)
        db.flush()

    ingestion = models.Ingestion(
        account_id=account.id,
        source_channel=source_channel,
        upload_state=upload_state,
        assignment_state="provisional",
        extraction_state="not_requested",
        display_filename="Asha_Rao_Lab_Report.pdf",
        completed_at=models.utcnow() if upload_state == "complete" else None,
    )
    db.add(ingestion)
    db.flush()

    specs = part_specs if part_specs is not None else [(0, "application/pdf", MINIMAL_PDF)]
    for ordinal, mime_type, content in specs:
        part_id = models.new_id()
        if storage is not None:
            stored = storage.save_bytes(
                account_id=account.id,
                ingestion_id=ingestion.id,
                part_id=part_id,
                filename=f"part-{ordinal}.bin",
                content=content,
            )
            bucket = stored.storage_bucket
            object_key = stored.object_key
        else:
            bucket = "private-medical-records"
            object_key = f"accounts/{account.id}/ingestions/{ingestion.id}/parts/{part_id}/obj"
        db.add(
            models.IngestionPart(
                id=part_id,
                account_id=account.id,
                ingestion_id=ingestion.id,
                actor_identity_id=identity.id,
                ordinal=ordinal,
                original_filename=f"Asha_Rao_page_{ordinal}.bin",
                detected_mime_type=mime_type,
                size_bytes=len(content),
                sha256=sha256(content).hexdigest(),
                storage_bucket=bucket,
                object_key=object_key,
                authorization_basis=authorization_basis,
                received_at=models.utcnow(),
            )
        )
    db.commit()
    db.refresh(ingestion)
    return ingestion


def _valid_production_settings(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "environment": "production",
        "database_url": "postgresql://app_user:secret@db.mumprojref123.supabase.co:5432/postgres",
        "storage_backend": "supabase",
        "supabase_data_boundary_enabled": True,
        "supabase_region": REQUIRED_PRODUCTION_REGION,
        "supabase_project_ref": "mumprojref123",
        "supabase_url": "https://mumprojref123.supabase.co",
        "supabase_storage_bucket": "private-medical-records",
        "supabase_service_storage_key": "storage-workload-secret-key",
        "supabase_signed_url_ttl_seconds": 60,
        "dev_auth_enabled": False,
        "production_extraction_enabled": True,
        "extraction_provider": "production",
        "extraction_run_inline": False,
        "extraction_queue_backend": "sqs",
        "aws_region": REQUIRED_PRODUCTION_REGION,
        "bedrock_model_id": REQUIRED_BEDROCK_MODEL_ID,
        "bedrock_zdr_verified": True,
        "aws_kms_key_arn": "arn:aws:kms:ap-south-1:123456789012:key/abc-123",
        "aws_textract_staging_bucket": "med-app-textract-staging-mumbai",
        "aws_textract_output_bucket": "med-app-textract-output-mumbai",
        "aws_textract_sns_topic_arn": "arn:aws:sns:ap-south-1:123456789012:textract-done",
        "aws_textract_sqs_queue_arn": "arn:aws:sqs:ap-south-1:123456789012:textract-queue",
        "aws_textract_role_arn": "arn:aws:iam::123456789012:role/textract-sns-publish",
        "aws_extraction_sqs_queue_url": "https://sqs.ap-south-1.amazonaws.com/123456789012/med-app-dispatch",
        "aws_extraction_dlq_url": "https://sqs.ap-south-1.amazonaws.com/123456789012/med-app-dlq",
        "aws_extraction_callback_sqs_queue_url": "https://sqs.ap-south-1.amazonaws.com/123456789012/med-app-callback",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 1. Immutable manifest validation & authenticated web-ingress enforcement
# ---------------------------------------------------------------------------


def test_manifest_enqueues_single_pdf_single_image_and_ordered_image_set(tmp_path):
    engine, db = _migrated_session(tmp_path)
    try:
        clock = _FakeClock()

        pdf_ing = _seed_web_ingestion(
            db,
            source_channel="direct_file",
            part_specs=[(0, "application/pdf", b"%PDF-1.4\npage1\n")],
        )
        job1, outbox1 = enqueue_logical_document_job(
            db, ingestion=pdf_ing, clock=clock, commit=True
        )
        assert job1.generation == 1
        assert job1.is_active_generation is True
        assert job1.max_attempts == 3
        assert job1.manifest_sha256 is not None and len(job1.manifest_sha256) == 64
        assert outbox1.status == "pending"
        assert outbox1.job_id == job1.id

        img_ing = _seed_web_ingestion(
            db,
            source_channel="camera",
            part_specs=[(0, "image/jpeg", b"\xff\xd8\xffpage0")],
        )
        job2, outbox2 = enqueue_logical_document_job(
            db, ingestion=img_ing, clock=clock, commit=True
        )
        assert job2.manifest_sha256 != job1.manifest_sha256
        assert outbox2.event_type == "extraction.dispatch"

        multi_img = _seed_web_ingestion(
            db,
            source_channel="camera",
            part_specs=[
                (0, "image/png", b"\x89PNGpage0"),
                (1, "image/png", b"\x89PNGpage1"),
                (2, "image/jpeg", b"\xff\xd8\xffpage2"),
            ],
        )
        job3, _outbox3 = enqueue_logical_document_job(
            db, ingestion=multi_img, clock=clock, commit=True
        )
        # Only one job + one outbox event for the entire multi-part logical document.
        assert (
            db.query(models.ExtractionJob)
            .filter(models.ExtractionJob.ingestion_id == multi_img.id)
            .count()
            == 1
        )
        assert (
            db.query(models.ExtractionOutboxEvent)
            .filter(models.ExtractionOutboxEvent.ingestion_id == multi_img.id)
            .count()
            == 1
        )

        # Mutating a finalized part (e.g. changing sha256 or reordering) is rejected.
        part0 = (
            db.query(models.IngestionPart)
            .filter(
                models.IngestionPart.ingestion_id == multi_img.id,
                models.IngestionPart.ordinal == 0,
            )
            .one()
        )
        part0.sha256 = "f" * 64
        db.commit()
        with pytest.raises(ManifestValidationError, match="mutated"):
            verify_logical_document_manifest(
                db,
                ingestion=multi_img,
                expected_manifest_sha256=job3.manifest_sha256,
            )
    finally:
        db.close()
        engine.dispose()


def test_manifest_rejects_non_web_ingress_incomplete_parts_and_ownership_mismatch(tmp_path):
    engine, db = _migrated_session(tmp_path)
    try:
        for channel in ("telegram", "abha"):
            ing = _seed_web_ingestion(db, source_channel=channel)
            with pytest.raises(ManifestValidationError, match="direct_file or camera"):
                enqueue_logical_document_job(db, ingestion=ing)

        wrong_basis = _seed_web_ingestion(db, authorization_basis="external_connector")
        with pytest.raises(ManifestValidationError, match="authenticated_web_upload"):
            enqueue_logical_document_job(db, ingestion=wrong_basis)

        incomplete = _seed_web_ingestion(db, upload_state="receiving")
        with pytest.raises(ManifestValidationError, match="upload-complete"):
            enqueue_logical_document_job(db, ingestion=incomplete)

        no_parts = _seed_web_ingestion(db, part_specs=[])
        with pytest.raises(ManifestValidationError, match="no source parts"):
            enqueue_logical_document_job(db, ingestion=no_parts)

        gap_ordinals = _seed_web_ingestion(
            db,
            part_specs=[(0, "image/png", b"a"), (2, "image/png", b"b")],
        )
        with pytest.raises(ManifestValidationError, match="contiguous"):
            enqueue_logical_document_job(db, ingestion=gap_ordinals)

        # Ownership mismatch on a source part is rejected.
        db.add(models.Account(id="acc-other"))
        db.commit()
        owned = _seed_web_ingestion(db, account_id="acc-1")
        part = (
            db.query(models.IngestionPart)
            .filter(models.IngestionPart.ingestion_id == owned.id)
            .one()
        )
        part.account_id = "acc-other"
        db.commit()
        with pytest.raises(ManifestValidationError, match="account_id"):
            enqueue_logical_document_job(db, ingestion=owned)
    finally:
        db.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# 2. Transactional outbox outage recovery & 10-minute lost-dispatch reconciliation
# ---------------------------------------------------------------------------


def test_outbox_dispatch_outage_recovery_and_10_min_lost_dispatch_reconciler(tmp_path):
    engine, db = _migrated_session(tmp_path)
    try:
        clock = _FakeClock()
        dispatcher = InMemoryQueueDispatcher(environment="test")
        ing = _seed_web_ingestion(db)
        job, outbox = enqueue_logical_document_job(db, ingestion=ing, clock=clock, commit=True)

        # Simulate SQS outage: outbox stays pending.
        dispatcher.fail_next_dispatch = True
        assert dispatch_pending_outbox_events(db, dispatcher=dispatcher, clock=clock) == 0
        db.refresh(outbox)
        assert outbox.status == "pending"
        assert dispatcher.dispatched_messages == []

        # Outage clears: outbox dispatches idempotently.
        assert dispatch_pending_outbox_events(db, dispatcher=dispatcher, clock=clock) == 1
        db.refresh(outbox)
        assert outbox.status == "dispatched"
        assert len(dispatcher.dispatched_messages) == 1

        # Before 10 minutes: reconciler does not create a redispatch.
        clock.advance(seconds=LOST_DISPATCH_STALE_SECONDS - 1)
        assert reconcile_lost_dispatches(db, clock=clock) == []

        # At 10 minutes with job still unclaimed: reconciler creates a new idempotent event.
        clock.advance(seconds=1)
        created = reconcile_lost_dispatches(db, clock=clock)
        assert len(created) == 1
        assert created[0].event_type == "extraction.redispatch"
        assert created[0].job_id == job.id
        assert created[0].status == "pending"

        # Calling reconciler again while pending exists is a no-op.
        assert reconcile_lost_dispatches(db, clock=clock) == []

        # Dispatching the redispatch publishes a second physical message.
        assert dispatch_pending_outbox_events(db, dispatcher=dispatcher, clock=clock) == 1
        assert len(dispatcher.dispatched_messages) == 2
    finally:
        db.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# 3. Exclusive phase claims, lease renewal, and expired-lease recovery
# ---------------------------------------------------------------------------


def test_concurrent_claims_lease_renewal_and_expired_lease_recovery(tmp_path):
    engine, db = _migrated_session(tmp_path)
    try:
        clock = _FakeClock()
        ing = _seed_web_ingestion(db)
        job, _ = enqueue_logical_document_job(db, ingestion=ing, clock=clock, commit=True)

        # Worker A claims; concurrent Worker B gets None.
        attempt = claim_job_phase(db, job_id=job.id, worker_id="worker-a", clock=clock)
        assert attempt is not None
        assert attempt.attempt_number == 1
        assert attempt.claim_token is not None
        assert attempt.claimed_by == "worker-a"

        second_claim = claim_job_phase(db, job_id=job.id, worker_id="worker-b", clock=clock)
        assert second_claim is None

        # Lease renewal succeeds with valid token and fails with wrong token.
        clock.advance(seconds=60)
        assert (
            renew_phase_lease(
                db,
                attempt_id=attempt.id,
                claim_token="wrong-token",
                clock=clock,
            )
            is False
        )
        assert (
            renew_phase_lease(
                db,
                attempt_id=attempt.id,
                claim_token=attempt.claim_token,
                clock=clock,
            )
            is True
        )

        # Phase transition succeeds while lease is live.
        assert (
            transition_attempt_phase(
                db,
                attempt_id=attempt.id,
                claim_token=attempt.claim_token,
                next_phase="native_extracting",
                processing_method="native_text",
                routing_reason="native_pdf_quality_gate_passed",
                clock=clock,
            )
            is True
        )

        # Advance past the 5-minute lease without renewal -> worker loses claim.
        clock.advance(seconds=PHASE_LEASE_SECONDS + 1)
        assert (
            transition_attempt_phase(
                db,
                attempt_id=attempt.id,
                claim_token=attempt.claim_token,
                next_phase="model_extracting",
                clock=clock,
            )
            is False
        )

        # Expired-lease recovery records interrupted_claim and schedules attempt 2.
        recovered = recover_expired_leases(db, clock=clock, jitter_fn=lambda: 1.0)
        assert [row.id for row in recovered] == [attempt.id]
        db.refresh(attempt)
        db.refresh(job)
        assert attempt.status == "retryable_failed"
        assert attempt.failure_code == "interrupted_claim"
        assert attempt.retry_delay_seconds == 30
        assert job.status == "retrying"
        assert job.active_attempt_id is None
    finally:
        db.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# 4. Exact 3-attempt retry policy, jitter bounds, and terminal no-retry
# ---------------------------------------------------------------------------


def test_exact_three_attempt_exhaustion_with_fake_clock_and_jitter_bounds(tmp_path):
    engine, db = _migrated_session(tmp_path)
    try:
        clock = _FakeClock()
        ing = _seed_web_ingestion(db)
        job, _ = enqueue_logical_document_job(db, ingestion=ing, clock=clock, commit=True)

        # Verify jitter bounds for attempt 1 (24-36s) and attempt 2 (96-144s).
        assert compute_retry_delay_seconds(1, jitter_fn=lambda: 0.8) == 24
        assert compute_retry_delay_seconds(1, jitter_fn=lambda: 1.2) == 36
        assert compute_retry_delay_seconds(2, jitter_fn=lambda: 0.8) == 96
        assert compute_retry_delay_seconds(2, jitter_fn=lambda: 1.2) == 144
        with pytest.raises(ValueError, match="No automatic retry delay"):
            compute_retry_delay_seconds(3, jitter_fn=lambda: 1.0)

        # Attempt 1 transient failure -> delay 36s (30 * 1.2), public status 'retrying'.
        a1 = claim_job_phase(db, job_id=job.id, worker_id="w1", clock=clock)
        assert a1 is not None and a1.attempt_number == 1 and a1.claim_token is not None
        record_attempt_failure(
            db,
            attempt_id=a1.id,
            claim_token=a1.claim_token,
            failure_code="provider_throttled",
            clock=clock,
            jitter_fn=lambda: 1.2,
        )
        db.refresh(job)
        db.refresh(a1)
        assert job.status == "retrying"
        assert a1.retry_delay_seconds == 36
        public_view = public_job_status_payload(job)
        assert public_view["status"] == "retrying"
        assert "next_retry_at" not in public_view
        assert "retry_delay_seconds" not in public_view
        assert "claim_token" not in public_view

        # Cannot claim before next_retry_at.
        clock.advance(seconds=35)
        assert claim_job_phase(db, job_id=job.id, worker_id="w1", clock=clock) is None

        # Attempt 2 transient failure -> delay 96s (120 * 0.8).
        clock.advance(seconds=1)
        a2 = claim_job_phase(db, job_id=job.id, worker_id="w1", clock=clock)
        assert a2 is not None and a2.attempt_number == 2 and a2.claim_token is not None
        record_attempt_failure(
            db,
            attempt_id=a2.id,
            claim_token=a2.claim_token,
            failure_code="http_429",
            clock=clock,
            jitter_fn=lambda: 0.8,
        )
        db.refresh(job)
        db.refresh(a2)
        assert job.status == "retrying"
        assert a2.retry_delay_seconds == 96

        # Attempt 3 transient failure -> terminal retry_exhausted, no automatic attempt 4.
        clock.advance(seconds=96)
        a3 = claim_job_phase(db, job_id=job.id, worker_id="w1", clock=clock)
        assert a3 is not None and a3.attempt_number == 3 and a3.claim_token is not None
        record_attempt_failure(
            db,
            attempt_id=a3.id,
            claim_token=a3.claim_token,
            failure_code="provider_5xx",
            clock=clock,
            jitter_fn=lambda: 1.0,
        )
        db.refresh(job)
        db.refresh(a3)
        assert job.status == "failed"
        assert job.failure_code == "retry_exhausted"
        assert a3.status == "terminal_failed"
        assert a3.failure_code == "provider_5xx"
        assert claim_job_phase(db, job_id=job.id, worker_id="w1", clock=clock) is None

        envelopes = db.query(models.SafeFailureEnvelope).filter_by(job_id=job.id).all()
        assert len(envelopes) == 1
        assert envelopes[0].failure_code == "retry_exhausted"
    finally:
        db.close()
        engine.dispose()


def test_terminal_failures_never_retry_automatically(tmp_path):
    engine, db = _migrated_session(tmp_path)
    try:
        for code in RETRYABLE_FAILURE_CODES:
            assert classify_failure(code) == ("retryable", code)
        for code in TERMINAL_FAILURE_CODES:
            assert classify_failure(code) == ("terminal", code)

        clock = _FakeClock()
        for code in (
            "corrupt_document",
            "access_denied",
            "zdr_unverified",
            "invalid_schema_output",
            "invalid_source_reference",
        ):
            ing = _seed_web_ingestion(db)
            job, _ = enqueue_logical_document_job(db, ingestion=ing, clock=clock, commit=True)
            attempt = claim_job_phase(db, job_id=job.id, worker_id="w1", clock=clock)
            assert attempt is not None and attempt.claim_token is not None
            record_attempt_failure(
                db,
                attempt_id=attempt.id,
                claim_token=attempt.claim_token,
                failure_code=code,
                clock=clock,
            )
            db.refresh(job)
            assert job.status == "failed"
            assert job.failure_code == code
            assert job.next_retry_at is None
            assert (
                db.query(models.ExtractionAttempt)
                .filter(models.ExtractionAttempt.job_id == job.id)
                .count()
                == 1
            )
    finally:
        db.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# 5. Explicit successor job generation, unique active generation, & supersession
# ---------------------------------------------------------------------------


def test_explicit_successor_generation_supersession_and_failed_replacement_preservation(tmp_path):
    engine, db = _migrated_session(tmp_path)
    try:
        clock = _FakeClock()
        ing = _seed_web_ingestion(db)
        gen1, _ = enqueue_logical_document_job(db, ingestion=ing, clock=clock, commit=True)

        # Partial unique index enforces at most one active generation per ingestion.
        duplicate_active = models.ExtractionJob(
            account_id=ing.account_id,
            ingestion_id=ing.id,
            generation=2,
            is_active_generation=True,
            status="queued",
        )
        db.add(duplicate_active)
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

        # Fail gen1 terminally.
        a1 = claim_job_phase(db, job_id=gen1.id, worker_id="w1", clock=clock)
        assert a1 is not None and a1.claim_token is not None
        record_attempt_failure(
            db,
            attempt_id=a1.id,
            claim_token=a1.claim_token,
            failure_code="invalid_schema_output",
            clock=clock,
        )

        # Explicit retry creates linked gen2 with fresh 3-attempt budget and preserves gen1 history.
        gen2, outbox2 = create_successor_job_generation(
            db, parent_job_id=gen1.id, account_id=ing.account_id, clock=clock
        )
        db.refresh(gen1)
        assert gen1.status == "failed"
        assert gen1.is_active_generation is False
        assert gen2.parent_job_id == gen1.id
        assert gen2.generation == 2
        assert gen2.manifest_sha256 == gen1.manifest_sha256
        assert gen2.max_attempts == 3
        assert gen2.is_active_generation is True
        assert outbox2.job_id == gen2.id

        # Publish gen2 successfully.
        a2 = claim_job_phase(db, job_id=gen2.id, worker_id="w1", clock=clock)
        assert a2 is not None and a2.claim_token is not None
        complete_attempt_publication(db, attempt_id=a2.id, claim_token=a2.claim_token, clock=clock)
        db.refresh(gen2)
        db.refresh(ing)
        assert gen2.status == "ready"
        assert ing.extraction_state == "ready"

        # Spawn gen3 re-extraction; if gen3 fails, prior ready gen2 and ingestion stay 'ready'.
        gen3, _ = create_successor_job_generation(
            db, parent_job_id=gen2.id, account_id=ing.account_id, clock=clock
        )
        a3 = claim_job_phase(db, job_id=gen3.id, worker_id="w1", clock=clock)
        assert a3 is not None and a3.claim_token is not None
        record_attempt_failure(
            db,
            attempt_id=a3.id,
            claim_token=a3.claim_token,
            failure_code="invalid_source_reference",
            clock=clock,
        )
        db.refresh(gen2)
        db.refresh(gen3)
        db.refresh(ing)
        assert gen3.status == "failed"
        assert gen2.status == "ready"
        assert ing.extraction_state == "ready"

        # Spawn gen4 and succeed -> gen2 is atomically marked superseded.
        gen4, _ = create_successor_job_generation(
            db, parent_job_id=gen3.id, account_id=ing.account_id, clock=clock
        )
        a4 = claim_job_phase(db, job_id=gen4.id, worker_id="w1", clock=clock)
        assert a4 is not None and a4.claim_token is not None
        complete_attempt_publication(db, attempt_id=a4.id, claim_token=a4.claim_token, clock=clock)
        db.refresh(gen2)
        db.refresh(gen4)
        assert gen4.status == "ready"
        assert gen2.status == "superseded"
    finally:
        db.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# 6. Async Textract submission, validated callbacks, 30m warn & 60m timeout
# ---------------------------------------------------------------------------


def test_async_textract_submit_callback_dedupe_mismatch_and_continuation(tmp_path):
    engine, db = _migrated_session(tmp_path)
    try:
        clock = _FakeClock()
        ing = _seed_web_ingestion(db)
        job, _ = enqueue_logical_document_job(db, ingestion=ing, clock=clock, commit=True)

        attempt = claim_job_phase(db, job_id=job.id, worker_id="w1", clock=clock)
        assert attempt is not None and attempt.claim_token is not None

        # Client token is deterministic and <= 64 chars.
        token1 = derive_textract_client_token(attempt.id)
        token2 = derive_textract_client_token(attempt.id)
        assert token1 == token2
        assert len(token1) <= 64

        # Submit Textract phase requires textract_submitting first -> claim-free waiting.
        with pytest.raises(PermissionError, match="textract_submitting"):
            submit_textract_phase(
                db,
                attempt_id=attempt.id,
                claim_token=attempt.claim_token,
                textract_job_id="tx-job-101",
                clock=clock,
            )
        assert (
            transition_attempt_phase(
                db,
                attempt_id=attempt.id,
                claim_token=attempt.claim_token,
                next_phase="textract_submitting",
                clock=clock,
            )
            is True
        )
        submit_textract_phase(
            db,
            attempt_id=attempt.id,
            claim_token=attempt.claim_token,
            textract_job_id="tx-job-101",
            clock=clock,
        )
        db.refresh(attempt)
        assert attempt.internal_phase == "textract_waiting"
        assert attempt.claim_token is None
        assert attempt.claimed_by is None
        assert attempt.lease_expires_at is None
        assert attempt.waiting_since is not None

        # Cannot claim while still in textract_waiting.
        assert claim_job_phase(db, job_id=job.id, worker_id="w2", clock=clock) is None

        # Mismatched provider job id is ignored harmlessly.
        mismatch = handle_textract_callback(
            db,
            textract_job_id="tx-job-WRONG",
            status="SUCCEEDED",
            callback_dedupe_key="cb-wrong-1",
            attempt_id=attempt.id,
            clock=clock,
        )
        assert mismatch["action"] == "ack_mismatch"

        # Valid SUCCEEDED callback advances to textract_collecting with 1 continuation outbox.
        ok = handle_textract_callback(
            db,
            textract_job_id="tx-job-101",
            status="SUCCEEDED",
            callback_dedupe_key="cb-ok-1",
            clock=clock,
        )
        assert ok["action"] == "continued"

        # Duplicate callback is acknowledged idempotently.
        dup = handle_textract_callback(
            db,
            textract_job_id="tx-job-101",
            status="SUCCEEDED",
            callback_dedupe_key="cb-ok-1",
            clock=clock,
        )
        assert dup["action"] == "ack_duplicate"

        # Worker resumes the SAME attempt in textract_collecting and publishes.
        resumed = claim_job_phase(db, job_id=job.id, worker_id="w2", clock=clock)
        assert resumed is not None
        assert resumed.id == attempt.id
        assert resumed.attempt_number == 1
        assert resumed.internal_phase == "textract_collecting"
        assert resumed.claim_token is not None

        complete_attempt_publication(
            db, attempt_id=resumed.id, claim_token=resumed.claim_token, clock=clock
        )

        # Late callback after publication is ignored without mutating published output.
        late = handle_textract_callback(
            db,
            textract_job_id="tx-job-101",
            status="FAILED",
            callback_dedupe_key="cb-late-2",
            attempt_id=attempt.id,
            clock=clock,
        )
        assert late["action"] == "ack_ignored_terminal_or_cancelled"
        db.refresh(job)
        assert job.status == "ready"
    finally:
        db.close()
        engine.dispose()


def test_textract_wait_30m_warning_and_60m_timeout_reconciliation(tmp_path, caplog):
    engine, db = _migrated_session(tmp_path)
    try:
        clock = _FakeClock()
        ing1 = _seed_web_ingestion(db)
        job1, _ = enqueue_logical_document_job(db, ingestion=ing1, clock=clock, commit=True)
        a1 = claim_job_phase(db, job_id=job1.id, worker_id="w1", clock=clock)
        assert a1 is not None and a1.claim_token is not None
        assert transition_attempt_phase(
            db,
            attempt_id=a1.id,
            claim_token=a1.claim_token,
            next_phase="textract_submitting",
            clock=clock,
        )
        submit_textract_phase(
            db, attempt_id=a1.id, claim_token=a1.claim_token, textract_job_id="tx-slow", clock=clock
        )

        ing2 = _seed_web_ingestion(db)
        job2, _ = enqueue_logical_document_job(db, ingestion=ing2, clock=clock, commit=True)
        a2 = claim_job_phase(db, job_id=job2.id, worker_id="w1", clock=clock)
        assert a2 is not None and a2.claim_token is not None
        assert transition_attempt_phase(
            db,
            attempt_id=a2.id,
            claim_token=a2.claim_token,
            next_phase="textract_submitting",
            clock=clock,
        )
        submit_textract_phase(
            db, attempt_id=a2.id, claim_token=a2.claim_token, textract_job_id="tx-done", clock=clock
        )

        # At 30 minutes: warning telemetry emitted, neither attempt timed out.
        clock.advance(seconds=TEXTRACT_WAIT_WARNING_SECONDS)
        worker_logger = logging.getLogger("app.services.queue_worker")
        worker_logger.disabled = False
        worker_logger.addHandler(caplog.handler)
        try:
            with caplog.at_level(logging.INFO, logger="app.services.queue_worker"):
                warn_res = reconcile_textract_waits(db, clock=clock)
        finally:
            worker_logger.removeHandler(caplog.handler)
        assert set(warn_res["warned"]) == {a1.id, a2.id}
        assert warn_res["timed_out"] == []
        assert "textract_wait_warning_30m" in caplog.text

        # At 60 minutes: tx-done continues via provider status check; tx-slow times out transiently.
        clock.advance(seconds=TEXTRACT_WAIT_TIMEOUT_SECONDS - TEXTRACT_WAIT_WARNING_SECONDS)
        reconcile_res = reconcile_textract_waits(
            db,
            clock=clock,
            check_provider_status=lambda tx_id: (
                "SUCCEEDED" if tx_id == "tx-done" else "IN_PROGRESS"
            ),
            jitter_fn=lambda: 1.0,
        )
        assert reconcile_res["continued"] == [a2.id]
        assert reconcile_res["timed_out"] == [a1.id]

        db.refresh(job1)
        db.refresh(a1)
        db.refresh(a2)
        assert job1.status == "retrying"
        assert a1.failure_code == "textract_callback_timeout"
        assert a2.internal_phase == "textract_collecting"
    finally:
        db.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# 7. Synchronous deletion cancellation, tombstone replay block, & retention purge
# ---------------------------------------------------------------------------


def test_delete_ingestion_cancels_outbox_creates_tombstone_and_purges_on_expiry(tmp_path):
    engine, db = _migrated_session(tmp_path)
    try:
        storage = LocalPrivateStorage(
            Settings(environment="test", local_storage_root=str(tmp_path / "storage"))
        )
        clock = _FakeClock(start=datetime.now(UTC))
        ing = _seed_web_ingestion(db, storage=storage)
        job, outbox = enqueue_logical_document_job(db, ingestion=ing, clock=clock, commit=True)

        attempt = claim_job_phase(db, job_id=job.id, worker_id="w1", clock=clock)
        assert attempt is not None and attempt.claim_token is not None
        assert transition_attempt_phase(
            db,
            attempt_id=attempt.id,
            claim_token=attempt.claim_token,
            next_phase="textract_submitting",
            clock=clock,
        )
        submit_textract_phase(
            db,
            attempt_id=attempt.id,
            claim_token=attempt.claim_token,
            textract_job_id="tx-del",
            clock=clock,
        )

        delete_ingestion(db, account_id=ing.account_id, ingestion_id=ing.id, storage=storage)

        db.refresh(job)
        db.refresh(attempt)
        db.refresh(outbox)
        assert job.status == "cancelled"
        assert attempt.status == "cancelled"
        assert outbox.status == "cancelled"

        tombstone = (
            db.query(models.ExtractionJobTombstone)
            .filter(models.ExtractionJobTombstone.job_id == job.id)
            .one()
        )
        assert tombstone.ingestion_id == ing.id

        # Late claims and late callbacks are blocked/ignored without reading source files.
        assert claim_job_phase(db, job_id=job.id, worker_id="w2", clock=clock) is None
        late_cb = handle_textract_callback(
            db,
            textract_job_id="tx-del",
            status="SUCCEEDED",
            callback_dedupe_key="cb-after-delete",
            attempt_id=attempt.id,
            clock=clock,
        )
        assert late_cb["action"] == "ack_ignored_terminal_or_cancelled"

        # Retention purge: outbox & callback events expire at 30 days, tombstone at 90 days.
        now_created = tombstone.created_at
        assert purge_expired_queue_records(
            db, now=now_created + timedelta(days=OUTBOX_RETENTION_DAYS - 1)
        ) == {"outbox_events": 0, "callback_events": 0, "tombstones": 0}

        after_30 = purge_expired_queue_records(
            db, now=now_created + timedelta(days=OUTBOX_RETENTION_DAYS + 1)
        )
        assert after_30 == {"outbox_events": 1, "callback_events": 0, "tombstones": 0}

        after_90 = purge_expired_queue_records(
            db, now=now_created + timedelta(days=TOMBSTONE_RETENTION_DAYS + 1)
        )
        assert after_90 == {"outbox_events": 0, "callback_events": 0, "tombstones": 1}
    finally:
        db.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# 8. Strict non-PHI serializer & telemetry log checks
# ---------------------------------------------------------------------------


def test_serializer_and_telemetry_reject_all_phi_categories(caplog):
    valid_dispatch = serialize_dispatch_message(
        event_id="evt-1",
        job_id="job-1",
        attempt_id="att-1",
        ingestion_id="ing-1",
        phase="queued",
        generation=1,
    )
    assert set(valid_dispatch.keys()) <= {
        "schema_version",
        "event_id",
        "event_type",
        "job_id",
        "attempt_id",
        "ingestion_id",
        "phase",
        "generation",
        "correlation_id",
    }

    valid_callback = serialize_callback_message(
        event_id="evt-2",
        job_id="job-1",
        attempt_id="att-1",
        ingestion_id="ing-1",
        phase="textract_collecting",
        generation=1,
        textract_job_id="tx-123",
        status="SUCCEEDED",
    )
    assert valid_callback["textract_job_id"] == "tx-123"

    for bad_key in sorted(PROHIBITED_PHI_KEYS):
        with pytest.raises(ValueError, match="Prohibited"):
            serialize_dispatch_message(
                event_id="evt-1",
                job_id="job-1",
                attempt_id="att-1",
                ingestion_id="ing-1",
                phase="queued",
                generation=1,
                **{bad_key: "secret-phi"},
            )

    # Embedded emails or URLs inside identifier fields are rejected.
    with pytest.raises(ValueError, match="Prohibited content"):
        serialize_dispatch_message(
            event_id="evt-1",
            job_id="asha.rao@example.com",
            attempt_id=None,
            ingestion_id="ing-1",
            phase="queued",
            generation=1,
        )
    with pytest.raises(ValueError, match="Prohibited content"):
        serialize_dispatch_message(
            event_id="evt-1",
            job_id="https://signed.example.com/report.pdf?token=secret",
            attempt_id=None,
            ingestion_id="ing-1",
            phase="queued",
            generation=1,
        )

    # Telemetry rejects prohibited PHI keys and emits clean non-PHI JSON.
    with pytest.raises(ValueError, match="Prohibited telemetry field"):
        emit_worker_telemetry("bad_event", patient_name="Asha Rao")

    worker_logger = logging.getLogger("app.services.queue_worker")
    worker_logger.disabled = False
    with caplog.at_level(logging.INFO, logger="app.services.queue_worker"):
        emit_worker_telemetry(
            "attempt_retry_scheduled",
            job_id="job-99",
            attempt_id="att-99",
            failure_code="provider_timeout",
            delay_seconds=30,
        )
    assert "Asha Rao" not in caplog.text
    assert "job-99" in caplog.text


# ---------------------------------------------------------------------------
# 9. Production startup validation, dispatcher guard, & PostgreSQL RLS DDL
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("override", "match"),
    [
        ({"extraction_queue_backend": "in_memory"}, "cannot be 'in_memory' in production"),
        ({"extraction_run_inline": True}, "EXTRACTION_RUN_INLINE must be false"),
        (
            {"aws_extraction_sqs_queue_url": None},
            "AWS_EXTRACTION_SQS_QUEUE_URL is required",
        ),
        (
            {
                "aws_extraction_sqs_queue_url": "https://sqs.us-east-1.amazonaws.com/123456789012/med-app-dispatch"
            },
            "must be a valid HTTPS SQS queue URL in 'ap-south-1'",
        ),
        (
            {
                "aws_extraction_dlq_url": "http://sqs.ap-south-1.amazonaws.com/123456789012/med-app-dlq"
            },
            "must be a valid HTTPS SQS queue URL in 'ap-south-1'",
        ),
        (
            {"aws_extraction_callback_sqs_queue_url": None},
            "AWS_EXTRACTION_CALLBACK_SQS_QUEUE_URL is required",
        ),
    ],
)
def test_production_startup_rejects_in_memory_inline_and_non_mumbai_sqs(override, match):
    with pytest.raises(ValidationError, match=match):
        Settings(**_valid_production_settings(**override))


def test_dispatcher_guards_block_in_memory_in_production_and_non_mumbai_sqs():
    prod_settings = Settings(**_valid_production_settings())
    dispatcher = build_queue_dispatcher(prod_settings)
    assert isinstance(dispatcher, SqsQueueDispatcher)

    with pytest.raises(QueueConfigurationError, match="prohibited in production"):
        InMemoryQueueDispatcher(environment="production")

    with pytest.raises(QueueConfigurationError, match="prohibited in production"):
        InMemoryQueueDispatcher(environment="local", production_extraction_enabled=True)

    with pytest.raises(QueueConfigurationError, match="ap-south-1"):
        SqsQueueDispatcher(
            aws_region="us-east-1",
            dispatch_queue_url="https://sqs.ap-south-1.amazonaws.com/123456789012/q1",
            callback_queue_url="https://sqs.ap-south-1.amazonaws.com/123456789012/q2",
        )


def test_postgresql_offline_migration_enables_rls_on_queue_worker_tables(capsys):
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_url"] = "postgresql+psycopg://user:pw@localhost:5432/med_app"

    command.upgrade(config, "head", sql=True)
    ddl = capsys.readouterr().out

    for table in (
        "extraction_outbox_events",
        "extraction_callback_events",
        "extraction_job_tombstones",
    ):
        assert f"CREATE TABLE {table}" in ddl
        assert f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY" in ddl
        assert f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY" in ddl
        assert f"CREATE POLICY {table}_account_isolation" in ddl

    assert "app_private.claim_pending_outbox_event_ids" in ddl
    assert "app_private.list_reconcilable_extraction_job_ids" in ddl
    assert "app_private.purge_expired_queue_records" in ddl


# ---------------------------------------------------------------------------
# 10. Review regression tests: due-time retry, stranded continuation, atomic guards,
#     manifest tamper on claim, telemetry value validation, & callback purge
# ---------------------------------------------------------------------------


def test_due_time_retry_dispatch_and_provider_message_id_persistence(tmp_path):
    engine, db = _migrated_session(tmp_path)
    try:
        clock = _FakeClock()
        dispatcher = InMemoryQueueDispatcher(environment="test")
        ing = _seed_web_ingestion(db)
        job, initial_outbox = enqueue_logical_document_job(
            db, ingestion=ing, clock=clock, commit=True
        )
        assert dispatch_pending_outbox_events(db, dispatcher=dispatcher, clock=clock) == 1
        db.refresh(initial_outbox)
        assert initial_outbox.provider_message_id == "mem-dispatch-1"

        attempt = claim_job_phase(db, job_id=job.id, worker_id="w1", clock=clock)
        assert attempt is not None and attempt.claim_token is not None
        record_attempt_failure(
            db,
            attempt_id=attempt.id,
            claim_token=attempt.claim_token,
            failure_code="provider_timeout",
            clock=clock,
            jitter_fn=lambda: 1.0,
        )

        # Retry outbox has available_at = t0 + 30s -> must NOT dispatch at +29s.
        clock.advance(seconds=29)
        assert dispatch_pending_outbox_events(db, dispatcher=dispatcher, clock=clock) == 0

        # At +30s -> dispatches and records provider_message_id.
        clock.advance(seconds=1)
        assert dispatch_pending_outbox_events(db, dispatcher=dispatcher, clock=clock) == 1
        retry_outbox = (
            db.query(models.ExtractionOutboxEvent)
            .filter(models.ExtractionOutboxEvent.event_type == "extraction.retry_dispatch")
            .one()
        )
        assert retry_outbox.status == "dispatched"
        assert retry_outbox.provider_message_id == "mem-dispatch-2"
    finally:
        db.close()
        engine.dispose()


def test_stranded_textract_collecting_continuation_reconciles_after_10_min(tmp_path):
    engine, db = _migrated_session(tmp_path)
    try:
        clock = _FakeClock()
        dispatcher = InMemoryQueueDispatcher(environment="test")
        ing = _seed_web_ingestion(db)
        job, _ = enqueue_logical_document_job(db, ingestion=ing, clock=clock, commit=True)
        dispatch_pending_outbox_events(db, dispatcher=dispatcher, clock=clock)

        attempt = claim_job_phase(db, job_id=job.id, worker_id="w1", clock=clock)
        assert attempt is not None and attempt.claim_token is not None
        assert transition_attempt_phase(
            db,
            attempt_id=attempt.id,
            claim_token=attempt.claim_token,
            next_phase="textract_submitting",
            clock=clock,
        )
        submit_textract_phase(
            db,
            attempt_id=attempt.id,
            claim_token=attempt.claim_token,
            textract_job_id="tx-strand-1",
            clock=clock,
        )
        handle_textract_callback(
            db,
            textract_job_id="tx-strand-1",
            status="SUCCEEDED",
            callback_dedupe_key="cb-strand-1",
            clock=clock,
        )
        assert dispatch_pending_outbox_events(db, dispatcher=dispatcher, clock=clock) == 1

        # Before 10 min -> no redispatch.
        clock.advance(seconds=LOST_DISPATCH_STALE_SECONDS - 1)
        assert reconcile_lost_dispatches(db, clock=clock) == []

        # At 10 min -> emits a new continuation outbox event for the stranded attempt.
        clock.advance(seconds=1)
        reconciled = reconcile_lost_dispatches(db, clock=clock)
        assert len(reconciled) == 1
        assert reconciled[0].event_type == "extraction.textract_continue"
        assert reconciled[0].payload["attempt_id"] == attempt.id
    finally:
        db.close()
        engine.dispose()


def test_stale_claim_token_and_expired_lease_rejected_across_mutations(tmp_path):
    engine, db = _migrated_session(tmp_path)
    try:
        clock = _FakeClock()
        ing = _seed_web_ingestion(db)
        job, _ = enqueue_logical_document_job(db, ingestion=ing, clock=clock, commit=True)
        attempt = claim_job_phase(db, job_id=job.id, worker_id="w1", clock=clock)
        assert attempt is not None and attempt.claim_token is not None
        live_token = attempt.claim_token

        # Wrong token rejected by all claim-guarded mutations.
        assert (
            renew_phase_lease(db, attempt_id=attempt.id, claim_token="stale", clock=clock) is False
        )
        assert (
            transition_attempt_phase(
                db,
                attempt_id=attempt.id,
                claim_token="stale",
                next_phase="textract_submitting",
                clock=clock,
            )
            is False
        )
        with pytest.raises(PermissionError):
            record_attempt_failure(
                db,
                attempt_id=attempt.id,
                claim_token="stale",
                failure_code="provider_timeout",
                clock=clock,
            )
        with pytest.raises(PermissionError):
            complete_attempt_publication(
                db, attempt_id=attempt.id, claim_token="stale", clock=clock
            )

        # Advance past lease expiry -> even original token is rejected atomically.
        clock.advance(seconds=PHASE_LEASE_SECONDS + 1)
        assert (
            renew_phase_lease(db, attempt_id=attempt.id, claim_token=live_token, clock=clock)
            is False
        )
        with pytest.raises(PermissionError):
            complete_attempt_publication(
                db, attempt_id=attempt.id, claim_token=live_token, clock=clock
            )
        with pytest.raises(PermissionError):
            record_attempt_failure(
                db,
                attempt_id=attempt.id,
                claim_token=live_token,
                failure_code="provider_timeout",
                clock=clock,
            )
    finally:
        db.close()
        engine.dispose()


def test_manifest_tamper_detected_during_claim_job_phase(tmp_path):
    engine, db = _migrated_session(tmp_path)
    try:
        clock = _FakeClock()
        ing = _seed_web_ingestion(db)
        job, _ = enqueue_logical_document_job(db, ingestion=ing, clock=clock, commit=True)

        # Tamper with finalized part sha256 before worker claims job.
        part = (
            db.query(models.IngestionPart).filter(models.IngestionPart.ingestion_id == ing.id).one()
        )
        part.sha256 = "0" * 64
        db.commit()

        assert claim_job_phase(db, job_id=job.id, worker_id="w1", clock=clock) is None
        db.refresh(job)
        assert job.status == "failed"
        assert job.failure_code == "invalid_document_input"
        assert (
            db.query(models.SafeFailureEnvelope).filter_by(job_id=job.id).one().failure_code
            == "invalid_document_input"
        )
    finally:
        db.close()
        engine.dispose()


def test_callback_event_30_day_purge_and_telemetry_value_validation(tmp_path):
    engine, db = _migrated_session(tmp_path)
    try:
        clock = _FakeClock()
        ing = _seed_web_ingestion(db)
        job, _ = enqueue_logical_document_job(db, ingestion=ing, clock=clock, commit=True)
        attempt = claim_job_phase(db, job_id=job.id, worker_id="w1", clock=clock)
        assert attempt is not None and attempt.claim_token is not None
        assert transition_attempt_phase(
            db,
            attempt_id=attempt.id,
            claim_token=attempt.claim_token,
            next_phase="textract_submitting",
            clock=clock,
        )
        submit_textract_phase(
            db,
            attempt_id=attempt.id,
            claim_token=attempt.claim_token,
            textract_job_id="tx-cb-purge",
            clock=clock,
        )

        # Invalid callback status rejected.
        with pytest.raises(ValueError, match="Unsupported Textract callback status"):
            handle_textract_callback(
                db,
                textract_job_id="tx-cb-purge",
                status="UNKNOWN_STATUS",
                callback_dedupe_key="cb-bad",
                clock=clock,
            )

        handle_textract_callback(
            db,
            textract_job_id="tx-cb-purge",
            status="SUCCEEDED",
            callback_dedupe_key="cb-purge-1",
            clock=clock,
        )
        assert db.query(models.ExtractionCallbackEvent).count() == 1

        # Purged after 30 days.
        clock.advance(days=OUTBOX_RETENTION_DAYS + 1)
        purged = purge_expired_queue_records(db, clock=clock)
        assert purged["callback_events"] == 1
        assert db.query(models.ExtractionCallbackEvent).count() == 0

        # Telemetry rejects PHI values in allowed fields.
        with pytest.raises(ValueError, match="Prohibited content"):
            emit_worker_telemetry("test_evt", failure_code="asha.rao@example.com")
        with pytest.raises(ValueError, match="Non-opaque"):
            emit_worker_telemetry("test_evt", failure_code="Patient Asha Rao HbA1c 8.4%")
    finally:
        db.close()
        engine.dispose()
