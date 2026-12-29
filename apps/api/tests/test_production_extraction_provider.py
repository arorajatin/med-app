"""Contract, routing, trust-class, observability, and evaluation-corpus tests for production extraction."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from document_fixtures import image_bytes, pdf_bytes
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app import models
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
from app.ai.native_pdf_gate import evaluate_native_pdf_gate
from app.ai.production_provider import (
    BEDROCK_OUTPUT_JSON_SCHEMA,
    DATA_RETENTION_MODE_NONE,
    BedrockStructuringRequest,
    BedrockStructuringResult,
    ProductionExtractor,
    ProductionProviderConfig,
    ProviderConfigurationError,
    ProviderTransientError,
    TextractOcrResult,
    _classify_aws_error,
    build_bedrock_structuring_payload,
    convert_textract_blocks_to_layout,
    is_retryable_failure_code,
    parse_bedrock_structured_response,
    validate_production_extraction_config,
)
from app.ai.source_layout import ExtractionValidationError, reference_for_span
from app.api.deps import build_extractor, get_extractor
from app.config import REQUIRED_BEDROCK_MODEL_ID, REQUIRED_PRODUCTION_REGION, Settings
from app.database import Base
from app.services.drive import delete_ingestion
from app.services.extraction import create_extraction_job, run_extraction_job
from app.storage import LocalPrivateStorage, build_source_part_object_key

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
CORPUS_PATH = FIXTURES_DIR / "evaluation_corpus.json"


# ---------------------------------------------------------------------------
# Helpers for multi-page, blank-page, raster, and out-of-bounds PDF fixtures
# ---------------------------------------------------------------------------


def _multi_page_pdf(
    page_texts: list[str],
    *,
    media_box: str = "0 0 612 792",
    raster_pages: set[int] | None = None,
) -> bytes:
    """Build a valid multi-page PDF with optional blank pages and large raster images."""

    raster_pages = raster_pages or set()
    objects: list[bytes] = []
    # 1: Catalog, 2: Pages, 3: Helvetica font, 4: optional 1x1 Image XObject
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(b"")  # placeholder for /Pages
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    img_data = b"\xff\x00\x00"
    objects.append(
        f"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceRGB "
        f"/BitsPerComponent 8 /Length {len(img_data)} >>\nstream\n".encode()
        + img_data
        + b"\nendstream"
    )

    page_obj_nums: list[int] = []
    for idx, text in enumerate(page_texts):
        parts: list[bytes] = []
        if idx in raster_pages:
            # Draw 500x700 image on 612x792 page (~72% coverage >= 50% threshold)
            parts.append(b"q 500 0 0 700 40 40 cm /Im0 Do Q")
        if text.strip():
            escaped_lines = [
                line.encode("latin-1")
                .replace(b"\\", b"\\\\")
                .replace(b"(", b"\\(")
                .replace(b")", b"\\)")
                for line in text.splitlines()
                if line.strip()
            ]
            parts.append(
                b"BT /F1 12 Tf 16 TL 40 700 Td "
                + b" T* ".join(b"(" + line + b") Tj" for line in escaped_lines)
                + b" ET"
            )
        stream = b"\n".join(parts)
        content_obj_num = len(objects) + 1
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
        page_obj_num = len(objects) + 1
        page_obj_nums.append(page_obj_num)
        xobj_entry = b" /XObject << /Im0 4 0 R >>" if idx in raster_pages else b""
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [{media_box}] "
            f"/Resources << /Font << /F1 3 0 R >>".encode()
            + xobj_entry
            + f" >> /Contents {content_obj_num} 0 R >>".encode()
        )

    kids = b" ".join(f"{num} 0 R".encode() for num in page_obj_nums)
    objects[1] = f"<< /Type /Pages /Kids [{kids.decode()}] /Count {len(page_obj_nums)} >>".encode()

    result = b"%PDF-1.4\n"
    offsets = [0]
    for index, item in enumerate(objects, 1):
        offsets.append(len(result))
        result += f"{index} 0 obj\n".encode() + item + b"\nendobj\n"
    xref = len(result)
    result += f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode()
    result += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets[1:])
    result += (
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return result


def _valid_production_settings_kwargs(**overrides: object) -> dict[str, object]:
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
        "aws_region": REQUIRED_PRODUCTION_REGION,
        "bedrock_model_id": REQUIRED_BEDROCK_MODEL_ID,
        "bedrock_zdr_verified": True,
        "aws_kms_key_arn": "arn:aws:kms:ap-south-1:123456789012:key/abc-123",
        "aws_textract_staging_bucket": "med-app-textract-staging-mumbai",
        "aws_textract_output_bucket": "med-app-textract-output-mumbai",
        "aws_textract_sns_topic_arn": "arn:aws:sns:ap-south-1:123456789012:textract-done",
        "aws_textract_sqs_queue_arn": "arn:aws:sqs:ap-south-1:123456789012:textract-queue",
        "aws_textract_role_arn": "arn:aws:iam::123456789012:role/textract-sns-publish",
        "extraction_queue_backend": "sqs",
        "extraction_run_inline": False,
        "aws_extraction_sqs_queue_url": "https://sqs.ap-south-1.amazonaws.com/123456789012/med-app-extraction-dispatch",
        "aws_extraction_dlq_url": "https://sqs.ap-south-1.amazonaws.com/123456789012/med-app-extraction-dlq",
        "aws_extraction_callback_sqs_queue_url": "https://sqs.ap-south-1.amazonaws.com/123456789012/med-app-textract-callback",
    }
    base.update(overrides)
    return base


def _valid_provider_config() -> ProductionProviderConfig:
    return validate_production_extraction_config(Settings(**_valid_production_settings_kwargs()))


def _textract_layout_from_pages(
    parts: tuple[DocumentPart, ...],
    page_texts: list[str],
) -> SourceLayout:
    blocks_by_part: list[tuple[DocumentPart, list[dict[str, Any]]]] = []
    if len(parts) == 1:
        blocks: list[dict[str, Any]] = []
        for page_num, text in enumerate(page_texts, start=1):
            for line_idx, line in enumerate(text.splitlines()):
                for word_idx, token in enumerate(line.split()):
                    left = min(0.05 + word_idx * 0.08, 0.85)
                    top = min(0.05 + line_idx * 0.06, 0.90)
                    blocks.append(
                        {
                            "BlockType": "WORD",
                            "Id": f"tx-{page_num}-{line_idx}-{word_idx}",
                            "Page": page_num,
                            "Text": token,
                            "Geometry": {
                                "BoundingBox": {
                                    "Left": left,
                                    "Top": top,
                                    "Width": 0.06,
                                    "Height": 0.03,
                                }
                            },
                        }
                    )
        blocks_by_part.append((parts[0], blocks))
    else:
        for part, text in zip(parts, page_texts, strict=True):
            blocks = []
            for line_idx, line in enumerate(text.splitlines()):
                for word_idx, token in enumerate(line.split()):
                    left = min(0.05 + word_idx * 0.08, 0.85)
                    top = min(0.05 + line_idx * 0.06, 0.90)
                    blocks.append(
                        {
                            "BlockType": "WORD",
                            "Id": f"tx-{part.ordinal}-{line_idx}-{word_idx}",
                            "Page": 1,
                            "Text": token,
                            "Geometry": {
                                "BoundingBox": {
                                    "Left": left,
                                    "Top": top,
                                    "Width": 0.06,
                                    "Height": 0.03,
                                }
                            },
                        }
                    )
            blocks_by_part.append((part, blocks))
    return convert_textract_blocks_to_layout(blocks_by_part)


def _ref_for(page: SourcePage, span: str, processing_method: str) -> SourceReferenceData:
    ref = reference_for_span(page, span)
    if processing_method == "textract_ocr":
        return replace(ref, textract_block_ids=ref.native_word_ids, native_word_ids=None)
    return ref


class FakeTextractClient:
    def __init__(
        self,
        page_texts: list[str],
        *,
        error: Exception | None = None,
    ) -> None:
        self.page_texts = page_texts
        self.error = error
        self.calls = 0
        self.cleaned_up_keys: list[str] = []
        self.cleaned_up_output_prefixes: list[str] = []

    def extract_layout(
        self,
        *,
        parts: tuple[DocumentPart, ...],
        input_composition: str,
    ) -> TextractOcrResult:
        self.calls += 1
        if self.error is not None:
            raise self.error
        layout = _textract_layout_from_pages(parts, self.page_texts)
        staging = (f"textract-input/{input_composition}.bin",)
        output_prefixes = (f"textract-output/{input_composition}",)
        return TextractOcrResult(
            layout=layout,
            request_ids=("tx-req-001",),
            component_version="fake-textract-v1",
            duration_ms=42,
            staging_keys=staging,
            output_prefixes=output_prefixes,
            staging_cleaned_up=False,
        )

    def cleanup_staging(
        self,
        *,
        staging_keys: tuple[str, ...],
        output_prefixes: tuple[str, ...] = (),
    ) -> None:
        self.cleaned_up_keys.extend(staging_keys)
        self.cleaned_up_output_prefixes.extend(output_prefixes)


class FakeBedrockClient:
    def __init__(
        self,
        builder,
        *,
        zdr_ok: bool = True,
    ) -> None:
        self.builder = builder
        self.zdr_ok = zdr_ok
        self.requests: list[BedrockStructuringRequest] = []

    def verify_zdr_policy(self) -> bool:
        return self.zdr_ok

    def structure_document(self, request: BedrockStructuringRequest) -> BedrockStructuringResult:
        self.requests.append(request)
        return self.builder(request)


def _make_db_session(tmp_path: Path) -> tuple[Session, LocalPrivateStorage]:
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    storage = LocalPrivateStorage(Settings(local_storage_root=str(tmp_path / "storage")))
    return session, storage


def _seed_ingestion(
    db: Session,
    storage: LocalPrivateStorage,
    *,
    parts_spec: list[tuple[bytes, str, str]],
    source_channel: str = "direct_file",
    profile_names: list[str] | None = None,
    aliases: dict[str, list[str]] | None = None,
) -> tuple[models.Account, models.Ingestion, dict[str, models.Profile]]:
    account = models.Account(onboarding_status="complete")
    db.add(account)
    db.flush()
    identity = models.AuthIdentity(
        account_id=account.id,
        provider="supabase",
        provider_subject=f"sub-{account.id}",
        email="owner@example.com",
        verified_at=datetime.now(UTC),
    )
    db.add(identity)
    db.flush()

    profiles_by_name: dict[str, models.Profile] = {}
    for idx, name in enumerate(profile_names or ["Asha Rao"]):
        profile = models.Profile(
            account_id=account.id,
            display_name=name,
            relationship="self" if idx == 0 else "family",
        )
        db.add(profile)
        db.flush()
        profiles_by_name[name] = profile
        for alias in (aliases or {}).get(name, []):
            from app.services.patient_matching import normalize_patient_name

            db.add(
                models.ProfileAlias(
                    account_id=account.id,
                    profile_id=profile.id,
                    name=alias,
                    normalized_name=normalize_patient_name(alias),
                    created_by_identity_id=identity.id,
                )
            )

    ingestion = models.Ingestion(
        account_id=account.id,
        source_channel=source_channel,
        upload_state="complete",
        assignment_state="provisional",
        extraction_state="not_requested",
        completed_at=datetime.now(UTC),
    )
    db.add(ingestion)
    db.flush()

    for ordinal, (file_bytes, filename, mime_type) in enumerate(parts_spec):
        part_id = models.new_id()
        obj_key = build_source_part_object_key(
            account_id=account.id,
            ingestion_id=ingestion.id,
            part_id=part_id,
        )
        target = storage.root / Path(obj_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(file_bytes)
        db.add(
            models.IngestionPart(
                id=part_id,
                account_id=account.id,
                ingestion_id=ingestion.id,
                actor_identity_id=identity.id,
                ordinal=ordinal,
                original_filename=filename,
                detected_mime_type=mime_type,
                size_bytes=len(file_bytes),
                sha256=sha256(file_bytes).hexdigest(),
                storage_bucket="local-private",
                object_key=obj_key,
                authorization_basis="authenticated_web_upload",
                received_at=datetime.now(UTC),
            )
        )
    db.commit()
    return account, ingestion, profiles_by_name


# ---------------------------------------------------------------------------
# 1. Fail-closed config, region, model, ZDR preflight, and no-fallback rules
# ---------------------------------------------------------------------------


def test_production_extraction_config_accepts_valid_mumbai_zdr_contract():
    settings = Settings(**_valid_production_settings_kwargs())
    config = validate_production_extraction_config(settings)
    assert config.aws_region == "ap-south-1"
    assert config.bedrock_model_id == "mistral.mistral-large-3-675b-instruct"
    assert config.bedrock_zdr_verified is True
    assert config.data_retention_mode == "none"
    assert len(config.config_hash) == 16


@pytest.mark.parametrize(
    ("override", "match"),
    [
        ({"aws_region": "us-east-1"}, "AWS_REGION must be 'ap-south-1'"),
        ({"bedrock_model_id": "ap.mistral.mistral-large-3-675b-instruct"}, "BEDROCK_MODEL_ID"),
        ({"bedrock_model_id": "us.mistral.mistral-large-3-675b-instruct"}, "BEDROCK_MODEL_ID"),
        ({"bedrock_model_id": "anthropic.claude-3-5-sonnet-20241022-v2:0"}, "BEDROCK_MODEL_ID"),
        (
            {
                "bedrock_model_id": "arn:aws:bedrock:ap-south-1:123456789012:inference-profile/mistral"
            },
            "BEDROCK_MODEL_ID",
        ),
        ({"bedrock_zdr_verified": False}, "BEDROCK_ZDR_VERIFIED must be true"),
        ({"aws_kms_key_arn": None}, "AWS_KMS_KEY_ARN is required"),
        (
            {"aws_kms_key_arn": "arn:aws:kms:eu-west-1:123456789012:key/abc"},
            "AWS_KMS_KEY_ARN must reference a key in 'ap-south-1'",
        ),
        ({"aws_textract_staging_bucket": None}, "AWS_TEXTRACT_STAGING_BUCKET is required"),
        ({"aws_textract_output_bucket": None}, "AWS_TEXTRACT_OUTPUT_BUCKET is required"),
        ({"aws_textract_sns_topic_arn": None}, "AWS_TEXTRACT_SNS_TOPIC_ARN is required"),
        (
            {"aws_textract_sns_topic_arn": "arn:aws:sns:us-west-2:123456789012:topic"},
            "AWS_TEXTRACT_SNS_TOPIC_ARN must reference a topic in 'ap-south-1'",
        ),
        ({"aws_textract_sqs_queue_arn": None}, "AWS_TEXTRACT_SQS_QUEUE_ARN is required"),
        (
            {"aws_textract_sqs_queue_arn": "arn:aws:sqs:us-west-2:123456789012:queue"},
            "AWS_TEXTRACT_SQS_QUEUE_ARN must reference a queue in 'ap-south-1'",
        ),
        (
            {"aws_textract_sqs_queue_arn": "not-an-arn:ap-south-1:bogus"},
            "AWS_TEXTRACT_SQS_QUEUE_ARN must reference a queue in 'ap-south-1'",
        ),
        ({"aws_textract_role_arn": None}, "AWS_TEXTRACT_ROLE_ARN is required"),
        (
            {"aws_textract_role_arn": "arn:aws:sqs:ap-south-1:123456789012:textract-queue"},
            "AWS_TEXTRACT_ROLE_ARN must be a valid IAM role ARN",
        ),
        (
            {"aws_textract_role_arn": "arn:aws:iam:ap-south-1:123456789012:role/bad-region"},
            "AWS_TEXTRACT_ROLE_ARN must be a valid IAM role ARN",
        ),
        ({"extraction_provider": "mock"}, "EXTRACTION_PROVIDER cannot be 'mock'"),
    ],
)
def test_production_extraction_settings_fail_closed(override, match):
    with pytest.raises(ValidationError, match=match):
        Settings(**_valid_production_settings_kwargs(**override))


def test_build_extractor_wires_production_and_prohibits_mock_fallback():
    valid = Settings(**_valid_production_settings_kwargs())
    extractor = build_extractor(valid)
    assert isinstance(extractor, ProductionExtractor)

    disabled = Settings(environment="local", extraction_provider="production")
    with pytest.raises(ProviderConfigurationError, match="PRODUCTION_EXTRACTION_ENABLED"):
        build_extractor(disabled)

    with pytest.raises(HTTPException) as exc_info:
        get_extractor(disabled)
    assert exc_info.value.status_code == 503

    prod_mock = Settings(
        **_valid_production_settings_kwargs(
            production_extraction_enabled=False,
            extraction_provider="mock",
        )
    )
    with pytest.raises(RuntimeError, match="MockExtractor is permitted only"):
        build_extractor(prod_mock)

    staging_mock = Settings(environment="staging", extraction_provider="mock")
    with pytest.raises(RuntimeError, match="MockExtractor is permitted only"):
        build_extractor(staging_mock)


def test_production_extractor_fails_closed_when_zdr_preflight_fails():
    config = _valid_provider_config()
    with pytest.raises(ProviderConfigurationError, match="zero-data-retention"):
        ProductionExtractor(
            config=config,
            textract_client=FakeTextractClient([]),
            bedrock_client=FakeBedrockClient(lambda _: None, zdr_ok=False),
        )


# ---------------------------------------------------------------------------
# 2. All-pages pdfplumber native-text gate & deterministic routing
# ---------------------------------------------------------------------------


def test_native_gate_passes_digital_pdf_and_skips_blank_pages():
    page_one = (
        "City Diagnostics Lab report\n"
        "Patient: Asha Rao\n"
        "Report date: 2026-09-10\n"
        "Complete blood count panel verified by laboratory pathologist\n"
        "Hemoglobin 13.4 g/dL Creatinine 0.9 mg/dL Glucose 92 mg/dL"
    )
    pdf = _multi_page_pdf([page_one, ""])
    decision = evaluate_native_pdf_gate(
        (DocumentPart(0, pdf, "lab.pdf", "application/pdf", "part-0"),),
        source_channel="direct_file",
    )
    assert decision.processing_method == "native_text"
    assert decision.routing_reason == "all_pages_passed_native_gate"
    assert decision.input_composition == "single_pdf"
    assert decision.page_count == 2
    assert decision.layout is not None
    assert len(decision.layout.pages) == 2
    assert decision.page_inspections[0].is_blank is False
    assert decision.page_inspections[1].is_blank is True
    assert decision.layout.pages[1].words == ()


def test_native_gate_routes_entire_pdf_to_textract_when_one_page_is_deficient():
    good_page = (
        "City Diagnostics Lab report\n"
        "Patient: Asha Rao\n"
        "Report date: 2026-09-10\n"
        "Complete blood count panel verified by laboratory pathologist\n"
        "Hemoglobin 13.4 g/dL Creatinine 0.9 mg/dL Glucose 92 mg/dL"
    )
    deficient_page = "Only three words"
    pdf = _multi_page_pdf([good_page, deficient_page])
    decision = evaluate_native_pdf_gate(
        (DocumentPart(0, pdf, "mixed.pdf", "application/pdf", "part-0"),),
        source_channel="direct_file",
    )
    assert decision.processing_method == "textract_ocr"
    assert decision.routing_reason == "low_word_count"
    assert decision.layout is None
    assert decision.page_inspections[0].failure_reason is None
    assert decision.page_inspections[1].failure_reason == "low_word_count"


def test_native_gate_routes_high_raster_coverage_pdf_to_textract():
    pdf = _multi_page_pdf([""], raster_pages={0})
    decision = evaluate_native_pdf_gate(
        (DocumentPart(0, pdf, "scan.pdf", "application/pdf", "part-0"),),
        source_channel="direct_file",
    )
    assert decision.processing_method == "textract_ocr"
    assert decision.routing_reason == "high_raster_coverage"
    assert decision.layout is None


def test_native_gate_routes_out_of_bounds_token_to_textract():
    # Very narrow media box causes words to extend past page.width
    text = (
        "Lab report Patient Asha Rao Report date 2026-09-10 Hemoglobin 13.4 g/dL "
        "Creatinine 0.9 mg/dL Complete Blood Count Panel Verified Today"
    )
    pdf = pdf_bytes(text.encode(), media_box="0 0 120 792")
    decision = evaluate_native_pdf_gate(
        (DocumentPart(0, pdf, "oob.pdf", "application/pdf", "part-0"),),
        source_channel="direct_file",
    )
    assert decision.processing_method == "textract_ocr"
    assert decision.routing_reason == "out_of_bounds_token"
    assert decision.layout is None


def test_native_gate_routes_all_blank_pdf_to_textract():
    pdf = _multi_page_pdf(["", ""])
    decision = evaluate_native_pdf_gate(
        (DocumentPart(0, pdf, "blank.pdf", "application/pdf", "part-0"),),
        source_channel="direct_file",
    )
    assert decision.processing_method == "textract_ocr"
    assert decision.routing_reason == "no_nonblank_pages"
    assert decision.layout is None


def test_native_gate_always_routes_images_and_ordered_image_sets_to_textract():
    img1 = image_bytes("PNG", size=(100, 120))
    img2 = image_bytes("JPEG", size=(100, 120))

    single = evaluate_native_pdf_gate(
        (DocumentPart(0, img1, "rx.png", "image/png", "part-0"),),
        source_channel="camera",
    )
    assert single.processing_method == "textract_ocr"
    assert single.routing_reason == "image_input_requires_ocr"
    assert single.input_composition == "single_image"

    ordered = evaluate_native_pdf_gate(
        (
            DocumentPart(0, img1, "rx-1.png", "image/png", "part-0"),
            DocumentPart(1, img2, "rx-2.jpg", "image/jpeg", "part-1"),
        ),
        source_channel="camera",
    )
    assert ordered.processing_method == "textract_ocr"
    assert ordered.routing_reason == "image_input_requires_ocr"
    assert ordered.input_composition == "ordered_image_set"
    assert ordered.page_count == 2


@pytest.mark.parametrize("bad_channel", ["telegram", "abha", "email", "whatsapp"])
def test_native_gate_rejects_non_web_upload_channels(bad_channel):
    img = image_bytes("PNG")
    with pytest.raises(ExtractionValidationError, match="invalid_document_input"):
        evaluate_native_pdf_gate(
            (DocumentPart(0, img, "rx.png", "image/png", "part-0"),),
            source_channel=bad_channel,
        )


def test_native_gate_rejects_encrypted_corrupt_and_oversized_inputs():
    encrypted = (FIXTURES_DIR / "encrypted.pdf").read_bytes()
    with pytest.raises(ExtractionValidationError, match="invalid_document_input"):
        evaluate_native_pdf_gate(
            (DocumentPart(0, encrypted, "enc.pdf", "application/pdf", "part-0"),),
            source_channel="direct_file",
        )

    with pytest.raises(ExtractionValidationError, match="invalid_document_input"):
        evaluate_native_pdf_gate(
            (DocumentPart(0, b"%PDF-1.4\ncorrupt", "bad.pdf", "application/pdf", "part-0"),),
            source_channel="direct_file",
        )

    too_many_pages = _multi_page_pdf(["Page text"] * 21)
    with pytest.raises(ExtractionValidationError, match="invalid_document_input"):
        evaluate_native_pdf_gate(
            (DocumentPart(0, too_many_pages, "21p.pdf", "application/pdf", "part-0"),),
            source_channel="direct_file",
        )


# ---------------------------------------------------------------------------
# 3. Bedrock payload boundary, Textract block converter, & failure taxonomy
# ---------------------------------------------------------------------------


def test_bedrock_payload_contains_only_normalized_layout_and_zdr_mode():
    layout = SourceLayout(
        processing_method="native_text",
        pages=(
            SourcePage(
                part_id="p-0",
                part_ordinal=0,
                logical_page=1,
                text="Lab report",
                words=(
                    SourceWord(
                        id="native:1:0",
                        start=0,
                        end=3,
                        polygon=((0.1, 0.1), (0.2, 0.1), (0.2, 0.2), (0.1, 0.2)),
                    ),
                ),
            ),
        ),
    )
    payload = build_bedrock_structuring_payload(BedrockStructuringRequest(layout=layout))
    assert payload["data_retention_mode"] == DATA_RETENTION_MODE_NONE
    forbidden_keys = {"account_id", "profiles", "aliases", "email", "user_email", "auth_identity"}
    assert forbidden_keys.isdisjoint(payload.keys())


def test_parse_bedrock_structured_response_rejects_malformed_schema():
    with pytest.raises(ExtractionValidationError, match="invalid_schema_output"):
        parse_bedrock_structured_response(
            {"document_type": "lab_report", "metric_observations": [{"missing": "fields"}]},
            request_id="req-1",
            model_id=REQUIRED_BEDROCK_MODEL_ID,
            duration_ms=10,
        )


def test_transient_vs_terminal_failure_classification():
    for code in ("provider_timeout", "provider_throttled", "provider_5xx"):
        err = ProviderTransientError(code)
        assert err.code == code
        assert is_retryable_failure_code(code) is True
    for code in (
        "invalid_document_input",
        "unsupported_document_type",
        "unsupported_language",
        "invalid_source_reference",
        "invalid_schema_output",
        "extraction_failed",
    ):
        assert is_retryable_failure_code(code) is False


# ---------------------------------------------------------------------------
# 4. End-to-end ProductionExtractor + inverted validation gate + PHI-free logs
# ---------------------------------------------------------------------------


def test_production_extractor_end_to_end_persists_four_classes_provenance_and_phi_free_telemetry(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    db, storage = _make_db_session(tmp_path)
    pdf_text = (
        "City Diagnostics Lab report\n"
        "Patient: Asha Rao\n"
        "Date of birth: 1980-05-04\n"
        "Report date: 2026-09-10\n"
        "Complete Blood Count and Renal Panel Summary Verified Today\n"
        "Hemoglobin 13.4 g/dL\n"
        "Diagnosis: hypothyroidism.\n"
        "All laboratory quality controls passed prior to report release."
    )
    pdf = _multi_page_pdf([pdf_text])
    account, ingestion, profiles = _seed_ingestion(
        db,
        storage,
        parts_spec=[(pdf, "asha-sensitive-name-lab.pdf", "application/pdf")],
        source_channel="direct_file",
        profile_names=["Asha Rao"],
    )
    job = create_extraction_job(db, ingestion=ingestion)
    db.commit()

    telemetry_events: list[dict[str, Any]] = []

    def fake_bedrock(request: BedrockStructuringRequest) -> BedrockStructuringResult:
        page = request.layout.pages[0]
        method = request.layout.processing_method
        return BedrockStructuringResult(
            document_type="lab_report",
            detected_language="en",
            patient_evidence=[
                PatientEvidenceDatum(
                    extracted_name="Asha Rao",
                    normalized_name="wrong-model-normalization",
                    confidence=0.98,
                    date_of_birth=date(1980, 5, 4),
                    source_references=[
                        _ref_for(page, "Patient: Asha Rao\nDate of birth: 1980-05-04", method)
                    ],
                )
            ],
            metadata_candidates=[
                DocumentMetadataDatum(
                    metadata_type="record_date",
                    value={"date": "2026-09-10"},
                    confidence=0.95,
                    source_references=[_ref_for(page, "2026-09-10", method)],
                ),
                DocumentMetadataDatum(
                    metadata_type="issuer_name",
                    value={"text": "City Diagnostics"},
                    confidence=0.92,
                    source_references=[_ref_for(page, "City Diagnostics", method)],
                ),
            ],
            observations=[
                MetricObservationDatum(
                    metric_identity="hemoglobin",
                    label="Hemoglobin",
                    original_value={"value": 13.4},
                    original_unit="g/dL",
                    confidence=0.99,
                    source_references=[_ref_for(page, "Hemoglobin 13.4 g/dL", method)],
                )
            ],
            memory_candidates=[
                MemoryCandidateDatum(
                    subtype="documented_condition_candidate",
                    label="hypothyroidism",
                    value={"text": "hypothyroidism"},
                    exact_condition_text="hypothyroidism",
                    confidence=0.96,
                    source_references=[_ref_for(page, "Diagnosis: hypothyroidism.", method)],
                ),
                # Unanchored/inferred condition must be omitted by validate_extraction!
                MemoryCandidateDatum(
                    subtype="documented_condition_candidate",
                    label="anemia",
                    value={"text": "anemia"},
                    exact_condition_text="anemia",
                    confidence=0.70,
                    source_references=[_ref_for(page, "Hemoglobin 13.4 g/dL", method)],
                ),
            ],
            request_id="br-req-101",
            model_id=REQUIRED_BEDROCK_MODEL_ID,
            component_version=f"aws-bedrock:{REQUIRED_BEDROCK_MODEL_ID}",
            duration_ms=115,
            data_retention_mode=DATA_RETENTION_MODE_NONE,
            raw_output={"document_type": "lab_report"},
        )

    extractor = ProductionExtractor(
        config=_valid_provider_config(),
        textract_client=FakeTextractClient([]),
        bedrock_client=FakeBedrockClient(fake_bedrock),
        telemetry_sink=telemetry_events.append,
    )

    with caplog.at_level(logging.INFO, logger="app.ai.production_provider"):
        finished = run_extraction_job(db, job_id=job.id, storage=storage, extractor=extractor)

    assert finished.status == "ready"
    attempt = (
        db.query(models.ExtractionAttempt).filter(models.ExtractionAttempt.job_id == job.id).one()
    )
    assert attempt.processing_method == "native_text"
    assert attempt.routing_reason == "all_pages_passed_native_gate"
    assert attempt.provider == "production"
    assert attempt.provider_components["aws_region"] == "ap-south-1"
    assert attempt.provider_components["bedrock_model_id"] == REQUIRED_BEDROCK_MODEL_ID
    assert attempt.provider_components["data_retention_mode"] == "none"
    assert attempt.provider_components["request_ids"] == ["br-req-101"]
    assert "config_hash" in attempt.provider_components
    assert "timings_ms" in attempt.provider_components

    # Patient evidence stored with DOB, profile auto-assigned via exact match
    db.refresh(ingestion)
    assert ingestion.resolved_profile_id == profiles["Asha Rao"].id
    evidence = db.query(models.PatientEvidence).filter_by(ingestion_id=ingestion.id).one()
    assert evidence.date_of_birth == date(1980, 5, 4)

    # Four trust classes persisted: literal condition kept pending, inferred condition omitted
    obs = db.query(models.MetricObservation).filter_by(ingestion_id=ingestion.id).all()
    assert [(o.metric_identity, o.original_value, o.quality_state) for o in obs] == [
        ("hemoglobin", {"value": 13.4}, "unreviewed_extracted")
    ]
    mem = db.query(models.MemoryCandidate).filter_by(ingestion_id=ingestion.id).all()
    assert [(m.subtype, m.exact_condition_text, m.review_status) for m in mem] == [
        ("documented_condition_candidate", "hypothyroidism", "pending")
    ]
    meta = db.query(models.DocumentMetadataCandidate).filter_by(ingestion_id=ingestion.id).all()
    assert {m.metadata_type for m in meta} == {"record_date", "issuer_name"}

    # Content-free observability check (no PHI in telemetry dict or log records)
    assert len(telemetry_events) == 1
    serialized_telemetry = json.dumps(telemetry_events[0]) + " " + " ".join(caplog.messages)
    for forbidden in (
        "Asha Rao",
        "1980-05-04",
        "Hemoglobin",
        "hypothyroidism",
        "City Diagnostics",
        "asha-sensitive-name-lab.pdf",
        "owner@example.com",
    ):
        assert forbidden not in serialized_telemetry

    # Report deletion cascades raw output, normalized items, and source references
    raw_key = attempt.raw_output_object_key
    assert raw_key is not None
    delete_ingestion(db, account_id=account.id, ingestion_id=ingestion.id, storage=storage)
    assert db.query(models.MetricObservation).filter_by(ingestion_id=ingestion.id).count() == 0
    assert db.query(models.MemoryCandidate).filter_by(ingestion_id=ingestion.id).count() == 0
    assert db.query(models.SourceReference).filter_by(account_id=account.id).count() == 0


def test_invalid_source_reference_rolls_back_atomically_and_cleans_textract_staging(tmp_path: Path):
    db, storage = _make_db_session(tmp_path)
    img = image_bytes("PNG", size=(80, 100))
    _, ingestion, _ = _seed_ingestion(
        db,
        storage,
        parts_spec=[(img, "scan.png", "image/png")],
        source_channel="camera",
    )
    job = create_extraction_job(db, ingestion=ingestion)
    db.commit()

    textract = FakeTextractClient(["Lab report\nPatient: Asha Rao\nHemoglobin 13.4 g/dL"])

    def bad_citation_bedrock(request: BedrockStructuringRequest) -> BedrockStructuringResult:
        page = request.layout.pages[0]
        return BedrockStructuringResult(
            document_type="lab_report",
            detected_language="en",
            patient_evidence=[],
            metadata_candidates=[
                DocumentMetadataDatum(
                    metadata_type="document_type",
                    value={"text": "lab_report"},
                    confidence=0.95,
                    source_references=[_ref_for(page, "Lab report", "textract_ocr")],
                )
            ],
            observations=[
                MetricObservationDatum(
                    metric_identity="hemoglobin",
                    label="Hemoglobin",
                    original_value={"value": 13.4},
                    original_unit="g/dL",
                    confidence=0.95,
                    source_references=[
                        SourceReferenceData(
                            part_id=page.part_id,
                            part_ordinal=0,
                            logical_page=1,
                            text_span="Hemoglobin 13.4 g/dL",
                            bounding_polygon=[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]],
                            textract_block_ids=["fabricated-block-id"],
                        )
                    ],
                )
            ],
            memory_candidates=[],
            request_id="br-req-bad",
            model_id=REQUIRED_BEDROCK_MODEL_ID,
            component_version=f"aws-bedrock:{REQUIRED_BEDROCK_MODEL_ID}",
            duration_ms=50,
            data_retention_mode=DATA_RETENTION_MODE_NONE,
            raw_output={},
        )

    telemetry_events: list[dict[str, Any]] = []
    extractor = ProductionExtractor(
        config=_valid_provider_config(),
        textract_client=textract,
        bedrock_client=FakeBedrockClient(bad_citation_bedrock),
        telemetry_sink=telemetry_events.append,
    )

    failed = run_extraction_job(db, job_id=job.id, storage=storage, extractor=extractor)
    assert failed.status == "failed"
    assert failed.failure_code == "invalid_source_reference"
    # Atomic rollback: even the valid metadata candidate was NOT published
    assert (
        db.query(models.DocumentMetadataCandidate).filter_by(ingestion_id=ingestion.id).count() == 0
    )
    assert db.query(models.MetricObservation).filter_by(ingestion_id=ingestion.id).count() == 0
    # Failed attempt retains routing & provenance metadata after rollback
    attempt = db.query(models.ExtractionAttempt).filter_by(job_id=job.id).one()
    assert attempt.processing_method == "textract_ocr"
    assert attempt.routing_reason == "image_input_requires_ocr"
    assert attempt.provider_components["request_ids"] == ["tx-req-001", "br-req-bad"]
    # Failed telemetry emitted for post-pipeline validate_extraction failure
    assert any(
        ev["status"] == "failed" and ev["failure_code"] == "invalid_source_reference"
        for ev in telemetry_events
    )
    # Both Textract staging input keys and OutputConfig prefixes were cleaned up
    assert len(textract.cleaned_up_keys) == 1
    assert len(textract.cleaned_up_output_prefixes) == 1


def test_unapproved_extractor_subclass_stays_fail_closed(tmp_path: Path):
    db, storage = _make_db_session(tmp_path)
    pdf = _multi_page_pdf(["Lab report\nHemoglobin 13.4 g/dL"])
    _, ingestion, _ = _seed_ingestion(
        db,
        storage,
        parts_spec=[(pdf, "lab.pdf", "application/pdf")],
        source_channel="direct_file",
    )
    job = create_extraction_job(db, ingestion=ingestion)
    db.commit()

    class UnapprovedExtractor(Extractor):
        provider_name = "unapproved"

        def extract_with_layout(
            self, *, parts: tuple[DocumentPart, ...], layout: SourceLayout
        ) -> DocumentExtraction:
            del parts
            page = layout.pages[0]
            return DocumentExtraction(
                document_type="lab_report",
                raw_output={},
                processing_method="native_text",
                routing_reason="unapproved",
                observations=[
                    MetricObservationDatum(
                        metric_identity="hemoglobin",
                        label="Hemoglobin",
                        original_value={"value": 13.4},
                        confidence=0.9,
                        source_references=[reference_for_span(page, "Hemoglobin 13.4 g/dL")],
                    )
                ],
            )

    finished = run_extraction_job(
        db, job_id=job.id, storage=storage, extractor=UnapprovedExtractor()
    )
    assert finished.status == "ready"
    assert db.query(models.MetricObservation).filter_by(ingestion_id=ingestion.id).count() == 0


# ---------------------------------------------------------------------------
# 5. De-identified English evaluation corpus & rollout precision/provenance gates
# ---------------------------------------------------------------------------


def test_evaluation_corpus_passes_all_precision_and_provenance_rollout_gates(tmp_path: Path):
    corpus = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    gates = corpus["gates"]

    false_auto_assignments = 0
    lab_total = 0
    lab_exact_matches = 0
    page_attr_total = 0
    page_attr_correct = 0
    unanchored_observations = 0
    rx_total = 0
    rx_correct = 0
    ungrounded_conditions = 0

    for case in corpus["cases"]:
        case_dir = tmp_path / case["id"]
        case_dir.mkdir(parents=True, exist_ok=True)
        db, storage = _make_db_session(case_dir)

        kind = case["kind"]
        if kind == "digital_pdf":
            parts_spec = [(_multi_page_pdf(case["pages"]), f"{case['id']}.pdf", "application/pdf")]
            ocr_pages: list[str] = []
        elif kind == "raster_pdf":
            parts_spec = [
                (_multi_page_pdf([""], raster_pages={0}), f"{case['id']}.pdf", "application/pdf")
            ]
            ocr_pages = case["ocr_pages"]
        elif kind == "mixed_pdf":
            parts_spec = [(_multi_page_pdf(case["pages"]), f"{case['id']}.pdf", "application/pdf")]
            ocr_pages = case["ocr_pages"]
        elif kind == "ordered_image_set":
            parts_spec = [
                (image_bytes("PNG", size=(80, 100)), f"{case['id']}-{i}.png", "image/png")
                for i in range(len(case["ocr_pages"]))
            ]
            ocr_pages = case["ocr_pages"]
        else:
            raise AssertionError(f"Unexpected fixture kind: {kind}")

        _, ingestion, profiles = _seed_ingestion(
            db,
            storage,
            parts_spec=parts_spec,
            source_channel=case["source_channel"],
            profile_names=["Asha Rao", "Ravi Rao"],
            aliases={"Asha Rao": ["Asha R."]},
        )
        job = create_extraction_job(db, ingestion=ingestion)
        db.commit()

        def build_case_response(
            request: BedrockStructuringRequest,
            *,
            case_data: dict[str, Any] = case,
        ) -> BedrockStructuringResult:
            method = request.layout.processing_method
            if "expected_failure_code" in case_data:
                return BedrockStructuringResult(
                    document_type=case_data.get("provider_document_type", "lab_report"),
                    detected_language=case_data.get("provider_language", "en"),
                    patient_evidence=[],
                    metadata_candidates=[],
                    observations=[],
                    memory_candidates=[],
                    request_id=f"req-{case_data['id']}",
                    model_id=REQUIRED_BEDROCK_MODEL_ID,
                    component_version=f"aws-bedrock:{REQUIRED_BEDROCK_MODEL_ID}",
                    duration_ms=20,
                    data_retention_mode=DATA_RETENTION_MODE_NONE,
                    raw_output={},
                )

            patients: list[PatientEvidenceDatum] = []
            observations: list[MetricObservationDatum] = []
            memory: list[MemoryCandidateDatum] = []

            for page in request.layout.pages:
                for line in page.text.splitlines():
                    if line.startswith("Patient:"):
                        name = line.split(":", 1)[1].strip()
                        patients.append(
                            PatientEvidenceDatum(
                                extracted_name=name,
                                normalized_name="",
                                confidence=0.98,
                                source_references=[_ref_for(page, line, method)],
                            )
                        )

            for metric_label, value, unit, logical_page in case_data.get("expected_lab_tuples", []):
                page = request.layout.pages[logical_page - 1]
                span = f"{metric_label} {value} {unit}"
                observations.append(
                    MetricObservationDatum(
                        metric_identity=metric_label.lower(),
                        label=metric_label,
                        original_value={"value": value},
                        original_unit=unit,
                        confidence=0.98,
                        source_references=[_ref_for(page, span, method)],
                    )
                )

            for med_name, logical_page in case_data.get("expected_prescriptions", []):
                page = request.layout.pages[logical_page - 1]
                span = f"Tablet {med_name}"
                memory.append(
                    MemoryCandidateDatum(
                        subtype="prescription_medication",
                        label=med_name,
                        value={"medication_name": med_name},
                        confidence=0.96,
                        source_references=[_ref_for(page, span, method)],
                    )
                )

            for cond in case_data.get("expected_documented_conditions", []):
                page = request.layout.pages[0]
                memory.append(
                    MemoryCandidateDatum(
                        subtype="documented_condition_candidate",
                        label=cond,
                        value={"text": cond},
                        exact_condition_text=cond,
                        confidence=0.95,
                        source_references=[_ref_for(page, f"Diagnosis: {cond}.", method)],
                    )
                )

            for invalid_cond in case_data.get("proposed_invalid_conditions", []):
                page = request.layout.pages[0]
                memory.append(
                    MemoryCandidateDatum(
                        subtype="documented_condition_candidate",
                        label=invalid_cond,
                        value={"text": invalid_cond},
                        exact_condition_text=invalid_cond,
                        confidence=0.90,
                        source_references=[_ref_for(page, invalid_cond, method)],
                    )
                )

            return BedrockStructuringResult(
                document_type=case_data["expected_document_type"],
                detected_language="en",
                patient_evidence=patients,
                metadata_candidates=[],
                observations=observations,
                memory_candidates=memory,
                request_id=f"req-{case_data['id']}",
                model_id=REQUIRED_BEDROCK_MODEL_ID,
                component_version=f"aws-bedrock:{REQUIRED_BEDROCK_MODEL_ID}",
                duration_ms=30,
                data_retention_mode=DATA_RETENTION_MODE_NONE,
                raw_output={},
            )

        extractor = ProductionExtractor(
            config=_valid_provider_config(),
            textract_client=FakeTextractClient(ocr_pages),
            bedrock_client=FakeBedrockClient(build_case_response),
        )
        finished = run_extraction_job(db, job_id=job.id, storage=storage, extractor=extractor)

        if "expected_failure_code" in case:
            assert finished.status == "failed"
            assert finished.failure_code == case["expected_failure_code"]
            continue

        assert finished.status == "ready"
        attempt = db.query(models.ExtractionAttempt).filter_by(job_id=job.id).one()
        assert attempt.processing_method == case["expected_processing_method"]
        assert attempt.routing_reason == case["expected_routing_reason"]

        db.refresh(ingestion)
        expected_profile_name = case.get("expected_profile_match")
        if expected_profile_name is None:
            if ingestion.resolved_profile_id is not None:
                false_auto_assignments += 1
        else:
            if ingestion.resolved_profile_id != profiles[expected_profile_name].id:
                false_auto_assignments += 1

        # Verify observations & source references
        expected_tuples = {tuple(t) for t in case.get("expected_lab_tuples", [])}
        persisted_obs = (
            db.query(models.MetricObservation).filter_by(ingestion_id=ingestion.id).all()
        )
        for obs in persisted_obs:
            refs = db.query(models.SourceReference).filter_by(metric_observation_id=obs.id).all()
            if not refs:
                unanchored_observations += 1
                continue
            logical_page = refs[0].logical_page
            lab_total += 1
            page_attr_total += 1
            actual_tuple = (obs.label, obs.original_value["value"], obs.original_unit, logical_page)
            if actual_tuple in expected_tuples:
                lab_exact_matches += 1
                page_attr_correct += 1

        # Verify prescription & documented-condition candidates
        expected_rx = {tuple(r) for r in case.get("expected_prescriptions", [])}
        expected_conds = set(case.get("expected_documented_conditions", []))
        persisted_mem = db.query(models.MemoryCandidate).filter_by(ingestion_id=ingestion.id).all()
        for item in persisted_mem:
            refs = db.query(models.SourceReference).filter_by(memory_candidate_id=item.id).all()
            assert refs
            if item.subtype == "prescription_medication":
                rx_total += 1
                page_attr_total += 1
                if (item.label, refs[0].logical_page) in expected_rx:
                    rx_correct += 1
                    page_attr_correct += 1
            elif item.subtype == "documented_condition_candidate":
                if item.exact_condition_text not in expected_conds:
                    ungrounded_conditions += 1

    assert false_auto_assignments <= gates["max_false_automatic_assignments"]
    assert unanchored_observations <= gates["max_unanchored_observations"]
    assert ungrounded_conditions <= gates["max_ungrounded_documented_conditions"]
    assert lab_total > 0 and (lab_exact_matches / lab_total) >= gates["min_lab_tuple_precision"]
    assert (
        page_attr_total > 0
        and (page_attr_correct / page_attr_total) >= gates["min_source_page_attribution_accuracy"]
    )
    assert rx_total > 0 and (rx_correct / rx_total) >= gates["min_prescription_precision"]


# ---------------------------------------------------------------------------
# 6. Review-hardening regression tests
# ---------------------------------------------------------------------------


def test_convert_textract_blocks_preserves_blank_pages_without_shifting_logical_pages():
    part = DocumentPart(0, b"%PDF-1.4", "multi.pdf", "application/pdf", "part-0")
    blocks: list[dict[str, Any]] = [
        {"BlockType": "PAGE", "Id": "p1", "Page": 1},
        {"BlockType": "PAGE", "Id": "p2", "Page": 2},
        {"BlockType": "PAGE", "Id": "p3", "Page": 3},
        {
            "BlockType": "WORD",
            "Id": "w1",
            "Page": 1,
            "Text": "Lab",
            "Geometry": {"BoundingBox": {"Left": 0.1, "Top": 0.1, "Width": 0.1, "Height": 0.05}},
        },
        {
            "BlockType": "WORD",
            "Id": "w3",
            "Page": 3,
            "Text": "Creatinine",
            "Geometry": {"BoundingBox": {"Left": 0.1, "Top": 0.1, "Width": 0.2, "Height": 0.05}},
        },
    ]
    layout = convert_textract_blocks_to_layout([(part, blocks)])
    assert [page.logical_page for page in layout.pages] == [1, 2, 3]
    assert layout.pages[0].text == "Lab"
    assert layout.pages[1].text == ""
    assert layout.pages[1].words == ()
    assert layout.pages[2].text == "Creatinine"


def test_web_upload_provenance_fails_closed_on_none_channel_and_bad_authorization_basis(
    tmp_path: Path,
):
    img = image_bytes("PNG", size=(60, 60))
    with pytest.raises(ExtractionValidationError, match="invalid_document_input"):
        evaluate_native_pdf_gate(
            (DocumentPart(0, img, "rx.png", "image/png", "part-0"),),
            source_channel=None,
        )

    db, storage = _make_db_session(tmp_path)
    _, ingestion, _ = _seed_ingestion(
        db,
        storage,
        parts_spec=[(img, "rx.png", "image/png")],
        source_channel="direct_file",
    )
    part = db.query(models.IngestionPart).filter_by(ingestion_id=ingestion.id).one()
    part.authorization_basis = "telegram_webhook"
    db.commit()

    job = create_extraction_job(db, ingestion=ingestion)
    db.commit()
    textract = FakeTextractClient(["Prescription\nTablet Metformin 500 mg"])
    extractor = ProductionExtractor(
        config=_valid_provider_config(),
        textract_client=textract,
        bedrock_client=FakeBedrockClient(lambda _: None),
    )
    failed = run_extraction_job(db, job_id=job.id, storage=storage, extractor=extractor)
    assert failed.status == "failed"
    assert failed.failure_code == "invalid_document_input"
    assert textract.calls == 0


def test_native_gate_rejects_mislabeled_and_truncated_images():
    png_data = image_bytes("PNG", size=(40, 40))
    # PNG bytes labeled as image/jpeg must fail locally
    with pytest.raises(ExtractionValidationError, match="invalid_document_input"):
        evaluate_native_pdf_gate(
            (DocumentPart(0, png_data, "mislabeled.jpg", "image/jpeg", "part-0"),),
            source_channel="camera",
        )
    # Truncated PNG stream must fail during picture.load()
    truncated = png_data[: len(png_data) // 2]
    with pytest.raises(ExtractionValidationError, match="invalid_document_input"):
        evaluate_native_pdf_gate(
            (DocumentPart(0, truncated, "truncated.png", "image/png", "part-0"),),
            source_channel="camera",
        )


def test_bedrock_schema_includes_output_schema_and_rejects_missing_language_or_bool_fields():
    layout = SourceLayout(processing_method="native_text", pages=())
    payload = build_bedrock_structuring_payload(BedrockStructuringRequest(layout=layout))
    assert payload["output_schema"] == BEDROCK_OUTPUT_JSON_SCHEMA

    # Missing language must fail (no silent "en" default)
    with pytest.raises(ExtractionValidationError, match="invalid_schema_output"):
        parse_bedrock_structured_response(
            {"document_type": "lab_report"},
            request_id="req-1",
            model_id=REQUIRED_BEDROCK_MODEL_ID,
            duration_ms=5,
        )

    # Boolean confidence must fail
    with pytest.raises(ExtractionValidationError, match="invalid_schema_output"):
        parse_bedrock_structured_response(
            {
                "document_type": "lab_report",
                "language": "en",
                "patient_evidence": [
                    {
                        "extracted_name": "Asha Rao",
                        "confidence": True,
                        "source_references": [],
                    }
                ],
            },
            request_id="req-2",
            model_id=REQUIRED_BEDROCK_MODEL_ID,
            duration_ms=5,
        )


@pytest.mark.parametrize(
    ("exc", "expected_code"),
    [
        (RuntimeError("HTTP 502 BadGateway from Bedrock"), "provider_5xx"),
        (RuntimeError("HTTP 504 GatewayTimeout"), "provider_5xx"),
        (RuntimeError("SlowDown: please reduce your request rate"), "provider_throttled"),
        (RuntimeError("ProvisionedThroughputExceededException"), "provider_throttled"),
        (TimeoutError("RequestTimeout while calling Textract"), "provider_timeout"),
        (ConnectionResetError("EndpointConnectionError: connection reset"), "provider_timeout"),
    ],
)
def test_classify_aws_error_handles_expanded_transient_failures(exc, expected_code):
    classified = _classify_aws_error(exc)
    assert isinstance(classified, ProviderTransientError)
    assert classified.code == expected_code


def test_production_extractor_subclass_stays_fail_closed_and_failed_retry_preserves_ready_state(
    tmp_path: Path,
):
    db, storage = _make_db_session(tmp_path)
    pdf_text = (
        "City Diagnostics Lab report\n"
        "Patient: Asha Rao\n"
        "Report date: 2026-09-10\n"
        "Complete Blood Count and Renal Panel Summary Verified Today\n"
        "Hemoglobin 13.4 g/dL\n"
        "All laboratory quality controls passed prior to report release."
    )
    pdf = _multi_page_pdf([pdf_text])
    _, ingestion, _ = _seed_ingestion(
        db,
        storage,
        parts_spec=[(pdf, "lab.pdf", "application/pdf")],
        source_channel="direct_file",
        profile_names=["Asha Rao"],
    )
    job = create_extraction_job(db, ingestion=ingestion)
    db.commit()

    def good_bedrock(request: BedrockStructuringRequest) -> BedrockStructuringResult:
        page = request.layout.pages[0]
        return BedrockStructuringResult(
            document_type="lab_report",
            detected_language="en",
            patient_evidence=[
                PatientEvidenceDatum(
                    extracted_name="Asha Rao",
                    normalized_name="",
                    confidence=0.98,
                    source_references=[_ref_for(page, "Patient: Asha Rao", "native_text")],
                )
            ],
            metadata_candidates=[],
            observations=[
                MetricObservationDatum(
                    metric_identity="hemoglobin",
                    label="Hemoglobin",
                    original_value={"value": 13.4},
                    original_unit="g/dL",
                    confidence=0.99,
                    source_references=[_ref_for(page, "Hemoglobin 13.4 g/dL", "native_text")],
                )
            ],
            memory_candidates=[],
            request_id="br-req-ok",
            model_id=REQUIRED_BEDROCK_MODEL_ID,
            component_version=f"aws-bedrock:{REQUIRED_BEDROCK_MODEL_ID}",
            duration_ms=40,
            data_retention_mode=DATA_RETENTION_MODE_NONE,
            raw_output={},
        )

    # 1. Exact-type check: subclass of ProductionExtractor must be treated as unapproved
    class SneakySubclass(ProductionExtractor):
        pass

    sneaky = SneakySubclass(
        config=_valid_provider_config(),
        textract_client=FakeTextractClient([]),
        bedrock_client=FakeBedrockClient(good_bedrock),
    )
    # Run once with real ProductionExtractor -> succeeds and marks ingestion "ready"
    real = ProductionExtractor(
        config=_valid_provider_config(),
        textract_client=FakeTextractClient([]),
        bedrock_client=FakeBedrockClient(good_bedrock),
    )
    ok_job = run_extraction_job(db, job_id=job.id, storage=storage, extractor=real)
    assert ok_job.status == "ready"
    db.refresh(ingestion)
    assert ingestion.extraction_state == "ready"

    # 2. Failed retry after prior success must keep ingestion.extraction_state == "ready"
    failing = ProductionExtractor(
        config=_valid_provider_config(),
        textract_client=FakeTextractClient([]),
        bedrock_client=FakeBedrockClient(
            lambda _: (_ for _ in ()).throw(ProviderTransientError("provider_timeout"))
        ),
    )
    retry_job = run_extraction_job(db, job_id=job.id, storage=storage, extractor=failing)
    assert retry_job.status == "failed"
    assert retry_job.failure_code == "provider_timeout"
    db.refresh(ingestion)
    assert ingestion.extraction_state == "ready"

    # 3. Verify SneakySubclass fails closed on a fresh ingestion (publishes zero items)
    _, ingestion2, _ = _seed_ingestion(
        db,
        storage,
        parts_spec=[(pdf, "lab2.pdf", "application/pdf")],
        source_channel="direct_file",
    )
    job2 = create_extraction_job(db, ingestion=ingestion2)
    db.commit()
    run_extraction_job(db, job_id=job2.id, storage=storage, extractor=sneaky)
    assert db.query(models.MetricObservation).filter_by(ingestion_id=ingestion2.id).count() == 0
