from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from pydantic import ValidationError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app import models
from app.ai.base import Extractor
from app.ai.chat_provider import ChatModelClient, ExternalRetrievalClient
from app.api.deps import (
    get_abdm_gateway_client,
    get_chat_client,
    get_external_retrieval_client,
    get_extractor,
    get_storage,
    get_telegram_client,
    require_abdm_callback_auth,
    require_telegram_webhook_secret,
)
from app.auth import get_current_user
from app.config import Settings, get_settings
from app.database import get_db
from app.document_inputs import (
    IMAGE_MIME_TYPES,
    MAX_DOCUMENT_BYTES,
    MAX_LOGICAL_PARTS,
    UploadValidationError,
)
from app.schemas import (
    AbdmCallbackAck,
    AbdmDataPushAck,
    AbdmDataPushPayload,
    AbdmNotifyPayload,
    AbdmOnInitPayload,
    AbhaLinkRequest,
    AbhaProfileStatusRead,
    AbhaSyncRequest,
    AbhaSyncTriggerRead,
    AbhaUnlinkRead,
    AccountRead,
    AppointmentCreate,
    AppointmentRead,
    AppointmentReviewCreate,
    AppointmentReviewRead,
    AttestedMemoryRead,
    AttestedMemoryUpdate,
    ChatConversationCreate,
    ChatConversationDetailRead,
    ChatConversationRead,
    ChatMessageCreate,
    ChatMessageRead,
    ChatRetryRequest,
    ChatSendMessageResult,
    ChecklistItemRead,
    CurrentUser,
    DriveRead,
    ExtractionJobRead,
    ExtractionRead,
    FeedRead,
    IngestionRead,
    IngestionUploadResult,
    MedicalRecordRead,
    MemoryCandidateRead,
    MemoryRead,
    MetricObservationRead,
    MetricObservationUpdate,
    MetricTrendSeriesRead,
    OnboardingRead,
    ProfileAliasesUpdate,
    ProfileAliasRead,
    ProfileCreate,
    ProfileHealthContextCreate,
    ProfileHealthContextRead,
    ProfileHealthContextSummary,
    ProfileObservationsRead,
    ProfileRead,
    RecordReviewRequest,
    ReportDeleteRead,
    ReportRenameRequest,
    SelfProfileUpdate,
    TelegramLinkCodeRead,
    TelegramLinkStatusRead,
    TelegramUnlinkRead,
    TelegramWebhookAck,
    TrendsTreeRead,
)
from app.services.abha import (
    AbdmGatewayClient,
    get_profile_abha_status,
    handle_abdm_data_push,
    handle_abdm_notify,
    handle_abdm_on_init,
    link_profile_abha,
    require_abha_enabled,
    trigger_profile_abha_sync,
    unlink_profile_abha,
)
from app.services.accounts import AccountContext, resolve_account_context
from app.services.appointments import generate_checklist
from app.services.chat import (
    create_conversation,
    get_conversation_detail,
    list_conversations,
    retry_conversation_message,
    send_conversation_message,
)
from app.services.common import (
    require_appointment,
    require_ingestion,
    require_profile,
    require_record,
)
from app.services.drive import (
    DriveGroupBy,
    delete_ingestion,
    get_download_part,
    list_drive,
    rename_ingestion,
)
from app.services.extraction import create_extraction_job, retry_extraction_job, run_extraction_job
from app.services.feed import FeedOrder, list_feed
from app.services.health_context import latest_health_context
from app.services.ingestions import latest_successful_attempt, resolve_ingestion_assignment
from app.services.memory import (
    apply_record_review,
    default_selected_for_subtype,
    filter_permitted_memory_facts,
    review_prompt_for_subtype,
)
from app.services.observations import (
    list_profile_observations,
    list_record_observations,
    update_observation,
)
from app.services.onboarding import (
    attested_facts,
    declare_attested_memory,
    ensure_self_profile,
    refresh_onboarding_status,
    self_profile,
)
from app.services.patient_matching import normalize_patient_name
from app.services.retention import record_safe_failure_envelope
from app.services.rls import apply_request_rls_context
from app.services.telegram import (
    TelegramBotClient,
    create_telegram_link_code,
    get_telegram_status,
    handle_telegram_webhook,
    unlink_telegram_account,
)
from app.services.trends import get_metric_trend_series, get_trends_tree
from app.storage import PrivateStorage

