"""Production India-resident extraction provider (pdfplumber + Textract + Bedrock Mistral Large 3).

Provider-neutral protocols keep AWS Textract and Amazon Bedrock response shapes
isolated inside this module so service code never couples to vendor payloads.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from typing import Any, Literal, Protocol
from uuid import uuid4

import pdfplumber

from app.ai.base import (
    DocumentExtraction,
    DocumentMetadataDatum,
    DocumentPart,
    Extractor,
    MemoryCandidateDatum,
    MetricObservationDatum,
    PatientEvidenceDatum,
    SourceLayout,
    SourcePage,
    SourceReferenceData,
    SourceWord,
)
from app.ai.native_pdf_gate import RoutingDecision, evaluate_native_pdf_gate
from app.ai.source_layout import ExtractionValidationError
from app.config import (
    REQUIRED_BEDROCK_MODEL_ID,
    REQUIRED_PRODUCTION_REGION,
    Settings,
    is_valid_aws_arn,
)

EXTRACTION_SCHEMA_VERSION = "v1-four-trust-classes"
DATA_RETENTION_MODE_NONE: Literal["none"] = "none"
SUPPORTED_V1_DOCUMENT_TYPES = frozenset({"lab_report", "prescription"})
SUPPORTED_V1_LANGUAGES = frozenset({"en", "en-in", "en-us", "en-gb", "english"})
DEFAULT_TEXTRACT_MAX_WAIT_SECONDS = 120.0

BEDROCK_OUTPUT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "document_type",
        "language",
        "patient_evidence",
        "document_metadata_candidates",
        "metric_observations",
        "memory_candidates",
    ],
    "properties": {
        "document_type": {"type": "string", "enum": ["lab_report", "prescription", "unsupported"]},
        "language": {"type": "string"},
        "patient_evidence": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["extracted_name", "confidence", "source_references"],
            },
        },
        "document_metadata_candidates": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["metadata_type", "value", "confidence", "source_references"],
            },
        },
        "metric_observations": {
            "type": "array",
            "items": {
                "type": "object",
                "required": [
                    "metric_identity",
                    "label",
                    "original_value",
                    "confidence",
                    "source_references",
                ],
            },
        },
        "memory_candidates": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["subtype", "label", "value", "confidence", "source_references"],
            },
        },
    },
}

# Shared safe terminal & transient failure taxonomy (aligned with queue-worker retry policy).
TERMINAL_FAILURE_CODES = frozenset(
    {
        "invalid_document_input",
        "unsupported_document_type",
        "unsupported_language",
        "invalid_source_reference",
        "invalid_schema_output",
        "invalid_extraction_schema",
        "extraction_failed",
    }
)
TRANSIENT_FAILURE_CODES = frozenset(
    {
        "provider_timeout",
        "provider_throttled",
        "provider_5xx",
    }
)
SAFE_FAILURE_CODES = TERMINAL_FAILURE_CODES | TRANSIENT_FAILURE_CODES

logger = logging.getLogger("app.ai.production_provider")


class ProviderConfigurationError(RuntimeError):
    """Fail-closed configuration or ZDR preflight error."""


class ProviderTransientError(ExtractionValidationError):
    """Retryable upstream failure classified by the canonical queue-worker retry policy."""

    retryable = True

    def __init__(self, code: str):
        if code not in TRANSIENT_FAILURE_CODES:
            raise ValueError(f"Unknown transient failure code: {code}")
        super().__init__(code)


def is_retryable_failure_code(code: str) -> bool:
    return code in TRANSIENT_FAILURE_CODES


@dataclass(frozen=True)
class ProductionProviderConfig:
    aws_region: str
    bedrock_model_id: str
    bedrock_zdr_verified: bool
    aws_kms_key_arn: str
    aws_textract_staging_bucket: str
    aws_textract_output_bucket: str
    aws_textract_sns_topic_arn: str
    aws_textract_sqs_queue_arn: str
    aws_textract_role_arn: str
    data_retention_mode: Literal["none"] = DATA_RETENTION_MODE_NONE
    schema_version: str = EXTRACTION_SCHEMA_VERSION
    textract_max_wait_seconds: float = DEFAULT_TEXTRACT_MAX_WAIT_SECONDS

    @property
    def config_hash(self) -> str:
        """Deterministic non-secret fingerprint for attempt provenance and content-free logs."""

        canonical = json.dumps(
            {
                "aws_region": self.aws_region,
                "bedrock_model_id": self.bedrock_model_id,
                "data_retention_mode": self.data_retention_mode,
                "schema_version": self.schema_version,
                "textract_staging_bucket": self.aws_textract_staging_bucket,
                "textract_output_bucket": self.aws_textract_output_bucket,
            },
            sort_keys=True,
        )
        return sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _is_cross_region_inference_profile(model_id: str) -> bool:
    lowered = model_id.strip().casefold()
    return (
        lowered.startswith(("ap.", "us.", "eu.", "global.", "arn:"))
        or "inference-profile" in lowered
    )


def validate_production_extraction_config(settings: Settings) -> ProductionProviderConfig:
    """Fail closed unless every Mumbai residency, model, staging, and ZDR precondition holds."""

    if not settings.production_extraction_enabled:
        raise ProviderConfigurationError(
            "PRODUCTION_EXTRACTION_ENABLED must be true to activate the production extractor."
        )

    provider = settings.extraction_provider.strip().lower()
    if provider != "production":
        raise ProviderConfigurationError(
            "EXTRACTION_PROVIDER must be 'production'; fallback to mock or another provider is "
            "prohibited."
        )

    if settings.aws_region != REQUIRED_PRODUCTION_REGION:
        raise ProviderConfigurationError(
            f"AWS_REGION must be '{REQUIRED_PRODUCTION_REGION}'; got '{settings.aws_region}'."
        )

    model_id = settings.bedrock_model_id.strip()
    if _is_cross_region_inference_profile(model_id) or model_id != REQUIRED_BEDROCK_MODEL_ID:
        raise ProviderConfigurationError(
            f"BEDROCK_MODEL_ID must be '{REQUIRED_BEDROCK_MODEL_ID}'; cross-region inference "
            "profiles and alternate models are prohibited."
        )

    if not settings.bedrock_zdr_verified:
        raise ProviderConfigurationError(
            "BEDROCK_ZDR_VERIFIED must be true (data_retention_mode: none) before invoking Bedrock."
        )

    if not is_valid_aws_arn(
        settings.aws_kms_key_arn,
        service="kms",
        region=REQUIRED_PRODUCTION_REGION,
        resource_prefix="key/",
    ):
        raise ProviderConfigurationError(
            f"AWS_KMS_KEY_ARN must be a valid KMS key ARN in '{REQUIRED_PRODUCTION_REGION}'."
        )

    if not settings.aws_textract_staging_bucket:
        raise ProviderConfigurationError("AWS_TEXTRACT_STAGING_BUCKET is required.")

    if not settings.aws_textract_output_bucket:
        raise ProviderConfigurationError("AWS_TEXTRACT_OUTPUT_BUCKET is required.")

    if not is_valid_aws_arn(
        settings.aws_textract_sns_topic_arn,
        service="sns",
        region=REQUIRED_PRODUCTION_REGION,
    ):
        raise ProviderConfigurationError(
            f"AWS_TEXTRACT_SNS_TOPIC_ARN must be a valid SNS topic ARN in "
            f"'{REQUIRED_PRODUCTION_REGION}'."
        )

    if not is_valid_aws_arn(
        settings.aws_textract_sqs_queue_arn,
        service="sqs",
        region=REQUIRED_PRODUCTION_REGION,
    ):
        raise ProviderConfigurationError(
            f"AWS_TEXTRACT_SQS_QUEUE_ARN must be a valid SQS queue ARN in "
            f"'{REQUIRED_PRODUCTION_REGION}'."
        )

    if not is_valid_aws_arn(
        settings.aws_textract_role_arn,
        service="iam",
        region=None,
        resource_prefix="role/",
    ):
        raise ProviderConfigurationError(
            "AWS_TEXTRACT_ROLE_ARN must be a valid IAM role ARN (arn:aws:iam::<account>:role/...)."
        )

    assert settings.aws_kms_key_arn is not None
    assert settings.aws_textract_sns_topic_arn is not None
    assert settings.aws_textract_sqs_queue_arn is not None
    assert settings.aws_textract_role_arn is not None

    return ProductionProviderConfig(
        aws_region=settings.aws_region,
        bedrock_model_id=model_id,
        bedrock_zdr_verified=True,
        aws_kms_key_arn=settings.aws_kms_key_arn,
        aws_textract_staging_bucket=settings.aws_textract_staging_bucket,
        aws_textract_output_bucket=settings.aws_textract_output_bucket,
        aws_textract_sns_topic_arn=settings.aws_textract_sns_topic_arn,
        aws_textract_sqs_queue_arn=settings.aws_textract_sqs_queue_arn,
        aws_textract_role_arn=settings.aws_textract_role_arn,
    )


# ---------------------------------------------------------------------------
# Provider-neutral protocols (no AWS response shapes exposed to service code)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TextractOcrResult:
    layout: SourceLayout
    request_ids: tuple[str, ...]
    component_version: str
    duration_ms: int
    staging_keys: tuple[str, ...] = ()
    output_prefixes: tuple[str, ...] = ()
    staging_cleaned_up: bool = False


class TextractOcrClient(Protocol):
    def extract_layout(
        self,
        *,
        parts: tuple[DocumentPart, ...],
        input_composition: str,
    ) -> TextractOcrResult: ...

    def cleanup_staging(
        self,
        *,
        staging_keys: tuple[str, ...],
        output_prefixes: tuple[str, ...] = (),
    ) -> None: ...


@dataclass(frozen=True)
class BedrockStructuringRequest:
    """Strictly document-only payload: no account, profile, alias, or auth email context."""

    layout: SourceLayout
    schema_version: str = EXTRACTION_SCHEMA_VERSION
    data_retention_mode: Literal["none"] = DATA_RETENTION_MODE_NONE


@dataclass(frozen=True)
class BedrockStructuringResult:
    document_type: str
    detected_language: str
    patient_evidence: list[PatientEvidenceDatum]
    metadata_candidates: list[DocumentMetadataDatum]
    observations: list[MetricObservationDatum]
    memory_candidates: list[MemoryCandidateDatum]
    request_id: str
    model_id: str
    component_version: str
    duration_ms: int
    data_retention_mode: Literal["none"]
    raw_output: dict[str, Any]


class BedrockStructuringClient(Protocol):
    def verify_zdr_policy(self) -> bool: ...

    def structure_document(
        self, request: BedrockStructuringRequest
    ) -> BedrockStructuringResult: ...


# ---------------------------------------------------------------------------
# Pure AWS Textract & Bedrock payload converters (vendor shapes stay here)
# ---------------------------------------------------------------------------


def _polygon_from_textract_geometry(
    geometry: dict[str, Any],
) -> tuple[tuple[float, float], ...]:
    polygon = geometry.get("Polygon")
    if isinstance(polygon, list) and len(polygon) == 4:
        pts: list[tuple[float, float]] = []
        for point in polygon:
            if not isinstance(point, dict):
                raise ExtractionValidationError("invalid_schema_output")
            x = float(point["X"])
            y = float(point["Y"])
            if not (math.isfinite(x) and math.isfinite(y)):
                raise ExtractionValidationError("invalid_schema_output")
            pts.append((min(max(x, 0.0), 1.0), min(max(y, 0.0), 1.0)))
        return tuple(pts)

    bbox = geometry.get("BoundingBox")
    if isinstance(bbox, dict):
        left = min(max(float(bbox["Left"]), 0.0), 1.0)
        top = min(max(float(bbox["Top"]), 0.0), 1.0)
        right = min(max(left + float(bbox["Width"]), 0.0), 1.0)
        bottom = min(max(top + float(bbox["Height"]), 0.0), 1.0)
        return ((left, top), (right, top), (right, bottom), (left, bottom))

    raise ExtractionValidationError("invalid_schema_output")


def convert_textract_blocks_to_layout(
    blocks_by_part: list[tuple[DocumentPart, list[dict[str, Any]]]],
) -> SourceLayout:
    """Convert raw AWS Textract Blocks into the provider-neutral SourceLayout.

    Blank pages stay addressable as empty SourcePage entries so later pages never shift
    logical_page numbering.
    """

    source_pages: list[SourcePage] = []
    logical_page = 0
    for part, blocks in blocks_by_part:
        part_id = part.part_id or f"part-{part.ordinal}"
        by_page: dict[int, list[dict[str, Any]]] = {}
        page_numbers: set[int] = set()
        for block in blocks:
            block_type = block.get("BlockType")
            if block_type == "PAGE":
                page_num = int(block.get("Page", 1))
                if page_num >= 1:
                    page_numbers.add(page_num)
            elif block_type == "WORD":
                page_num = int(block.get("Page", 1))
                if page_num >= 1:
                    page_numbers.add(page_num)
                    by_page.setdefault(page_num, []).append(block)

        max_page = max(page_numbers, default=1)
        for page_num in range(1, max_page + 1):
            logical_page += 1
            page_words = by_page.get(page_num, [])
            if not page_words:
                source_pages.append(
                    SourcePage(
                        part_id=part_id,
                        part_ordinal=part.ordinal,
                        logical_page=logical_page,
                        text="",
                        words=(),
                    )
                )
                continue

            page_text = ""
            words: list[SourceWord] = []
            previous_top: float | None = None
            for block in page_words:
                block_id = str(block.get("Id", "")).strip()
                token_text = str(block.get("Text", ""))
                geometry = block.get("Geometry")
                if not block_id or not token_text or not isinstance(geometry, dict):
                    raise ExtractionValidationError("invalid_schema_output")
                polygon = _polygon_from_textract_geometry(geometry)
                top = min(point[1] for point in polygon)
                if page_text:
                    page_text += (
                        "\n"
                        if previous_top is not None and abs(top - previous_top) > 0.012
                        else " "
                    )
                start = len(page_text)
                page_text += token_text
                words.append(
                    SourceWord(
                        id=block_id,
                        start=start,
                        end=len(page_text),
                        polygon=polygon,
                    )
                )
                previous_top = top
            source_pages.append(
                SourcePage(
                    part_id=part_id,
                    part_ordinal=part.ordinal,
                    logical_page=logical_page,
                    text=page_text,
                    words=tuple(words),
                )
            )

    return SourceLayout(processing_method="textract_ocr", pages=tuple(source_pages))


def build_bedrock_structuring_payload(request: BedrockStructuringRequest) -> dict[str, Any]:
    """Build the Mistral Large 3 payload containing ONLY normalized layout and schema rules."""

    if request.data_retention_mode != DATA_RETENTION_MODE_NONE:
        raise ProviderConfigurationError("Bedrock invocation requires data_retention_mode='none'.")

    serialized_pages = [
        {
            "part_id": page.part_id,
            "part_ordinal": page.part_ordinal,
            "logical_page": page.logical_page,
            "text": page.text,
            "words": [
                {
                    "id": word.id,
                    "start": word.start,
                    "end": word.end,
                    "polygon": [[x, y] for x, y in word.polygon],
                }
                for word in page.words
            ],
        }
        for page in request.layout.pages
    ]
    return {
        "schema_version": request.schema_version,
        "data_retention_mode": request.data_retention_mode,
        "processing_method": request.layout.processing_method,
        "instructions": (
            "Extract only literal facts from the provided English lab report or prescription. "
            "Respond strictly with JSON conforming to output_schema. "
            "Classify output into patient_evidence, document_metadata_candidates, "
            "metric_observations, and memory_candidates. Cite exact source word/block IDs, "
            "spans, and bounding polygons for every item. Never infer or diagnose conditions "
            "from medications, lab values, ranges, flags, symptoms, or general medical knowledge."
        ),
        "output_schema": BEDROCK_OUTPUT_JSON_SCHEMA,
        "pages": serialized_pages,
    }


def _require_str(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ExtractionValidationError("invalid_schema_output")
    return value


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ExtractionValidationError("invalid_schema_output")
    return value


def _require_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ExtractionValidationError("invalid_schema_output")
    return value


def _require_float(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExtractionValidationError("invalid_schema_output")
    result = float(value)
    if not math.isfinite(result):
        raise ExtractionValidationError("invalid_schema_output")
    return result


def _require_dict(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ExtractionValidationError("invalid_schema_output")
    return dict(value)


def _optional_dict(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    return _require_dict(value)


def _require_list(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise ExtractionValidationError("invalid_schema_output")
    return value


def _optional_str_list(value: Any) -> list[str] | None:
    if value is None:
        return None
    items = _require_list(value)
    return [_require_str(item) for item in items]


def _parse_source_reference(raw: Any) -> SourceReferenceData:
    if not isinstance(raw, dict):
        raise ExtractionValidationError("invalid_schema_output")
    try:
        part_ordinal = _require_int(raw["part_ordinal"])
        logical_page = _require_int(raw["logical_page"])
        text_span = _require_str(raw["text_span"])
        polygon_raw = _require_list(raw["bounding_polygon"])
        polygon = [
            [_require_float(point[0]), _require_float(point[1])]
            for point in polygon_raw
            if isinstance(point, list) and len(point) == 2
        ]
        if len(polygon) != len(polygon_raw):
            raise ExtractionValidationError("invalid_schema_output")
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise ExtractionValidationError("invalid_schema_output") from exc

    return SourceReferenceData(
        part_id=_optional_str(raw.get("part_id")),
        part_ordinal=part_ordinal,
        logical_page=logical_page,
        text_span=text_span,
        bounding_polygon=polygon,
        native_word_ids=_optional_str_list(raw.get("native_word_ids")),
        textract_block_ids=_optional_str_list(raw.get("textract_block_ids")),
    )


def _parse_optional_iso_date(value: Any) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ExtractionValidationError("invalid_schema_output")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ExtractionValidationError("invalid_schema_output") from exc


def parse_bedrock_structured_response(
    payload: dict[str, Any],
    *,
    request_id: str,
    model_id: str,
    duration_ms: int,
    data_retention_mode: Literal["none"] = DATA_RETENTION_MODE_NONE,
    component_version: str = EXTRACTION_SCHEMA_VERSION,
) -> BedrockStructuringResult:
    """Parse schema-constrained Mistral JSON output into provider-neutral dataclasses."""

    if not isinstance(payload, dict):
        raise ExtractionValidationError("invalid_schema_output")

    document_type = _require_str(payload.get("document_type"))
    detected_language = _require_str(payload.get("language"))

    try:
        raw_patients = _require_list(payload.get("patient_evidence", []))
        raw_metadata = _require_list(payload.get("document_metadata_candidates", []))
        raw_observations = _require_list(payload.get("metric_observations", []))
        raw_memory = _require_list(payload.get("memory_candidates", []))

        patients = [
            PatientEvidenceDatum(
                extracted_name=_require_str(_require_dict(item)["extracted_name"]),
                normalized_name="",
                confidence=_require_float(item["confidence"]),
                source_references=[
                    _parse_source_reference(ref) for ref in _require_list(item["source_references"])
                ],
                date_of_birth=_parse_optional_iso_date(item.get("date_of_birth")),
                patient_identifier=_optional_str(item.get("patient_identifier")),
            )
            for item in raw_patients
        ]
        metadata = [
            DocumentMetadataDatum(
                metadata_type=_require_str(_require_dict(item)["metadata_type"]),
                value=_require_dict(item["value"]),
                confidence=_require_float(item["confidence"]),
                source_references=[
                    _parse_source_reference(ref) for ref in _require_list(item["source_references"])
                ],
            )
            for item in raw_metadata
        ]
        observations = [
            MetricObservationDatum(
                metric_identity=_require_str(_require_dict(item)["metric_identity"]),
                label=_require_str(item["label"]),
                original_value=_require_dict(item["original_value"]),
                original_unit=_optional_str(item.get("original_unit")),
                normalized_value=_optional_dict(item.get("normalized_value")),
                normalized_unit=_optional_str(item.get("normalized_unit")),
                reference_range=_optional_dict(item.get("reference_range")),
                flag=_optional_str(item.get("flag")),
                observed_on=_parse_optional_iso_date(item.get("observed_on")),
                body_system=_optional_str(item.get("body_system")),
                confidence=_require_float(item["confidence"]),
                source_references=[
                    _parse_source_reference(ref) for ref in _require_list(item["source_references"])
                ],
            )
            for item in raw_observations
        ]
        memory = [
            MemoryCandidateDatum(
                subtype=_require_str(_require_dict(item)["subtype"]),
                label=_require_str(item["label"]),
                value=_require_dict(item["value"]),
                confidence=_require_float(item["confidence"]),
                source_references=[
                    _parse_source_reference(ref) for ref in _require_list(item["source_references"])
                ],
                exact_condition_text=_optional_str(item.get("exact_condition_text")),
            )
            for item in raw_memory
        ]
    except ExtractionValidationError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise ExtractionValidationError("invalid_schema_output") from exc

    return BedrockStructuringResult(
        document_type=document_type.strip().casefold(),
        detected_language=detected_language.strip().casefold(),
        patient_evidence=patients,
        metadata_candidates=metadata,
        observations=observations,
        memory_candidates=memory,
        request_id=request_id,
        model_id=model_id,
        component_version=component_version,
        duration_ms=duration_ms,
        data_retention_mode=data_retention_mode,
        raw_output=payload,
    )


# ---------------------------------------------------------------------------
# Live AWS adapters (Mumbai ap-south-1 only; boto3 imported lazily at runtime)
# ---------------------------------------------------------------------------


def _classify_aws_error(exc: Exception) -> ExtractionValidationError:
    name = type(exc).__name__.lower()
    message = str(exc).lower()
    combined = f"{name} {message}"
    if any(
        token in combined
        for token in (
            "internalserver",
            "serviceunavailable",
            "badgateway",
            "gatewaytimeout",
            "500",
            "502",
            "503",
            "504",
        )
    ):
        return ProviderTransientError("provider_5xx")
    if any(
        token in combined
        for token in (
            "throttl",
            "429",
            "toomanyrequests",
            "slowdown",
            "provisionedthroughputexceeded",
            "limitexceeded",
        )
    ):
        return ProviderTransientError("provider_throttled")
    if any(
        token in combined
        for token in (
            "timeout",
            "timed out",
            "requesttimeout",
            "connecttimeout",
            "readtimeout",
            "endpointconnectionerror",
            "connectionclosederror",
            "connectionreseterror",
            "brokenpipeerror",
            "newconnectionerror",
        )
    ):
        return ProviderTransientError("provider_timeout")
    return ExtractionValidationError("extraction_failed")


class AwsTextractOcrClient:
    """Amazon Textract adapter pinned to ap-south-1 with KMS-encrypted staging & OutputConfig."""

    component_version = "aws-textract-analyze-document-v1"

    def __init__(self, config: ProductionProviderConfig) -> None:
        if config.aws_region != REQUIRED_PRODUCTION_REGION:
            raise ProviderConfigurationError("AwsTextractOcrClient is restricted to ap-south-1.")
        self._config = config

    def extract_layout(
        self,
        *,
        parts: tuple[DocumentPart, ...],
        input_composition: str,
    ) -> TextractOcrResult:
        started = time.monotonic()
        try:
            import boto3  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ProviderConfigurationError(
                "boto3 is required for live AWS Textract invocations."
            ) from exc

        s3 = boto3.client("s3", region_name=self._config.aws_region)
        textract = boto3.client("textract", region_name=self._config.aws_region)
        staging_keys: list[str] = []
        output_prefixes: list[str] = []
        request_ids: list[str] = []
        blocks_by_part: list[tuple[DocumentPart, list[dict[str, Any]]]] = []

        try:
            if input_composition == "single_pdf":
                part = parts[0]
                input_key = f"textract-input/{uuid4().hex}.pdf"
                output_prefix = f"textract-output/{uuid4().hex}"
                s3.put_object(
                    Bucket=self._config.aws_textract_staging_bucket,
                    Key=input_key,
                    Body=part.file_bytes,
                    ServerSideEncryption="aws:kms",
                    SSEKMSKeyId=self._config.aws_kms_key_arn,
                )
                staging_keys.append(input_key)
                output_prefixes.append(output_prefix)
                start_resp = textract.start_document_analysis(
                    DocumentLocation={
                        "S3Object": {
                            "Bucket": self._config.aws_textract_staging_bucket,
                            "Name": input_key,
                        }
                    },
                    FeatureTypes=["LAYOUT", "TABLES", "FORMS"],
                    KMSKeyId=self._config.aws_kms_key_arn,
                    NotificationChannel={
                        "SNSTopicArn": self._config.aws_textract_sns_topic_arn,
                        "RoleArn": self._config.aws_textract_role_arn,
                    },
                    OutputConfig={
                        "S3Bucket": self._config.aws_textract_output_bucket,
                        "S3Prefix": output_prefix,
                    },
                )
                job_id = str(start_resp["JobId"])
                request_ids.append(
                    str(start_resp.get("ResponseMetadata", {}).get("RequestId", job_id))
                )
                blocks: list[dict[str, Any]] = []
                next_token: str | None = None
                deadline = time.monotonic() + self._config.textract_max_wait_seconds
                while True:
                    if time.monotonic() > deadline:
                        raise ProviderTransientError("provider_timeout")
                    kwargs: dict[str, Any] = {"JobId": job_id}
                    if next_token:
                        kwargs["NextToken"] = next_token
                    page_resp = textract.get_document_analysis(**kwargs)
                    status = page_resp.get("JobStatus")
                    if status == "IN_PROGRESS":
                        if time.monotonic() > deadline:
                            raise ProviderTransientError("provider_timeout")
                        time.sleep(0.5)
                        continue
                    if status == "FAILED":
                        raise ProviderTransientError("provider_5xx")
                    if status != "SUCCEEDED":
                        raise ExtractionValidationError("extraction_failed")
                    blocks.extend(page_resp.get("Blocks", []))
                    next_token = page_resp.get("NextToken")
                    if not next_token:
                        break
                blocks_by_part.append((part, blocks))
            else:
                for part in parts:
                    resp = textract.analyze_document(
                        Document={"Bytes": part.file_bytes},
                        FeatureTypes=["LAYOUT", "TABLES", "FORMS"],
                    )
                    request_ids.append(
                        str(resp.get("ResponseMetadata", {}).get("RequestId", uuid4().hex))
                    )
                    blocks_by_part.append((part, list(resp.get("Blocks", []))))

            layout = convert_textract_blocks_to_layout(blocks_by_part)
            duration_ms = int((time.monotonic() - started) * 1000)
            return TextractOcrResult(
                layout=layout,
                request_ids=tuple(request_ids),
                component_version=self.component_version,
                duration_ms=duration_ms,
                staging_keys=tuple(staging_keys),
                output_prefixes=tuple(output_prefixes),
                staging_cleaned_up=False,
            )
        except ExtractionValidationError:
            self.cleanup_staging(
                staging_keys=tuple(staging_keys),
                output_prefixes=tuple(output_prefixes),
            )
            raise
        except Exception as exc:  # noqa: BLE001
            self.cleanup_staging(
                staging_keys=tuple(staging_keys),
                output_prefixes=tuple(output_prefixes),
            )
            raise _classify_aws_error(exc) from exc

    def cleanup_staging(
        self,
        *,
        staging_keys: tuple[str, ...],
        output_prefixes: tuple[str, ...] = (),
    ) -> None:
        if not staging_keys and not output_prefixes:
            return
        try:
            import boto3
        except ImportError:
            return
        s3 = boto3.client("s3", region_name=self._config.aws_region)
        for key in staging_keys:
            try:
                s3.delete_object(Bucket=self._config.aws_textract_staging_bucket, Key=key)
            except Exception:  # noqa: BLE001
                continue
        for prefix in output_prefixes:
            try:
                continuation_token: str | None = None
                while True:
                    list_kwargs: dict[str, Any] = {
                        "Bucket": self._config.aws_textract_output_bucket,
                        "Prefix": prefix,
                    }
                    if continuation_token:
                        list_kwargs["ContinuationToken"] = continuation_token
                    listed = s3.list_objects_v2(**list_kwargs)
                    for item in listed.get("Contents", []):
                        obj_key = item.get("Key")
                        if obj_key:
                            try:
                                s3.delete_object(
                                    Bucket=self._config.aws_textract_output_bucket,
                                    Key=str(obj_key),
                                )
                            except Exception:  # noqa: BLE001
                                continue
                    if not listed.get("IsTruncated"):
                        break
                    continuation_token = listed.get("NextContinuationToken")
            except Exception:  # noqa: BLE001
                continue


class AwsBedrockStructuringClient:
    """Amazon Bedrock Mistral Large 3 adapter pinned to ap-south-1 with ZDR enforcement."""

    component_version = f"aws-bedrock:{REQUIRED_BEDROCK_MODEL_ID}"

    def __init__(self, config: ProductionProviderConfig) -> None:
        if config.aws_region != REQUIRED_PRODUCTION_REGION:
            raise ProviderConfigurationError(
                "AwsBedrockStructuringClient is restricted to ap-south-1."
            )
        if config.bedrock_model_id != REQUIRED_BEDROCK_MODEL_ID:
            raise ProviderConfigurationError(
                f"AwsBedrockStructuringClient requires '{REQUIRED_BEDROCK_MODEL_ID}'."
            )
        self._config = config

    def verify_zdr_policy(self) -> bool:
        return (
            self._config.bedrock_zdr_verified
            and self._config.data_retention_mode == DATA_RETENTION_MODE_NONE
            and self._config.aws_region == REQUIRED_PRODUCTION_REGION
            and self._config.bedrock_model_id == REQUIRED_BEDROCK_MODEL_ID
        )

    def structure_document(self, request: BedrockStructuringRequest) -> BedrockStructuringResult:
        if not self.verify_zdr_policy():
            raise ProviderConfigurationError("Bedrock ZDR preflight failed.")
        started = time.monotonic()
        payload = build_bedrock_structuring_payload(request)
        try:
            import boto3
        except ImportError as exc:
            raise ProviderConfigurationError(
                "boto3 is required for live Amazon Bedrock invocations."
            ) from exc

        client = boto3.client("bedrock-runtime", region_name=self._config.aws_region)
        try:
            response = client.converse(
                modelId=self._config.bedrock_model_id,
                messages=[{"role": "user", "content": [{"text": json.dumps(payload)}]}],
                inferenceConfig={"temperature": 0.0, "maxTokens": 4096},
                additionalModelRequestFields={"data_retention_mode": DATA_RETENTION_MODE_NONE},
            )
            request_id = str(response.get("ResponseMetadata", {}).get("RequestId", uuid4().hex))
            text_blocks = response["output"]["message"]["content"]
            raw_text = "".join(
                str(block.get("text", "")) for block in text_blocks if isinstance(block, dict)
            )
            parsed = json.loads(raw_text)
        except ExtractionValidationError:
            raise
        except json.JSONDecodeError as exc:
            raise ExtractionValidationError("invalid_schema_output") from exc
        except Exception as exc:  # noqa: BLE001
            raise _classify_aws_error(exc) from exc

        duration_ms = int((time.monotonic() - started) * 1000)
        return parse_bedrock_structured_response(
            parsed,
            request_id=request_id,
            model_id=self._config.bedrock_model_id,
            duration_ms=duration_ms,
            data_retention_mode=DATA_RETENTION_MODE_NONE,
            component_version=self.component_version,
        )


# ---------------------------------------------------------------------------
# Content-free observability & telemetry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExtractionTelemetryEvent:
    provider: str
    processing_method: str | None
    routing_reason: str | None
    input_composition: str | None
    document_family: str | None
    status: str
    failure_code: str | None
    retry_class: Literal["none", "transient", "terminal"]
    page_count: int
    patient_evidence_count: int
    metadata_candidate_count: int
    observation_count: int
    memory_candidate_count: int
    duration_ms: int
    request_ids: tuple[str, ...]
    config_hash: str
    component_versions: dict[str, str]
    attempt_id: str | None = None
    ingestion_id: str | None = None

    def to_safe_dict(self) -> dict[str, Any]:
        """Return strictly allowlisted operational fields with zero PHI or document content."""

        safe_failure = self.failure_code if self.failure_code in SAFE_FAILURE_CODES else None
        return {
            "attempt_id": self.attempt_id,
            "ingestion_id": self.ingestion_id,
            "provider": self.provider,
            "processing_method": self.processing_method,
            "routing_reason": self.routing_reason,
            "input_composition": self.input_composition,
            "document_family": self.document_family,
            "status": self.status,
            "failure_code": safe_failure,
            "retry_class": self.retry_class,
            "page_count": self.page_count,
            "normalized_item_counts": {
                "patient_evidence": self.patient_evidence_count,
                "document_metadata_candidate": self.metadata_candidate_count,
                "metric_observation": self.observation_count,
                "memory_candidate": self.memory_candidate_count,
            },
            "duration_ms": self.duration_ms,
            "request_ids": list(self.request_ids),
            "config_hash": self.config_hash,
            "component_versions": dict(self.component_versions),
        }


def emit_extraction_telemetry(
    event: ExtractionTelemetryEvent,
    *,
    sink: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    payload = event.to_safe_dict()
    if sink is not None:
        sink(payload)
    logger.info("extraction_attempt_telemetry %s", json.dumps(payload, sort_keys=True))
    return payload


# ---------------------------------------------------------------------------
# ProductionExtractor
# ---------------------------------------------------------------------------


class ProductionExtractor(Extractor):
    """Mumbai-resident production extraction pipeline."""

    provider_name = "production"

    def __init__(
        self,
        *,
        config: ProductionProviderConfig,
        textract_client: TextractOcrClient,
        bedrock_client: BedrockStructuringClient,
        telemetry_sink: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        if config.aws_region != REQUIRED_PRODUCTION_REGION:
            raise ProviderConfigurationError(
                f"ProductionExtractor requires '{REQUIRED_PRODUCTION_REGION}'."
            )
        if config.bedrock_model_id != REQUIRED_BEDROCK_MODEL_ID:
            raise ProviderConfigurationError(
                f"ProductionExtractor requires '{REQUIRED_BEDROCK_MODEL_ID}'."
            )
        if not config.bedrock_zdr_verified or not bedrock_client.verify_zdr_policy():
            raise ProviderConfigurationError(
                "Bedrock zero-data-retention (data_retention_mode: none) preflight failed."
            )
        self._config = config
        self._textract_client = textract_client
        self._bedrock_client = bedrock_client
        self._telemetry_sink = telemetry_sink
        self.last_attempt_provenance: dict[str, Any] = {}

    @property
    def config(self) -> ProductionProviderConfig:
        return self._config

    def emit_failure_telemetry(
        self,
        *,
        attempt_id: str | None,
        ingestion_id: str | None,
        failure_code: str,
        processing_method: str | None = None,
        routing_reason: str | None = None,
        provider_components: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Emit a content-free failed telemetry event for post-pipeline validation/commit errors."""

        components = provider_components or {}
        retry_class: Literal["none", "transient", "terminal"] = (
            "transient" if is_retryable_failure_code(failure_code) else "terminal"
        )
        return emit_extraction_telemetry(
            ExtractionTelemetryEvent(
                attempt_id=attempt_id,
                ingestion_id=ingestion_id,
                provider=self.provider_name,
                processing_method=processing_method,
                routing_reason=routing_reason,
                input_composition=components.get("input_composition"),
                document_family=None,
                status="failed",
                failure_code=failure_code,
                retry_class=retry_class,
                page_count=int(components.get("page_count", 0)),
                patient_evidence_count=0,
                metadata_candidate_count=0,
                observation_count=0,
                memory_candidate_count=0,
                duration_ms=int(components.get("timings_ms", {}).get("total_ms", 0)),
                request_ids=tuple(components.get("request_ids", ())),
                config_hash=self._config.config_hash,
                component_versions=dict(components.get("component_versions", {})),
            ),
            sink=self._telemetry_sink,
        )

    def run_pipeline(
        self,
        *,
        parts: tuple[DocumentPart, ...],
        source_channel: str | None = None,
        attempt_id: str | None = None,
        ingestion_id: str | None = None,
    ) -> tuple[DocumentExtraction, SourceLayout, dict[str, Any]]:
        """Execute native-gate -> OCR (if needed) -> Bedrock structuring and return provenance."""

        if not self._bedrock_client.verify_zdr_policy():
            raise ProviderConfigurationError(
                "Bedrock zero-data-retention (data_retention_mode: none) preflight failed."
            )

        started = time.monotonic()
        decision: RoutingDecision | None = None
        ocr_result: TextractOcrResult | None = None
        request_ids: list[str] = []
        component_versions: dict[str, str] = {
            "pdfplumber": str(getattr(pdfplumber, "__version__", "unknown")),
            "normalizer": EXTRACTION_SCHEMA_VERSION,
        }
        timings_ms: dict[str, int] = {}

        self.last_attempt_provenance = {}
        try:
            gate_started = time.monotonic()
            decision = evaluate_native_pdf_gate(parts, source_channel=source_channel)
            timings_ms["native_gate_ms"] = int((time.monotonic() - gate_started) * 1000)

            if decision.processing_method == "native_text":
                assert decision.layout is not None
                layout = decision.layout
            else:
                ocr_result = self._textract_client.extract_layout(
                    parts=parts,
                    input_composition=decision.input_composition,
                )
                layout = ocr_result.layout
                request_ids.extend(ocr_result.request_ids)
                component_versions["textract"] = ocr_result.component_version
                timings_ms["textract_ms"] = ocr_result.duration_ms

            bedrock_request = BedrockStructuringRequest(
                layout=layout,
                schema_version=self._config.schema_version,
                data_retention_mode=DATA_RETENTION_MODE_NONE,
            )
            structured = self._bedrock_client.structure_document(bedrock_request)
            request_ids.append(structured.request_id)
            component_versions["bedrock"] = structured.component_version
            timings_ms["bedrock_ms"] = structured.duration_ms

            if structured.data_retention_mode != DATA_RETENTION_MODE_NONE:
                raise ProviderConfigurationError(
                    "Bedrock response did not confirm data_retention_mode='none'."
                )
            if structured.model_id != REQUIRED_BEDROCK_MODEL_ID:
                raise ProviderConfigurationError(
                    f"Bedrock model mismatch: expected '{REQUIRED_BEDROCK_MODEL_ID}'."
                )

            if structured.detected_language not in SUPPORTED_V1_LANGUAGES:
                raise ExtractionValidationError("unsupported_language")
            if structured.document_type not in SUPPORTED_V1_DOCUMENT_TYPES:
                raise ExtractionValidationError("unsupported_document_type")

            total_ms = int((time.monotonic() - started) * 1000)
            timings_ms["total_ms"] = total_ms
            provider_components: dict[str, Any] = {
                "extractor": self.provider_name,
                "aws_region": self._config.aws_region,
                "bedrock_model_id": self._config.bedrock_model_id,
                "data_retention_mode": DATA_RETENTION_MODE_NONE,
                "input_composition": decision.input_composition,
                "page_count": len(layout.pages),
                "component_versions": component_versions,
                "request_ids": request_ids,
                "config_hash": self._config.config_hash,
                "timings_ms": timings_ms,
            }
            self.last_attempt_provenance = {
                "processing_method": decision.processing_method,
                "routing_reason": decision.routing_reason,
                "provider_components": provider_components,
            }

            extraction = DocumentExtraction(
                document_type=structured.document_type,
                raw_output={
                    "document_type": structured.document_type,
                    "language": structured.detected_language,
                    "bedrock_request_id": structured.request_id,
                    "bedrock_output": structured.raw_output,
                    "component_provenance": provider_components,
                },
                processing_method=decision.processing_method,
                routing_reason=decision.routing_reason,
                patient_evidence=structured.patient_evidence,
                metadata_candidates=structured.metadata_candidates,
                observations=structured.observations,
                memory_candidates=structured.memory_candidates,
            )

            emit_extraction_telemetry(
                ExtractionTelemetryEvent(
                    attempt_id=attempt_id,
                    ingestion_id=ingestion_id,
                    provider=self.provider_name,
                    processing_method=decision.processing_method,
                    routing_reason=decision.routing_reason,
                    input_composition=decision.input_composition,
                    document_family=structured.document_type,
                    status="staged",
                    failure_code=None,
                    retry_class="none",
                    page_count=len(layout.pages),
                    patient_evidence_count=len(structured.patient_evidence),
                    metadata_candidate_count=len(structured.metadata_candidates),
                    observation_count=len(structured.observations),
                    memory_candidate_count=len(structured.memory_candidates),
                    duration_ms=total_ms,
                    request_ids=tuple(request_ids),
                    config_hash=self._config.config_hash,
                    component_versions=component_versions,
                ),
                sink=self._telemetry_sink,
            )
            return extraction, layout, provider_components
        except Exception as exc:
            total_ms = int((time.monotonic() - started) * 1000)
            timings_ms["total_ms"] = total_ms
            failure_components: dict[str, Any] = {
                "extractor": self.provider_name,
                "aws_region": self._config.aws_region,
                "bedrock_model_id": self._config.bedrock_model_id,
                "data_retention_mode": DATA_RETENTION_MODE_NONE,
                "input_composition": decision.input_composition if decision else None,
                "page_count": decision.page_count if decision else 0,
                "component_versions": component_versions,
                "request_ids": request_ids,
                "config_hash": self._config.config_hash,
                "timings_ms": timings_ms,
            }
            self.last_attempt_provenance = {
                "processing_method": decision.processing_method if decision else None,
                "routing_reason": decision.routing_reason if decision else None,
                "provider_components": failure_components,
            }
            failure_code = (
                exc.code if isinstance(exc, ExtractionValidationError) else "extraction_failed"
            )
            retry_class: Literal["none", "transient", "terminal"] = (
                "transient" if is_retryable_failure_code(failure_code) else "terminal"
            )
            emit_extraction_telemetry(
                ExtractionTelemetryEvent(
                    attempt_id=attempt_id,
                    ingestion_id=ingestion_id,
                    provider=self.provider_name,
                    processing_method=decision.processing_method if decision else None,
                    routing_reason=decision.routing_reason if decision else None,
                    input_composition=decision.input_composition if decision else None,
                    document_family=None,
                    status="failed",
                    failure_code=failure_code,
                    retry_class=retry_class,
                    page_count=decision.page_count if decision else 0,
                    patient_evidence_count=0,
                    metadata_candidate_count=0,
                    observation_count=0,
                    memory_candidate_count=0,
                    duration_ms=total_ms,
                    request_ids=tuple(request_ids),
                    config_hash=self._config.config_hash,
                    component_versions=component_versions,
                ),
                sink=self._telemetry_sink,
            )
            raise
        finally:
            if ocr_result is not None and (ocr_result.staging_keys or ocr_result.output_prefixes):
                self._textract_client.cleanup_staging(
                    staging_keys=ocr_result.staging_keys,
                    output_prefixes=ocr_result.output_prefixes,
                )

    def extract_logical_document(
        self,
        *,
        parts: tuple[DocumentPart, ...],
    ) -> DocumentExtraction:
        extraction, _, _ = self.run_pipeline(parts=parts)
        return extraction

    def extract_with_layout(
        self,
        *,
        parts: tuple[DocumentPart, ...],
        layout: SourceLayout,
    ) -> DocumentExtraction:
        del layout
        extraction, _, _ = self.run_pipeline(parts=parts)
        return extraction


def build_production_extractor(
    config: ProductionProviderConfig,
    *,
    textract_client: TextractOcrClient | None = None,
    bedrock_client: BedrockStructuringClient | None = None,
    telemetry_sink: Callable[[dict[str, Any]], None] | None = None,
) -> ProductionExtractor:
    return ProductionExtractor(
        config=config,
        textract_client=textract_client or AwsTextractOcrClient(config),
        bedrock_client=bedrock_client or AwsBedrockStructuringClient(config),
        telemetry_sink=telemetry_sink,
    )
