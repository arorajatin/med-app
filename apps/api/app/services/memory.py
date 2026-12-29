from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.ai.condition_safety import is_permitted_memory_fact
from app.schemas import RecordReviewRequest, ReviewCandidateDecision
from app.services.common import recalculate_review_state
from app.services.extraction import parse_iso_date

TRUSTED_STATUSES = {"confirmed", "edited"}
PRESCRIPTION_SUBTYPES = frozenset({"prescription_medication", "prescription_instruction"})
DOCUMENTED_CONDITION_REVIEW_PROMPT = "Condition written in this document — verify before saving"


def review_prompt_for_subtype(subtype: str) -> str | None:
    if subtype == "documented_condition_candidate":
        return DOCUMENTED_CONDITION_REVIEW_PROMPT
    return None


def default_selected_for_subtype(subtype: str) -> bool:
    return subtype in PRESCRIPTION_SUBTYPES


def filter_permitted_memory_facts(
    db: Session,
    facts: list[models.MemoryFact],
) -> list[models.MemoryFact]:
    """Return only facts allowed into trusted memory, verifying documented-condition provenance."""

    condition_candidate_ids = {
        fact.source_candidate_id
        for fact in facts
        if fact.provenance == "reviewed_candidate"
        and fact.category.strip().casefold() == "condition"
        and fact.source_record_id is not None
        and fact.source_candidate_id is not None
        and fact.source_reference_id is not None
    }
    verified_candidates: dict[str, models.MemoryCandidate] = {}
    verified_ref_pairs: set[tuple[str, str, str]] = set()
    if condition_candidate_ids:
        candidates = (
            db.query(models.MemoryCandidate)
            .filter(
                models.MemoryCandidate.id.in_(condition_candidate_ids),
                models.MemoryCandidate.subtype == "documented_condition_candidate",
                models.MemoryCandidate.review_status.in_(TRUSTED_STATUSES),
            )
            .all()
        )
        verified_candidates = {
            candidate.id: candidate
            for candidate in candidates
            if isinstance(candidate.exact_condition_text, str)
            and candidate.exact_condition_text.strip()
        }
        if verified_candidates:
            refs = (
                db.query(models.SourceReference)
                .filter(
                    models.SourceReference.memory_candidate_id.in_(set(verified_candidates)),
                )
                .all()
            )
            verified_ref_pairs = {
                (ref.memory_candidate_id, ref.id, ref.account_id)
                for ref in refs
                if ref.memory_candidate_id is not None and bool(ref.text_span.strip())
            }

    permitted: list[models.MemoryFact] = []
    for fact in facts:
        has_verified_source = False
        if (
            fact.provenance == "reviewed_candidate"
            and fact.category.strip().casefold() == "condition"
            and fact.source_record_id is not None
            and fact.source_candidate_id is not None
            and fact.source_reference_id is not None
        ):
            candidate = verified_candidates.get(fact.source_candidate_id)
            has_verified_source = (
                candidate is not None
                and candidate.account_id == fact.account_id
                and candidate.profile_id == fact.profile_id
                and candidate.record_id == fact.source_record_id
                and (fact.source_candidate_id, fact.source_reference_id, fact.account_id)
                in verified_ref_pairs
            )
        if is_permitted_memory_fact(
            category=fact.category,
            provenance=fact.provenance,
            has_verified_condition_source=has_verified_source,
        ):
            permitted.append(fact)
    return permitted


def apply_record_review(
    db: Session,
    *,
    account_id: str,
    reviewer_identity_id: str,
    record: models.MedicalRecord,
    review: RecordReviewRequest,
) -> models.MedicalRecord:
    metadata_decisions = {
        decision.candidate_id: decision
        for decision in review.decisions
        if decision.candidate_type == "metadata"
    }
    memory_decisions = {
        decision.candidate_id: decision
        for decision in review.decisions
        if decision.candidate_type == "memory"
    }
    metadata = _load_metadata_candidates(
        db, account_id=account_id, record_id=record.id, candidate_ids=set(metadata_decisions)
    )
    memory = _load_memory_candidates(
        db, account_id=account_id, record_id=record.id, candidate_ids=set(memory_decisions)
    )
    if len(metadata) != len(metadata_decisions) or len(memory) != len(memory_decisions):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="One or more review candidates do not belong to this record.",
        )

    reviewed_at = datetime.now(UTC)
    for metadata_candidate in metadata:
        _review_metadata_candidate(
            db,
            candidate=metadata_candidate,
            decision=metadata_decisions[metadata_candidate.id],
            reviewer_identity_id=reviewer_identity_id,
            reviewed_at=reviewed_at,
        )
    for memory_candidate in memory:
        _review_memory_candidate(
            db,
            candidate=memory_candidate,
            decision=memory_decisions[memory_candidate.id],
            reviewer_identity_id=reviewer_identity_id,
            reviewed_at=reviewed_at,
        )

    db.flush()
    _apply_record_metadata(db, record=record)
    _update_memory_review_state(db, record=record)
    db.commit()
    db.refresh(record)
    return record


