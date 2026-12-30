from __future__ import annotations

import math
import re
from dataclasses import dataclass

BODY_SYSTEM_LABELS: dict[str, str] = {
    "lipids": "Heart & Lipids",
    "liver": "Liver",
    "kidney": "Kidney",
    "blood": "Blood",
    "metabolic": "Metabolic",
    "thyroid": "Thyroid",
    "other": "Other Measurements",
}

BODY_SYSTEM_ORDER: tuple[str, ...] = (
    "lipids",
    "liver",
    "kidney",
    "blood",
    "metabolic",
    "thyroid",
    "other",
)

_BODY_SYSTEM_ALIASES: dict[str, str] = {
    "lipids": "lipids",
    "lipid": "lipids",
    "heart": "lipids",
    "heart & lipids": "lipids",
    "heart and lipids": "lipids",
    "cardiovascular": "lipids",
    "lipid profile": "lipids",
    "liver": "liver",
    "hepatic": "liver",
    "lft": "liver",
    "kidney": "kidney",
    "renal": "kidney",
    "kft": "kidney",
    "rft": "kidney",
    "blood": "blood",
    "hematology": "blood",
    "haematology": "blood",
    "cbc": "blood",
    "metabolic": "metabolic",
    "glucose": "metabolic",
    "diabetes": "metabolic",
    "glycemic": "metabolic",
    "thyroid": "thyroid",
    "endocrine": "thyroid",
    "other": "other",
    "other measurements": "other",
}


@dataclass(frozen=True)
class MetricSpec:
    metric_key: str
    label: str
    body_system_key: str
    canonical_unit: str | None
    aliases: tuple[str, ...] = ()
    # Mapping from normalized source unit key -> multiplicative factor to canonical_unit.
    unit_multipliers: tuple[tuple[str, float], ...] = ()


