"""All-pages pdfplumber native-text gate and deterministic whole-document routing."""

from __future__ import annotations

import math
import warnings
from dataclasses import dataclass
from io import BytesIO
from typing import Literal

import pdfplumber
from pdfminer.pdfdocument import PDFPasswordIncorrect
from PIL import Image, UnidentifiedImageError

from app.ai.base import DocumentPart, SourceLayout, SourcePage, SourceWord
from app.ai.source_layout import ExtractionValidationError

MIN_NATIVE_WORDS_PER_PAGE = 20
MIN_PRINTABLE_RATIO = 0.99
MAX_RASTER_COVERAGE_RATIO = 0.50

MAX_LOGICAL_DOCUMENT_BYTES = 15_000_000
MAX_LOGICAL_PAGES = 20
MAX_IMAGE_BYTES = 10_000_000
MAX_IMAGE_DIMENSION = 10_000
MAX_IMAGE_PIXELS = 40_000_000

SUPPORTED_PDF_MIME = "application/pdf"
SUPPORTED_IMAGE_MIMES = frozenset({"image/jpeg", "image/png"})
ALLOWED_WEB_UPLOAD_CHANNELS = frozenset({"direct_file", "camera"})

InputComposition = Literal["single_pdf", "single_image", "ordered_image_set"]
ProcessingMethod = Literal["native_text", "textract_ocr"]


@dataclass(frozen=True)
class PageGateInspection:
    logical_page: int
    is_blank: bool
    word_count: int
    printable_ratio: float
    out_of_bounds_token: bool
    raster_coverage_ratio: float
    failure_reason: str | None


@dataclass(frozen=True)
class RoutingDecision:
    processing_method: ProcessingMethod
    routing_reason: str
    input_composition: InputComposition
    page_count: int
    layout: SourceLayout | None
    page_inspections: tuple[PageGateInspection, ...]


def validate_logical_document_inputs(
    parts: tuple[DocumentPart, ...],
    *,
    source_channel: str | None,
) -> InputComposition:
    """Validate logical-document bounds, provenance, and composition before provider submission."""

    if source_channel not in ALLOWED_WEB_UPLOAD_CHANNELS:
        raise ExtractionValidationError("invalid_document_input")

    if not parts or len(parts) > MAX_LOGICAL_PAGES:
        raise ExtractionValidationError("invalid_document_input")

    if [part.ordinal for part in parts] != list(range(len(parts))):
        raise ExtractionValidationError("invalid_document_input")

    total_bytes = sum(len(part.file_bytes) for part in parts)
    if total_bytes <= 0 or total_bytes > MAX_LOGICAL_DOCUMENT_BYTES:
        raise ExtractionValidationError("invalid_document_input")

    if any(len(part.file_bytes) == 0 for part in parts):
        raise ExtractionValidationError("invalid_document_input")

    has_pdf = any(
        part.mime_type == SUPPORTED_PDF_MIME or part.file_bytes.startswith(b"%PDF-")
        for part in parts
    )
    if has_pdf:
        if len(parts) != 1 or parts[0].mime_type != SUPPORTED_PDF_MIME:
            raise ExtractionValidationError("invalid_document_input")
        if not parts[0].file_bytes.startswith(b"%PDF-"):
            raise ExtractionValidationError("invalid_document_input")
        return "single_pdf"

    for part in parts:
        if part.mime_type not in SUPPORTED_IMAGE_MIMES:
            raise ExtractionValidationError("invalid_document_input")
        if len(part.file_bytes) > MAX_IMAGE_BYTES:
            raise ExtractionValidationError("invalid_document_input")
        _validate_image_part(part.file_bytes, expected_mime_type=part.mime_type)

    return "single_image" if len(parts) == 1 else "ordered_image_set"