def _load_metadata_candidates(
    db: Session, *, account_id: str, record_id: str, candidate_ids: set[str]
) -> list[models.DocumentMetadataCandidate]:
    if not candidate_ids:
        return []
    return (
        db.query(models.DocumentMetadataCandidate)
        .filter(
            models.DocumentMetadataCandidate.account_id == account_id,
            models.DocumentMetadataCandidate.record_id == record_id,
            models.DocumentMetadataCandidate.id.in_(candidate_ids),
        )
        .all()
    )


def _load_memory_candidates(
    db: Session, *, account_id: str, record_id: str, candidate_ids: set[str]
) -> list[models.MemoryCandidate]:
    if not candidate_ids:
        return []
    return (
        db.query(models.MemoryCandidate)
        .filter(
            models.MemoryCandidate.account_id == account_id,
            models.MemoryCandidate.record_id == record_id,
            models.MemoryCandidate.id.in_(candidate_ids),
        )
        .all()
    )


METADATA_MAX_LENGTHS = {
    "document_type": 120,
    "issuer": 240,
    "issuer_name": 240,
    "display_filename": 260,
}
PRESCRIPTION_EDIT_KEYS = frozenset(
    {
        "medication_name",
        "strength",
        "dosage_form",
        "dose",
        "route",
        "frequency",
        "duration",
        "instructions",
        "text",
    }
)


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _validate_metadata_edit(metadata_type: str, value: dict) -> dict:
    if metadata_type == "record_date":
        parsed = parse_iso_date(value)
        if parsed is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Report date must be a valid ISO date (YYYY-MM-DD).",
            )
        return {"date": parsed.isoformat()}
    text = value.get("text")
    if not isinstance(text, str):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Metadata replacement must include a non-empty text value.",
        )
    cleaned = text.strip()
    max_len = METADATA_MAX_LENGTHS.get(metadata_type, 240)
    if not cleaned or len(cleaned) > max_len or _has_control_chars(cleaned):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Metadata text must be 1 to {max_len} characters without control characters.",
        )
    return {"text": cleaned}


def _validate_memory_edit(subtype: str, value: dict) -> dict:
    if not value:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Memory replacement must be non-empty.",
        )
    if subtype == "documented_condition_candidate":
        text = value.get("text")
        if not isinstance(text, str) or not text.strip():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Condition replacement must include non-empty text.",
            )
        cleaned = text.strip()
        if len(cleaned) > 240 or _has_control_chars(cleaned):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Condition text must be 1 to 240 characters without control characters.",
            )
        return {"text": cleaned}
    if set(value) - PRESCRIPTION_EDIT_KEYS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Prescription replacement contains unsupported fields.",
        )
    cleaned_map: dict[str, str] = {}
    for key, entry in value.items():
        if entry is None:
            continue
        if isinstance(entry, bool) or not isinstance(entry, str):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Prescription replacement values must be non-empty text.",
            )
        cleaned_entry = entry.strip()
        if not cleaned_entry:
            continue
        if len(cleaned_entry) > 240 or _has_control_chars(cleaned_entry):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Prescription fields must be 1 to 240 characters without control characters.",
            )
        cleaned_map[key] = cleaned_entry
    if not cleaned_map:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Replacement must include at least one non-empty value.",
        )
    return cleaned_map


def _review_metadata_candidate(
    db: Session,
    *,
    candidate: models.DocumentMetadataCandidate,
    decision: ReviewCandidateDecision,
    reviewer_identity_id: str,
    reviewed_at: datetime,
) -> None:
    submitted_value = (
        _validate_metadata_edit(candidate.metadata_type, decision.value)
        if decision.action == "edit" and decision.value is not None
        else None
    )
    candidate.review_status = _review_status(decision)
    candidate.submitted_value = submitted_value
    db.add(
        models.DocumentMetadataReview(
            account_id=candidate.account_id,
            candidate_id=candidate.id,
            reviewer_identity_id=reviewer_identity_id,
            action=decision.action,
            submitted_value=submitted_value,
            reviewed_at=reviewed_at,
        )
    )


