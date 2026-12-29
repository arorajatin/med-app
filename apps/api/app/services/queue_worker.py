"""Queue-backed extraction worker orchestration, transactional outbox, leases, and callbacks.

All queue payloads, callbacks, and structured telemetry are strictly limited to opaque
identifiers and enumerated non-PHI control metadata. Production execution is fail-closed
to AWS ap-south-1 SQS and prohibits in-memory or inline fallbacks.
"""

from __future__ import annotations

import json
import logging
import random
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any, Literal, Protocol
from uuid import uuid4

from sqlalchemy import func, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models
from app.ai.source_layout import ExtractionValidationError
from app.config import (
    REQUIRED_PRODUCTION_REGION,
    Settings,
    is_valid_mumbai_sqs_queue_url,
)
from app.services.ingestions import latest_successful_attempt
from app.services.retention import record_safe_failure_envelope

logger = logging.getLogger("app.services.queue_worker")

# ---------------------------------------------------------------------------
# Policy constants
# ---------------------------------------------------------------------------

ALLOWED_WEB_SOURCE_CHANNELS = frozenset({"direct_file", "camera"})
REQUIRED_AUTHORIZATION_BASIS = "authenticated_web_upload"
ALLOWED_TEXTRACT_CALLBACK_STATUSES = frozenset({"SUCCEEDED", "FAILED", "PARTIAL_SUCCESS"})

MAX_AUTOMATIC_ATTEMPTS = 3
RETRY_BASE_DELAYS_SECONDS: dict[int, int] = {1: 30, 2: 120}
RETRY_JITTER_MIN = 0.8
RETRY_JITTER_MAX = 1.2

PHASE_LEASE_SECONDS = 300
LEASE_RENEWAL_INTERVAL_SECONDS = 60
LOST_DISPATCH_STALE_SECONDS = 600
TEXTRACT_WAIT_WARNING_SECONDS = 1800
TEXTRACT_WAIT_TIMEOUT_SECONDS = 3600

OUTBOX_RETENTION_DAYS = 30
TOMBSTONE_RETENTION_DAYS = 90

MESSAGE_SCHEMA_VERSION = "1"

ALLOWED_PHASES = frozenset(
    {
        "queued",
        "inspecting",
        "native_extracting",
        "textract_extracting",
        "textract_submitting",
        "textract_waiting",
        "textract_collecting",
        "model_extracting",
        "normalizing",
        "publishing",
        "succeeded",
    }
)

