from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime

from sqlalchemy.orm import Session

from app import models
from app.schemas import (
    MetricTrendPointRead,
    MetricTrendSeriesRead,
    ProfileRead,
    TrendsBodySystemNodeRead,
    TrendsMetricLeafRead,
    TrendsProfileNodeRead,
    TrendsTreeRead,
)
from app.services.common import require_profile
from app.services.metric_catalog import (
    MetricSpec,
    body_system_label,
    body_system_sort_index,
    normalize_measurement,
    normalize_reference_range,
    resolve_metric,
)

_NORMAL_FLAGS = {"", "normal", "within_range", "in_range"}


def _is_abnormal_flag(flag: str | None) -> bool:
    if flag is None:
        return False
    return flag.strip().casefold() not in _NORMAL_FLAGS


def _effective_date(
    observation: models.MetricObservation,
    record: models.MedicalRecord,
    ingestion: models.Ingestion,
) -> date:
    if observation.observed_on is not None:
        return observation.observed_on
    if record.record_date is not None:
        return record.record_date
    if ingestion.completed_at is not None:
        return ingestion.completed_at.date()
    return observation.created_at.date()


def _chronological_key(
    observation: models.MetricObservation,
    record: models.MedicalRecord,
    ingestion: models.Ingestion,
) -> tuple[date, datetime, str]:
    return (_effective_date(observation, record, ingestion), observation.created_at, observation.id)


def _active_observation_rows(
    db: Session,
    *,
    account_id: str,
    profile_id: str | None = None,
) -> list[tuple[models.MetricObservation, models.MedicalRecord, models.Ingestion]]:
    query = (
        db.query(models.MetricObservation, models.MedicalRecord, models.Ingestion)
        .join(models.MedicalRecord, models.MedicalRecord.id == models.MetricObservation.record_id)
        .join(models.Ingestion, models.Ingestion.id == models.MetricObservation.ingestion_id)
        .filter(
            models.MetricObservation.account_id == account_id,
            models.MetricObservation.record_id.is_not(None),
            models.MetricObservation.profile_id.is_not(None),
            models.MetricObservation.is_active.is_(True),
            models.MetricObservation.quality_state != "excluded",
            models.Ingestion.tombstoned_at.is_(None),
            models.Ingestion.assignment_state == "resolved",
        )
    )
    if profile_id is not None:
        query = query.filter(models.MetricObservation.profile_id == profile_id)
    return [(obs, rec, ing) for obs, rec, ing in query.all()]


def get_trends_tree(db: Session, *, account_id: str) -> TrendsTreeRead:
    """Build the My Family -> Profile -> Body System -> Metric hierarchy."""

    profiles = (
        db.query(models.Profile)
        .filter(models.Profile.account_id == account_id)
        .order_by(
            (models.Profile.relationship != "self").asc(),
            models.Profile.created_at.asc(),
            models.Profile.id.asc(),
        )
        .all()
    )
    rows = _active_observation_rows(db, account_id=account_id)

    # profile_id -> metric_key -> list of (spec, obs, record, ingestion)
    grouped_by_metric: dict[
        str,
        dict[
            str,
            list[
                tuple[
                    MetricSpec,
                    models.MetricObservation,
                    models.MedicalRecord,
                    models.Ingestion,
                ]
            ],
        ],
    ] = defaultdict(lambda: defaultdict(list))

    for observation, record, ingestion in rows:
        if observation.profile_id is None:
            continue
        spec = resolve_metric(
            observation.metric_identity,
            label=observation.label,
            body_system=observation.body_system,
        )
        grouped_by_metric[observation.profile_id][spec.metric_key].append(
            (spec, observation, record, ingestion)
        )

    profile_nodes: list[TrendsProfileNodeRead] = []
    for profile in profiles:
        metric_map = grouped_by_metric.get(profile.id, {})
        leaves_by_system: dict[str, list[TrendsMetricLeafRead]] = defaultdict(list)

        for entries in metric_map.values():
            entries.sort(key=lambda item: _chronological_key(item[1], item[2], item[3]))
            latest_spec, latest_obs, latest_rec, latest_ing = entries[-1]
            active_val = (
                latest_obs.corrected_value
                if latest_obs.corrected_value is not None
                else latest_obs.original_value
            )
            active_unit = (
                latest_obs.corrected_unit
                if latest_obs.corrected_value is not None and latest_obs.corrected_unit is not None
                else (latest_obs.corrected_unit or latest_obs.original_unit)
            )
            normalized = normalize_measurement(
                latest_spec,
                active_value=active_val,
                active_unit=active_unit,
            )
            has_abnormal = any(_is_abnormal_flag(obs.flag) for _, obs, _, _ in entries)
            leaves_by_system[latest_spec.body_system_key].append(
                TrendsMetricLeafRead(
                    metric_key=latest_spec.metric_key,
                    label=latest_spec.label,
                    canonical_unit=latest_spec.canonical_unit or normalized.canonical_unit,
                    latest_value=normalized.canonical_value,
                    latest_unit=normalized.canonical_unit,
                    latest_flag=latest_obs.flag,
                    latest_observed_on=_effective_date(latest_obs, latest_rec, latest_ing),
                    observation_count=len(entries),
                    has_abnormal=has_abnormal,
                )
            )

        body_system_nodes: list[TrendsBodySystemNodeRead] = []
        for system_key in sorted(leaves_by_system.keys(), key=body_system_sort_index):
            metric_leaves = sorted(
                leaves_by_system[system_key],
                key=lambda leaf: (leaf.label.casefold(), leaf.metric_key),
            )
            body_system_nodes.append(
                TrendsBodySystemNodeRead(
                    key=system_key,
                    label=body_system_label(system_key),
                    metric_count=len(metric_leaves),
                    has_abnormal=any(leaf.has_abnormal for leaf in metric_leaves),
                    metrics=metric_leaves,
                )
            )

        profile_nodes.append(
            TrendsProfileNodeRead(
                profile=ProfileRead.model_validate(profile),
                body_systems=body_system_nodes,
            )
        )

    return TrendsTreeRead(root_label="My Family", profiles=profile_nodes)


