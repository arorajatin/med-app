import math
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services.patient_matching import normalize_patient_name


class CurrentUser(BaseModel):
    """Verified authentication identity injected into protected routes."""

    id: str
    email: str | None = None
    # Which upstream method verified this person, such as `google`. Read only from
    # claims the identity provider controls, never from user-writable metadata.
    upstream_provider: str | None = None


class AccountRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    onboarding_status: str
    created_at: datetime
    updated_at: datetime


class ProfileCreate(BaseModel):
    display_name: str = Field(min_length=1, max_length=160)
    relationship: str = Field(default="self", min_length=1, max_length=80)
    sex: str | None = Field(default=None, max_length=40)


class ProfileRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    display_name: str
    relationship: str
    sex: str | None
    created_at: datetime
    updated_at: datetime


class ProfileAliasesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    aliases: list[str] = Field(max_length=20)

    @field_validator("aliases")
    @classmethod
    def validate_aliases(cls, aliases: list[str]) -> list[str]:
        cleaned = [name.strip() for name in aliases]
        if any(
            not name or len(name) > 160 or any(ord(char) < 32 or ord(char) == 127 for char in name)
            for name in cleaned
        ):
            raise ValueError("Aliases must contain 1 to 160 characters without control characters.")
        normalized = [normalize_patient_name(name) for name in cleaned]
        if len(set(normalized)) != len(normalized):
            raise ValueError("Each alias must be distinct after name normalization.")
        return cleaned


class ProfileAliasRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    profile_id: str
    name: str
    created_at: datetime


class SelfProfileUpdate(BaseModel):
    display_name: str = Field(min_length=1, max_length=160)
    sex: str | None = Field(default=None, max_length=40)


class OnboardingRead(BaseModel):
    status: str
    next_step: str | None
    completed_steps: list[str]
    self_profile: ProfileRead | None


class ProfileHealthContextCreate(BaseModel):
    reported_age: int | None = Field(default=None, ge=0, le=130)
    age_reported_at: datetime | None = None
    entered_weight: Decimal | None = Field(default=None, gt=0)
    weight_unit: Literal["kg", "lb"] | None = None
    weight_reported_at: datetime | None = None

    @model_validator(mode="after")
    def validate_reported_values(self):
        if self.reported_age is None and self.entered_weight is None:
            raise ValueError("At least one reported age or weight value is required.")
        if (self.reported_age is None) != (self.age_reported_at is None):
            raise ValueError("Reported age and its reported time must be supplied together.")
        weight_values = (self.entered_weight, self.weight_unit, self.weight_reported_at)
        if any(value is not None for value in weight_values) and not all(
            value is not None for value in weight_values
        ):
            raise ValueError("Weight value, unit, and reported time must be supplied together.")
        if self.entered_weight is not None and self.weight_unit is not None:
            normalized = (
                self.entered_weight
                if self.weight_unit == "kg"
                else self.entered_weight * Decimal("0.45359237")
            )
            if normalized < Decimal("0.5") or normalized > Decimal("500"):
                raise ValueError("Normalized weight must be between 0.5 and 500 kilograms.")
        return self


class ProfileHealthContextRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    profile_id: str
    reported_age: int | None
    age_reported_at: datetime | None
    entered_weight: Decimal | None
    weight_unit: str | None
    normalized_weight_kg: Decimal | None
    weight_reported_at: datetime | None
    created_at: datetime


class ProfileHealthContextSummary(BaseModel):
    """The latest reported age and weight, with a non-blocking refresh prompt."""

    model_config = ConfigDict(from_attributes=True)

    profile_id: str
    reported_age: int | None
    age_reported_at: datetime | None
    age_refresh_due: bool
    entered_weight: Decimal | None
    weight_unit: str | None
    normalized_weight_kg: Decimal | None
    weight_reported_at: datetime | None
    weight_refresh_due: bool


class IngestionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    provisional_profile_id: str | None
    resolved_profile_id: str | None
    source_channel: str
    user_context: str | None
    display_filename: str | None
    upload_state: str
    assignment_state: str
    extraction_state: str
    review_state: str
    completed_at: datetime | None
    resolved_at: datetime | None
    created_at: datetime
    updated_at: datetime


class IngestionPartRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    ingestion_id: str
    ordinal: int
    original_filename: str
    detected_mime_type: str
    size_bytes: int
    received_at: datetime


class MedicalRecordRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    profile_id: str
    ingestion_id: str
    display_filename: str
    record_type: str | None
    record_date: date | None
    issuer_name: str | None
    created_at: datetime
    updated_at: datetime


class ExtractionJobRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    ingestion_id: str
    status: str
    current_phase: str | None
    failure_code: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class FeedItemRead(BaseModel):
    id: str
    record_id: str | None
    profile: ProfileRead | None
    display_filename: str
    source_channel: Literal["direct_file", "camera", "telegram", "abha"]
    source_label: Literal["File upload", "Camera capture", "Telegram", "ABHA"]
    completed_at: datetime
    report_date: date | None
    assignment_state: str
    extraction_state: str
    review_state: str
    metadata_review_pending: bool
    attention_required: bool


class FeedRead(BaseModel):
    items: list[FeedItemRead]
    next_cursor: str | None


class DriveItemRead(BaseModel):
    ingestion_id: str
    record_id: str
    profile: ProfileRead
    display_filename: str
    source_channel: Literal["direct_file", "camera", "telegram", "abha"]
    source_label: Literal["File upload", "Camera capture", "Telegram", "ABHA"]
    completed_at: datetime
    report_date: date | None
    record_type: str | None
    issuer_name: str | None


class DriveGroupRead(BaseModel):
    key: str
    label: str
    items: list[DriveItemRead]


class DriveRead(BaseModel):
    group_by: Literal["month", "condition"]
    profile_id: str | None
    groups: list[DriveGroupRead]


class ReportRenameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_filename: str = Field(min_length=1, max_length=260)


class ReportDeleteRead(BaseModel):
    ingestion_id: str
    tombstoned_at: datetime
    purged_objects: int


class ExtractionAttemptRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    job_id: str
    attempt_number: int
    status: str
    internal_phase: str | None
    provider: str
    provider_components: dict
    processing_method: str | None
    routing_reason: str | None
    failure_code: str | None
    started_at: datetime
    finished_at: datetime | None


class PatientEvidenceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    ingestion_id: str
    attempt_id: str
    extracted_name: str
    date_of_birth: date | None
    patient_identifier: str | None
    confidence: float


class DocumentMetadataCandidateRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    record_id: str | None
    attempt_id: str
    metadata_type: str
    original_value: dict
    submitted_value: dict | None
    confidence: float
    review_status: str


class MetricObservationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    record_id: str | None
    profile_id: str | None
    attempt_id: str
    metric_identity: str
    label: str
    original_value: dict
    original_unit: str | None
    normalized_value: dict | None
    normalized_unit: str | None
    reference_range: dict | None
    flag: str | None
    observed_on: date | None
    body_system: str | None
    confidence: float
    quality_state: str
    corrected_value: dict | None = None
    corrected_unit: str | None = None
    corrected_at: datetime | None = None
    excluded_at: datetime | None = None
    exclusion_reason: str | None = None
    is_active: bool


class MetricObservationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["correct", "exclude"]
    value: dict | None = None
    unit: str | None = Field(default=None, max_length=80)
    reason: str | None = Field(default=None, max_length=240)

    @model_validator(mode="after")
    def validate_update(self):
        if self.action == "correct":
            if not self.value or set(self.value) != {"value"}:
                raise ValueError("A correction requires a single 'value' field.")
            raw = self.value.get("value")
            if isinstance(raw, bool):
                raise ValueError("Correction value cannot be boolean.")
            if isinstance(raw, (int, float)):
                if not math.isfinite(raw):
                    raise ValueError("Correction value must be a finite number.")
            elif isinstance(raw, str):
                cleaned_val = raw.strip()
                if (
                    not cleaned_val
                    or len(cleaned_val) > 240
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned_val)
                ):
                    raise ValueError(
                        "Correction text must be 1 to 240 characters without control characters."
                    )
                self.value = {"value": cleaned_val}
            else:
                raise ValueError("Correction value must be a number or non-empty text.")
            if self.reason is not None:
                raise ValueError("A correction cannot include an exclusion reason.")
            if self.unit is not None:
                cleaned = self.unit.strip()
                if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
                    raise ValueError("Unit cannot contain control characters.")
                self.unit = cleaned or None
        else:
            if self.value is not None or self.unit is not None:
                raise ValueError("Excluding an observation cannot include a replacement value.")
            if self.reason is not None:
                cleaned = self.reason.strip()
                if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
                    raise ValueError("Exclusion reason cannot contain control characters.")
                self.reason = cleaned or None
        return self


class ProfileObservationsRead(BaseModel):
    profile: ProfileRead
    observations: list[MetricObservationRead]


class TrendsMetricLeafRead(BaseModel):
    metric_key: str
    label: str
    canonical_unit: str | None
    latest_value: float | None
    latest_unit: str | None
    latest_flag: str | None
    latest_observed_on: date | None
    observation_count: int
    has_abnormal: bool


class TrendsBodySystemNodeRead(BaseModel):
    key: str
    label: str
    metric_count: int
    has_abnormal: bool
    metrics: list[TrendsMetricLeafRead]


class TrendsProfileNodeRead(BaseModel):
    profile: ProfileRead
    body_systems: list[TrendsBodySystemNodeRead]


class TrendsTreeRead(BaseModel):
    root_label: str = "My Family"
    profiles: list[TrendsProfileNodeRead]


class MetricTrendPointRead(BaseModel):
    observation_id: str
    record_id: str
    ingestion_id: str
    report_display_filename: str
    observed_on: date | None
    effective_date: date
    canonical_value: float | None
    canonical_unit: str | None
    unit_normalized: bool
    original_value: dict
    original_unit: str | None
    corrected_value: dict | None
    corrected_unit: str | None
    reference_range: dict | None
    flag: str | None
    quality_state: str
    confidence: float
    source_text_span: str | None
    logical_page: int | None


class MetricTrendSeriesRead(BaseModel):
    profile: ProfileRead
    body_system_key: str
    body_system_label: str
    metric_key: str
    label: str
    canonical_unit: str | None
    points: list[MetricTrendPointRead]


class MemoryCandidateRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    record_id: str | None
    attempt_id: str
    subtype: str
    label: str
    original_value: dict
    submitted_value: dict | None
    exact_condition_text: str | None
    confidence: float
    review_status: str
    review_prompt: str | None = None
    default_selected: bool = False


class SourceReferenceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    part_id: str
    patient_evidence_id: str | None
    metadata_candidate_id: str | None
    metric_observation_id: str | None
    memory_candidate_id: str | None
    logical_page: int
    native_word_ids: list | None
    textract_block_ids: list | None
    text_span: str
    bounding_polygon: list


class IngestionUploadResult(BaseModel):
    ingestion: IngestionRead
    parts: list[IngestionPartRead]
    record: MedicalRecordRead | None
    extraction_job: ExtractionJobRead | None


class IngestionAssignmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    attempt_id: str
    profile_id: str | None
    method: str
    match_version: str
    evidence_ids: list[str]
    candidate_profile_ids: list[str]
    created_at: datetime


class ExtractionRead(BaseModel):
    ingestion: IngestionRead
    parts: list[IngestionPartRead] = Field(default_factory=list)
    record: MedicalRecordRead | None
    jobs: list[ExtractionJobRead]
    attempts: list[ExtractionAttemptRead]
    patient_evidence: list[PatientEvidenceRead]
    metadata_candidates: list[DocumentMetadataCandidateRead]
    observations: list[MetricObservationRead]
    memory_candidates: list[MemoryCandidateRead]
    source_references: list[SourceReferenceRead]
    assignment_history: list[IngestionAssignmentRead]