def _validate_image_part(file_bytes: bytes, *, expected_mime_type: str) -> None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(BytesIO(file_bytes)) as picture:
                width, height = picture.size
                if max(width, height) > MAX_IMAGE_DIMENSION or width * height > MAX_IMAGE_PIXELS:
                    raise ExtractionValidationError("invalid_document_input")
                if getattr(picture, "n_frames", 1) != 1:
                    raise ExtractionValidationError("invalid_document_input")
                if picture.format not in {"JPEG", "PNG"}:
                    raise ExtractionValidationError("invalid_document_input")
                if Image.MIME.get(picture.format) != expected_mime_type:
                    raise ExtractionValidationError("invalid_document_input")
                picture.verify()
            # Reopen and decode pixels to catch truncated or corrupt image streams locally.
            with Image.open(BytesIO(file_bytes)) as picture:
                picture.load()
    except ExtractionValidationError:
        raise
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
        SyntaxError,
        ValueError,
    ) as exc:
        raise ExtractionValidationError("invalid_document_input") from exc


def _page_raster_coverage(page: object, page_width: float, page_height: float) -> float:
    page_area = page_width * page_height
    if page_area <= 0:
        return 0.0
    images = getattr(page, "images", None) or []
    covered_area = 0.0
    for image in images:
        try:
            x0 = float(image.get("x0", 0.0))
            x1 = float(image.get("x1", x0 + float(image.get("width", 0.0))))
            top = float(image.get("top", 0.0))
            bottom = float(image.get("bottom", top + float(image.get("height", 0.0))))
        except (TypeError, ValueError):
            continue
        if not all(map(math.isfinite, (x0, x1, top, bottom))):
            continue
        clamped_left = min(max(x0, 0.0), page_width)
        clamped_right = min(max(x1, 0.0), page_width)
        clamped_top = min(max(top, 0.0), page_height)
        clamped_bottom = min(max(bottom, 0.0), page_height)
        if clamped_right > clamped_left and clamped_bottom > clamped_top:
            covered_area += (clamped_right - clamped_left) * (clamped_bottom - clamped_top)
    return min(covered_area / page_area, 1.0)


def _printable_character_ratio(words: list[dict[str, object]]) -> float:
    total_chars = 0
    printable_chars = 0
    for word in words:
        raw_text = str(word.get("text", ""))
        for ch in raw_text:
            total_chars += 1
            if ch.isprintable() and ch != "\ufffd":
                printable_chars += 1
    if total_chars == 0:
        return 1.0
    return printable_chars / total_chars