METRIC_SPECS: tuple[MetricSpec, ...] = (
    # Heart & Lipids
    MetricSpec(
        metric_key="ldl",
        label="LDL Cholesterol",
        body_system_key="lipids",
        canonical_unit="mg/dL",
        aliases=(
            "ldl",
            "ldl cholesterol",
            "ldl-c",
            "ldl c",
            "low density lipoprotein",
            "low-density lipoprotein",
        ),
        unit_multipliers=(("mmol/l", 38.67),),
    ),
    MetricSpec(
        metric_key="hdl",
        label="HDL Cholesterol",
        body_system_key="lipids",
        canonical_unit="mg/dL",
        aliases=(
            "hdl",
            "hdl cholesterol",
            "hdl-c",
            "hdl c",
            "high density lipoprotein",
            "high-density lipoprotein",
        ),
        unit_multipliers=(("mmol/l", 38.67),),
    ),
    MetricSpec(
        metric_key="total_cholesterol",
        label="Total Cholesterol",
        body_system_key="lipids",
        canonical_unit="mg/dL",
        aliases=(
            "total_cholesterol",
            "total cholesterol",
            "cholesterol",
            "cholesterol total",
            "serum cholesterol",
            "tc",
        ),
        unit_multipliers=(("mmol/l", 38.67),),
    ),
    MetricSpec(
        metric_key="triglycerides",
        label="Triglycerides",
        body_system_key="lipids",
        canonical_unit="mg/dL",
        aliases=("triglycerides", "triglyceride", "tg", "trigs"),
        unit_multipliers=(("mmol/l", 88.57),),
    ),
    MetricSpec(
        metric_key="vldl",
        label="VLDL Cholesterol",
        body_system_key="lipids",
        canonical_unit="mg/dL",
        aliases=("vldl", "vldl cholesterol", "vldl-c", "vldl c"),
    ),
    # Liver
    MetricSpec(
        metric_key="alt",
        label="ALT (SGPT)",
        body_system_key="liver",
        canonical_unit="U/L",
        aliases=(
            "alt",
            "sgpt",
            "alt (sgpt)",
            "sgpt (alt)",
            "alt/sgpt",
            "sgpt/alt",
            "alanine aminotransferase",
            "alanine transaminase",
        ),
    ),
    MetricSpec(
        metric_key="ast",
        label="AST (SGOT)",
        body_system_key="liver",
        canonical_unit="U/L",
        aliases=(
            "ast",
            "sgot",
            "ast (sgot)",
            "sgot (ast)",
            "ast/sgot",
            "sgot/ast",
            "aspartate aminotransferase",
            "aspartate transaminase",
        ),
    ),
    MetricSpec(
        metric_key="bilirubin_total",
        label="Total Bilirubin",
        body_system_key="liver",
        canonical_unit="mg/dL",
        aliases=(
            "bilirubin_total",
            "total bilirubin",
            "bilirubin total",
            "bilirubin",
            "t bilirubin",
            "t. bilirubin",
        ),
        unit_multipliers=(("umol/l", 1.0 / 17.1),),
    ),
    MetricSpec(
        metric_key="alkaline_phosphatase",
        label="Alkaline Phosphatase (ALP)",
        body_system_key="liver",
        canonical_unit="U/L",
        aliases=(
            "alkaline_phosphatase",
            "alkaline phosphatase",
            "alp",
            "alk phos",
            "alkaline phosphatase (alp)",
        ),
    ),
    MetricSpec(
        metric_key="albumin",
        label="Albumin",
        body_system_key="liver",
        canonical_unit="g/dL",
        aliases=("albumin", "serum albumin"),
        unit_multipliers=(("g/l", 0.1),),
    ),
    # Kidney
    MetricSpec(
        metric_key="creatinine",
        label="Creatinine",
        body_system_key="kidney",
        canonical_unit="mg/dL",
        aliases=(
            "creatinine",
            "serum creatinine",
            "s creatinine",
            "s. creatinine",
            "creat",
        ),
        unit_multipliers=(("umol/l", 1.0 / 88.4),),
    ),
    MetricSpec(
        metric_key="bun",
        label="BUN",
        body_system_key="kidney",
        canonical_unit="mg/dL",
        aliases=("bun", "blood urea nitrogen", "urea nitrogen"),
    ),
    MetricSpec(
        metric_key="egfr",
        label="eGFR",
        body_system_key="kidney",
        canonical_unit="mL/min/1.73m2",
        aliases=("egfr", "estimated gfr", "gfr"),
    ),
    MetricSpec(
        metric_key="uric_acid",
        label="Uric Acid",
        body_system_key="kidney",
        canonical_unit="mg/dL",
        aliases=("uric_acid", "uric acid", "serum uric acid"),
        unit_multipliers=(("umol/l", 1.0 / 59.48),),
    ),
    # Blood
    MetricSpec(
        metric_key="hemoglobin",
        label="Hemoglobin",
        body_system_key="blood",
        canonical_unit="g/dL",
        aliases=("hemoglobin", "haemoglobin", "hb", "hgb"),
        unit_multipliers=(("g/l", 0.1),),
    ),
    MetricSpec(
        metric_key="wbc",
        label="WBC",
        body_system_key="blood",
        canonical_unit="10^3/uL",
        aliases=(
            "wbc",
            "white blood cell",
            "white blood cells",
            "total leukocyte count",
            "tlc",
            "leukocytes",
        ),
    ),
    MetricSpec(
        metric_key="platelets",
        label="Platelets",
        body_system_key="blood",
        canonical_unit="10^3/uL",
        aliases=("platelets", "platelet count", "plt"),
    ),
    MetricSpec(
        metric_key="rbc",
        label="RBC",
        body_system_key="blood",
        canonical_unit="10^6/uL",
        aliases=("rbc", "red blood cell", "red blood cells", "erythrocytes"),
    ),
    # Metabolic
    MetricSpec(
        metric_key="hba1c",
        label="HbA1c",
        body_system_key="metabolic",
        canonical_unit="%",
        aliases=(
            "hba1c",
            "hb a1c",
            "a1c",
            "glycated hemoglobin",
            "glycosylated hemoglobin",
        ),
    ),
    MetricSpec(
        metric_key="fasting_glucose",
        label="Fasting Glucose",
        body_system_key="metabolic",
        canonical_unit="mg/dL",
        aliases=(
            "fasting_glucose",
            "fasting glucose",
            "fasting blood sugar",
            "fbs",
            "fasting blood glucose",
            "glucose fasting",
        ),
        unit_multipliers=(("mmol/l", 18.018),),
    ),
    MetricSpec(
        metric_key="postprandial_glucose",
        label="Postprandial Glucose",
        body_system_key="metabolic",
        canonical_unit="mg/dL",
        aliases=(
            "postprandial_glucose",
            "postprandial glucose",
            "ppbs",
            "pp glucose",
            "post prandial glucose",
            "postprandial blood sugar",
            "glucose pp",
        ),
        unit_multipliers=(("mmol/l", 18.018),),
    ),
    # Thyroid
    MetricSpec(
        metric_key="tsh",
        label="TSH",
        body_system_key="thyroid",
        canonical_unit="uIU/mL",
        aliases=("tsh", "thyroid stimulating hormone", "thyrotropin"),
    ),
    MetricSpec(
        metric_key="free_t4",
        label="Free T4",
        body_system_key="thyroid",
        canonical_unit="ng/dL",
        aliases=("free_t4", "free t4", "ft4", "free thyroxine"),
        unit_multipliers=(("pmol/l", 1.0 / 12.87),),
    ),
    MetricSpec(
        metric_key="free_t3",
        label="Free T3",
        body_system_key="thyroid",
        canonical_unit="pg/mL",
        aliases=("free_t3", "free t3", "ft3", "free triiodothyronine"),
        unit_multipliers=(("pmol/l", 1.0 / 1.536),),
    ),
)