ALLOWED_DISPATCH_MESSAGE_KEYS = frozenset(
    {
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
)

ALLOWED_CALLBACK_MESSAGE_KEYS = frozenset(
    {
        "schema_version",
        "event_id",
        "event_type",
        "job_id",
        "attempt_id",
        "ingestion_id",
        "phase",
        "generation",
        "textract_job_id",
        "status",
        "correlation_id",
    }
)

ALLOWED_TELEMETRY_KEYS = frozenset(
    {
        "event",
        "event_type",
        "job_id",
        "attempt_id",
        "phase",
        "generation",
        "status",
        "failure_code",
        "delay_seconds",
        "wait_seconds",
        "duration_ms",
        "count",
    }
)

PROHIBITED_PHI_KEYS = frozenset(
    {
        "account_id",
        "profile_id",
        "patient_id",
        "patient_name",
        "display_name",
        "email",
        "phone",
        "filename",
        "original_filename",
        "display_filename",
        "file_bytes",
        "content",
        "text",
        "extracted_text",
        "normalized_value",
        "raw_output",
        "object_key",
        "storage_path",
        "storage_bucket",
        "sha256",
        "manifest_sha256",
        "presigned_url",
        "url",
        "error_body",
        "exception",
        "credentials",
        "token",
        "secret",
        "user_context",
        "sns_body",
    }
)

RETRYABLE_FAILURE_CODES = frozenset(
    {
        "provider_timeout",
        "provider_throttled",
        "provider_5xx",
        "http_429",
        "network_timeout",
        "aws_transport_error",
        "interrupted_claim",
        "textract_retryable_failure",
        "textract_callback_timeout",
    }
)

TERMINAL_FAILURE_CODES = frozenset(
    {
        "invalid_document_input",
        "unsupported_document_type",
        "unsupported_language",
        "corrupt_document",
        "encrypted_document",
        "oversized_document",
        "over_part_limit",
        "region_mismatch",
        "zdr_unverified",
        "auth_failed",
        "access_denied",
        "missing_kms_key",
        "invalid_iam_role",
        "provider_config_error",
        "invalid_schema_output",
        "invalid_extraction_schema",
        "invalid_source_reference",
        "normalization_failed",
        "extraction_failed",
        "retry_exhausted",
    }
)

_OPAQUE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_URL_RE = re.compile(r"https?://", re.IGNORECASE)

ClockFn = Callable[[], datetime]
JitterFn = Callable[[], float]


class ManifestValidationError(ValueError):
    """Raised when a logical document manifest is incomplete, mutated, or unauthorized."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class QueueConfigurationError(RuntimeError):
    """Raised when queue dispatch configuration violates production safety rules."""


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _now(clock: ClockFn | None = None, now: datetime | None = None) -> datetime:
    if now is not None:
        return _utc(now)
    if clock is not None:
        return _utc(clock())
    return datetime.now(UTC)


def _dialect_name(db: Session) -> str | None:
    bind = db.get_bind()
    return getattr(bind.dialect, "name", None)


def _sql_dt(db: Session, value: datetime) -> datetime:
    """Normalize datetime for SQL comparisons (SQLite stores naive UTC strings)."""

    utc_val = _utc(value)
    if _dialect_name(db) == "sqlite":
        return utc_val.replace(tzinfo=None)
    return utc_val


# ---------------------------------------------------------------------------
# Strict non-PHI serializer & structured telemetry
# ---------------------------------------------------------------------------


def _validate_safe_control_string(key: str, value: str) -> None:
    if _EMAIL_RE.search(value) or _URL_RE.search(value) or "\n" in value or "\r" in value:
        raise ValueError(f"Prohibited content pattern in control field: {key!r}")
    if not _OPAQUE_ID_RE.match(value):
        raise ValueError(f"Non-opaque or overly long value in control field: {key!r}")


def assert_non_phi_payload(
    payload: dict[str, Any],
    *,
    allowed_keys: frozenset[str],
) -> dict[str, Any]:
    """Verify a queue payload contains ONLY allowlisted non-PHI opaque identifiers."""

    if not isinstance(payload, dict):
        raise ValueError("Queue payload must be a dict.")

    for key, value in payload.items():
        lowered = key.strip().lower()
        if lowered in PROHIBITED_PHI_KEYS or key not in allowed_keys:
            raise ValueError(f"Prohibited or non-allowlisted queue payload key: {key!r}")
        if value is None:
            continue
        if isinstance(value, bool):
            raise ValueError(f"Unexpected boolean value for queue payload key: {key!r}")
        if isinstance(value, int):
            continue
        if isinstance(value, str):
            _validate_safe_control_string(key, value)
            continue
        raise ValueError(f"Unsupported value type in queue payload key: {key!r}")

    return dict(payload)


def serialize_dispatch_message(
    *,
    event_id: str,
    job_id: str,
    attempt_id: str | None,
    ingestion_id: str,
    phase: str,
    generation: int,
    event_type: str = "extraction.dispatch",
    correlation_id: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Serialize an extraction dispatch message with strictly non-PHI identifier fields."""

    if extra:
        raise ValueError(f"Prohibited extra fields in dispatch message: {sorted(extra.keys())}")
    if phase not in ALLOWED_PHASES:
        raise ValueError(f"Unsupported extraction phase: {phase!r}")
    if generation < 1:
        raise ValueError("generation must be >= 1.")

    payload: dict[str, Any] = {
        "schema_version": MESSAGE_SCHEMA_VERSION,
        "event_id": event_id,
        "event_type": event_type,
        "job_id": job_id,
        "attempt_id": attempt_id,
        "ingestion_id": ingestion_id,
        "phase": phase,
        "generation": generation,
        "correlation_id": correlation_id or event_id,
    }
    return assert_non_phi_payload(payload, allowed_keys=ALLOWED_DISPATCH_MESSAGE_KEYS)


def serialize_callback_message(
    *,
    event_id: str,
    job_id: str,
    attempt_id: str,
    ingestion_id: str,
    phase: str,
    generation: int,
    textract_job_id: str,
    status: str,
    event_type: str = "extraction.textract_callback",
    correlation_id: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Serialize a Textract continuation/callback message with strictly non-PHI fields."""

    if extra:
        raise ValueError(f"Prohibited extra fields in callback message: {sorted(extra.keys())}")
    if phase not in ALLOWED_PHASES:
        raise ValueError(f"Unsupported extraction phase: {phase!r}")
    if status not in ALLOWED_TEXTRACT_CALLBACK_STATUSES:
        raise ValueError(f"Unsupported Textract callback status: {status!r}")
    if generation < 1:
        raise ValueError("generation must be >= 1.")

    payload: dict[str, Any] = {
        "schema_version": MESSAGE_SCHEMA_VERSION,
        "event_id": event_id,
        "event_type": event_type,
        "job_id": job_id,
        "attempt_id": attempt_id,
        "ingestion_id": ingestion_id,
        "phase": phase,
        "generation": generation,
        "textract_job_id": textract_job_id,
        "status": status,
        "correlation_id": correlation_id or event_id,
    }
    return assert_non_phi_payload(payload, allowed_keys=ALLOWED_CALLBACK_MESSAGE_KEYS)


def emit_worker_telemetry(event: str, **fields: Any) -> dict[str, Any]:
    """Emit a strictly non-PHI structured log entry for queue-worker observability."""

    _validate_safe_control_string("event", event)
    record: dict[str, Any] = {"event": event}
    for key, value in fields.items():
        if key not in ALLOWED_TELEMETRY_KEYS or key.lower() in PROHIBITED_PHI_KEYS:
            raise ValueError(f"Prohibited telemetry field: {key!r}")
        if value is None:
            continue
        if isinstance(value, bool):
            raise ValueError(f"Unexpected boolean telemetry value for key: {key!r}")
        if isinstance(value, str):
            _validate_safe_control_string(key, value)
        elif not isinstance(value, int):
            raise ValueError(f"Unsupported telemetry value type for key: {key!r}")
        record[key] = value
    logger.info(json.dumps(record, sort_keys=True))
    return record


# ---------------------------------------------------------------------------
# Queue Dispatcher protocol & local/production adapters
# ---------------------------------------------------------------------------


class QueueDispatcher(Protocol):
    def publish_dispatch(self, message: dict[str, Any]) -> str: ...

    def publish_callback(self, message: dict[str, Any]) -> str: ...


class InMemoryQueueDispatcher:
    """Deterministic local/test queue dispatcher; strictly prohibited in production."""

    def __init__(
        self,
        *,
        environment: str = "local",
        production_extraction_enabled: bool = False,
    ) -> None:
        if environment.strip().lower() == "production" or production_extraction_enabled:
            raise QueueConfigurationError("InMemoryQueueDispatcher is prohibited in production.")
        self.dispatched_messages: list[dict[str, Any]] = []
        self.callback_messages: list[dict[str, Any]] = []
        self.fail_next_dispatch: bool = False

    def publish_dispatch(self, message: dict[str, Any]) -> str:
        validated = assert_non_phi_payload(message, allowed_keys=ALLOWED_DISPATCH_MESSAGE_KEYS)
        if self.fail_next_dispatch:
            self.fail_next_dispatch = False
            raise RuntimeError("Simulated SQS dispatch outage")
        self.dispatched_messages.append(validated)
        return f"mem-dispatch-{len(self.dispatched_messages)}"

    def publish_callback(self, message: dict[str, Any]) -> str:
        validated = assert_non_phi_payload(message, allowed_keys=ALLOWED_CALLBACK_MESSAGE_KEYS)
        self.callback_messages.append(validated)
        return f"mem-callback-{len(self.callback_messages)}"


class SqsQueueDispatcher:
    """Production Amazon SQS dispatcher pinned strictly to AWS ap-south-1."""

    def __init__(
        self,
        *,
        aws_region: str,
        dispatch_queue_url: str,
        callback_queue_url: str,
    ) -> None:
        if aws_region != REQUIRED_PRODUCTION_REGION:
            raise QueueConfigurationError(
                f"SqsQueueDispatcher is restricted to '{REQUIRED_PRODUCTION_REGION}'."
            )
        if not is_valid_mumbai_sqs_queue_url(dispatch_queue_url):
            raise QueueConfigurationError(
                "dispatch_queue_url must be a valid ap-south-1 HTTPS SQS queue URL."
            )
        if not is_valid_mumbai_sqs_queue_url(callback_queue_url):
            raise QueueConfigurationError(
                "callback_queue_url must be a valid ap-south-1 HTTPS SQS queue URL."
            )
        self._aws_region = aws_region
        self._dispatch_queue_url = dispatch_queue_url
        self._callback_queue_url = callback_queue_url

    def _client(self) -> Any:
        try:
            import boto3  # type: ignore[import-not-found]
        except ImportError as exc:
            raise QueueConfigurationError(
                "boto3 is required for live AWS SQS queue dispatch."
            ) from exc
        return boto3.client("sqs", region_name=self._aws_region)

    def publish_dispatch(self, message: dict[str, Any]) -> str:
        validated = assert_non_phi_payload(message, allowed_keys=ALLOWED_DISPATCH_MESSAGE_KEYS)
        response = self._client().send_message(
            QueueUrl=self._dispatch_queue_url,
            MessageBody=json.dumps(validated, sort_keys=True),
        )
        return str(response["MessageId"])

    def publish_callback(self, message: dict[str, Any]) -> str:
        validated = assert_non_phi_payload(message, allowed_keys=ALLOWED_CALLBACK_MESSAGE_KEYS)
        response = self._client().send_message(
            QueueUrl=self._callback_queue_url,
            MessageBody=json.dumps(validated, sort_keys=True),
        )
        return str(response["MessageId"])


def build_queue_dispatcher(settings: Settings) -> QueueDispatcher:
    """Construct the configured QueueDispatcher, failing closed in production."""

    is_production = settings.environment.strip().lower() == "production"
    if is_production or settings.production_extraction_enabled:
        if settings.extraction_queue_backend != "sqs":
            raise QueueConfigurationError("EXTRACTION_QUEUE_BACKEND must be 'sqs' in production.")
        if (
            not settings.aws_extraction_sqs_queue_url
            or not settings.aws_extraction_callback_sqs_queue_url
        ):
            raise QueueConfigurationError(
                "Mumbai SQS dispatch and callback queue URLs are required in production."
            )
        return SqsQueueDispatcher(
            aws_region=settings.aws_region or "",
            dispatch_queue_url=settings.aws_extraction_sqs_queue_url,
            callback_queue_url=settings.aws_extraction_callback_sqs_queue_url,
        )

    if settings.extraction_queue_backend == "sqs":
        if (
            not settings.aws_extraction_sqs_queue_url
            or not settings.aws_extraction_callback_sqs_queue_url
        ):
            raise QueueConfigurationError(
                "SQS backend requires AWS_EXTRACTION_SQS_QUEUE_URL and "
                "AWS_EXTRACTION_CALLBACK_SQS_QUEUE_URL."
            )
        return SqsQueueDispatcher(
            aws_region=settings.aws_region or REQUIRED_PRODUCTION_REGION,
            dispatch_queue_url=settings.aws_extraction_sqs_queue_url,
            callback_queue_url=settings.aws_extraction_callback_sqs_queue_url,
        )

    return InMemoryQueueDispatcher(
        environment=settings.environment,
        production_extraction_enabled=settings.production_extraction_enabled,
    )


# ---------------------------------------------------------------------------
# Immutable logical-document manifest & transactional outbox
# ---------------------------------------------------------------------------


def compute_manifest_sha256(
    parts: Sequence[models.IngestionPart],
    *,
    ingestion_id: str | None = None,
    source_channel: str | None = None,
) -> str:
    """Compute a deterministic SHA-256 digest over logical document identity and ordered parts."""

    if not parts:
        raise ManifestValidationError(
            "incomplete_manifest", "Logical document has no source parts."
        )
    ordered = sorted(parts, key=lambda part: part.ordinal)
    ordinals = [part.ordinal for part in ordered]
    if ordinals != list(range(len(ordered))):
        raise ManifestValidationError(
            "incomplete_manifest",
            "Source part ordinals must be contiguous starting at 0.",
        )
    canonical_manifest = {
        "ingestion_id": ingestion_id or ordered[0].ingestion_id,
        "source_channel": source_channel,
        "parts": [
            {
                "part_id": part.id,
                "ordinal": part.ordinal,
                "sha256": part.sha256,
                "size_bytes": part.size_bytes,
                "detected_mime_type": part.detected_mime_type,
            }
            for part in ordered
        ],
    }
    encoded = json.dumps(canonical_manifest, separators=(",", ":"), sort_keys=True).encode()
    return sha256(encoded).hexdigest()


def verify_logical_document_manifest(
    db: Session,
    *,
    ingestion: models.Ingestion,
    expected_manifest_sha256: str | None = None,
) -> tuple[list[models.IngestionPart], str]:
    """Validate authenticated web-upload provenance, completeness, and manifest immutability."""

    if ingestion.tombstoned_at is not None:
        raise ManifestValidationError("document_deleted", "Logical document has been deleted.")
    if ingestion.upload_state != "complete":
        raise ManifestValidationError(
            "incomplete_manifest",
            "Extraction requires an upload-complete logical document.",
        )
    if ingestion.source_channel not in ALLOWED_WEB_SOURCE_CHANNELS:
        raise ManifestValidationError(
            "unsupported_ingress",
            "Queue-backed extraction accepts only authenticated direct_file or camera web uploads.",
        )

    parts = (
        db.query(models.IngestionPart)
        .filter(models.IngestionPart.ingestion_id == ingestion.id)
        .order_by(models.IngestionPart.ordinal.asc())
        .all()
    )
    if not parts:
        raise ManifestValidationError(
            "incomplete_manifest", "Logical document has no source parts."
        )

    for part in parts:
        if part.account_id != ingestion.account_id:
            raise ManifestValidationError(
                "ownership_mismatch",
                "Source part account_id does not match logical document account_id.",
            )
        if part.authorization_basis != REQUIRED_AUTHORIZATION_BASIS:
            raise ManifestValidationError(
                "unsupported_ingress",
                "All source parts must carry authenticated_web_upload authorization basis.",
            )
        if part.size_bytes <= 0 or not part.sha256 or not part.object_key:
            raise ManifestValidationError(
                "incomplete_manifest",
                "Every source part must be finalized with valid bytes, sha256, and object_key.",
            )

    digest = compute_manifest_sha256(
        parts,
        ingestion_id=ingestion.id,
        source_channel=ingestion.source_channel,
    )
    if expected_manifest_sha256 is not None and digest != expected_manifest_sha256:
        raise ManifestValidationError(
            "manifest_mutated",
            "Finalized logical document manifest was mutated; changed input requires a new document.",
        )
    return parts, digest


def enqueue_logical_document_job(
    db: Session,
    *,
    ingestion: models.Ingestion,
    now: datetime | None = None,
    clock: ClockFn | None = None,
    commit: bool = False,
) -> tuple[models.ExtractionJob, models.ExtractionOutboxEvent]:
    """Create one queued job and one transactional non-PHI outbox event for a finalized document."""

    ts = _now(clock=clock, now=now)
    _parts, manifest_sha256 = verify_logical_document_manifest(db, ingestion=ingestion)

    job = models.ExtractionJob(
        account_id=ingestion.account_id,
        ingestion_id=ingestion.id,
        generation=1,
        parent_job_id=None,
        manifest_sha256=manifest_sha256,
        max_attempts=MAX_AUTOMATIC_ATTEMPTS,
        next_retry_at=None,
        active_attempt_id=None,
        is_active_generation=True,
        status="queued",
        current_phase="queued",
        created_at=ts,
    )
    ingestion.extraction_state = "queued"
    db.add(job)
    db.flush()

    event_id = models.new_id()
    payload = serialize_dispatch_message(
        event_id=event_id,
        job_id=job.id,
        attempt_id=None,
        ingestion_id=ingestion.id,
        phase="queued",
        generation=job.generation,
        event_type="extraction.dispatch",
    )
    outbox = models.ExtractionOutboxEvent(
        id=event_id,
        account_id=ingestion.account_id,
        ingestion_id=ingestion.id,
        job_id=job.id,
        event_type="extraction.dispatch",
        dedupe_key=f"dispatch:{job.id}:g{job.generation}:initial",
        payload=payload,
        status="pending",
        available_at=None,
        created_at=ts,
    )
    db.add(outbox)
    if commit:
        db.commit()
        db.refresh(job)
        db.refresh(outbox)
    else:
        db.flush()
    emit_worker_telemetry(
        "job_enqueued",
        job_id=job.id,
        generation=job.generation,
        phase="queued",
        status="queued",
    )
    return job, outbox


def dispatch_pending_outbox_events(
    db: Session,
    *,
    dispatcher: QueueDispatcher,
    now: datetime | None = None,
    clock: ClockFn | None = None,
    limit: int = 50,
) -> int:
    """Publish due pending non-PHI outbox events idempotently; leave failed publishes pending."""

    ts = _now(clock=clock, now=now)
    sql_ts = _sql_dt(db, ts)
    events = (
        db.query(models.ExtractionOutboxEvent)
        .filter(
            models.ExtractionOutboxEvent.status == "pending",
            or_(
                models.ExtractionOutboxEvent.available_at.is_(None),
                models.ExtractionOutboxEvent.available_at <= sql_ts,
            ),
        )
        .order_by(models.ExtractionOutboxEvent.created_at.asc())
        .limit(limit)
        .all()
    )
    dispatched_count = 0
    for event in events:
        tombstone = (
            db.query(models.ExtractionJobTombstone)
            .filter(models.ExtractionJobTombstone.job_id == event.job_id)
            .one_or_none()
        )
        job = (
            db.query(models.ExtractionJob)
            .filter(models.ExtractionJob.id == event.job_id)
            .one_or_none()
        )
        if tombstone is not None or job is None or job.status == "cancelled":
            event.status = "cancelled"
            db.commit()
            continue

        try:
            if event.event_type == "extraction.textract_continue":
                message_id = dispatcher.publish_callback(event.payload)
            else:
                message_id = dispatcher.publish_dispatch(event.payload)
        except Exception:  # noqa: BLE001
            emit_worker_telemetry(
                "outbox_dispatch_failed",
                job_id=event.job_id,
                event_type=event.event_type,
                status="pending",
            )
            continue

        event.status = "dispatched"
        event.provider_message_id = message_id
        event.dispatched_at = ts
        db.commit()
        dispatched_count += 1
        emit_worker_telemetry(
            "outbox_dispatched",
            job_id=event.job_id,
            event_type=event.event_type,
            status="dispatched",
        )
    return dispatched_count


def reconcile_lost_dispatches(
    db: Session,
    *,
    now: datetime | None = None,
    clock: ClockFn | None = None,
    stale_after_seconds: int = LOST_DISPATCH_STALE_SECONDS,
) -> list[models.ExtractionOutboxEvent]:
    """Re-emit idempotent outbox events for due unclaimed jobs or stranded textract_collecting."""

    ts = _now(clock=clock, now=now)
    stale_cutoff = ts - timedelta(seconds=stale_after_seconds)
    created_events: list[models.ExtractionOutboxEvent] = []

    # 1. Due, unclaimed queued/retrying jobs with stale latest dispatch.
    candidate_jobs = (
        db.query(models.ExtractionJob)
        .filter(
            models.ExtractionJob.is_active_generation.is_(True),
            models.ExtractionJob.status.in_(("queued", "retrying")),
            models.ExtractionJob.active_attempt_id.is_(None),
        )
        .all()
    )
    for job in candidate_jobs:
        if job.next_retry_at is not None and _utc(job.next_retry_at) > ts:
            continue
        if (
            db.query(models.ExtractionJobTombstone.id)
            .filter(models.ExtractionJobTombstone.job_id == job.id)
            .first()
            is not None
        ):
            continue
        has_pending = (
            db.query(models.ExtractionOutboxEvent.id)
            .filter(
                models.ExtractionOutboxEvent.job_id == job.id,
                models.ExtractionOutboxEvent.status == "pending",
            )
            .first()
            is not None
        )
        if has_pending:
            continue

        latest_dispatched = (
            db.query(models.ExtractionOutboxEvent)
            .filter(
                models.ExtractionOutboxEvent.job_id == job.id,
                models.ExtractionOutboxEvent.status == "dispatched",
            )
            .order_by(models.ExtractionOutboxEvent.dispatched_at.desc())
            .first()
        )
        if latest_dispatched is None or latest_dispatched.dispatched_at is None:
            continue
        if _utc(latest_dispatched.dispatched_at) > stale_cutoff:
            continue

        redispatch_index = (
            db.query(func.count(models.ExtractionOutboxEvent.id))
            .filter(models.ExtractionOutboxEvent.job_id == job.id)
            .scalar()
            or 0
        ) + 1
        event_id = models.new_id()
        phase = job.current_phase or "queued"
        payload = serialize_dispatch_message(
            event_id=event_id,
            job_id=job.id,
            attempt_id=None,
            ingestion_id=job.ingestion_id,
            phase=phase,
            generation=job.generation,
            event_type="extraction.redispatch",
        )
        outbox = models.ExtractionOutboxEvent(
            id=event_id,
            account_id=job.account_id,
            ingestion_id=job.ingestion_id,
            job_id=job.id,
            event_type="extraction.redispatch",
            dedupe_key=f"redispatch:{job.id}:g{job.generation}:n{redispatch_index}",
            payload=payload,
            status="pending",
            available_at=None,
            created_at=ts,
        )
        db.add(outbox)
        db.flush()
        created_events.append(outbox)
        emit_worker_telemetry(
            "lost_dispatch_reconciled",
            job_id=job.id,
            generation=job.generation,
            phase=phase,
        )

    # 2. Stranded claim-free textract_collecting continuations stale >= stale_after_seconds.
    stranded_attempts = (
        db.query(models.ExtractionAttempt)
        .filter(
            models.ExtractionAttempt.status == "extracting",
            models.ExtractionAttempt.internal_phase == "textract_collecting",
            models.ExtractionAttempt.claim_token.is_(None),
            models.ExtractionAttempt.textract_job_id.is_not(None),
        )
        .all()
    )
    for attempt in stranded_attempts:
        attempt_job = (
            db.query(models.ExtractionJob)
            .filter(models.ExtractionJob.id == attempt.job_id)
            .one_or_none()
        )
        if (
            attempt_job is None
            or not attempt_job.is_active_generation
            or attempt_job.status != "extracting"
        ):
            continue
        if (
            db.query(models.ExtractionJobTombstone.id)
            .filter(models.ExtractionJobTombstone.job_id == attempt_job.id)
            .first()
            is not None
        ):
            continue
        has_pending = (
            db.query(models.ExtractionOutboxEvent.id)
            .filter(
                models.ExtractionOutboxEvent.job_id == attempt_job.id,
                models.ExtractionOutboxEvent.event_type == "extraction.textract_continue",
                models.ExtractionOutboxEvent.status == "pending",
            )
            .first()
            is not None
        )
        if has_pending:
            continue

        latest_continue = (
            db.query(models.ExtractionOutboxEvent)
            .filter(
                models.ExtractionOutboxEvent.job_id == attempt_job.id,
                models.ExtractionOutboxEvent.event_type == "extraction.textract_continue",
                models.ExtractionOutboxEvent.status == "dispatched",
            )
            .order_by(models.ExtractionOutboxEvent.dispatched_at.desc())
            .first()
        )
        if latest_continue is None or latest_continue.dispatched_at is None:
            continue
        if _utc(latest_continue.dispatched_at) > stale_cutoff:
            continue

        assert attempt.textract_job_id is not None
        redispatch_index = (
            db.query(func.count(models.ExtractionOutboxEvent.id))
            .filter(models.ExtractionOutboxEvent.job_id == attempt_job.id)
            .scalar()
            or 0
        ) + 1
        event_id = models.new_id()
        payload = serialize_callback_message(
            event_id=event_id,
            job_id=attempt_job.id,
            attempt_id=attempt.id,
            ingestion_id=attempt_job.ingestion_id,
            phase="textract_collecting",
            generation=attempt_job.generation,
            textract_job_id=attempt.textract_job_id,
            status="SUCCEEDED",
            event_type="extraction.textract_continue",
        )
        outbox = models.ExtractionOutboxEvent(
            id=event_id,
            account_id=attempt_job.account_id,
            ingestion_id=attempt_job.ingestion_id,
            job_id=attempt_job.id,
            event_type="extraction.textract_continue",
            dedupe_key=f"continue-redispatch:{attempt.id}:{attempt.textract_job_id}:n{redispatch_index}",
            payload=payload,
            status="pending",
            available_at=None,
            created_at=ts,
        )
        db.add(outbox)
        db.flush()
        created_events.append(outbox)
        emit_worker_telemetry(
            "lost_continuation_reconciled",
            job_id=attempt_job.id,
            attempt_id=attempt.id,
            generation=attempt_job.generation,
            phase="textract_collecting",
        )

    if created_events:
        db.commit()
    return created_events


# ---------------------------------------------------------------------------
# Renewable phase leases & exclusive claims
# ---------------------------------------------------------------------------


def claim_job_phase(
    db: Session,
    *,
    job_id: str,
    worker_id: str,
    provider: str = "production",
    phase: str = "inspecting",
    now: datetime | None = None,
    clock: ClockFn | None = None,
    lease_seconds: int = PHASE_LEASE_SECONDS,
) -> models.ExtractionAttempt | None:
    """Atomically claim a runnable phase with a 5-minute renewable lease."""

    if phase not in ALLOWED_PHASES:
        raise ValueError(f"Unsupported extraction phase: {phase!r}")

    ts = _now(clock=clock, now=now)
    lease_expires = ts + timedelta(seconds=lease_seconds)

    if (
        db.query(models.ExtractionJobTombstone.id)
        .filter(models.ExtractionJobTombstone.job_id == job_id)
        .first()
        is not None
    ):
        return None

    job = (
        db.query(models.ExtractionJob)
        .filter(models.ExtractionJob.id == job_id)
        .with_for_update()
        .one_or_none()
    )
    if job is None or not job.is_active_generation:
        return None
    if job.status not in {"queued", "retrying", "extracting"}:
        return None

    ingestion = (
        db.query(models.Ingestion)
        .filter(models.Ingestion.id == job.ingestion_id)
        .with_for_update()
        .one_or_none()
    )
    if (
        ingestion is None
        or ingestion.tombstoned_at is not None
        or ingestion.account_id != job.account_id
    ):
        return None

    if job.status == "retrying" and job.next_retry_at is not None and _utc(job.next_retry_at) > ts:
        return None

    # Re-verify immutable manifest before claiming work; fail terminally if tampered.
    if job.manifest_sha256 is not None:
        try:
            verify_logical_document_manifest(
                db,
                ingestion=ingestion,
                expected_manifest_sha256=job.manifest_sha256,
            )
        except ManifestValidationError:
            job.status = "failed"
            job.current_phase = None
            job.active_attempt_id = None
            job.failure_code = "invalid_document_input"
            job.next_retry_at = None
            job.finished_at = ts
            has_prior_success = latest_successful_attempt(db, ingestion_id=ingestion.id) is not None
            ingestion.extraction_state = "ready" if has_prior_success else "failed"
            record_safe_failure_envelope(
                db,
                account_id=job.account_id,
                stage="extraction",
                failure_code="invalid_document_input",
                ingestion_id=ingestion.id,
                job_id=job.id,
                source_channel=ingestion.source_channel,
                now=ts,
                commit=False,
            )
            db.commit()
            emit_worker_telemetry(
                "manifest_verification_failed",
                job_id=job.id,
                generation=job.generation,
                failure_code="invalid_document_input",
                status="failed",
            )
            return None

    # Resume an existing attempt waiting to collect Textract output after callback.
    if job.active_attempt_id is not None:
        existing = (
            db.query(models.ExtractionAttempt)
            .filter(models.ExtractionAttempt.id == job.active_attempt_id)
            .one_or_none()
        )
        if existing is None:
            return None
        if existing.internal_phase == "textract_collecting" and existing.claim_token is None:
            claim_token = uuid4().hex
            updated = (
                db.query(models.ExtractionAttempt)
                .filter(
                    models.ExtractionAttempt.id == existing.id,
                    models.ExtractionAttempt.claim_token.is_(None),
                    models.ExtractionAttempt.internal_phase == "textract_collecting",
                    models.ExtractionAttempt.status == "extracting",
                )
                .update(
                    {
                        models.ExtractionAttempt.claim_token: claim_token,
                        models.ExtractionAttempt.claimed_by: worker_id,
                        models.ExtractionAttempt.lease_expires_at: lease_expires,
                    },
                    synchronize_session=False,
                )
            )
            if updated != 1:
                db.rollback()
                return None
            db.commit()
            db.refresh(existing)
            emit_worker_telemetry(
                "phase_claimed",
                job_id=job.id,
                attempt_id=existing.id,
                phase=existing.internal_phase,
                generation=job.generation,
            )
            return existing
        # Already claimed or still in claim-free textract_waiting.
        return None

    # Start a fresh numbered attempt within the job's 3-attempt budget.
    next_attempt_number = (
        db.query(func.max(models.ExtractionAttempt.attempt_number))
        .filter(models.ExtractionAttempt.job_id == job.id)
        .scalar()
        or 0
    ) + 1
    if next_attempt_number > job.max_attempts:
        return None

    claim_token = uuid4().hex
    attempt = models.ExtractionAttempt(
        account_id=job.account_id,
        job_id=job.id,
        attempt_number=next_attempt_number,
        status="extracting",
        internal_phase=phase,
        claim_token=claim_token,
        claimed_by=worker_id,
        lease_expires_at=lease_expires,
        provider=provider,
        provider_components={"extractor": provider},
        started_at=ts,
    )
    try:
        with db.begin_nested():
            db.add(attempt)
            db.flush()
    except IntegrityError:
        db.rollback()
        return None

    updated_jobs = (
        db.query(models.ExtractionJob)
        .filter(
            models.ExtractionJob.id == job.id,
            models.ExtractionJob.is_active_generation.is_(True),
            models.ExtractionJob.active_attempt_id.is_(None),
            models.ExtractionJob.status.in_(("queued", "retrying")),
        )
        .update(
            {
                models.ExtractionJob.active_attempt_id: attempt.id,
                models.ExtractionJob.status: "extracting",
                models.ExtractionJob.current_phase: phase,
                models.ExtractionJob.started_at: job.started_at or ts,
                models.ExtractionJob.next_retry_at: None,
                models.ExtractionJob.failure_code: None,
            },
            synchronize_session=False,
        )
    )
    if updated_jobs != 1:
        db.rollback()
        return None

    ingestion.extraction_state = "extracting"
    db.commit()
    db.refresh(attempt)
    emit_worker_telemetry(
        "phase_claimed",
        job_id=job.id,
        attempt_id=attempt.id,
        phase=phase,
        generation=job.generation,
    )
    return attempt


def renew_phase_lease(
    db: Session,
    *,
    attempt_id: str,
    claim_token: str,
    now: datetime | None = None,
    clock: ClockFn | None = None,
    lease_seconds: int = PHASE_LEASE_SECONDS,
) -> bool:
    """Atomically renew an active 5-minute claim lease; returns False if lost, expired, or cancelled."""

    ts = _now(clock=clock, now=now)
    sql_ts = _sql_dt(db, ts)
    attempt = (
        db.query(models.ExtractionAttempt)
        .filter(models.ExtractionAttempt.id == attempt_id)
        .one_or_none()
    )
    if attempt is None:
        return False

    job = (
        db.query(models.ExtractionJob)
        .filter(models.ExtractionJob.id == attempt.job_id)
        .with_for_update()
        .one_or_none()
    )
    if job is None or job.status == "cancelled":
        return False
    ingestion = (
        db.query(models.Ingestion)
        .filter(models.Ingestion.id == job.ingestion_id)
        .with_for_update()
        .one_or_none()
    )
    if ingestion is None or ingestion.tombstoned_at is not None:
        return False

    new_expiry = ts + timedelta(seconds=lease_seconds)
    updated = (
        db.query(models.ExtractionAttempt)
        .filter(
            models.ExtractionAttempt.id == attempt_id,
            models.ExtractionAttempt.claim_token == claim_token,
            models.ExtractionAttempt.status == "extracting",
            models.ExtractionAttempt.lease_expires_at.is_not(None),
            models.ExtractionAttempt.lease_expires_at > sql_ts,
        )
        .update(
            {models.ExtractionAttempt.lease_expires_at: new_expiry},
            synchronize_session=False,
        )
    )
    if updated != 1:
        db.rollback()
        return False
    db.commit()
    return True


def transition_attempt_phase(
    db: Session,
    *,
    attempt_id: str,
    claim_token: str,
    next_phase: str,
    processing_method: str | None = None,
    routing_reason: str | None = None,
    now: datetime | None = None,
    clock: ClockFn | None = None,
) -> bool:
    """Atomically advance an attempt's phase only while the caller holds a live claim token."""

    if next_phase not in ALLOWED_PHASES:
        raise ValueError(f"Unsupported extraction phase: {next_phase!r}")

    ts = _now(clock=clock, now=now)
    sql_ts = _sql_dt(db, ts)
    attempt = (
        db.query(models.ExtractionAttempt)
        .filter(models.ExtractionAttempt.id == attempt_id)
        .one_or_none()
    )
    if attempt is None:
        return False

    job = (
        db.query(models.ExtractionJob)
        .filter(models.ExtractionJob.id == attempt.job_id)
        .with_for_update()
        .one_or_none()
    )
    if job is None or job.status == "cancelled":
        return False
    ingestion = (
        db.query(models.Ingestion)
        .filter(models.Ingestion.id == job.ingestion_id)
        .with_for_update()
        .one_or_none()
    )
    if ingestion is None or ingestion.tombstoned_at is not None:
        return False

    values: dict[Any, Any] = {models.ExtractionAttempt.internal_phase: next_phase}
    if processing_method is not None:
        values[models.ExtractionAttempt.processing_method] = processing_method
    if routing_reason is not None:
        values[models.ExtractionAttempt.routing_reason] = routing_reason

    updated = (
        db.query(models.ExtractionAttempt)
        .filter(
            models.ExtractionAttempt.id == attempt_id,
            models.ExtractionAttempt.claim_token == claim_token,
            models.ExtractionAttempt.status == "extracting",
            models.ExtractionAttempt.lease_expires_at.is_not(None),
            models.ExtractionAttempt.lease_expires_at > sql_ts,
        )
        .update(values, synchronize_session=False)
    )
    if updated != 1:
        db.rollback()
        return False

    job.current_phase = next_phase
    db.commit()
    emit_worker_telemetry(
        "phase_transitioned",
        job_id=job.id,
        attempt_id=attempt.id,
        phase=next_phase,
        generation=job.generation,
    )
    return True


def recover_expired_leases(
    db: Session,
    *,
    now: datetime | None = None,
    clock: ClockFn | None = None,
    jitter_fn: JitterFn | None = None,
) -> list[models.ExtractionAttempt]:
    """Mark expired synchronous claims as interrupted_claim retryable failures."""

    ts = _now(clock=clock, now=now)
    active_attempts = (
        db.query(models.ExtractionAttempt)
        .filter(
            models.ExtractionAttempt.status == "extracting",
            models.ExtractionAttempt.claim_token.is_not(None),
            models.ExtractionAttempt.lease_expires_at.is_not(None),
        )
        .all()
    )
    recovered: list[models.ExtractionAttempt] = []
    for attempt in active_attempts:
        if attempt.internal_phase == "textract_waiting":
            continue
        assert attempt.lease_expires_at is not None
        if _utc(attempt.lease_expires_at) > ts:
            continue
        record_attempt_failure(
            db,
            attempt_id=attempt.id,
            claim_token=attempt.claim_token,
            failure_code="interrupted_claim",
            now=ts,
            jitter_fn=jitter_fn,
            require_claim=False,
        )
        db.refresh(attempt)
        recovered.append(attempt)
        emit_worker_telemetry(
            "lease_expired_recovered",
            job_id=attempt.job_id,
            attempt_id=attempt.id,
            failure_code="interrupted_claim",
        )
    return recovered


# ---------------------------------------------------------------------------
# Fixed 3-attempt retry policy with persisted jitter
# ---------------------------------------------------------------------------


def classify_failure(failure: str | Exception) -> tuple[Literal["retryable", "terminal"], str]:
    """Classify a failure code or exception into the canonical retryable vs terminal policy."""

    if isinstance(failure, ExtractionValidationError):
        code = failure.code.strip().lower()
    elif isinstance(failure, Exception):
        code = "extraction_failed"
    else:
        code = failure.strip().lower()

    if code in RETRYABLE_FAILURE_CODES:
        return "retryable", code
    if code in TERMINAL_FAILURE_CODES:
        return "terminal", code
    return "terminal", "extraction_failed"


def compute_retry_delay_seconds(
    attempt_number: int,
    *,
    jitter_fn: JitterFn | None = None,
) -> int:
    """Compute persisted retry delay: base (30s or 120s) * uniform factor in [0.8, 1.2]."""

    base_seconds = RETRY_BASE_DELAYS_SECONDS.get(attempt_number)
    if base_seconds is None:
        raise ValueError(f"No automatic retry delay defined for attempt {attempt_number}.")
    factor = (
        jitter_fn() if jitter_fn is not None else random.uniform(RETRY_JITTER_MIN, RETRY_JITTER_MAX)
    )
    if not (RETRY_JITTER_MIN <= factor <= RETRY_JITTER_MAX):
        raise ValueError(
            f"Jitter factor must be within [{RETRY_JITTER_MIN}, {RETRY_JITTER_MAX}]; got {factor}."
        )
    return int(round(base_seconds * factor))


def record_attempt_failure(
    db: Session,
    *,
    attempt_id: str,
    claim_token: str | None,
    failure_code: str | Exception,
    now: datetime | None = None,
    clock: ClockFn | None = None,
    jitter_fn: JitterFn | None = None,
    require_claim: bool = True,
) -> models.ExtractionJob:
    """Apply the fixed 3-attempt retry policy or terminal failure transition atomically."""

    ts = _now(clock=clock, now=now)
    sql_ts = _sql_dt(db, ts)
    attempt = (
        db.query(models.ExtractionAttempt).filter(models.ExtractionAttempt.id == attempt_id).one()
    )
    job = (
        db.query(models.ExtractionJob)
        .filter(models.ExtractionJob.id == attempt.job_id)
        .with_for_update()
        .one()
    )
    ingestion = (
        db.query(models.Ingestion)
        .filter(models.Ingestion.id == job.ingestion_id)
        .with_for_update()
        .one()
    )

    if ingestion.tombstoned_at is not None or job.status == "cancelled":
        return job

    failure_class, safe_code = classify_failure(failure_code)
    is_retry = failure_class == "retryable" and attempt.attempt_number < job.max_attempts
    delay_seconds = (
        compute_retry_delay_seconds(attempt.attempt_number, jitter_fn=jitter_fn)
        if is_retry
        else None
    )

    attempt_update_values: dict[Any, Any] = {
        models.ExtractionAttempt.claim_token: None,
        models.ExtractionAttempt.claimed_by: None,
        models.ExtractionAttempt.lease_expires_at: None,
        models.ExtractionAttempt.waiting_since: None,
        models.ExtractionAttempt.finished_at: ts,
        models.ExtractionAttempt.status: "retryable_failed" if is_retry else "terminal_failed",
        models.ExtractionAttempt.failure_code: safe_code,
        models.ExtractionAttempt.retry_delay_seconds: delay_seconds,
    }

    if require_claim:
        if claim_token is None:
            raise PermissionError("Worker does not hold an active claim for this attempt.")
        updated = (
            db.query(models.ExtractionAttempt)
            .filter(
                models.ExtractionAttempt.id == attempt_id,
                models.ExtractionAttempt.claim_token == claim_token,
                models.ExtractionAttempt.status == "extracting",
                models.ExtractionAttempt.lease_expires_at.is_not(None),
                models.ExtractionAttempt.lease_expires_at > sql_ts,
            )
            .update(attempt_update_values, synchronize_session=False)
        )
        if updated != 1:
            db.rollback()
            raise PermissionError("Worker does not hold an active claim for this attempt.")
    else:
        updated = (
            db.query(models.ExtractionAttempt)
            .filter(
                models.ExtractionAttempt.id == attempt_id,
                models.ExtractionAttempt.status == "extracting",
            )
            .update(attempt_update_values, synchronize_session=False)
        )
        if updated != 1:
            db.rollback()
            return job

    job.active_attempt_id = None

    if is_retry and delay_seconds is not None:
        next_retry_at = ts + timedelta(seconds=delay_seconds)
        job.status = "retrying"
        job.current_phase = None
        job.failure_code = None
        job.next_retry_at = next_retry_at
        ingestion.extraction_state = "retrying"

        event_id = models.new_id()
        payload = serialize_dispatch_message(
            event_id=event_id,
            job_id=job.id,
            attempt_id=attempt.id,
            ingestion_id=ingestion.id,
            phase="queued",
            generation=job.generation,
            event_type="extraction.retry_dispatch",
        )
        outbox = models.ExtractionOutboxEvent(
            id=event_id,
            account_id=job.account_id,
            ingestion_id=ingestion.id,
            job_id=job.id,
            event_type="extraction.retry_dispatch",
            dedupe_key=f"retry:{job.id}:g{job.generation}:attempt{attempt.attempt_number + 1}",
            payload=payload,
            status="pending",
            available_at=next_retry_at,
            created_at=ts,
        )
        db.add(outbox)
        db.commit()
        db.refresh(job)
        emit_worker_telemetry(
            "attempt_retry_scheduled",
            job_id=job.id,
            attempt_id=attempt.id,
            generation=job.generation,
            failure_code=safe_code,
            delay_seconds=delay_seconds,
            status="retrying",
        )
        return job

    # Terminal failure or exhausted 3rd attempt.
    job_failure_code = (
        "retry_exhausted"
        if (failure_class == "retryable" and attempt.attempt_number >= job.max_attempts)
        else safe_code
    )
    job.status = "failed"
    job.current_phase = None
    job.failure_code = job_failure_code
    job.next_retry_at = None
    job.finished_at = ts

    has_prior_success = latest_successful_attempt(db, ingestion_id=ingestion.id) is not None
    ingestion.extraction_state = "ready" if has_prior_success else "failed"

    record_safe_failure_envelope(
        db,
        account_id=job.account_id,
        stage="extraction",
        failure_code=job_failure_code,
        ingestion_id=ingestion.id,
        job_id=job.id,
        source_channel=ingestion.source_channel,
        now=ts,
        commit=False,
    )
    db.commit()
    db.refresh(job)
    emit_worker_telemetry(
        "attempt_terminal_failed",
        job_id=job.id,
        attempt_id=attempt.id,
        generation=job.generation,
        failure_code=job_failure_code,
        status="failed",
    )
    return job


def public_job_status_payload(job: models.ExtractionJob) -> dict[str, Any]:
    """Project only public client-safe job status fields (no internal scheduling/claim state)."""

    return {
        "job_id": job.id,
        "ingestion_id": job.ingestion_id,
        "generation": job.generation,
        "status": job.status,
        "failure_code": job.failure_code if job.status == "failed" else None,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
    }


# ---------------------------------------------------------------------------
# Async Textract submission, validated callbacks, and waiting reconciliation
# ---------------------------------------------------------------------------


def derive_textract_client_token(attempt_id: str) -> str:
    """Derive a deterministic idempotency token (<= 64 chars) from attempt identity."""

    digest = sha256(f"textract-attempt:{attempt_id}".encode()).hexdigest()
    return f"att-{digest[:48]}"


def submit_textract_phase(
    db: Session,
    *,
    attempt_id: str,
    claim_token: str,
    textract_job_id: str,
    now: datetime | None = None,
    clock: ClockFn | None = None,
) -> models.ExtractionAttempt:
    """Atomically transition textract_submitting -> textract_waiting and release the worker claim."""

    ts = _now(clock=clock, now=now)
    sql_ts = _sql_dt(db, ts)
    attempt = (
        db.query(models.ExtractionAttempt).filter(models.ExtractionAttempt.id == attempt_id).one()
    )
    job = (
        db.query(models.ExtractionJob)
        .filter(models.ExtractionJob.id == attempt.job_id)
        .with_for_update()
        .one()
    )
    ingestion = (
        db.query(models.Ingestion)
        .filter(models.Ingestion.id == job.ingestion_id)
        .with_for_update()
        .one()
    )
    if ingestion.tombstoned_at is not None or job.status == "cancelled":
        raise PermissionError("Cannot submit Textract work for a deleted or cancelled report.")

    updated = (
        db.query(models.ExtractionAttempt)
        .filter(
            models.ExtractionAttempt.id == attempt_id,
            models.ExtractionAttempt.claim_token == claim_token,
            models.ExtractionAttempt.status == "extracting",
            models.ExtractionAttempt.internal_phase == "textract_submitting",
            models.ExtractionAttempt.lease_expires_at.is_not(None),
            models.ExtractionAttempt.lease_expires_at > sql_ts,
        )
        .update(
            {
                models.ExtractionAttempt.internal_phase: "textract_waiting",
                models.ExtractionAttempt.textract_job_id: textract_job_id,
                models.ExtractionAttempt.waiting_since: ts,
                models.ExtractionAttempt.claim_token: None,
                models.ExtractionAttempt.claimed_by: None,
                models.ExtractionAttempt.lease_expires_at: None,
            },
            synchronize_session=False,
        )
    )
    if updated != 1:
        db.rollback()
        raise PermissionError(
            "Worker must hold an active claim in 'textract_submitting' to submit Textract work."
        )

    job.current_phase = "textract_waiting"
    db.commit()
    db.refresh(attempt)
    emit_worker_telemetry(
        "textract_submitted_waiting",
        job_id=job.id,
        attempt_id=attempt.id,
        phase="textract_waiting",
        generation=job.generation,
    )
    return attempt


def handle_textract_callback(
    db: Session,
    *,
    textract_job_id: str,
    status: str,
    callback_dedupe_key: str,
    attempt_id: str | None = None,
    now: datetime | None = None,
    clock: ClockFn | None = None,
    jitter_fn: JitterFn | None = None,
) -> dict[str, Any]:
    """Process a regional Textract completion callback idempotently without PHI."""

    if status not in ALLOWED_TEXTRACT_CALLBACK_STATUSES:
        raise ValueError(f"Unsupported Textract callback status: {status!r}")

    ts = _now(clock=clock, now=now)
    existing_cb = (
        db.query(models.ExtractionCallbackEvent)
        .filter(models.ExtractionCallbackEvent.callback_dedupe_key == callback_dedupe_key)
        .one_or_none()
    )
    if existing_cb is not None:
        return {"action": "ack_duplicate", "callback_id": existing_cb.id}

    if attempt_id is not None:
        attempt = (
            db.query(models.ExtractionAttempt)
            .filter(models.ExtractionAttempt.id == attempt_id)
            .one_or_none()
        )
    else:
        attempt = (
            db.query(models.ExtractionAttempt)
            .filter(models.ExtractionAttempt.textract_job_id == textract_job_id)
            .one_or_none()
        )

    if attempt is None:
        return {"action": "ack_mismatch"}

    tombstone = (
        db.query(models.ExtractionJobTombstone)
        .filter(models.ExtractionJobTombstone.job_id == attempt.job_id)
        .one_or_none()
    )
    job = (
        db.query(models.ExtractionJob)
        .filter(models.ExtractionJob.id == attempt.job_id)
        .with_for_update()
        .one()
    )
    ingestion = (
        db.query(models.Ingestion)
        .filter(models.Ingestion.id == job.ingestion_id)
        .with_for_update()
        .one()
    )

    if (
        tombstone is not None
        or ingestion.tombstoned_at is not None
        or job.status in {"cancelled", "ready", "failed", "superseded"}
        or attempt.status
        in {"cancelled", "ready", "succeeded", "terminal_failed", "retryable_failed"}
    ):
        return {"action": "ack_ignored_terminal_or_cancelled"}

    if attempt.textract_job_id != textract_job_id or attempt.internal_phase != "textract_waiting":
        return {"action": "ack_mismatch"}

    callback_event = models.ExtractionCallbackEvent(
        account_id=attempt.account_id,
        attempt_id=attempt.id,
        textract_job_id=textract_job_id,
        callback_dedupe_key=callback_dedupe_key,
        status=status,
        received_at=ts,
    )
    try:
        with db.begin_nested():
            db.add(callback_event)
            db.flush()
    except IntegrityError:
        db.rollback()
        return {"action": "ack_duplicate"}

    if status == "SUCCEEDED":
        updated = (
            db.query(models.ExtractionAttempt)
            .filter(
                models.ExtractionAttempt.id == attempt.id,
                models.ExtractionAttempt.status == "extracting",
                models.ExtractionAttempt.internal_phase == "textract_waiting",
                models.ExtractionAttempt.textract_job_id == textract_job_id,
            )
            .update(
                {
                    models.ExtractionAttempt.internal_phase: "textract_collecting",
                    models.ExtractionAttempt.waiting_since: None,
                },
                synchronize_session=False,
            )
        )
        if updated != 1:
            db.rollback()
            return {"action": "ack_mismatch"}

        job.current_phase = "textract_collecting"

        continuation_dedupe_key = f"continue:{attempt.id}:{textract_job_id}"
        existing_outbox = (
            db.query(models.ExtractionOutboxEvent)
            .filter(models.ExtractionOutboxEvent.dedupe_key == continuation_dedupe_key)
            .one_or_none()
        )
        if existing_outbox is None:
            event_id = models.new_id()
            payload = serialize_callback_message(
                event_id=event_id,
                job_id=job.id,
                attempt_id=attempt.id,
                ingestion_id=ingestion.id,
                phase="textract_collecting",
                generation=job.generation,
                textract_job_id=textract_job_id,
                status="SUCCEEDED",
                event_type="extraction.textract_continue",
            )
            outbox = models.ExtractionOutboxEvent(
                id=event_id,
                account_id=job.account_id,
                ingestion_id=ingestion.id,
                job_id=job.id,
                event_type="extraction.textract_continue",
                dedupe_key=continuation_dedupe_key,
                payload=payload,
                status="pending",
                available_at=None,
                created_at=ts,
            )
            try:
                with db.begin_nested():
                    db.add(outbox)
                    db.flush()
                outbox_id = outbox.id
            except IntegrityError:
                existing_outbox = (
                    db.query(models.ExtractionOutboxEvent)
                    .filter(models.ExtractionOutboxEvent.dedupe_key == continuation_dedupe_key)
                    .one()
                )
                outbox_id = existing_outbox.id
        else:
            outbox_id = existing_outbox.id

        db.commit()
        emit_worker_telemetry(
            "textract_callback_continued",
            job_id=job.id,
            attempt_id=attempt.id,
            phase="textract_collecting",
            generation=job.generation,
            status="SUCCEEDED",
        )
        return {"action": "continued", "outbox_event_id": outbox_id}

    # Provider reported a failure status on callback -> retryable failure under 3-attempt policy.
    db.flush()
    record_attempt_failure(
        db,
        attempt_id=attempt.id,
        claim_token=None,
        failure_code="textract_retryable_failure",
        now=ts,
        jitter_fn=jitter_fn,
        require_claim=False,
    )
    return {"action": "retryable_failed"}


def reconcile_textract_waits(
    db: Session,
    *,
    now: datetime | None = None,
    clock: ClockFn | None = None,
    check_provider_status: Callable[[str], str] | None = None,
    jitter_fn: JitterFn | None = None,
) -> dict[str, list[str]]:
    """Emit 30-min warning telemetry and reconcile 60-min timed-out Textract waits."""

    ts = _now(clock=clock, now=now)
    waiting_attempts = (
        db.query(models.ExtractionAttempt)
        .filter(
            models.ExtractionAttempt.status == "extracting",
            models.ExtractionAttempt.internal_phase == "textract_waiting",
            models.ExtractionAttempt.waiting_since.is_not(None),
        )
        .all()
    )
    result: dict[str, list[str]] = {"warned": [], "continued": [], "timed_out": []}
    for attempt in waiting_attempts:
        job = (
            db.query(models.ExtractionJob)
            .filter(models.ExtractionJob.id == attempt.job_id)
            .one_or_none()
        )
        if job is None or job.status in {"cancelled", "ready", "failed", "superseded"}:
            continue
        ingestion = (
            db.query(models.Ingestion).filter(models.Ingestion.id == job.ingestion_id).one_or_none()
        )
        if ingestion is None or ingestion.tombstoned_at is not None:
            continue

        assert attempt.waiting_since is not None
        wait_seconds = int((ts - _utc(attempt.waiting_since)).total_seconds())
        if wait_seconds >= TEXTRACT_WAIT_TIMEOUT_SECONDS:
            provider_status = "IN_PROGRESS"
            if check_provider_status is not None and attempt.textract_job_id is not None:
                try:
                    provider_status = check_provider_status(attempt.textract_job_id)
                except Exception:  # noqa: BLE001
                    provider_status = "UNAVAILABLE"

            if provider_status == "SUCCEEDED" and attempt.textract_job_id is not None:
                handle_textract_callback(
                    db,
                    textract_job_id=attempt.textract_job_id,
                    status="SUCCEEDED",
                    callback_dedupe_key=f"reconcile:{attempt.id}:{attempt.textract_job_id}",
                    attempt_id=attempt.id,
                    now=ts,
                    jitter_fn=jitter_fn,
                )
                result["continued"].append(attempt.id)
            else:
                record_attempt_failure(
                    db,
                    attempt_id=attempt.id,
                    claim_token=None,
                    failure_code="textract_callback_timeout",
                    now=ts,
                    jitter_fn=jitter_fn,
                    require_claim=False,
                )
                result["timed_out"].append(attempt.id)
                emit_worker_telemetry(
                    "textract_wait_timed_out",
                    job_id=attempt.job_id,
                    attempt_id=attempt.id,
                    wait_seconds=wait_seconds,
                    failure_code="textract_callback_timeout",
                )
        elif wait_seconds >= TEXTRACT_WAIT_WARNING_SECONDS:
            result["warned"].append(attempt.id)
            emit_worker_telemetry(
                "textract_wait_warning_30m",
                job_id=attempt.job_id,
                attempt_id=attempt.id,
                phase="textract_waiting",
                wait_seconds=wait_seconds,
            )
    return result


# ---------------------------------------------------------------------------
# Atomic publication & explicit successor job generation
# ---------------------------------------------------------------------------


def complete_attempt_publication(
    db: Session,
    *,
    attempt_id: str,
    claim_token: str,
    now: datetime | None = None,
    clock: ClockFn | None = None,
) -> models.ExtractionJob:
    """Atomically finalize one active generation's publication and supersede prior ready jobs."""

    ts = _now(clock=clock, now=now)
    sql_ts = _sql_dt(db, ts)
    attempt = (
        db.query(models.ExtractionAttempt).filter(models.ExtractionAttempt.id == attempt_id).one()
    )
    job = (
        db.query(models.ExtractionJob)
        .filter(models.ExtractionJob.id == attempt.job_id)
        .with_for_update()
        .one()
    )
    ingestion = (
        db.query(models.Ingestion)
        .filter(models.Ingestion.id == job.ingestion_id)
        .with_for_update()
        .one()
    )

    if ingestion.tombstoned_at is not None or job.status == "cancelled":
        raise PermissionError("Cannot publish output for a deleted or cancelled report.")
    if not job.is_active_generation:
        raise PermissionError("Only the active job generation may publish results.")

    updated = (
        db.query(models.ExtractionAttempt)
        .filter(
            models.ExtractionAttempt.id == attempt_id,
            models.ExtractionAttempt.claim_token == claim_token,
            models.ExtractionAttempt.status == "extracting",
            models.ExtractionAttempt.lease_expires_at.is_not(None),
            models.ExtractionAttempt.lease_expires_at > sql_ts,
        )
        .update(
            {
                models.ExtractionAttempt.status: "ready",
                models.ExtractionAttempt.internal_phase: "succeeded",
                models.ExtractionAttempt.claim_token: None,
                models.ExtractionAttempt.claimed_by: None,
                models.ExtractionAttempt.lease_expires_at: None,
                models.ExtractionAttempt.finished_at: ts,
            },
            synchronize_session=False,
        )
    )
    if updated != 1:
        db.rollback()
        raise PermissionError("Worker lost its claim before publication.")

    # Mark any prior successful job generation for this ingestion as superseded.
    prior_ready_jobs = (
        db.query(models.ExtractionJob)
        .filter(
            models.ExtractionJob.ingestion_id == job.ingestion_id,
            models.ExtractionJob.id != job.id,
            models.ExtractionJob.status == "ready",
        )
        .all()
    )
    for prior in prior_ready_jobs:
        prior.status = "superseded"

    job.status = "ready"
    job.current_phase = None
    job.active_attempt_id = None
    job.failure_code = None
    job.finished_at = ts

    ingestion.extraction_state = "ready"

    (
        db.query(models.ExtractionOutboxEvent)
        .filter(
            models.ExtractionOutboxEvent.job_id == job.id,
            models.ExtractionOutboxEvent.status == "dispatched",
        )
        .update({models.ExtractionOutboxEvent.status: "acknowledged"}, synchronize_session=False)
    )
    db.commit()
    db.refresh(job)
    emit_worker_telemetry(
        "attempt_published",
        job_id=job.id,
        attempt_id=attempt.id,
        generation=job.generation,
        status="ready",
    )
    return job


def create_successor_job_generation(
    db: Session,
    *,
    parent_job_id: str,
    account_id: str,
    now: datetime | None = None,
    clock: ClockFn | None = None,
) -> tuple[models.ExtractionJob, models.ExtractionOutboxEvent]:
    """Create a linked successor job generation after terminal failure or for re-extraction."""

    ts = _now(clock=clock, now=now)
    parent = (
        db.query(models.ExtractionJob)
        .filter(
            models.ExtractionJob.id == parent_job_id,
            models.ExtractionJob.account_id == account_id,
        )
        .with_for_update()
        .one_or_none()
    )
    if parent is None:
        raise ValueError(f"Extraction job not found: {parent_job_id}")
    if parent.status not in {"failed", "ready"}:
        raise ValueError(
            f"Successor generation requires a terminal failed or ready job; got {parent.status!r}."
        )
    if not parent.is_active_generation:
        raise ValueError("Only the current active job generation can spawn a successor.")

    ingestion = (
        db.query(models.Ingestion)
        .filter(
            models.Ingestion.id == parent.ingestion_id,
            models.Ingestion.account_id == account_id,
        )
        .with_for_update()
        .one()
    )
    _parts, manifest_sha256 = verify_logical_document_manifest(
        db,
        ingestion=ingestion,
        expected_manifest_sha256=parent.manifest_sha256,
    )

    # Deactivate prior generation while preserving its terminal status and full attempt history.
    parent.is_active_generation = False
    db.flush()

    successor = models.ExtractionJob(
        account_id=account_id,
        ingestion_id=parent.ingestion_id,
        generation=parent.generation + 1,
        parent_job_id=parent.id,
        manifest_sha256=manifest_sha256,
        max_attempts=MAX_AUTOMATIC_ATTEMPTS,
        next_retry_at=None,
        active_attempt_id=None,
        is_active_generation=True,
        status="queued",
        current_phase="queued",
        created_at=ts,
    )
    try:
        with db.begin_nested():
            db.add(successor)
            db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ValueError(
            "An active successor generation already exists for this document."
        ) from exc

    if latest_successful_attempt(db, ingestion_id=ingestion.id) is None:
        ingestion.extraction_state = "queued"

    event_id = models.new_id()
    payload = serialize_dispatch_message(
        event_id=event_id,
        job_id=successor.id,
        attempt_id=None,
        ingestion_id=ingestion.id,
        phase="queued",
        generation=successor.generation,
        event_type="extraction.dispatch",
    )
    outbox = models.ExtractionOutboxEvent(
        id=event_id,
        account_id=account_id,
        ingestion_id=ingestion.id,
        job_id=successor.id,
        event_type="extraction.dispatch",
        dedupe_key=f"dispatch:{successor.id}:g{successor.generation}:initial",
        payload=payload,
        status="pending",
        available_at=None,
        created_at=ts,
    )
    db.add(outbox)
    db.commit()
    db.refresh(successor)
    db.refresh(outbox)
    emit_worker_telemetry(
        "successor_generation_created",
        job_id=successor.id,
        generation=successor.generation,
        status="queued",
    )
    return successor, outbox


# ---------------------------------------------------------------------------
# Synchronous deletion cancellation & retention purge
# ---------------------------------------------------------------------------


def cancel_extraction_work_for_deletion(
    db: Session,
    *,
    account_id: str,
    ingestion_id: str,
    now: datetime | None = None,
    clock: ClockFn | None = None,
) -> list[models.ExtractionJobTombstone]:
    """Synchronously cancel pending/active/waiting extraction work and create 90-day tombstones."""

    ts = _now(clock=clock, now=now)
    jobs = (
        db.query(models.ExtractionJob)
        .filter(
            models.ExtractionJob.ingestion_id == ingestion_id,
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

    for attempt in attempts:
        if attempt.status in {"queued", "extracting", "retrying"}:
            attempt.status = "cancelled"
            attempt.internal_phase = None
            attempt.claim_token = None
            attempt.claimed_by = None
            attempt.lease_expires_at = None
            attempt.waiting_since = None
            attempt.finished_at = ts

    for job in jobs:
        if job.status in {"queued", "extracting", "retrying"}:
            job.status = "cancelled"
            job.current_phase = None
            job.active_attempt_id = None
            job.next_retry_at = None
            job.finished_at = ts

    (
        db.query(models.ExtractionOutboxEvent)
        .filter(
            models.ExtractionOutboxEvent.ingestion_id == ingestion_id,
            models.ExtractionOutboxEvent.account_id == account_id,
            models.ExtractionOutboxEvent.status.in_(("pending", "dispatched")),
        )
        .update({models.ExtractionOutboxEvent.status: "cancelled"}, synchronize_session=False)
    )

    tombstones: list[models.ExtractionJobTombstone] = []
    expires_at = ts + timedelta(days=TOMBSTONE_RETENTION_DAYS)
    for job in jobs:
        existing = (
            db.query(models.ExtractionJobTombstone)
            .filter(models.ExtractionJobTombstone.job_id == job.id)
            .one_or_none()
        )
        if existing is not None:
            tombstones.append(existing)
            continue
        tombstone = models.ExtractionJobTombstone(
            account_id=account_id,
            job_id=job.id,
            ingestion_id=ingestion_id,
            expires_at=expires_at,
            created_at=ts,
        )
        db.add(tombstone)
        tombstones.append(tombstone)

    db.flush()
    return tombstones


def purge_expired_queue_records(
    db: Session,
    *,
    now: datetime | None = None,
    clock: ClockFn | None = None,
) -> dict[str, int]:
    """Purge delivered/cancelled outbox & callback rows (> 30 days) and expired tombstones (> 90 days)."""

    ts = _now(clock=clock, now=now)
    outbox_cutoff = ts - timedelta(days=OUTBOX_RETENTION_DAYS)

    if _dialect_name(db) == "postgresql":
        total = db.execute(
            text(
                "SELECT app_private.purge_expired_queue_records(:outbox_cutoff, :tombstone_cutoff)"
            ),
            {"outbox_cutoff": outbox_cutoff, "tombstone_cutoff": ts},
        ).scalar_one()
        db.commit()
        return {"total_deleted": int(total or 0)}

    sql_outbox_cutoff = _sql_dt(db, outbox_cutoff)
    sql_ts = _sql_dt(db, ts)

    deleted_outbox = (
        db.query(models.ExtractionOutboxEvent)
        .filter(
            models.ExtractionOutboxEvent.status.in_(("dispatched", "acknowledged", "cancelled")),
            models.ExtractionOutboxEvent.created_at <= sql_outbox_cutoff,
        )
        .delete(synchronize_session=False)
    )
    deleted_callbacks = (
        db.query(models.ExtractionCallbackEvent)
        .filter(models.ExtractionCallbackEvent.received_at <= sql_outbox_cutoff)
        .delete(synchronize_session=False)
    )
    deleted_tombstones = (
        db.query(models.ExtractionJobTombstone)
        .filter(models.ExtractionJobTombstone.expires_at <= sql_ts)
        .delete(synchronize_session=False)
    )
    db.commit()
    return {
        "outbox_events": int(deleted_outbox),
        "callback_events": int(deleted_callbacks),
        "tombstones": int(deleted_tombstones),
    }