router = APIRouter()


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/account", response_model=AccountRead)
def get_account(
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> models.Account:
    return _account_context(db, user=user, settings=settings).account


@router.get("/account/onboarding", response_model=OnboardingRead)
def get_onboarding(
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> OnboardingRead:
    context = _account_context(db, user=user, settings=settings)
    state = refresh_onboarding_status(db, account=context.account)
    return OnboardingRead.model_validate(
        {
            "status": state.status,
            "next_step": state.next_step,
            "completed_steps": list(state.completed_steps),
            "self_profile": state.self_profile,
        }
    )


@router.put("/account/onboarding/self-profile", response_model=ProfileRead)
def put_self_profile(
    payload: SelfProfileUpdate,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> models.Profile:
    """Create the account's `self` profile, or reuse it when onboarding resumes."""

    context = _account_context(db, user=user, settings=settings)
    profile = ensure_self_profile(
        db,
        account_id=context.account.id,
        display_name=payload.display_name,
        sex=payload.sex,
    )
    refresh_onboarding_status(db, account=context.account)
    return profile


@router.post("/profiles", response_model=ProfileRead, status_code=status.HTTP_201_CREATED)
def create_profile(
    payload: ProfileCreate,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> models.Profile:
    context = _account_context(db, user=user, settings=settings)
    if payload.relationship == "self" and self_profile(db, account_id=context.account.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This account already has a self profile.",
        )
    profile = models.Profile(account_id=context.account.id, **payload.model_dump())
    db.add(profile)
    db.commit()
    db.refresh(profile)
    refresh_onboarding_status(db, account=context.account)
    return profile


@router.get("/profiles", response_model=list[ProfileRead])
def list_profiles(
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> list[models.Profile]:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return (
        db.query(models.Profile)
        .filter(models.Profile.account_id == account_id)
        .order_by(models.Profile.created_at.desc())
        .all()
    )


@router.get("/profiles/{profile_id}", response_model=ProfileRead)
def get_profile(
    profile_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> models.Profile:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return require_profile(db, account_id=account_id, profile_id=profile_id)


@router.get("/profiles/{profile_id}/aliases", response_model=list[ProfileAliasRead])
def get_profile_aliases(
    profile_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> list[models.ProfileAlias]:
    account_id = _account_context(db, user=user, settings=settings).account.id
    require_profile(db, account_id=account_id, profile_id=profile_id)
    return (
        db.query(models.ProfileAlias)
        .filter(
            models.ProfileAlias.account_id == account_id,
            models.ProfileAlias.profile_id == profile_id,
        )
        .order_by(models.ProfileAlias.normalized_name)
        .all()
    )


@router.put("/profiles/{profile_id}/aliases", response_model=list[ProfileAliasRead])
def put_profile_aliases(
    profile_id: str,
    payload: ProfileAliasesUpdate,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> list[models.ProfileAlias]:
    context = _account_context(db, user=user, settings=settings)
    require_profile(db, account_id=context.account.id, profile_id=profile_id)
    db.query(models.Profile).filter(models.Profile.id == profile_id).with_for_update().one()
    existing = (
        db.query(models.ProfileAlias)
        .filter(
            models.ProfileAlias.account_id == context.account.id,
            models.ProfileAlias.profile_id == profile_id,
        )
        .all()
    )
    requested = {normalize_patient_name(name): name for name in payload.aliases}
    retained = {alias.normalized_name for alias in existing}
    for alias in existing:
        if alias.normalized_name not in requested:
            db.delete(alias)
        else:
            alias.name = requested[alias.normalized_name]
    for normalized, name in requested.items():
        if normalized not in retained:
            db.add(
                models.ProfileAlias(
                    account_id=context.account.id,
                    profile_id=profile_id,
                    name=name,
                    normalized_name=normalized,
                    created_by_identity_id=context.identity.id,
                )
            )
    db.commit()
    return get_profile_aliases(profile_id, db, user, settings)


@router.post(
    "/profiles/{profile_id}/health-context",
    response_model=ProfileHealthContextRead,
    status_code=status.HTTP_201_CREATED,
)
def create_profile_health_context(
    profile_id: str,
    payload: ProfileHealthContextCreate,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> models.ProfileHealthContext:
    context = _account_context(db, user=user, settings=settings)
    account_id = context.account.id
    require_profile(db, account_id=account_id, profile_id=profile_id)
    normalized_weight = None
    if payload.entered_weight is not None and payload.weight_unit is not None:
        normalized_weight = (
            payload.entered_weight
            if payload.weight_unit == "kg"
            else payload.entered_weight * Decimal("0.45359237")
        )
    health_context = models.ProfileHealthContext(
        account_id=account_id,
        profile_id=profile_id,
        reported_age=payload.reported_age,
        age_reported_at=payload.age_reported_at,
        entered_weight=payload.entered_weight,
        weight_unit=payload.weight_unit,
        normalized_weight_kg=normalized_weight,
        weight_reported_at=payload.weight_reported_at,
    )
    db.add(health_context)
    db.commit()
    db.refresh(health_context)
    refresh_onboarding_status(db, account=context.account)
    return health_context


@router.get(
    "/profiles/{profile_id}/health-context",
    response_model=ProfileHealthContextSummary,
)
def get_profile_health_context(
    profile_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> ProfileHealthContextSummary:
    """Return the latest reported age and weight so a resumed session can show them."""

    account_id = _account_context(db, user=user, settings=settings).account.id
    require_profile(db, account_id=account_id, profile_id=profile_id)
    return ProfileHealthContextSummary.model_validate(
        latest_health_context(db, profile_id=profile_id)
    )


@router.put("/profiles/{profile_id}/attested-conditions", response_model=AttestedMemoryRead)
def declare_attested_conditions(
    profile_id: str,
    payload: AttestedMemoryUpdate,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> AttestedMemoryRead:
    return _declare_attested_memory(
        profile_id=profile_id,
        payload=payload,
        category="condition",
        db=db,
        user=user,
        settings=settings,
    )


@router.put("/profiles/{profile_id}/attested-medications", response_model=AttestedMemoryRead)
def declare_attested_medications(
    profile_id: str,
    payload: AttestedMemoryUpdate,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> AttestedMemoryRead:
    return _declare_attested_memory(
        profile_id=profile_id,
        payload=payload,
        category="medication",
        db=db,
        user=user,
        settings=settings,
    )


@router.post(
    "/ingestions/direct-file",
    response_model=IngestionUploadResult,
    status_code=status.HTTP_201_CREATED,
)
async def upload_direct_file(
    request: Request,
    uploads: list[UploadFile] = File(...),
    provisional_profile_id: str | None = Form(default=None),
    display_filename: str | None = Form(default=None),
    user_context: str | None = Form(default=None),
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
    storage: PrivateStorage = Depends(get_storage),
    extractor: Extractor = Depends(get_extractor),
) -> IngestionUploadResult:
    return await _receive_ingestion(
        request=request,
        uploads=uploads,
        provisional_profile_id=provisional_profile_id,
        display_filename=display_filename,
        user_context=user_context,
        source_channel="direct_file",
        db=db,
        user=user,
        settings=settings,
        storage=storage,
        extractor=extractor,
    )


@router.post(
    "/ingestions/camera",
    response_model=IngestionUploadResult,
    status_code=status.HTTP_201_CREATED,
)
async def upload_camera_capture(
    request: Request,
    uploads: list[UploadFile] = File(...),
    provisional_profile_id: str | None = Form(default=None),
    display_filename: str | None = Form(default=None),
    user_context: str | None = Form(default=None),
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
    storage: PrivateStorage = Depends(get_storage),
    extractor: Extractor = Depends(get_extractor),
) -> IngestionUploadResult:
    return await _receive_ingestion(
        request=request,
        uploads=uploads,
        provisional_profile_id=provisional_profile_id,
        display_filename=display_filename,
        user_context=user_context,
        source_channel="camera",
        db=db,
        user=user,
        settings=settings,
        storage=storage,
        extractor=extractor,
    )


@router.get("/feed", response_model=FeedRead)
def get_feed(
    request: Request,
    order: FeedOrder = "upload_date",
    profile_id: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
    cursor: Annotated[str | None, Query(max_length=500)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> FeedRead:
    account_id = _account_context(db, user=user, settings=settings).account.id
    if set(request.query_params) - {"order", "profile_id", "cursor", "limit"}:
        raise HTTPException(
            422, "Feed accepts only family view, ordering, and pagination parameters."
        )
    return list_feed(
        db, account_id=account_id, order=order, cursor=cursor, limit=limit, profile_id=profile_id
    )


@router.get("/drive", response_model=DriveRead)
def get_drive(
    request: Request,
    group_by: DriveGroupBy = "month",
    profile_id: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> DriveRead:
    account_id = _account_context(db, user=user, settings=settings).account.id
    if set(request.query_params) - {"group_by", "profile_id"}:
        raise HTTPException(
            422, "Drive accepts only family view and organization grouping parameters."
        )
    return list_drive(db, account_id=account_id, group_by=group_by, profile_id=profile_id)


@router.patch("/ingestions/{ingestion_id}/rename", response_model=IngestionRead)
def patch_ingestion_rename(
    ingestion_id: str,
    payload: ReportRenameRequest,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> models.Ingestion:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return rename_ingestion(
        db,
        account_id=account_id,
        ingestion_id=ingestion_id,
        display_filename=payload.display_filename,
    )


@router.get("/ingestions/{ingestion_id}/parts/{part_id}/download")
def download_ingestion_part(
    ingestion_id: str,
    part_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
    storage: PrivateStorage = Depends(get_storage),
) -> Response:
    account_id = _account_context(db, user=user, settings=settings).account.id
    part, content = get_download_part(
        db,
        account_id=account_id,
        ingestion_id=ingestion_id,
        part_id=part_id,
        storage=storage,
    )
    safe_name = (
        "".join(
            ch if 32 <= ord(ch) < 127 and ch not in {'"', "\\", ";"} else "_"
            for ch in part.original_filename
        ).strip()
        or "report"
    )
    return Response(
        content=content,
        media_type=part.detected_mime_type,
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete("/ingestions/{ingestion_id}", response_model=ReportDeleteRead)
def delete_report_ingestion(
    ingestion_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
    storage: PrivateStorage = Depends(get_storage),
) -> ReportDeleteRead:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return delete_ingestion(
        db,
        account_id=account_id,
        ingestion_id=ingestion_id,
        storage=storage,
    )


@router.post("/ingestions/{ingestion_id}/assignment/{profile_id}", response_model=MedicalRecordRead)
def assign_ingestion(
    ingestion_id: str,
    profile_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> models.MedicalRecord:
    context = _account_context(db, user=user, settings=settings)
    ingestion = require_ingestion(db, account_id=context.account.id, ingestion_id=ingestion_id)
    profile = require_profile(db, account_id=context.account.id, profile_id=profile_id)
    return resolve_ingestion_assignment(
        db,
        ingestion=ingestion,
        profile=profile,
        resolver_identity_id=context.identity.id,
    )


@router.get("/profiles/{profile_id}/records", response_model=list[MedicalRecordRead])
def list_records(
    profile_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> list[models.MedicalRecord]:
    account_id = _account_context(db, user=user, settings=settings).account.id
    require_profile(db, account_id=account_id, profile_id=profile_id)
    return (
        db.query(models.MedicalRecord)
        .join(models.Ingestion, models.Ingestion.id == models.MedicalRecord.ingestion_id)
        .filter(
            models.MedicalRecord.account_id == account_id,
            models.MedicalRecord.profile_id == profile_id,
            models.Ingestion.tombstoned_at.is_(None),
        )
        .order_by(models.MedicalRecord.created_at.desc())
        .all()
    )


@router.get("/records/{record_id}", response_model=MedicalRecordRead)
def get_record(
    record_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> models.MedicalRecord:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return require_record(db, account_id=account_id, record_id=record_id)


@router.get("/ingestions/{ingestion_id}/extraction", response_model=ExtractionRead)
def get_ingestion_extraction(
    ingestion_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> ExtractionRead:
    account_id = _account_context(db, user=user, settings=settings).account.id
    ingestion = require_ingestion(db, account_id=account_id, ingestion_id=ingestion_id)
    return _extraction_read(db, ingestion=ingestion)


@router.get("/records/{record_id}/extraction", response_model=ExtractionRead)
def get_record_extraction(
    record_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> ExtractionRead:
    account_id = _account_context(db, user=user, settings=settings).account.id
    record = require_record(db, account_id=account_id, record_id=record_id)
    ingestion = require_ingestion(db, account_id=account_id, ingestion_id=record.ingestion_id)
    return _extraction_read(db, ingestion=ingestion)


@router.patch("/records/{record_id}/review", response_model=ExtractionRead)
def review_record_extraction(
    record_id: str,
    payload: RecordReviewRequest,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> ExtractionRead:
    context = _account_context(db, user=user, settings=settings)
    record = require_record(db, account_id=context.account.id, record_id=record_id)
    apply_record_review(
        db,
        account_id=context.account.id,
        reviewer_identity_id=context.identity.id,
        record=record,
        review=payload,
    )
    ingestion = require_ingestion(
        db, account_id=context.account.id, ingestion_id=record.ingestion_id
    )
    return _extraction_read(db, ingestion=ingestion)


@router.get("/extraction/jobs/{job_id}", response_model=ExtractionJobRead)
def get_extraction_job(
    job_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> models.ExtractionJob:
    account_id = _account_context(db, user=user, settings=settings).account.id
    job = (
        db.query(models.ExtractionJob)
        .join(models.Ingestion, models.Ingestion.id == models.ExtractionJob.ingestion_id)
        .filter(
            models.ExtractionJob.id == job_id,
            models.ExtractionJob.account_id == account_id,
            models.Ingestion.tombstoned_at.is_(None),
        )
        .one_or_none()
    )
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Extraction job not found."
        )
    return job


@router.post("/extraction/jobs/{job_id}/run", response_model=ExtractionJobRead)
def run_job(
    job_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
    storage: PrivateStorage = Depends(get_storage),
    extractor: Extractor = Depends(get_extractor),
) -> models.ExtractionJob:
    job = get_extraction_job(job_id, db, user, settings)
    if job.status not in {"queued", "failed"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Job cannot be run from status: {job.status}",
        )
    return run_extraction_job(db, job_id=job.id, storage=storage, extractor=extractor)


@router.post("/extraction/jobs/{job_id}/retry", response_model=ExtractionJobRead)
def retry_job(
    job_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
    storage: PrivateStorage = Depends(get_storage),
    extractor: Extractor = Depends(get_extractor),
) -> models.ExtractionJob:
    job = get_extraction_job(job_id, db, user, settings)
    return retry_extraction_job(
        db,
        job=job,
        storage=storage,
        extractor=extractor,
        run_inline=settings.extraction_run_inline,
    )


@router.get("/trends/tree", response_model=TrendsTreeRead)
def get_account_trends_tree(
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> TrendsTreeRead:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return get_trends_tree(db, account_id=account_id)


@router.get("/profiles/{profile_id}/trends/{metric_key}", response_model=MetricTrendSeriesRead)
def get_profile_metric_trends(
    profile_id: str,
    metric_key: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> MetricTrendSeriesRead:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return get_metric_trend_series(
        db,
        account_id=account_id,
        profile_id=profile_id,
        metric_key=metric_key,
    )


@router.get("/profiles/{profile_id}/observations", response_model=ProfileObservationsRead)
def get_profile_observations(
    profile_id: str,
    metric_identity: Annotated[str | None, Query(min_length=1, max_length=160)] = None,
    body_system: Annotated[str | None, Query(min_length=1, max_length=120)] = None,
    include_excluded: bool = False,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> ProfileObservationsRead:
    account_id = _account_context(db, user=user, settings=settings).account.id
    profile, observations = list_profile_observations(
        db,
        account_id=account_id,
        profile_id=profile_id,
        metric_identity=metric_identity,
        body_system=body_system,
        include_excluded=include_excluded,
    )
    return ProfileObservationsRead.model_validate(
        {"profile": profile, "observations": observations}
    )


@router.get("/records/{record_id}/observations", response_model=list[MetricObservationRead])
def get_record_observations(
    record_id: str,
    include_excluded: bool = True,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> list[models.MetricObservation]:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return list_record_observations(
        db,
        account_id=account_id,
        record_id=record_id,
        include_excluded=include_excluded,
    )


@router.patch("/observations/{observation_id}", response_model=MetricObservationRead)
def patch_observation(
    observation_id: str,
    payload: MetricObservationUpdate,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> models.MetricObservation:
    context = _account_context(db, user=user, settings=settings)
    return update_observation(
        db,
        account_id=context.account.id,
        actor_identity_id=context.identity.id,
        observation_id=observation_id,
        payload=payload,
    )


@router.get("/profiles/{profile_id}/memory", response_model=MemoryRead)
def get_memory(
    profile_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> MemoryRead:
    account_id = _account_context(db, user=user, settings=settings).account.id
    profile = require_profile(db, account_id=account_id, profile_id=profile_id)
    stored_facts = (
        db.query(models.MemoryFact)
        .filter(
            models.MemoryFact.account_id == account_id,
            models.MemoryFact.profile_id == profile.id,
            models.MemoryFact.is_active.is_(True),
        )
        .order_by(models.MemoryFact.created_at.desc())
        .all()
    )
    facts = filter_permitted_memory_facts(db, stored_facts)
    return MemoryRead.model_validate({"profile": profile, "facts": facts})


@router.post("/appointments", response_model=AppointmentRead, status_code=status.HTTP_201_CREATED)
def create_appointment(
    payload: AppointmentCreate,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> models.Appointment:
    account_id = _account_context(db, user=user, settings=settings).account.id
    require_profile(db, account_id=account_id, profile_id=payload.profile_id)
    appointment = models.Appointment(account_id=account_id, **payload.model_dump())
    db.add(appointment)
    db.commit()
    db.refresh(appointment)
    return appointment


@router.get("/profiles/{profile_id}/appointments", response_model=list[AppointmentRead])
def list_appointments(
    profile_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> list[models.Appointment]:
    account_id = _account_context(db, user=user, settings=settings).account.id
    require_profile(db, account_id=account_id, profile_id=profile_id)
    return (
        db.query(models.Appointment)
        .filter(
            models.Appointment.account_id == account_id,
            models.Appointment.profile_id == profile_id,
        )
        .order_by(models.Appointment.scheduled_for.asc())
        .all()
    )


@router.post(
    "/appointments/{appointment_id}/checklist/generate", response_model=list[ChecklistItemRead]
)
def generate_appointment_checklist(
    appointment_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> list[models.AppointmentChecklistItem]:
    account_id = _account_context(db, user=user, settings=settings).account.id
    appointment = require_appointment(db, account_id=account_id, appointment_id=appointment_id)
    return generate_checklist(db, appointment=appointment)


@router.get("/appointments/{appointment_id}/checklist", response_model=list[ChecklistItemRead])
def get_appointment_checklist(
    appointment_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> list[models.AppointmentChecklistItem]:
    account_id = _account_context(db, user=user, settings=settings).account.id
    appointment = require_appointment(db, account_id=account_id, appointment_id=appointment_id)
    items = (
        db.query(models.AppointmentChecklistItem)
        .filter(
            models.AppointmentChecklistItem.account_id == account_id,
            models.AppointmentChecklistItem.appointment_id == appointment.id,
        )
        .order_by(models.AppointmentChecklistItem.created_at.asc())
        .all()
    )
    source_fact_ids = {item.source_fact_id for item in items if item.source_fact_id}
    stored_source_facts = (
        db.query(models.MemoryFact)
        .filter(
            models.MemoryFact.id.in_(source_fact_ids),
            models.MemoryFact.is_active.is_(True),
        )
        .all()
        if source_fact_ids
        else []
    )
    permitted_source_fact_ids = {
        fact.id for fact in filter_permitted_memory_facts(db, stored_source_facts)
    }
    return [
        item
        for item in items
        if (item.is_generic and item.source_fact_id is None)
        or item.source_fact_id in permitted_source_fact_ids
    ]


@router.post(
    "/appointments/{appointment_id}/review",
    response_model=AppointmentReviewRead,
    status_code=status.HTTP_201_CREATED,
)
def create_appointment_review(
    appointment_id: str,
    payload: AppointmentReviewCreate,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> models.AppointmentReview:
    account_id = _account_context(db, user=user, settings=settings).account.id
    appointment = require_appointment(db, account_id=account_id, appointment_id=appointment_id)
    review = models.AppointmentReview(
        account_id=account_id,
        profile_id=appointment.profile_id,
        appointment_id=appointment.id,
        stars=payload.stars,
    )
    appointment.status = "reviewed"
    db.add(review)
    db.commit()
    db.refresh(review)
    return review


@router.get("/integrations/telegram", response_model=TelegramLinkStatusRead)
def get_telegram_integration(
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> TelegramLinkStatusRead:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return get_telegram_status(db, account_id=account_id, settings=settings)


@router.post(
    "/integrations/telegram/link-code",
    response_model=TelegramLinkCodeRead,
    status_code=status.HTTP_201_CREATED,
)
def post_telegram_link_code(
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> TelegramLinkCodeRead:
    context = _account_context(db, user=user, settings=settings)
    return create_telegram_link_code(
        db,
        account_id=context.account.id,
        identity_id=context.identity.id,
        settings=settings,
    )


@router.delete("/integrations/telegram", response_model=TelegramUnlinkRead)
def delete_telegram_integration(
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> TelegramUnlinkRead:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return unlink_telegram_account(db, account_id=account_id, settings=settings)


@router.post(
    "/webhooks/telegram",
    response_model=TelegramWebhookAck,
    dependencies=[Depends(require_telegram_webhook_secret)],
)
async def post_telegram_webhook(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    storage: PrivateStorage = Depends(get_storage),
    extractor: Extractor = Depends(get_extractor),
    telegram_client: TelegramBotClient = Depends(get_telegram_client),
) -> TelegramWebhookAck:
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Telegram webhook JSON payload.",
        ) from exc
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Telegram webhook JSON payload.",
        )
    return await run_in_threadpool(
        handle_telegram_webhook,
        db,
        payload=payload,
        settings=settings,
        storage=storage,
        extractor=extractor,
        client=telegram_client,
    )


@router.get("/profiles/{profile_id}/abha", response_model=AbhaProfileStatusRead)
def get_profile_abha(
    profile_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> AbhaProfileStatusRead:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return get_profile_abha_status(
        db,
        account_id=account_id,
        profile_id=profile_id,
        settings=settings,
    )


@router.put("/profiles/{profile_id}/abha", response_model=AbhaProfileStatusRead)
def put_profile_abha(
    profile_id: str,
    payload: AbhaLinkRequest,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
    gateway: AbdmGatewayClient | None = Depends(get_abdm_gateway_client),
) -> AbhaProfileStatusRead:
    context = _account_context(db, user=user, settings=settings)
    require_profile(db, account_id=context.account.id, profile_id=profile_id)
    require_abha_enabled(settings)
    if gateway is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ABHA integration is not enabled.",
        )
    return link_profile_abha(
        db,
        account_id=context.account.id,
        profile_id=profile_id,
        identity_id=context.identity.id,
        abha_address=payload.abha_address,
        settings=settings,
        gateway=gateway,
    )


@router.delete("/profiles/{profile_id}/abha", response_model=AbhaUnlinkRead)
def delete_profile_abha(
    profile_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> AbhaUnlinkRead:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return unlink_profile_abha(
        db,
        account_id=account_id,
        profile_id=profile_id,
        settings=settings,
    )


@router.post(
    "/profiles/{profile_id}/abha/sync",
    response_model=AbhaSyncTriggerRead,
    status_code=status.HTTP_201_CREATED,
)
def post_profile_abha_sync(
    profile_id: str,
    payload: AbhaSyncRequest | None = None,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
    gateway: AbdmGatewayClient | None = Depends(get_abdm_gateway_client),
) -> AbhaSyncTriggerRead:
    context = _account_context(db, user=user, settings=settings)
    require_profile(db, account_id=context.account.id, profile_id=profile_id)
    require_abha_enabled(settings)
    if gateway is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ABHA integration is not enabled.",
        )
    return trigger_profile_abha_sync(
        db,
        account_id=context.account.id,
        profile_id=profile_id,
        identity_id=context.identity.id,
        payload=payload or AbhaSyncRequest(),
        settings=settings,
        gateway=gateway,
    )


@router.post(
    "/webhooks/abdm/on-init",
    response_model=AbdmCallbackAck,
    dependencies=[Depends(require_abdm_callback_auth)],
)
async def post_abdm_on_init(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> AbdmCallbackAck:
    raw_payload = await _parse_abdm_callback_json(request)
    try:
        payload = AbdmOnInitPayload.model_validate(raw_payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid ABDM on-init callback payload.",
        ) from exc
    return await run_in_threadpool(
        handle_abdm_on_init,
        db,
        payload=payload,
        settings=settings,
    )


@router.post(
    "/webhooks/abdm/notify",
    response_model=AbdmCallbackAck,
    dependencies=[Depends(require_abdm_callback_auth)],
)
async def post_abdm_notify(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    gateway: AbdmGatewayClient | None = Depends(get_abdm_gateway_client),
) -> AbdmCallbackAck:
    require_abha_enabled(settings)
    if gateway is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ABHA integration is not enabled.",
        )
    raw_payload = await _parse_abdm_callback_json(request)
    try:
        payload = AbdmNotifyPayload.model_validate(raw_payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid ABDM notify callback payload.",
        ) from exc
    return await run_in_threadpool(
        handle_abdm_notify,
        db,
        payload=payload,
        settings=settings,
        gateway=gateway,
    )


@router.post(
    "/webhooks/abdm/data-push",
    response_model=AbdmDataPushAck,
    dependencies=[Depends(require_abdm_callback_auth)],
)
async def post_abdm_data_push(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    storage: PrivateStorage = Depends(get_storage),
    extractor: Extractor = Depends(get_extractor),
) -> AbdmDataPushAck:
    raw_payload = await _parse_abdm_callback_json(request)
    try:
        payload = AbdmDataPushPayload.model_validate(raw_payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid ABDM data-push callback payload.",
        ) from exc
    return await run_in_threadpool(
        handle_abdm_data_push,
        db,
        payload=payload,
        settings=settings,
        storage=storage,
        extractor=extractor,
    )


@router.post(
    "/profiles/{profile_id}/conversations",
    response_model=ChatConversationRead,
    status_code=status.HTTP_201_CREATED,
)
def post_profile_conversation(
    profile_id: str,
    payload: ChatConversationCreate | None = None,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> models.ChatConversation:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return create_conversation(
        db,
        account_id=account_id,
        profile_id=profile_id,
        title=payload.title if payload is not None else None,
    )


@router.get(
    "/profiles/{profile_id}/conversations",
    response_model=list[ChatConversationRead],
)
def get_profile_conversations(
    profile_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> list[models.ChatConversation]:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return list_conversations(db, account_id=account_id, profile_id=profile_id)


@router.get(
    "/conversations/{conversation_id}",
    response_model=ChatConversationDetailRead,
)
def get_conversation(
    conversation_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> ChatConversationDetailRead:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return get_conversation_detail(db, account_id=account_id, conversation_id=conversation_id)


@router.post(
    "/conversations/{conversation_id}/messages",
    response_model=ChatSendMessageResult,
    status_code=status.HTTP_201_CREATED,
)
def post_conversation_message(
    conversation_id: str,
    payload: ChatMessageCreate,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
    chat_client: ChatModelClient = Depends(get_chat_client),
    external_client: ExternalRetrievalClient = Depends(get_external_retrieval_client),
) -> ChatSendMessageResult:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return send_conversation_message(
        db,
        account_id=account_id,
        conversation_id=conversation_id,
        content=payload.content,
        use_external_retrieval=payload.use_external_retrieval,
        settings=settings,
        chat_client=chat_client,
        external_client=external_client,
    )


@router.post(
    "/conversations/{conversation_id}/messages/{message_id}/retry",
    response_model=ChatMessageRead,
)
def post_retry_conversation_message(
    conversation_id: str,
    message_id: str,
    payload: ChatRetryRequest | None = None,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
    chat_client: ChatModelClient = Depends(get_chat_client),
    external_client: ExternalRetrievalClient = Depends(get_external_retrieval_client),
) -> ChatMessageRead:
    account_id = _account_context(db, user=user, settings=settings).account.id
    return retry_conversation_message(
        db,
        account_id=account_id,
        conversation_id=conversation_id,
        message_id=message_id,
        use_external_retrieval=(payload.use_external_retrieval if payload is not None else False),
        settings=settings,
        chat_client=chat_client,
        external_client=external_client,
    )


async def _parse_abdm_callback_json(request: Request) -> dict:
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid ABDM callback JSON payload.",
        ) from exc
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid ABDM callback JSON payload.",
        )
    return payload


def _account_context(db: Session, *, user: CurrentUser, settings: Settings) -> AccountContext:
    provider = "development" if settings.dev_auth_enabled else "supabase"
    context = resolve_account_context(
        db,
        provider=provider,
        provider_subject=user.id,
        upstream_provider=user.upstream_provider,
        email=user.email,
    )
    apply_request_rls_context(
        db,
        account_id=context.account.id,
        provider_subject=user.id,
    )
    return context


def _declare_attested_memory(
    *,
    profile_id: str,
    payload: AttestedMemoryUpdate,
    category: str,
    db: Session,
    user: CurrentUser,
    settings: Settings,
) -> AttestedMemoryRead:
    context = _account_context(db, user=user, settings=settings)
    account_id = context.account.id
    profile = require_profile(db, account_id=account_id, profile_id=profile_id)
    declared_at = declare_attested_memory(
        db,
        account_id=account_id,
        profile=profile,
        category=category,
        entries=[(entry.title, entry.details) for entry in payload.entries],
        attested_by_identity_id=context.identity.id,
    )
    refresh_onboarding_status(db, account=context.account)
    return AttestedMemoryRead.model_validate(
        {
            "category": category,
            "declared_at": declared_at,
            "facts": attested_facts(
                db, account_id=account_id, profile_id=profile.id, category=category
            ),
        }
    )


async def _receive_ingestion(
    *,
    request: Request,
    uploads: list[UploadFile],
    provisional_profile_id: str | None,
    display_filename: str | None,
    user_context: str | None,
    source_channel: str,
    db: Session,
    user: CurrentUser,
    settings: Settings,
    storage: PrivateStorage,
    extractor: Extractor,
) -> IngestionUploadResult:
    context = _account_context(db, user=user, settings=settings)
    if provisional_profile_id is not None:
        require_profile(db, account_id=context.account.id, profile_id=provisional_profile_id)
    form = await request.form()
    allowed_fields = {"uploads", "provisional_profile_id", "display_filename", "user_context"}
    if (
        set(form) - allowed_fields
        or request.query_params
        or any(len(form.getlist(key)) != 1 for key in form if key != "uploads")
    ):
        raise HTTPException(
            422, "Upload fields are invalid. Source and account are set by the service."
        )
    if display_filename is not None:
        display_filename = display_filename.strip()
        if (
            not display_filename
            or len(display_filename) > 260
            or any(ord(character) < 32 or ord(character) == 127 for character in display_filename)
        ):
            raise HTTPException(
                422, "Use a report name between 1 and 260 characters without control characters."
            )
    if user_context is not None and len(user_context) > 4000:
        raise HTTPException(422, "Keep the optional context to 4,000 characters or fewer.")
    if not uploads or len(uploads) > MAX_LOGICAL_PARTS:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="A logical document must contain between 1 and 20 source parts.",
            headers={"X-Upload-Error-Code": "too_many_parts"},
        )
    ingestion = models.Ingestion(
        account_id=context.account.id,
        provisional_profile_id=provisional_profile_id,
        source_channel=source_channel,
        display_filename=display_filename,
        user_renamed=display_filename is not None,
        user_context=user_context,
    )
    db.add(ingestion)
    db.flush()

    stored_keys: list[str] = []
    parts: list[models.IngestionPart] = []
    total_size = 0
    try:
        for ordinal, upload in enumerate(uploads):
            part_id = models.new_id()
            stored = await storage.save_upload(
                account_id=context.account.id,
                ingestion_id=ingestion.id,
                part_id=part_id,
                upload=upload,
            )
            stored_keys.append(stored.object_key)
            total_size += stored.size_bytes
            if total_size > min(settings.max_upload_bytes, MAX_DOCUMENT_BYTES):
                raise UploadValidationError(
                    "document_too_large",
                    "The report exceeds the upload size limit (at most 15 MB).",
                    413,
                )
            if stored.mime_type not in IMAGE_MIME_TYPES and (
                source_channel == "camera" or len(uploads) > 1
            ):
                raise UploadValidationError(
                    "invalid_document_group",
                    "Upload one PDF or a set of JPEG/PNG pages for one report.",
                    415,
                )
            part = models.IngestionPart(
                id=part_id,
                account_id=context.account.id,
                ingestion_id=ingestion.id,
                actor_identity_id=context.identity.id,
                ordinal=ordinal,
                original_filename=stored.filename,
                detected_mime_type=stored.mime_type,
                size_bytes=stored.size_bytes,
                sha256=stored.sha256,
                storage_bucket=stored.storage_bucket,
                object_key=stored.object_key,
                authorization_basis="authenticated_web_upload",
                received_at=datetime.now(UTC),
            )
            db.add(part)
            parts.append(part)
        ingestion.upload_state = "complete"
        ingestion.completed_at = datetime.now(UTC)
        ingestion.display_filename = ingestion.display_filename or parts[0].original_filename
        job = create_extraction_job(db, ingestion=ingestion)
        db.commit()
    except Exception as exc:
        db.rollback()
        for object_key in stored_keys:
            storage.delete_object(object_key)
        failure_code = exc.code if isinstance(exc, UploadValidationError) else "upload_failed"
        record_safe_failure_envelope(
            db,
            account_id=context.account.id,
            stage="upload",
            failure_code=failure_code,
            source_channel=source_channel,
        )
        if isinstance(exc, UploadValidationError):
            raise HTTPException(
                status_code=exc.status_code,
                detail=str(exc),
                headers={"X-Upload-Error-Code": exc.code},
            ) from exc
        raise HTTPException(503, "The report could not be saved. Try uploading it again.") from exc

    if settings.extraction_run_inline:
        job = run_extraction_job(db, job_id=job.id, storage=storage, extractor=extractor)

    for part in parts:
        db.refresh(part)
    db.refresh(ingestion)
    return IngestionUploadResult.model_validate(
        {
            "ingestion": ingestion,
            "parts": parts,
            "record": db.query(models.MedicalRecord)
            .filter(models.MedicalRecord.ingestion_id == ingestion.id)
            .one_or_none(),
            "extraction_job": job,
        }
    )


def _extraction_read(db: Session, *, ingestion: models.Ingestion) -> ExtractionRead:
    record = (
        db.query(models.MedicalRecord)
        .filter(models.MedicalRecord.ingestion_id == ingestion.id)
        .one_or_none()
    )
    jobs = (
        db.query(models.ExtractionJob)
        .filter(models.ExtractionJob.ingestion_id == ingestion.id)
        .order_by(models.ExtractionJob.created_at.desc())
        .all()
    )
    job_ids = [job.id for job in jobs]
    attempts = (
        db.query(models.ExtractionAttempt)
        .filter(models.ExtractionAttempt.job_id.in_(job_ids))
        .order_by(models.ExtractionAttempt.attempt_number.asc())
        .all()
        if job_ids
        else []
    )
    active_attempt = latest_successful_attempt(db, ingestion_id=ingestion.id)
    patient_evidence = (
        db.query(models.PatientEvidence)
        .filter(
            models.PatientEvidence.ingestion_id == ingestion.id,
            models.PatientEvidence.attempt_id == (active_attempt.id if active_attempt else None),
        )
        .all()
    )
    metadata_candidates = (
        db.query(models.DocumentMetadataCandidate)
        .filter(models.DocumentMetadataCandidate.ingestion_id == ingestion.id)
        .all()
    )
    observations = (
        db.query(models.MetricObservation)
        .filter(
            models.MetricObservation.ingestion_id == ingestion.id,
            models.MetricObservation.is_active.is_(True),
        )
        .all()
    )
    memory_candidates = (
        db.query(models.MemoryCandidate)
        .filter(models.MemoryCandidate.ingestion_id == ingestion.id)
        .all()
    )
    # Only cite items this response actually returns; a superseded attempt keeps its patient
    # evidence for audit, so an unfiltered query hands back references to absent rows.
    returned_ids = {
        item.id
        for group in (patient_evidence, metadata_candidates, observations, memory_candidates)
        for item in group
    }
    source_references = [
        reference
        for reference in db.query(models.SourceReference)
        .join(models.IngestionPart, models.IngestionPart.id == models.SourceReference.part_id)
        .filter(models.IngestionPart.ingestion_id == ingestion.id)
        .all()
        if {
            reference.patient_evidence_id,
            reference.metadata_candidate_id,
            reference.metric_observation_id,
            reference.memory_candidate_id,
        }
        & returned_ids
    ]
    memory_candidate_reads = [
        MemoryCandidateRead.model_validate(candidate).model_copy(
            update={
                "review_prompt": review_prompt_for_subtype(candidate.subtype),
                "default_selected": default_selected_for_subtype(candidate.subtype),
            }
        )
        for candidate in memory_candidates
    ]
    parts = (
        db.query(models.IngestionPart)
        .filter(models.IngestionPart.ingestion_id == ingestion.id)
        .order_by(models.IngestionPart.ordinal.asc())
        .all()
    )
    return ExtractionRead.model_validate(
        {
            "ingestion": ingestion,
            "parts": parts,
            "record": record,
            "jobs": jobs,
            "attempts": attempts,
            "patient_evidence": patient_evidence,
            "metadata_candidates": metadata_candidates,
            "observations": observations,
            "memory_candidates": memory_candidate_reads,
            "source_references": source_references,
            "assignment_history": db.query(models.IngestionAssignment)
            .filter(
                models.IngestionAssignment.account_id == ingestion.account_id,
                models.IngestionAssignment.ingestion_id == ingestion.id,
            )
            .order_by(models.IngestionAssignment.created_at, models.IngestionAssignment.id)
            .all(),
        }
    )