_UNIT_SYNONYMS: dict[str, str] = {
    "mg/dl": "mg/dl",
    "mg/100ml": "mg/dl",
    "mmol/l": "mmol/l",
    "umol/l": "umol/l",
    "g/dl": "g/dl",
    "gm/dl": "g/dl",
    "g/l": "g/l",
    "gm/l": "g/l",
    "u/l": "u/l",
    "iu/l": "u/l",
    "uiu/ml": "uiu/ml",
    "miu/l": "uiu/ml",
    "ng/dl": "ng/dl",
    "pg/ml": "pg/ml",
    "pmol/l": "pmol/l",
    "%": "%",
    "percent": "%",
    "ml/min/1.73m2": "ml/min/1.73m2",
    "ml/min/1.73 m2": "ml/min/1.73m2",
    "ml/min/1.73m^2": "ml/min/1.73m2",
    "ml/min/1.73 m^2": "ml/min/1.73m2",
    "10^3/ul": "10^3/ul",
    "x10^3/ul": "10^3/ul",
    "k/ul": "10^3/ul",
    "thousand/ul": "10^3/ul",
    "10^6/ul": "10^6/ul",
    "x10^6/ul": "10^6/ul",
    "m/ul": "10^6/ul",
    "million/ul": "10^6/ul",
}


def _normalize_lookup_key(raw: str) -> str:
    cleaned = re.sub(r"[_\-\s]+", " ", raw.strip().casefold())
    return cleaned.strip()