ReviewAction = Literal["confirm", "edit", "ignore"]
CandidateType = Literal["metadata", "memory"]


class ReviewCandidateDecision(BaseModel):
    candidate_type: CandidateType
    candidate_id: str
    action: ReviewAction
    value: dict | None = None

    @model_validator(mode="after")
    def validate_edit_value(self):
        if self.action == "edit" and self.value is None:
            raise ValueError("An edit decision requires a replacement value.")
        if self.action != "edit" and self.value is not None:
            raise ValueError("Only an edit decision may include a replacement value.")
        return self


class RecordReviewRequest(BaseModel):
    decisions: list[ReviewCandidateDecision] = Field(min_length=1)


class MemoryFactRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    profile_id: str
    source_record_id: str | None
    source_candidate_id: str | None
    source_reference_id: str | None
    provenance: str
    category: str
    title: str
    details: dict
    is_active: bool
    created_at: datetime


class MemoryRead(BaseModel):
    profile: ProfileRead
    facts: list[MemoryFactRead]


class AttestedEntry(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    details: dict = Field(default_factory=dict)


class AttestedMemoryUpdate(BaseModel):
    """The complete current set. An empty list declares that there are none."""

    entries: list[AttestedEntry] = Field(default_factory=list, max_length=100)


class AttestedMemoryRead(BaseModel):
    category: str
    declared_at: datetime
    facts: list[MemoryFactRead]


class AppointmentCreate(BaseModel):
    profile_id: str
    scheduled_for: datetime
    clinician_name: str | None = Field(default=None, max_length=200)
    location: str | None = Field(default=None, max_length=240)
    reason: str | None = Field(default=None, max_length=300)


class AppointmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    profile_id: str
    scheduled_for: datetime
    clinician_name: str | None
    location: str | None
    reason: str | None
    status: str
    created_at: datetime


class ChecklistItemRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    appointment_id: str
    question: str
    source_fact_id: str | None
    is_generic: bool
    created_at: datetime


class AppointmentReviewCreate(BaseModel):
    stars: int = Field(ge=1, le=5)


class AppointmentReviewRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    appointment_id: str
    stars: int
    created_at: datetime


class TelegramLinkStatusRead(BaseModel):
    enabled: bool
    linked: bool
    linked_at: datetime | None = None
    bot_username: str | None = None


class TelegramLinkCodeRead(BaseModel):
    code: str
    expires_at: datetime
    bot_username: str | None = None
    command: str


class TelegramUnlinkRead(BaseModel):
    unlinked: bool
    revoked_at: datetime | None = None


class TelegramWebhookAck(BaseModel):
    ok: bool = True
    status: str
    ingestion_id: str | None = None


AbhaHiType = Literal["DiagnosticReport", "Prescription", "DischargeSummary", "OPConsultation"]


def _default_abha_hi_types() -> list[AbhaHiType]:
    return [
        "DiagnosticReport",
        "Prescription",
        "DischargeSummary",
        "OPConsultation",
    ]


class AbhaLinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    abha_address: str = Field(min_length=5, max_length=255)


class AbhaConsentStatusRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    abdm_request_id: str
    consent_request_id: str | None = None
    consent_artefact_id: str | None = None
    status: str
    hi_types: list[str]
    date_from: datetime
    date_to: datetime
    expires_at: datetime
    granted_at: datetime | None = None
    revoked_at: datetime | None = None
    created_at: datetime


class AbhaSyncStatusRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    consent_request_id: str
    transaction_id: str | None = None
    status: str
    imported_count: int
    deduplicated_count: int
    failed_count: int
    failure_code: str | None = None
    started_at: datetime
    finished_at: datetime | None = None


class AbhaProfileStatusRead(BaseModel):
    enabled: bool
    environment: Literal["sandbox", "production"]
    linked: bool
    abha_address: str | None = None
    abha_number_last4: str | None = None
    linked_at: datetime | None = None
    latest_consent: AbhaConsentStatusRead | None = None
    latest_sync: AbhaSyncStatusRead | None = None


class AbhaUnlinkRead(BaseModel):
    unlinked: bool
    revoked_at: datetime | None = None


class AbhaSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hi_types: list[AbhaHiType] = Field(
        default_factory=_default_abha_hi_types,
        min_length=1,
        max_length=4,
    )
    date_from: datetime | None = None
    date_to: datetime | None = None
    expires_in_hours: int = Field(default=24, ge=1, le=168)

    @model_validator(mode="after")
    def validate_dates(self):
        if (
            self.date_from is not None
            and self.date_to is not None
            and self.date_from >= self.date_to
        ):
            raise ValueError("date_from must be earlier than date_to.")
        return self


class AbhaSyncTriggerRead(BaseModel):
    consent: AbhaConsentStatusRead
    sync_run: AbhaSyncStatusRead


class AbdmOnInitPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    abdm_request_id: str = Field(min_length=1, max_length=128)
    consent_request_id: str | None = Field(default=None, max_length=128)
    error_code: str | None = Field(default=None, max_length=80)


class AbdmNotifyPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    consent_request_id: str | None = Field(default=None, max_length=128)
    abdm_request_id: str | None = Field(default=None, max_length=128)
    status: Literal["GRANTED", "DENIED", "EXPIRED", "REVOKED"]
    consent_artefact_id: str | None = Field(default=None, max_length=128)
    expires_at: datetime | None = None


class AbdmEncryptedEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    care_context_ref: str = Field(min_length=1, max_length=255)
    external_document_ref: str = Field(min_length=1, max_length=255)
    media_type: str = Field(default="application/fhir+json", max_length=160)
    filename: str | None = Field(default=None, max_length=260)
    ciphertext_b64: str = Field(min_length=1, max_length=25_000_000)
    sender_public_key_b64: str = Field(min_length=1, max_length=256)
    sender_nonce_b64: str = Field(min_length=1, max_length=256)


class AbdmDataPushPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    transaction_id: str = Field(min_length=1, max_length=128)
    entries: list[AbdmEncryptedEntry] = Field(min_length=1, max_length=50)


class AbdmCallbackAck(BaseModel):
    ok: bool = True
    status: str
    consent_request_id: str | None = None
    transaction_id: str | None = None


class AbdmDataPushAck(BaseModel):
    ok: bool = True
    status: str
    transaction_id: str
    imported_count: int
    deduplicated_count: int
    failed_count: int
    ingestion_ids: list[str] = Field(default_factory=list)


class ChatConversationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=200)


class ChatConversationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    profile_id: str
    title: str
    status: str
    created_at: datetime
    updated_at: datetime


class ChatPersonalCitationRead(BaseModel):
    id: str
    memory_fact_id: str | None
    source_record_id: str | None
    source_reference_id: str | None
    label: str
    excerpt: str | None
    is_tombstoned: bool
    source_available: bool


class ChatExternalCitationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    url: str
    publisher: str | None
    snippet: str | None
    fetched_at: datetime


class ChatMessageRead(BaseModel):
    id: str
    conversation_id: str
    role: Literal["user", "assistant"]
    content: str
    status: Literal["completed", "failed"]
    provider_name: str | None
    model_id: str | None
    failure_code: str | None
    created_at: datetime
    personal_citations: list[ChatPersonalCitationRead] = Field(default_factory=list)
    external_citations: list[ChatExternalCitationRead] = Field(default_factory=list)


class ChatConversationDetailRead(BaseModel):
    conversation: ChatConversationRead
    profile: ProfileRead
    messages: list[ChatMessageRead]


class ChatMessageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=4000)
    use_external_retrieval: bool = False


class ChatRetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    use_external_retrieval: bool = False


class ChatSendMessageResult(BaseModel):
    conversation: ChatConversationRead
    user_message: ChatMessageRead
    assistant_message: ChatMessageRead
