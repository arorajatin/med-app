"""Durable deletion cleanup outbox and 30-day non-PHI failure envelope retention."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from app import models
from app.services.rls import (
    WORKER_CLEANUP_ROLE,
    apply_worker_rls_context,
    claim_pending_cleanup_job_ids,
)
from app.storage import PrivateStorage, PrivateStorageError

FAILURE_ENVELOPE_TTL_DAYS = 30
ALLOWED_FAILURE_STAGES = frozenset({"upload", "extraction", "storage", "cleanup"})
ALLOWED_FAILURE_SOURCE_CHANNELS = frozenset({"direct_file", "camera", "telegram", "abha"})
_SAFE_CODE_RE = re.compile(r"^[a-z0-9_.-]{1,80}$")


def _sanitize_failure_code(code: str) -> str:
    cleaned = code.strip().lower()
    if _SAFE_CODE_RE.match(cleaned):
        return cleaned
    return "unknown_failure"


def record_safe_failure_envelope(
    db: Session,
    *,
    account_id: str,
    stage: str,
    failure_code: str,
    ingestion_id: str | None = None,
    job_id: str | None = None,
    source_channel: str | None = None,
    now: datetime | None = None,
    commit: bool = True,
) -> models.SafeFailureEnvelope:
    """Persist strictly non-PHI failure metadata with a 30-day expiry."""

    if stage not in ALLOWED_FAILURE_STAGES:
        raise ValueError(f"Unsupported failure envelope stage: {stage!r}")
    if source_channel is not None and source_channel not in ALLOWED_FAILURE_SOURCE_CHANNELS:
        raise ValueError(f"Unsupported failure envelope source_channel: {source_channel!r}")

    created = now or datetime.now(UTC)
    envelope = models.SafeFailureEnvelope(
        account_id=account_id,
        ingestion_id=ingestion_id,
        job_id=job_id,
        stage=stage,
        source_channel=source_channel,
        failure_code=_sanitize_failure_code(failure_code),
        created_at=created,
        expires_at=created + timedelta(days=FAILURE_ENVELOPE_TTL_DAYS),
    )
    db.add(envelope)
    if commit:
        db.commit()
        db.refresh(envelope)
    else:
        db.flush()
    return envelope


def create_deletion_cleanup_job(
    db: Session,
    *,
    account_id: str,
    ingestion_id: str,
    pending_object_keys: list[str],
) -> models.DeletionCleanupJob:
    """Add an idempotent deletion cleanup job to the current transaction (caller commits)."""

    unique_keys = list(dict.fromkeys(key for key in pending_object_keys if key))
    job = models.DeletionCleanupJob(
        account_id=account_id,
        ingestion_id=ingestion_id,
        status="pending",
        pending_object_keys=unique_keys,
        attempts=0,
    )
    db.add(job)
    db.flush()
    return job


def _clear_object_key_references(
    db: Session,
    *,
    account_id: str,
    ingestion_id: str,
    object_key: str,
) -> None:
    (
        db.query(models.IngestionPart)
        .filter(
            models.IngestionPart.account_id == account_id,
            models.IngestionPart.ingestion_id == ingestion_id,
            models.IngestionPart.object_key == object_key,
        )
        .update(
            {
                models.IngestionPart.object_key: "",
                models.IngestionPart.storage_bucket: "",
            },
            synchronize_session=False,
        )
    )
    job_ids = [
        job_id
        for (job_id,) in db.query(models.ExtractionJob.id).filter(
            models.ExtractionJob.account_id == account_id,
            models.ExtractionJob.ingestion_id == ingestion_id,
        )
    ]
    if job_ids:
        (
            db.query(models.ExtractionAttempt)
            .filter(
                models.ExtractionAttempt.account_id == account_id,
                models.ExtractionAttempt.job_id.in_(job_ids),
                models.ExtractionAttempt.raw_output_object_key == object_key,
            )
            .update(
                {
                    models.ExtractionAttempt.raw_output_object_key: None,
                    models.ExtractionAttempt.raw_output_bucket: None,
                },
                synchronize_session=False,
            )
        )


def execute_deletion_cleanup_job(
    db: Session,
    *,
    job: models.DeletionCleanupJob,
    storage: PrivateStorage,
    apply_worker_rls: bool = True,
) -> int:
    """Attempt idempotent object deletion for one DeletionCleanupJob; return purged count."""

    if apply_worker_rls:
        apply_worker_rls_context(db, role=WORKER_CLEANUP_ROLE, work_id=job.id)
    job.status = "in_progress"
    job.attempts += 1

    remaining_keys: list[str] = []
    purged_count = 0
    had_error = False

    for object_key in list(job.pending_object_keys or []):
        if not object_key:
            continue
        try:
            storage.delete_object(object_key)
        except (OSError, PrivateStorageError):
            remaining_keys.append(object_key)
            had_error = True
            continue
        _clear_object_key_references(
            db,
            account_id=job.account_id,
            ingestion_id=job.ingestion_id,
            object_key=object_key,
        )
        purged_count += 1

    job.pending_object_keys = remaining_keys
    if not remaining_keys and not had_error:
        job.status = "completed"
        job.last_error_code = None
        job.completed_at = datetime.now(UTC)
    else:
        job.status = "failed"
        job.last_error_code = "storage_delete_failed"
    db.commit()
    return purged_count


def process_deletion_cleanup_jobs(
    db: Session,
    *,
    storage: PrivateStorage,
    account_id: str | None = None,
    limit: int = 50,
) -> int:
    """Process pending and failed DeletionCleanupJob rows idempotently."""

    job_ids = claim_pending_cleanup_job_ids(db, account_id=account_id, limit=limit)
    processed = 0
    for job_id in job_ids:
        apply_worker_rls_context(db, role=WORKER_CLEANUP_ROLE, work_id=job_id)
        job = (
            db.query(models.DeletionCleanupJob)
            .filter(models.DeletionCleanupJob.id == job_id)
            .one_or_none()
        )
        if job is None or job.status not in {"pending", "failed"}:
            continue
        execute_deletion_cleanup_job(db, job=job, storage=storage, apply_worker_rls=False)
        processed += 1
    return processed


def purge_expired_failure_envelopes(
    db: Session,
    *,
    now: datetime | None = None,
) -> int:
    """Delete SafeFailureEnvelope records whose 30-day retention window has elapsed."""

    cutoff = now or datetime.now(UTC)
    deleted = (
        db.query(models.SafeFailureEnvelope)
        .filter(models.SafeFailureEnvelope.expires_at <= cutoff)
        .delete(synchronize_session=False)
    )
    db.commit()
    return int(deleted)