def normalize_unit_token(unit: str | None) -> str | None:
    """Normalize a raw unit string for exact catalog comparison."""

    if unit is None:
        return None
    cleaned = (
        unit.strip().replace("\u00b5", "u").replace("\u03bc", "u").replace("\u00b2", "2").casefold()
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return None
    compact = cleaned.replace(" ", "")
    return _UNIT_SYNONYMS.get(cleaned) or _UNIT_SYNONYMS.get(compact) or cleaned


_SPECS_BY_KEY: dict[str, MetricSpec] = {spec.metric_key: spec for spec in METRIC_SPECS}
_SPECS_BY_ALIAS: dict[str, MetricSpec] = {}
for _spec in METRIC_SPECS:
    _SPECS_BY_ALIAS[_normalize_lookup_key(_spec.metric_key)] = _spec
    _SPECS_BY_ALIAS[_normalize_lookup_key(_spec.label)] = _spec
    for _alias in _spec.aliases:
        _SPECS_BY_ALIAS[_normalize_lookup_key(_alias)] = _spec


def body_system_label(body_system_key: str) -> str:
    return BODY_SYSTEM_LABELS.get(body_system_key, BODY_SYSTEM_LABELS["other"])


def body_system_sort_index(body_system_key: str) -> int:
    try:
        return BODY_SYSTEM_ORDER.index(body_system_key)
    except ValueError:
        return len(BODY_SYSTEM_ORDER)


def resolve_metric(
    metric_identity: str,
    *,
    label: str | None = None,
    body_system: str | None = None,
) -> MetricSpec:
    """Resolve an observation's identity/label to a canonical MetricSpec."""

    for candidate in (metric_identity, label):
        if not candidate:
            continue
        spec = _SPECS_BY_ALIAS.get(_normalize_lookup_key(candidate))
        if spec is not None:
            return spec

    fallback_key = re.sub(r"[^a-z0-9]+", "_", metric_identity.strip().casefold()).strip("_")
    if not fallback_key:
        fallback_key = "other_measurement"

    resolved_system = "other"
    if body_system:
        resolved_system = _BODY_SYSTEM_ALIASES.get(_normalize_lookup_key(body_system), "other")

    display_label = (label or "").strip() or metric_identity.replace("_", " ").strip().title()
    return MetricSpec(
        metric_key=fallback_key,
        label=display_label,
        body_system_key=resolved_system,
        canonical_unit=None,
    )


def extract_numeric_value(value_dict: dict | None) -> float | None:
    """Extract a finite float from an observation value JSON object if numeric."""

    if not isinstance(value_dict, dict):
        return None
    raw = value_dict.get("value")
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        numeric = float(raw)
        return numeric if math.isfinite(numeric) else None
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None
        try:
            numeric = float(cleaned)
        except ValueError:
            return None
        return numeric if math.isfinite(numeric) else None
    return None


@dataclass(frozen=True)
class NormalizedMeasurement:
    canonical_value: float | None
    canonical_unit: str | None
    unit_normalized: bool
    conversion_factor: float | None = None


def normalize_measurement(
    spec: MetricSpec,
    *,
    active_value: dict | None,
    active_unit: str | None,
) -> NormalizedMeasurement:
    """Convert an active numeric observation to its canonical unit when safely defined.

    Never fabricates conversions for unknown or missing units.
    """

    numeric = extract_numeric_value(active_value)
    cleaned_unit = (
        active_unit.strip() if isinstance(active_unit, str) and active_unit.strip() else None
    )

    if numeric is None:
        return NormalizedMeasurement(
            canonical_value=None,
            canonical_unit=cleaned_unit,
            unit_normalized=False,
        )

    if spec.canonical_unit is None or cleaned_unit is None:
        return NormalizedMeasurement(
            canonical_value=numeric,
            canonical_unit=cleaned_unit,
            unit_normalized=False,
        )

    source_token = normalize_unit_token(cleaned_unit)
    canonical_token = normalize_unit_token(spec.canonical_unit)

    if source_token == canonical_token:
        return NormalizedMeasurement(
            canonical_value=round(numeric, 4),
            canonical_unit=spec.canonical_unit,
            unit_normalized=True,
            conversion_factor=1.0,
        )

    for unit_key, multiplier in spec.unit_multipliers:
        if source_token == unit_key:
            return NormalizedMeasurement(
                canonical_value=round(numeric * multiplier, 2),
                canonical_unit=spec.canonical_unit,
                unit_normalized=True,
                conversion_factor=multiplier,
            )

    return NormalizedMeasurement(
        canonical_value=numeric,
        canonical_unit=cleaned_unit,
        unit_normalized=False,
    )


def _format_bound(value: float) -> str:
    if value == int(value):
        return str(int(value))
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _text_has_conflicting_unit(text: str, source_token: str) -> bool:
    cleaned = text.replace("\u00b5", "u").replace("\u03bc", "u").replace("\u00b2", "2").casefold()
    found_tokens: set[str] = set()
    for raw_unit, canonical_token in _UNIT_SYNONYMS.items():
        pattern = rf"(?<![a-z0-9]){re.escape(raw_unit)}(?![a-z0-9/])"
        if re.search(pattern, cleaned):
            found_tokens.add(canonical_token)
    return any(token != source_token for token in found_tokens)


def normalize_reference_range(
    spec: MetricSpec,
    *,
    reference_range: dict | None,
    active_unit: str | None,
    normalized: NormalizedMeasurement,
) -> dict | None:
    """Convert numeric reference_range bounds when active_unit was converted to canonical_unit.

    Leaves the reference range unchanged if it already specifies a conflicting unit.
    """

    if not isinstance(reference_range, dict):
        return reference_range
    if (
        not normalized.unit_normalized
        or normalized.conversion_factor is None
        or normalized.conversion_factor == 1.0
        or spec.canonical_unit is None
    ):
        return reference_range

    source_token = normalize_unit_token(active_unit)
    if source_token is None:
        return reference_range

    explicit_unit = reference_range.get("unit")
    if isinstance(explicit_unit, str) and explicit_unit.strip():
        if normalize_unit_token(explicit_unit) != source_token:
            return reference_range
    else:
        text_val = reference_range.get("text")
        if isinstance(text_val, str) and text_val.strip():
            if _text_has_conflicting_unit(text_val, source_token):
                return reference_range

    factor = normalized.conversion_factor
    raw_low = reference_range.get("low")
    raw_high = reference_range.get("high")
    new_low: float | None = None
    new_high: float | None = None
    if (
        isinstance(raw_low, (int, float))
        and not isinstance(raw_low, bool)
        and math.isfinite(raw_low)
    ):
        new_low = round(float(raw_low) * factor, 2)
    if (
        isinstance(raw_high, (int, float))
        and not isinstance(raw_high, bool)
        and math.isfinite(raw_high)
    ):
        new_high = round(float(raw_high) * factor, 2)
    if new_low is None and new_high is None:
        return reference_range

    converted = dict(reference_range)
    if new_low is not None:
        converted["low"] = new_low
    if new_high is not None:
        converted["high"] = new_high
    converted["unit"] = spec.canonical_unit
    if new_low is not None and new_high is not None:
        converted["text"] = (
            f"{_format_bound(new_low)} - {_format_bound(new_high)} {spec.canonical_unit}"
        )
    elif new_high is not None:
        converted["text"] = f"<= {_format_bound(new_high)} {spec.canonical_unit}"
    elif new_low is not None:
        converted["text"] = f">= {_format_bound(new_low)} {spec.canonical_unit}"
    return converted
