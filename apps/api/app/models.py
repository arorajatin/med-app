from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def new_id() -> str:
    return str(uuid4())


def utcnow() -> datetime:
    return datetime.now(UTC)


class Account(Base):
    """Application owner for every private family-health resource."""

    __tablename__ = "accounts"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    onboarding_status: Mapped[str] = mapped_column(
        String(40), default="not_started", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class AuthIdentity(Base):
    """Verified external identity mapped to exactly one application account."""

    __tablename__ = "auth_identities"
    __table_args__ = (
        UniqueConstraint("provider", "provider_subject", name="uq_auth_identity_provider_subject"),
        Index("uq_auth_identities_id_account", "id", "account_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    provider_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    # The account key stays the authentication provider and its stable subject.
    # How the person proved who they are, such as `google`, is provenance beside
    # it, so a later sign-in method never repoints the account.
    upstream_provider: Mapped[str | None] = mapped_column(String(40), nullable=True)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Profile(Base):
    """A family member managed inside one application account."""

    __tablename__ = "profiles"
    __table_args__ = (
        Index("uq_profiles_id_account", "id", "account_id", unique=True),
        Index(
            "uq_profiles_one_self_per_account",
            "account_id",
            unique=True,
            sqlite_where=text("relationship = 'self'"),
            postgresql_where=text("relationship = 'self'"),
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(160), nullable=False)
    relationship: Mapped[str] = mapped_column(String(80), default="self", nullable=False)
    sex: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # An empty condition or medication list creates no fact, so these record that the
    # account manager answered the question rather than skipped it.
    conditions_declared_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    medications_declared_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ProfileAlias(Base):
    """An account manager's explicit alternate full name for a profile."""

    __tablename__ = "profile_aliases"
    __table_args__ = (
        ForeignKeyConstraint(["profile_id", "account_id"], ["profiles.id", "profiles.account_id"]),
        ForeignKeyConstraint(
            ["created_by_identity_id", "account_id"],
            ["auth_identities.id", "auth_identities.account_id"],
        ),
        UniqueConstraint("profile_id", "normalized_name", name="uq_profile_alias_name"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    profile_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(480), nullable=False)
    created_by_identity_id: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ProfileHealthContext(Base):
    """One user-reported age or unit-aware weight observation for a profile."""

    __tablename__ = "profile_health_context"
    __table_args__ = (
        CheckConstraint(
            "reported_age IS NOT NULL OR entered_weight IS NOT NULL",
            name="ck_profile_health_context_has_value",
        ),
        CheckConstraint(
            "reported_age IS NULL OR (reported_age >= 0 AND reported_age <= 130)",
            name="ck_profile_health_context_age_range",
        ),
        CheckConstraint(
            "weight_unit IS NULL OR weight_unit IN ('kg', 'lb')",
            name="ck_profile_health_context_weight_unit",
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    profile_id: Mapped[str] = mapped_column(ForeignKey("profiles.id"), index=True, nullable=False)
    reported_age: Mapped[int | None] = mapped_column(Integer, nullable=True)
    age_reported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    entered_weight: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)
    weight_unit: Mapped[str | None] = mapped_column(String(2), nullable=True)
    normalized_weight_kg: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)
    weight_reported_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Ingestion(Base):
    """Account-owned logical document staged independently of final patient assignment."""

    __tablename__ = "ingestions"
    __table_args__ = (
        Index("uq_ingestions_id_account", "id", "account_id", unique=True),
        CheckConstraint(
            "source_channel IN ('direct_file', 'camera', 'telegram', 'abha')",
            name="ck_ingestions_source_channel",
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    provisional_profile_id: Mapped[str | None] = mapped_column(
        ForeignKey("profiles.id"), index=True, nullable=True
    )
    resolved_profile_id: Mapped[str | None] = mapped_column(
        ForeignKey("profiles.id"), index=True, nullable=True
    )
    resolved_by_identity_id: Mapped[str | None] = mapped_column(
        ForeignKey("auth_identities.id"), nullable=True
    )
    source_channel: Mapped[str] = mapped_column(String(20), nullable=False)
    grouping_id: Mapped[str] = mapped_column(String, nullable=False, default=new_id)
    user_context: Mapped[str | None] = mapped_column(Text, nullable=True)
    display_filename: Mapped[str | None] = mapped_column(String(260), nullable=True)
    user_renamed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    upload_state: Mapped[str] = mapped_column(String(40), default="receiving", nullable=False)
    assignment_state: Mapped[str] = mapped_column(String(40), default="provisional", nullable=False)
    extraction_state: Mapped[str] = mapped_column(
        String(40), default="not_requested", nullable=False
    )
    review_state: Mapped[str] = mapped_column(String(40), default="not_required", nullable=False)
    patient_match_version: Mapped[str | None] = mapped_column(String(80), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    tombstoned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class IngestionPart(Base):
    """One immutable ordered private source part within a logical document."""

    __tablename__ = "ingestion_parts"
    __table_args__ = (
        UniqueConstraint("ingestion_id", "ordinal", name="uq_ingestion_parts_ordinal"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    ingestion_id: Mapped[str] = mapped_column(
        ForeignKey("ingestions.id"), index=True, nullable=False
    )
    actor_identity_id: Mapped[str] = mapped_column(
        ForeignKey("auth_identities.id"), index=True, nullable=False
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    original_filename: Mapped[str] = mapped_column(String(260), nullable=False)
    detected_mime_type: Mapped[str] = mapped_column(String(160), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_bucket: Mapped[str] = mapped_column(String(120), nullable=False)
    object_key: Mapped[str] = mapped_column(String(700), nullable=False)
    authorization_basis: Mapped[str] = mapped_column(String(80), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MedicalRecord(Base):
    """Profile-resolved report metadata projected from a completed ingestion."""

    __tablename__ = "medical_records"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    profile_id: Mapped[str] = mapped_column(ForeignKey("profiles.id"), index=True, nullable=False)
    ingestion_id: Mapped[str] = mapped_column(
        ForeignKey("ingestions.id"), unique=True, index=True, nullable=False
    )
    display_filename: Mapped[str] = mapped_column(String(260), nullable=False)
    record_type: Mapped[str | None] = mapped_column(String(120), nullable=True)
    record_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    issuer_name: Mapped[str | None] = mapped_column(String(240), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ExtractionJob(Base):
    """Public lifecycle for extracting one immutable logical document."""

    __tablename__ = "extraction_jobs"
    __table_args__ = (
        Index(
            "uq_extraction_jobs_active_generation",
            "ingestion_id",
            unique=True,
            sqlite_where=text("is_active_generation IS TRUE"),
            postgresql_where=text("is_active_generation IS TRUE"),
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    ingestion_id: Mapped[str] = mapped_column(
        ForeignKey("ingestions.id"), index=True, nullable=False
    )
    generation: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    parent_job_id: Mapped[str | None] = mapped_column(
        ForeignKey("extraction_jobs.id"), index=True, nullable=True
    )
    manifest_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    active_attempt_id: Mapped[str | None] = mapped_column(String, nullable=True)
    is_active_generation: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    status: Mapped[str] = mapped_column(String(40), default="queued", nullable=False)
    current_phase: Mapped[str | None] = mapped_column(String(60), nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ExtractionAttempt(Base):
    """Atomic provider attempt and protected raw-output object reference."""

    __tablename__ = "extraction_attempts"
    __table_args__ = (
        Index("uq_extraction_attempts_id_account", "id", "account_id", unique=True),
        UniqueConstraint("job_id", "attempt_number", name="uq_extraction_attempt_number"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    job_id: Mapped[str] = mapped_column(
        ForeignKey("extraction_jobs.id"), index=True, nullable=False
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    internal_phase: Mapped[str | None] = mapped_column(String(60), nullable=True)
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claimed_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    textract_job_id: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    waiting_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retry_delay_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provider: Mapped[str] = mapped_column(String(80), nullable=False)
    provider_components: Mapped[dict] = mapped_column(JSON, nullable=False)
    processing_method: Mapped[str | None] = mapped_column(String(40), nullable=True)
    routing_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    raw_output_bucket: Mapped[str | None] = mapped_column(String(120), nullable=True)
    raw_output_object_key: Mapped[str | None] = mapped_column(String(700), nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ExtractionOutboxEvent(Base):
    """Transactional non-PHI outbox event for regional extraction dispatch and continuation."""

    __tablename__ = "extraction_outbox_events"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'dispatched', 'acknowledged', 'cancelled')",
            name="ck_extraction_outbox_events_status",
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    ingestion_id: Mapped[str] = mapped_column(
        ForeignKey("ingestions.id"), index=True, nullable=False
    )
    job_id: Mapped[str] = mapped_column(
        ForeignKey("extraction_jobs.id"), index=True, nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(60), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(180), unique=True, index=True, nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True, nullable=False)
    available_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True, nullable=True
    )
    provider_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class ExtractionCallbackEvent(Base):
    """Idempotent ledger for regional Textract completion callbacks."""

    __tablename__ = "extraction_callback_events"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    attempt_id: Mapped[str] = mapped_column(
        ForeignKey("extraction_attempts.id"), index=True, nullable=False
    )
    textract_job_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    callback_dedupe_key: Mapped[str] = mapped_column(
        String(180), unique=True, index=True, nullable=False
    )
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class ExtractionJobTombstone(Base):
    """Non-PHI replay tombstone retained for 90 days after report deletion."""

    __tablename__ = "extraction_job_tombstones"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    job_id: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    ingestion_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), index=True, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class IngestionAssignment(Base):
    """Append-only match/resolution audit tied to the successful source attempt."""

    __tablename__ = "ingestion_assignments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["ingestion_id", "account_id"], ["ingestions.id", "ingestions.account_id"]
        ),
        ForeignKeyConstraint(
            ["attempt_id", "account_id"],
            ["extraction_attempts.id", "extraction_attempts.account_id"],
        ),
        ForeignKeyConstraint(["profile_id", "account_id"], ["profiles.id", "profiles.account_id"]),
        ForeignKeyConstraint(
            ["resolver_identity_id", "account_id"],
            ["auth_identities.id", "auth_identities.account_id"],
        ),
        CheckConstraint("method IN ('automatic', 'manual')", name="ck_assignment_method"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    ingestion_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    attempt_id: Mapped[str] = mapped_column(String, nullable=False)
    profile_id: Mapped[str | None] = mapped_column(String, nullable=True)
    resolver_identity_id: Mapped[str | None] = mapped_column(String, nullable=True)
    method: Mapped[str] = mapped_column(String(20), nullable=False)
    match_version: Mapped[str] = mapped_column(String(80), nullable=False)
    evidence_ids: Mapped[list] = mapped_column(JSON, nullable=False)
    candidate_profile_ids: Mapped[list] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PatientEvidence(Base):
    """Source-linked literal patient identity evidence used only for local matching."""

    __tablename__ = "patient_evidence"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    ingestion_id: Mapped[str] = mapped_column(
        ForeignKey("ingestions.id"), index=True, nullable=False
    )
    attempt_id: Mapped[str] = mapped_column(
        ForeignKey("extraction_attempts.id"), index=True, nullable=False
    )
    extracted_name: Mapped[str] = mapped_column(String(240), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(240), index=True, nullable=False)
    date_of_birth: Mapped[date | None] = mapped_column(Date, nullable=True)
    patient_identifier: Mapped[str | None] = mapped_column(String(160), nullable=True)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DocumentMetadataCandidate(Base):
    """Review-required extracted report metadata."""

    __tablename__ = "document_metadata_candidates"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    ingestion_id: Mapped[str] = mapped_column(
        ForeignKey("ingestions.id"), index=True, nullable=False
    )
    record_id: Mapped[str | None] = mapped_column(
        ForeignKey("medical_records.id"), index=True, nullable=True
    )
    profile_id: Mapped[str | None] = mapped_column(ForeignKey("profiles.id"), nullable=True)
    attempt_id: Mapped[str] = mapped_column(
        ForeignKey("extraction_attempts.id"), index=True, nullable=False
    )
    metadata_type: Mapped[str] = mapped_column(String(60), nullable=False)
    original_value: Mapped[dict] = mapped_column(JSON, nullable=False)
    submitted_value: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    review_status: Mapped[str] = mapped_column(String(40), default="pending", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DocumentMetadataReview(Base):
    """Immutable review history for a document-metadata candidate."""

    __tablename__ = "document_metadata_reviews"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    candidate_id: Mapped[str] = mapped_column(
        ForeignKey("document_metadata_candidates.id"), index=True, nullable=False
    )
    reviewer_identity_id: Mapped[str] = mapped_column(
        ForeignKey("auth_identities.id"), nullable=False
    )
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    submitted_value: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MetricObservation(Base):
    """Untrusted, auditable measurement kept outside reviewed medical memory."""

    __tablename__ = "metric_observations"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    ingestion_id: Mapped[str] = mapped_column(
        ForeignKey("ingestions.id"), index=True, nullable=False
    )
    record_id: Mapped[str | None] = mapped_column(
        ForeignKey("medical_records.id"), index=True, nullable=True
    )
    profile_id: Mapped[str | None] = mapped_column(
        ForeignKey("profiles.id"), index=True, nullable=True
    )
    attempt_id: Mapped[str] = mapped_column(
        ForeignKey("extraction_attempts.id"), index=True, nullable=False
    )
    metric_identity: Mapped[str] = mapped_column(String(160), index=True, nullable=False)
    label: Mapped[str] = mapped_column(String(180), nullable=False)
    original_value: Mapped[dict] = mapped_column(JSON, nullable=False)
    original_unit: Mapped[str | None] = mapped_column(String(80), nullable=True)
    normalized_value: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    normalized_unit: Mapped[str | None] = mapped_column(String(80), nullable=True)
    reference_range: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    flag: Mapped[str | None] = mapped_column(String(40), nullable=True)
    observed_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    body_system: Mapped[str | None] = mapped_column(String(120), nullable=True)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    quality_state: Mapped[str] = mapped_column(
        String(40), default="unreviewed_extracted", nullable=False
    )
    corrected_value: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    corrected_unit: Mapped[str | None] = mapped_column(String(80), nullable=True)
    corrected_by_identity_id: Mapped[str | None] = mapped_column(
        ForeignKey("auth_identities.id"), nullable=True
    )
    corrected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    excluded_by_identity_id: Mapped[str | None] = mapped_column(
        ForeignKey("auth_identities.id"), nullable=True
    )
    excluded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    exclusion_reason: Mapped[str | None] = mapped_column(String(240), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    superseded_by_id: Mapped[str | None] = mapped_column(
        ForeignKey("metric_observations.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MemoryCandidate(Base):
    """Review-required prescription or literal documented-condition candidate."""

    __tablename__ = "memory_candidates"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    ingestion_id: Mapped[str] = mapped_column(
        ForeignKey("ingestions.id"), index=True, nullable=False
    )
    record_id: Mapped[str | None] = mapped_column(
        ForeignKey("medical_records.id"), index=True, nullable=True
    )
    profile_id: Mapped[str | None] = mapped_column(
        ForeignKey("profiles.id"), index=True, nullable=True
    )
    attempt_id: Mapped[str] = mapped_column(
        ForeignKey("extraction_attempts.id"), index=True, nullable=False
    )
    subtype: Mapped[str] = mapped_column(String(80), nullable=False)
    label: Mapped[str] = mapped_column(String(180), nullable=False)
    original_value: Mapped[dict] = mapped_column(JSON, nullable=False)
    submitted_value: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    exact_condition_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    review_status: Mapped[str] = mapped_column(String(40), default="pending", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MemoryCandidateReview(Base):
    """Immutable explicit review history for one candidate-memory item."""

    __tablename__ = "memory_candidate_reviews"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    candidate_id: Mapped[str] = mapped_column(
        ForeignKey("memory_candidates.id"), index=True, nullable=False
    )
    reviewer_identity_id: Mapped[str] = mapped_column(
        ForeignKey("auth_identities.id"), nullable=False
    )
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    submitted_value: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SourceReference(Base):
    """Resolvable page, block, text, and polygon evidence for one normalized item."""

    __tablename__ = "source_references"
    __table_args__ = (
        CheckConstraint(
            "(CASE WHEN patient_evidence_id IS NULL THEN 0 ELSE 1 END) + "
            "(CASE WHEN metadata_candidate_id IS NULL THEN 0 ELSE 1 END) + "
            "(CASE WHEN metric_observation_id IS NULL THEN 0 ELSE 1 END) + "
            "(CASE WHEN memory_candidate_id IS NULL THEN 0 ELSE 1 END) = 1",
            name="ck_source_references_one_item",
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    part_id: Mapped[str] = mapped_column(
        ForeignKey("ingestion_parts.id"), index=True, nullable=False
    )
    patient_evidence_id: Mapped[str | None] = mapped_column(
        ForeignKey("patient_evidence.id"), index=True, nullable=True
    )
    metadata_candidate_id: Mapped[str | None] = mapped_column(
        ForeignKey("document_metadata_candidates.id"), index=True, nullable=True
    )
    metric_observation_id: Mapped[str | None] = mapped_column(
        ForeignKey("metric_observations.id"), index=True, nullable=True
    )
    memory_candidate_id: Mapped[str | None] = mapped_column(
        ForeignKey("memory_candidates.id"), index=True, nullable=True
    )
    logical_page: Mapped[int] = mapped_column(Integer, nullable=False)
    native_word_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    textract_block_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    text_span: Mapped[str] = mapped_column(Text, nullable=False)
    bounding_polygon: Mapped[list] = mapped_column(JSON, nullable=False)


class MemoryFact(Base):
    """Versioned trusted fact with user-attested or reviewed-candidate provenance."""

    __tablename__ = "memory_facts"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    profile_id: Mapped[str] = mapped_column(ForeignKey("profiles.id"), index=True, nullable=False)
    source_record_id: Mapped[str | None] = mapped_column(
        ForeignKey("medical_records.id"), index=True, nullable=True
    )
    source_candidate_id: Mapped[str | None] = mapped_column(
        ForeignKey("memory_candidates.id"), index=True, nullable=True
    )
    source_reference_id: Mapped[str | None] = mapped_column(
        ForeignKey("source_references.id"), nullable=True
    )
    attested_by_identity_id: Mapped[str | None] = mapped_column(
        ForeignKey("auth_identities.id"), nullable=True
    )
    provenance: Mapped[str] = mapped_column(String(40), nullable=False)
    category: Mapped[str] = mapped_column(String(80), nullable=False)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    details: Mapped[dict] = mapped_column(JSON, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    superseded_by_id: Mapped[str | None] = mapped_column(
        ForeignKey("memory_facts.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Appointment(Base):
    """Profile-scoped appointment for a reviewed-memory checklist."""

    __tablename__ = "appointments"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    profile_id: Mapped[str] = mapped_column(ForeignKey("profiles.id"), index=True, nullable=False)
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    clinician_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    location: Mapped[str | None] = mapped_column(String(240), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    status: Mapped[str] = mapped_column(String(60), default="scheduled", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AppointmentChecklistItem(Base):
    """Stored generic or memory-grounded appointment question."""

    __tablename__ = "appointment_checklist_items"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    profile_id: Mapped[str] = mapped_column(ForeignKey("profiles.id"), index=True, nullable=False)
    appointment_id: Mapped[str] = mapped_column(
        ForeignKey("appointments.id"), index=True, nullable=False
    )
    question: Mapped[str] = mapped_column(String(500), nullable=False)
    source_fact_id: Mapped[str | None] = mapped_column(ForeignKey("memory_facts.id"), nullable=True)
    is_generic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AppointmentReview(Base):
    """One-to-five-star feedback for an owned appointment."""

    __tablename__ = "appointment_reviews"
    __table_args__ = (
        CheckConstraint("stars >= 1 AND stars <= 5", name="ck_appointment_reviews_stars"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    profile_id: Mapped[str] = mapped_column(ForeignKey("profiles.id"), index=True, nullable=False)
    appointment_id: Mapped[str] = mapped_column(
        ForeignKey("appointments.id"), index=True, nullable=False
    )
    stars: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TelegramAccountLink(Base):
    """Revocable one-to-one binding between an application account and a Telegram user."""

    __tablename__ = "telegram_account_links"
    __table_args__ = (
        ForeignKeyConstraint(
            ["linked_by_identity_id", "account_id"],
            ["auth_identities.id", "auth_identities.account_id"],
        ),
        Index(
            "uq_telegram_links_active_account",
            "account_id",
            unique=True,
            sqlite_where=text("revoked_at IS NULL"),
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index(
            "uq_telegram_links_active_user",
            "telegram_user_id",
            unique=True,
            sqlite_where=text("revoked_at IS NULL"),
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    telegram_user_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    telegram_chat_id: Mapped[str] = mapped_column(String(64), nullable=False)
    linked_by_identity_id: Mapped[str] = mapped_column(String, nullable=False)
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TelegramLinkCode(Base):
    """Short-lived single-use salted hash code for linking a Telegram user to an account."""

    __tablename__ = "telegram_link_codes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["created_by_identity_id", "account_id"],
            ["auth_identities.id", "auth_identities.account_id"],
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    created_by_identity_id: Mapped[str] = mapped_column(String, nullable=False)
    code_salt: Mapped[str] = mapped_column(String(64), nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TelegramWebhookUpdate(Base):
    """Idempotency ledger for received Telegram webhook update identifiers."""

    __tablename__ = "telegram_webhook_updates"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    update_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True, nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    status: Mapped[str] = mapped_column(String(40), nullable=False)


class TelegramMediaGroupPart(Base):
    """Staged photo part belonging to an in-flight Telegram media_group_id album."""

    __tablename__ = "telegram_media_group_parts"
    __table_args__ = (
        UniqueConstraint(
            "account_id",
            "media_group_id",
            "message_id",
            name="uq_telegram_media_group_message",
        ),
        CheckConstraint(
            "status IN ('staged', 'processing', 'finalized', 'failed')",
            name="ck_telegram_media_group_status",
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    telegram_user_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    telegram_chat_id: Mapped[str] = mapped_column(String(64), nullable=False)
    media_group_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    file_id: Mapped[str] = mapped_column(String(256), nullable=False)
    file_name: Mapped[str] = mapped_column(String(260), nullable=False)
    mime_type: Mapped[str | None] = mapped_column(String(160), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="staged", nullable=False)
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    finalized_ingestion_id: Mapped[str | None] = mapped_column(
        ForeignKey("ingestions.id"), index=True, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ProfileAbhaLink(Base):
    """Revocable one-to-one binding between an owned family profile and a verified ABHA address."""

    __tablename__ = "profile_abha_links"
    __table_args__ = (
        ForeignKeyConstraint(["profile_id", "account_id"], ["profiles.id", "profiles.account_id"]),
        ForeignKeyConstraint(
            ["linked_by_identity_id", "account_id"],
            ["auth_identities.id", "auth_identities.account_id"],
        ),
        Index("uq_profile_abha_links_id_account", "id", "account_id", unique=True),
        Index(
            "uq_profile_abha_links_active_profile",
            "profile_id",
            unique=True,
            sqlite_where=text("revoked_at IS NULL"),
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index(
            "uq_profile_abha_links_active_address",
            "account_id",
            "normalized_abha_address",
            unique=True,
            sqlite_where=text("revoked_at IS NULL"),
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    profile_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    abha_address: Mapped[str] = mapped_column(String(255), nullable=False)
    normalized_abha_address: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    abha_number_last4: Mapped[str | None] = mapped_column(String(4), nullable=True)
    patient_name: Mapped[str | None] = mapped_column(String(240), nullable=True)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    linked_by_identity_id: Mapped[str] = mapped_column(String, nullable=False)
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AbhaConsentRequest(Base):
    """Time-bounded ABDM HIU consent request scoped to one linked family profile."""

    __tablename__ = "abha_consent_requests"
    __table_args__ = (
        ForeignKeyConstraint(["profile_id", "account_id"], ["profiles.id", "profiles.account_id"]),
        ForeignKeyConstraint(
            ["link_id", "account_id"],
            ["profile_abha_links.id", "profile_abha_links.account_id"],
        ),
        ForeignKeyConstraint(
            ["requested_by_identity_id", "account_id"],
            ["auth_identities.id", "auth_identities.account_id"],
        ),
        Index("uq_abha_consent_requests_id_account", "id", "account_id", unique=True),
        CheckConstraint(
            "status IN ('requested', 'acknowledged', 'granted', 'denied', 'expired', 'revoked', 'failed')",
            name="ck_abha_consent_requests_status",
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    profile_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    link_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    requested_by_identity_id: Mapped[str] = mapped_column(String, nullable=False)
    abdm_request_id: Mapped[str] = mapped_column(
        String(128), unique=True, index=True, nullable=False
    )
    consent_request_id: Mapped[str | None] = mapped_column(
        String(128), unique=True, index=True, nullable=True
    )
    consent_artefact_id: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    status: Mapped[str] = mapped_column(String(40), default="requested", nullable=False)
    hi_types: Mapped[list] = mapped_column(JSON, nullable=False)
    date_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    date_to: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    granted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class AbhaSyncRun(Base):
    """One ABDM HIU health-information pull session and its ephemeral transfer key."""

    __tablename__ = "abha_sync_runs"
    __table_args__ = (
        ForeignKeyConstraint(["profile_id", "account_id"], ["profiles.id", "profiles.account_id"]),
        ForeignKeyConstraint(
            ["consent_request_id", "account_id"],
            ["abha_consent_requests.id", "abha_consent_requests.account_id"],
        ),
        Index("uq_abha_sync_runs_id_account", "id", "account_id", unique=True),
        CheckConstraint(
            "status IN ('pending_consent', 'fetching', 'completed', 'partial', 'failed', 'expired', 'revoked')",
            name="ck_abha_sync_runs_status",
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    profile_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    consent_request_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    transaction_id: Mapped[str | None] = mapped_column(
        String(128), unique=True, index=True, nullable=True
    )
    status: Mapped[str] = mapped_column(String(40), default="pending_consent", nullable=False)
    ephemeral_public_key_b64: Mapped[str | None] = mapped_column(Text, nullable=True)
    ephemeral_nonce_b64: Mapped[str | None] = mapped_column(String(128), nullable=True)
    ephemeral_private_key_pem: Mapped[str | None] = mapped_column(Text, nullable=True)
    key_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    imported_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    deduplicated_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failure_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AbhaExternalDocument(Base):
    """Deduplication and non-PHI deletion tombstone ledger for ABDM care-context documents."""

    __tablename__ = "abha_external_documents"
    __table_args__ = (
        ForeignKeyConstraint(["profile_id", "account_id"], ["profiles.id", "profiles.account_id"]),
        ForeignKeyConstraint(
            ["sync_run_id", "account_id"],
            ["abha_sync_runs.id", "abha_sync_runs.account_id"],
        ),
        ForeignKeyConstraint(
            ["ingestion_id", "account_id"],
            ["ingestions.id", "ingestions.account_id"],
        ),
        UniqueConstraint(
            "account_id",
            "profile_id",
            "external_document_ref",
            name="uq_abha_external_doc_ref",
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    profile_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    sync_run_id: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    consent_artefact_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    care_context_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    external_document_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    ingestion_id: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DeletionCleanupJob(Base):
    """Durable, retryable outbox job for idempotent deletion of private objects."""

    __tablename__ = "deletion_cleanup_jobs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["ingestion_id", "account_id"],
            ["ingestions.id", "ingestions.account_id"],
        ),
        CheckConstraint(
            "status IN ('pending', 'in_progress', 'completed', 'failed')",
            name="ck_deletion_cleanup_jobs_status",
        ),
        Index("ix_deletion_cleanup_jobs_status_created", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    ingestion_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True, nullable=False)
    pending_object_keys: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SafeFailureEnvelope(Base):
    """Bounded, strictly non-PHI terminal failure metadata retained for 30 days."""

    __tablename__ = "safe_failure_envelopes"
    __table_args__ = (
        CheckConstraint(
            "stage IN ('upload', 'extraction', 'storage', 'cleanup')",
            name="ck_safe_failure_envelopes_stage",
        ),
        CheckConstraint(
            "source_channel IS NULL OR source_channel IN ('direct_file', 'camera', 'telegram', 'abha')",
            name="ck_safe_failure_envelopes_source_channel",
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    ingestion_id: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    job_id: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    stage: Mapped[str] = mapped_column(String(40), nullable=False)
    source_channel: Mapped[str | None] = mapped_column(String(32), nullable=True)
    failure_code: Mapped[str] = mapped_column(String(80), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), index=True, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class ChatConversation(Base):
    """Retained conversation scoped immutably to one account-owned family profile."""

    __tablename__ = "chat_conversations"
    __table_args__ = (
        ForeignKeyConstraint(["profile_id", "account_id"], ["profiles.id", "profiles.account_id"]),
        Index("uq_chat_conversations_id_account", "id", "account_id", unique=True),
        CheckConstraint("status IN ('active')", name="ck_chat_conversations_status"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    profile_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(200), default="New conversation", nullable=False)
    status: Mapped[str] = mapped_column(String(40), default="active", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ChatMessage(Base):
    """Ordered user or assistant turn within a retained profile-scoped conversation."""

    __tablename__ = "chat_messages"
    __table_args__ = (
        ForeignKeyConstraint(
            ["conversation_id", "account_id"],
            ["chat_conversations.id", "chat_conversations.account_id"],
        ),
        Index("uq_chat_messages_id_account", "id", "account_id", unique=True),
        Index(
            "uq_chat_messages_conversation_seq",
            "conversation_id",
            "sequence_number",
            unique=True,
        ),
        CheckConstraint("role IN ('user', 'assistant')", name="ck_chat_messages_role"),
        CheckConstraint("status IN ('completed', 'failed')", name="ck_chat_messages_status"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    conversation_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    sequence_number: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="completed", nullable=False)
    provider_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    model_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ChatPersonalCitation(Base):
    """Verified citation linking an assistant answer to trusted personal memory and source."""

    __tablename__ = "chat_personal_citations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["message_id", "account_id"],
            ["chat_messages.id", "chat_messages.account_id"],
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    message_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    memory_fact_id: Mapped[str | None] = mapped_column(
        ForeignKey("memory_facts.id"), index=True, nullable=True
    )
    source_record_id: Mapped[str | None] = mapped_column(
        ForeignKey("medical_records.id"), index=True, nullable=True
    )
    source_reference_id: Mapped[str | None] = mapped_column(
        ForeignKey("source_references.id"), nullable=True
    )
    label: Mapped[str] = mapped_column(String(240), nullable=False)
    excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_tombstoned: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class ChatExternalCitation(Base):
    """Persisted external web reference cited separately from personal medical memory."""

    __tablename__ = "chat_external_citations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["message_id", "account_id"],
            ["chat_messages.id", "chat_messages.account_id"],
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    message_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    url: Mapped[str] = mapped_column(String(2000), nullable=False)
    publisher: Mapped[str | None] = mapped_column(String(200), nullable=True)
    snippet: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