def get_metric_trend_series(
    db: Session,
    *,
    account_id: str,
    profile_id: str,
    metric_key: str,
) -> MetricTrendSeriesRead:
    """Return a chronological, unit-normalized trend series for one owned profile and metric."""

    profile = require_profile(db, account_id=account_id, profile_id=profile_id)
    target_spec = resolve_metric(metric_key)
    rows = _active_observation_rows(db, account_id=account_id, profile_id=profile.id)

    matched: list[
        tuple[MetricSpec, models.MetricObservation, models.MedicalRecord, models.Ingestion]
    ] = []
    for observation, record, ingestion in rows:
        spec = resolve_metric(
            observation.metric_identity,
            label=observation.label,
            body_system=observation.body_system,
        )
        if spec.metric_key == target_spec.metric_key:
            matched.append((spec, observation, record, ingestion))

    matched.sort(key=lambda item: _chronological_key(item[1], item[2], item[3]))

    obs_ids = [obs.id for _, obs, _, _ in matched]
    source_ref_by_obs: dict[str, models.SourceReference] = {}
    if obs_ids:
        refs = (
            db.query(models.SourceReference)
            .filter(
                models.SourceReference.account_id == account_id,
                models.SourceReference.metric_observation_id.in_(obs_ids),
            )
            .order_by(
                models.SourceReference.logical_page.asc(),
                models.SourceReference.id.asc(),
            )
            .all()
        )
        for ref in refs:
            if ref.metric_observation_id and ref.metric_observation_id not in source_ref_by_obs:
                source_ref_by_obs[ref.metric_observation_id] = ref

    resolved_spec = matched[-1][0] if matched else target_spec
    points: list[MetricTrendPointRead] = []
    for spec, obs, record, ingestion in matched:
        active_val = obs.corrected_value if obs.corrected_value is not None else obs.original_value
        active_unit = (
            obs.corrected_unit
            if obs.corrected_value is not None and obs.corrected_unit is not None
            else (obs.corrected_unit or obs.original_unit)
        )
        normalized = normalize_measurement(
            spec,
            active_value=active_val,
            active_unit=active_unit,
        )
        normalized_range = normalize_reference_range(
            spec,
            reference_range=obs.reference_range,
            active_unit=active_unit,
            normalized=normalized,
        )
        source_ref = source_ref_by_obs.get(obs.id)
        points.append(
            MetricTrendPointRead(
                observation_id=obs.id,
                record_id=record.id,
                ingestion_id=ingestion.id,
                report_display_filename=record.display_filename,
                observed_on=obs.observed_on,
                effective_date=_effective_date(obs, record, ingestion),
                canonical_value=normalized.canonical_value,
                canonical_unit=normalized.canonical_unit,
                unit_normalized=normalized.unit_normalized,
                original_value=obs.original_value,
                original_unit=obs.original_unit,
                corrected_value=obs.corrected_value,
                corrected_unit=obs.corrected_unit,
                reference_range=normalized_range,
                flag=obs.flag,
                quality_state=obs.quality_state,
                confidence=obs.confidence,
                source_text_span=source_ref.text_span if source_ref else None,
                logical_page=source_ref.logical_page if source_ref else None,
            )
        )

    return MetricTrendSeriesRead(
        profile=ProfileRead.model_validate(profile),
        body_system_key=resolved_spec.body_system_key,
        body_system_label=body_system_label(resolved_spec.body_system_key),
        metric_key=resolved_spec.metric_key,
        label=resolved_spec.label,
        canonical_unit=resolved_spec.canonical_unit,
        points=points,
    )
