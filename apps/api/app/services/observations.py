from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.schemas import MetricObservationUpdate
from app.services.common import require_profile, require_record


def list_profile_observations(
    db: Session,
    *,
    account_id: str,
    profile_id: str,
    metric_identity: str | None = None,
    body_system: str | None = None,
    include_excluded: bool = False,
) -> tuple[models.Profile, list[models.MetricObservation]]:
    """Return active observations for an owned profile ordered by observation date."""

    profile = require_profile(db, account_id=account_id, profile_id=profile_id)
    query = (
        db.query(models.MetricObservation)
        .join(models.Ingestion, models.Ingestion.id == models.MetricObservation.ingestion_id)
        .filter(
            models.MetricObservation.account_id == account_id,
            models.MetricObservation.profile_id == profile.id,
            models.MetricObservation.record_id.is_not(None),
            models.MetricObservation.is_active.is_(True),
            models.Ingestion.tombstoned_at.is_(None),
            models.Ingestion.assignment_state == "resolved",
        )
    )
    if metric_identity is not None:
        query = query.filter(models.MetricObservation.metric_identity == metric_identity.strip())
    if body_system is not None:
        query = query.filter(models.MetricObservation.body_system == body_system.strip())
    if not include_excluded:
        query = query.filter(models.MetricObservation.quality_state != "excluded")

    observations = query.order_by(
        models.MetricObservation.observed_on.is_(None).asc(),
        models.MetricObservation.observed_on.asc(),
        models.MetricObservation.created_at.asc(),
        models.MetricObservation.id.asc(),
    ).all()
    return profile, observations


def list_record_observations(
    db: Session,
    *,
    account_id: str,
    record_id: str,
    include_excluded: bool = True,
) -> list[models.MetricObservation]:
    """Return active observations linked to one owned source report."""

    record = require_record(db, account_id=account_id, record_id=record_id)
    query = (
        db.query(models.MetricObservation)
        .join(models.Ingestion, models.Ingestion.id == models.MetricObservation.ingestion_id)
        .filter(
            models.MetricObservation.account_id == account_id,
            models.MetricObservation.record_id == record.id,
            models.MetricObservation.is_active.is_(True),
            models.Ingestion.tombstoned_at.is_(None),
        )
    )
    if not include_excluded:
        query = query.filter(models.MetricObservation.quality_state != "excluded")
    return query.order_by(
        models.MetricObservation.created_at.asc(),
        models.MetricObservation.id.asc(),
    ).all()


def update_observation(
    db: Session,
    *,
    account_id: str,
    actor_identity_id: str,
    observation_id: str,
    payload: MetricObservationUpdate,
) -> models.MetricObservation:
    """Correct or exclude an owned active observation while keeping original provenance."""

    observation = (
        db.query(models.MetricObservation)
        .join(models.Ingestion, models.Ingestion.id == models.MetricObservation.ingestion_id)
        .filter(
            models.MetricObservation.id == observation_id,
            models.MetricObservation.account_id == account_id,
            models.MetricObservation.is_active.is_(True),
            models.Ingestion.tombstoned_at.is_(None),
        )
        .one_or_none()
    )
    if observation is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Observation not found.",
        )
    if observation.record_id is None or observation.profile_id is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Assign the report to a family member before editing measurements.",
        )

    now = datetime.now(UTC)
    if payload.action == "correct":
        observation.corrected_value = payload.value
        if "unit" in payload.model_fields_set:
            observation.corrected_unit = payload.unit
        observation.quality_state = "user_corrected"
        observation.corrected_by_identity_id = actor_identity_id
        observation.corrected_at = now
    else:
        observation.quality_state = "excluded"
        observation.excluded_by_identity_id = actor_identity_id
        observation.excluded_at = now
        observation.exclusion_reason = payload.reason

    db.commit()
    db.refresh(observation)
    return observation