def _review_memory_candidate(
    db: Session,
    *,
    candidate: models.MemoryCandidate,
    decision: ReviewCandidateDecision,
    reviewer_identity_id: str,
    reviewed_at: datetime,
) -> None:
    submitted_value = (
        _validate_memory_edit(candidate.subtype, decision.value)
        if decision.action == "edit" and decision.value is not None
        else None
    )
    source_reference = (
        db.query(models.SourceReference)
        .filter(
            models.SourceReference.memory_candidate_id == candidate.id,
            models.SourceReference.account_id == candidate.account_id,
        )
        .order_by(models.SourceReference.id.asc())
        .first()
    )
    if candidate.subtype == "documented_condition_candidate" and decision.action != "ignore":
        if (
            not isinstance(candidate.exact_condition_text, str)
            or not candidate.exact_condition_text.strip()
            or source_reference is None
            or not source_reference.text_span.strip()
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Documented condition lacks verified literal source text.",
            )
    candidate.review_status = _review_status(decision)
    candidate.submitted_value = submitted_value
    db.add(
        models.MemoryCandidateReview(
            account_id=candidate.account_id,
            candidate_id=candidate.id,
            reviewer_identity_id=reviewer_identity_id,
            action=decision.action,
            submitted_value=submitted_value,
            reviewed_at=reviewed_at,
        )
    )

    prior_facts = (
        db.query(models.MemoryFact)
        .filter(
            models.MemoryFact.source_candidate_id == candidate.id,
            models.MemoryFact.is_active.is_(True),
        )
        .all()
    )
    if decision.action == "ignore":
        for fact in prior_facts:
            fact.is_active = False
            fact.superseded_at = reviewed_at
        return

    category = _memory_category(candidate.subtype)
    if category is None or candidate.profile_id is None or candidate.record_id is None:
        return
    value = (
        submitted_value
        if decision.action == "edit" and submitted_value is not None
        else candidate.original_value
    )
    title = candidate.label
    details: dict = dict(value)
    if candidate.subtype == "documented_condition_candidate":
        resolved_text = (
            str(value.get("text")).strip()
            if isinstance(value.get("text"), str) and str(value.get("text")).strip()
            else (candidate.exact_condition_text or candidate.label)
        )
        title = resolved_text[:240]
        details = {
            "text": resolved_text,
            "exact_condition_text": candidate.exact_condition_text,
            "reviewer_identity_id": reviewer_identity_id,
            "reviewed_at": reviewed_at.isoformat(),
        }
    elif candidate.subtype == "prescription_medication":
        med_name = value.get("medication_name") or value.get("text")
        if isinstance(med_name, str) and med_name.strip():
            title = med_name.strip()[:240]
    elif candidate.subtype == "prescription_instruction":
        instruction = value.get("instructions") or value.get("text")
        if isinstance(instruction, str) and instruction.strip():
            title = instruction.strip()[:240]

    new_fact = models.MemoryFact(
        account_id=candidate.account_id,
        profile_id=candidate.profile_id,
        source_record_id=candidate.record_id,
        source_candidate_id=candidate.id,
        source_reference_id=source_reference.id if source_reference else None,
        provenance="reviewed_candidate",
        category=category,
        title=title,
        details=details,
    )
    db.add(new_fact)
    db.flush()
    for fact in prior_facts:
        fact.is_active = False
        fact.superseded_by_id = new_fact.id
        fact.superseded_at = reviewed_at


def _review_status(decision: ReviewCandidateDecision) -> str:
    return {"confirm": "confirmed", "edit": "edited", "ignore": "ignored"}[decision.action]


def _memory_category(subtype: str) -> str | None:
    if subtype == "prescription_medication":
        return "medication"
    if subtype == "prescription_instruction":
        return "follow_up"
    if subtype == "documented_condition_candidate":
        return "condition"
    return None


def _apply_record_metadata(db: Session, *, record: models.MedicalRecord) -> None:
    ingestion = db.query(models.Ingestion).filter(models.Ingestion.id == record.ingestion_id).one()
    record.record_type = None
    record.record_date = None
    record.issuer_name = None
    if not ingestion.user_renamed:
        first_part = (
            db.query(models.IngestionPart)
            .filter(models.IngestionPart.ingestion_id == ingestion.id)
            .order_by(models.IngestionPart.ordinal.asc())
            .first()
        )
        fallback_name = first_part.original_filename if first_part else "medical-record"
        record.display_filename = fallback_name
        ingestion.display_filename = fallback_name

    trusted = (
        db.query(models.DocumentMetadataCandidate)
        .filter(
            models.DocumentMetadataCandidate.record_id == record.id,
            models.DocumentMetadataCandidate.review_status.in_(TRUSTED_STATUSES),
        )
        .order_by(models.DocumentMetadataCandidate.created_at.asc())
        .all()
    )
    for candidate in trusted:
        value = candidate.submitted_value or candidate.original_value
        if candidate.metadata_type == "document_type":
            record.record_type = value.get("text")
        elif candidate.metadata_type == "record_date":
            record.record_date = parse_iso_date(value)
        elif candidate.metadata_type in {"issuer", "issuer_name"}:
            record.issuer_name = value.get("text")
        elif candidate.metadata_type == "display_filename" and not ingestion.user_renamed:
            display_filename = value.get("text")
            if isinstance(display_filename, str) and display_filename:
                record.display_filename = display_filename
                ingestion.display_filename = display_filename


def _update_memory_review_state(db: Session, *, record: models.MedicalRecord) -> None:
    ingestion = db.query(models.Ingestion).filter(models.Ingestion.id == record.ingestion_id).one()
    recalculate_review_state(db, ingestion=ingestion)