def evaluate_native_pdf_gate(
    parts: tuple[DocumentPart, ...],
    *,
    source_channel: str | None,
) -> RoutingDecision:
    """Inspect all pages of a PDF or route images deterministically to Textract OCR."""

    composition = validate_logical_document_inputs(parts, source_channel=source_channel)
    if composition in {"single_image", "ordered_image_set"}:
        return RoutingDecision(
            processing_method="textract_ocr",
            routing_reason="image_input_requires_ocr",
            input_composition=composition,
            page_count=len(parts),
            layout=None,
            page_inspections=(),
        )

    part = parts[0]
    part_id = part.part_id or f"part-{part.ordinal}"
    inspections: list[PageGateInspection] = []
    source_pages: list[SourcePage] = []
    first_failure_reason: str | None = None
    nonblank_pages = 0

    try:
        with pdfplumber.open(BytesIO(part.file_bytes)) as pdf:
            if pdf.doc.encryption:
                raise PDFPasswordIncorrect
            if not pdf.pages or len(pdf.pages) > MAX_LOGICAL_PAGES:
                raise ExtractionValidationError("invalid_document_input")

            for page_index, page in enumerate(pdf.pages, start=1):
                page_width = float(page.width)
                page_height = float(page.height)
                if not (
                    math.isfinite(page_width)
                    and math.isfinite(page_height)
                    and page_width > 0
                    and page_height > 0
                ):
                    raise ExtractionValidationError("invalid_document_input")

                raw_words = page.extract_words()
                raster_coverage = _page_raster_coverage(page, page_width, page_height)
                has_images = bool(getattr(page, "images", None)) and raster_coverage > 0.0
                is_blank = len(raw_words) == 0 and not has_images

                if is_blank:
                    inspections.append(
                        PageGateInspection(
                            logical_page=page_index,
                            is_blank=True,
                            word_count=0,
                            printable_ratio=1.0,
                            out_of_bounds_token=False,
                            raster_coverage_ratio=0.0,
                            failure_reason=None,
                        )
                    )
                    source_pages.append(
                        SourcePage(
                            part_id=part_id,
                            part_ordinal=part.ordinal,
                            logical_page=page_index,
                            text="",
                            words=(),
                        )
                    )
                    continue

                nonblank_pages += 1
                out_of_bounds = False
                page_text = ""
                source_words: list[SourceWord] = []
                previous_top: float | None = None

                for word_index, word in enumerate(raw_words):
                    left = float(word["x0"])
                    top = float(word["top"])
                    right = float(word["x1"])
                    bottom = float(word["bottom"])
                    if (
                        not all(map(math.isfinite, (left, top, right, bottom)))
                        or left < -1e-6
                        or top < -1e-6
                        or right > page_width + 1e-6
                        or bottom > page_height + 1e-6
                        or left >= right
                        or top >= bottom
                    ):
                        out_of_bounds = True
                        continue

                    clamped_left = min(max(left, 0.0), page_width)
                    clamped_right = min(max(right, 0.0), page_width)
                    clamped_top = min(max(top, 0.0), page_height)
                    clamped_bottom = min(max(bottom, 0.0), page_height)

                    if page_text:
                        page_text += (
                            "\n"
                            if previous_top is not None and abs(clamped_top - previous_top) > 3
                            else " "
                        )
                    start = len(page_text)
                    token_text = str(word["text"])
                    page_text += token_text
                    source_words.append(
                        SourceWord(
                            id=f"native:{page_index}:{word_index}",
                            start=start,
                            end=len(page_text),
                            polygon=(
                                (clamped_left / page_width, clamped_top / page_height),
                                (clamped_right / page_width, clamped_top / page_height),
                                (clamped_right / page_width, clamped_bottom / page_height),
                                (clamped_left / page_width, clamped_bottom / page_height),
                            ),
                        )
                    )
                    previous_top = clamped_top

                word_count = len(raw_words)
                printable_ratio = _printable_character_ratio(raw_words)

                failure_reason: str | None = None
                if out_of_bounds:
                    failure_reason = "out_of_bounds_token"
                elif raster_coverage >= MAX_RASTER_COVERAGE_RATIO:
                    failure_reason = "high_raster_coverage"
                elif word_count < MIN_NATIVE_WORDS_PER_PAGE:
                    failure_reason = "low_word_count"
                elif printable_ratio < MIN_PRINTABLE_RATIO:
                    failure_reason = "low_printable_ratio"

                if failure_reason is not None and first_failure_reason is None:
                    first_failure_reason = failure_reason

                inspections.append(
                    PageGateInspection(
                        logical_page=page_index,
                        is_blank=False,
                        word_count=word_count,
                        printable_ratio=printable_ratio,
                        out_of_bounds_token=out_of_bounds,
                        raster_coverage_ratio=raster_coverage,
                        failure_reason=failure_reason,
                    )
                )
                source_pages.append(
                    SourcePage(
                        part_id=part_id,
                        part_ordinal=part.ordinal,
                        logical_page=page_index,
                        text=page_text,
                        words=tuple(source_words),
                    )
                )
    except ExtractionValidationError:
        raise
    except PDFPasswordIncorrect as exc:
        raise ExtractionValidationError("invalid_document_input") from exc
    except Exception as exc:
        if isinstance(exc.__context__, PDFPasswordIncorrect):
            raise ExtractionValidationError("invalid_document_input") from exc
        raise ExtractionValidationError("invalid_document_input") from exc

    if nonblank_pages == 0:
        return RoutingDecision(
            processing_method="textract_ocr",
            routing_reason="no_nonblank_pages",
            input_composition="single_pdf",
            page_count=len(source_pages),
            layout=None,
            page_inspections=tuple(inspections),
        )

    if first_failure_reason is not None:
        return RoutingDecision(
            processing_method="textract_ocr",
            routing_reason=first_failure_reason,
            input_composition="single_pdf",
            page_count=len(source_pages),
            layout=None,
            page_inspections=tuple(inspections),
        )

    return RoutingDecision(
        processing_method="native_text",
        routing_reason="all_pages_passed_native_gate",
        input_composition="single_pdf",
        page_count=len(source_pages),
        layout=SourceLayout(processing_method="native_text", pages=tuple(source_pages)),
        page_inspections=tuple(inspections),
    )
