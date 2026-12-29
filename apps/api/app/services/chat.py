"""Profile-scoped conversational assistant service with trusted-memory grounding."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urlparse

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models
from app.ai.chat_provider import (
    ChatModelClient,
    ChatModelRequest,
    ChatTurn,
    ExternalRetrievalClient,
    ExternalSnippet,
    TrustedMemorySnippet,
    minimize_external_query,
)
from app.config import Settings
from app.schemas import (
    ChatConversationDetailRead,
    ChatConversationRead,
    ChatExternalCitationRead,
    ChatMessageRead,
    ChatPersonalCitationRead,
    ChatSendMessageResult,
    ProfileRead,
)
from app.services.common import require_profile
from app.services.memory import filter_permitted_memory_facts

TOMBSTONED_SOURCE_LABEL = "Source report is no longer available"
DEFAULT_CONVERSATION_TITLE = "New conversation"
MAX_EXTERNAL_URL_LENGTH = 2000


def _require_conversation(
    db: Session,
    *,
    account_id: str,
    conversation_id: str,
) -> models.ChatConversation:
    conversation = (
        db.query(models.ChatConversation)
        .filter(
            models.ChatConversation.id == conversation_id,
            models.ChatConversation.account_id == account_id,
        )
        .one_or_none()
    )
    if conversation is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found.",
        )
    return conversation


def _clean_text(value: str, *, max_length: int, field_name: str) -> str:
    cleaned = value.strip()
    if (
        not cleaned
        or len(cleaned) > max_length
        or any((ord(ch) < 32 and ch not in {"\n", "\r", "\t"}) or ord(ch) == 127 for ch in cleaned)
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{field_name} must be 1 to {max_length} characters without control characters.",
        )
    return cleaned


def _next_sequence_number(db: Session, *, account_id: str, conversation_id: str) -> int:
    current_max = (
        db.query(func.max(models.ChatMessage.sequence_number))
        .filter(
            models.ChatMessage.account_id == account_id,
            models.ChatMessage.conversation_id == conversation_id,
        )
        .scalar()
    )
    return int(current_max or 0) + 1


def create_conversation(
    db: Session,
    *,
    account_id: str,
    profile_id: str,
    title: str | None = None,
) -> models.ChatConversation:
    """Create a retained conversation immutably scoped to one owned family profile."""

    profile = require_profile(db, account_id=account_id, profile_id=profile_id)
    resolved_title = (
        _clean_text(title, max_length=200, field_name="Conversation title")
        if title is not None and title.strip()
        else DEFAULT_CONVERSATION_TITLE
    )
    conversation = models.ChatConversation(
        account_id=account_id,
        profile_id=profile.id,
        title=resolved_title,
        status="active",
    )
    db.add(conversation)
    db.commit()
    db.refresh(conversation)
    return conversation


def list_conversations(
    db: Session,
    *,
    account_id: str,
    profile_id: str,
) -> list[models.ChatConversation]:
    """List retained conversations for one owned family profile."""

    require_profile(db, account_id=account_id, profile_id=profile_id)
    return (
        db.query(models.ChatConversation)
        .filter(
            models.ChatConversation.account_id == account_id,
            models.ChatConversation.profile_id == profile_id,
        )
        .order_by(
            models.ChatConversation.updated_at.desc(),
            models.ChatConversation.created_at.desc(),
        )
        .all()
    )


def _is_valid_external_url(url: str) -> bool:
    cleaned = url.strip()
    if not cleaned or len(cleaned) > MAX_EXTERNAL_URL_LENGTH:
        return False
    parsed = urlparse(cleaned)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _serialize_messages(
    db: Session,
    *,
    account_id: str,
    messages: list[models.ChatMessage],
) -> list[ChatMessageRead]:
    if not messages:
        return []

    message_ids = [msg.id for msg in messages]
    personal_rows = (
        db.query(models.ChatPersonalCitation)
        .filter(
            models.ChatPersonalCitation.account_id == account_id,
            models.ChatPersonalCitation.message_id.in_(message_ids),
        )
        .order_by(models.ChatPersonalCitation.id.asc())
        .all()
    )
    external_rows = (
        db.query(models.ChatExternalCitation)
        .filter(
            models.ChatExternalCitation.account_id == account_id,
            models.ChatExternalCitation.message_id.in_(message_ids),
        )
        .order_by(models.ChatExternalCitation.id.asc())
        .all()
    )

    record_ids = {row.source_record_id for row in personal_rows if row.source_record_id is not None}
    tombstoned_record_ids: set[str] = set()
    if record_ids:
        tombstoned_record_ids = {
            record_id
            for (record_id,) in (
                db.query(models.MedicalRecord.id)
                .join(models.Ingestion, models.Ingestion.id == models.MedicalRecord.ingestion_id)
                .filter(
                    models.MedicalRecord.account_id == account_id,
                    models.MedicalRecord.id.in_(record_ids),
                    models.Ingestion.tombstoned_at.is_not(None),
                )
                .all()
            )
        }

    fact_ids = {row.memory_fact_id for row in personal_rows if row.memory_fact_id is not None}
    tombstoned_fact_ids: set[str] = set()
    if fact_ids:
        for fact in (
            db.query(models.MemoryFact)
            .filter(
                models.MemoryFact.account_id == account_id,
                models.MemoryFact.id.in_(fact_ids),
            )
            .all()
        ):
            if isinstance(fact.details, dict) and fact.details.get("tombstoned") is True:
                tombstoned_fact_ids.add(fact.id)

    personal_by_message: dict[str, list[ChatPersonalCitationRead]] = {}
    for row in personal_rows:
        tombstoned = (
            row.is_tombstoned
            or (row.source_record_id is not None and row.source_record_id in tombstoned_record_ids)
            or (row.memory_fact_id is not None and row.memory_fact_id in tombstoned_fact_ids)
        )
        personal_by_message.setdefault(row.message_id, []).append(
            ChatPersonalCitationRead(
                id=row.id,
                memory_fact_id=row.memory_fact_id,
                source_record_id=None if tombstoned else row.source_record_id,
                source_reference_id=None if tombstoned else row.source_reference_id,
                label=TOMBSTONED_SOURCE_LABEL if tombstoned else row.label,
                excerpt=None if tombstoned else row.excerpt,
                is_tombstoned=tombstoned,
                source_available=not tombstoned,
            )
        )

    external_by_message: dict[str, list[ChatExternalCitationRead]] = {}
    for ext in external_rows:
        external_by_message.setdefault(ext.message_id, []).append(
            ChatExternalCitationRead.model_validate(ext)
        )

    serialized: list[ChatMessageRead] = []
    for msg in messages:
        role: Literal["user", "assistant"] = "user" if msg.role == "user" else "assistant"
        msg_status: Literal["completed", "failed"] = (
            "failed" if msg.status == "failed" else "completed"
        )
        serialized.append(
            ChatMessageRead(
                id=msg.id,
                conversation_id=msg.conversation_id,
                role=role,
                content=msg.content,
                status=msg_status,
                provider_name=msg.provider_name,
                model_id=msg.model_id,
                failure_code=msg.failure_code,
                created_at=msg.created_at,
                personal_citations=personal_by_message.get(msg.id, []),
                external_citations=external_by_message.get(msg.id, []),
            )
        )
    return serialized


def get_conversation_detail(
    db: Session,
    *,
    account_id: str,
    conversation_id: str,
) -> ChatConversationDetailRead:
    """Return one owned conversation with ordered messages and resolved citation availability."""

    conversation = _require_conversation(db, account_id=account_id, conversation_id=conversation_id)
    profile = require_profile(db, account_id=account_id, profile_id=conversation.profile_id)
    messages = (
        db.query(models.ChatMessage)
        .filter(
            models.ChatMessage.account_id == account_id,
            models.ChatMessage.conversation_id == conversation.id,
        )
        .order_by(models.ChatMessage.sequence_number.asc())
        .all()
    )
    return ChatConversationDetailRead(
        conversation=ChatConversationRead.model_validate(conversation),
        profile=ProfileRead.model_validate(profile),
        messages=_serialize_messages(db, account_id=account_id, messages=messages),
    )


def _load_trusted_memory_snippets(
    db: Session,
    *,
    account_id: str,
    profile_id: str,
) -> tuple[list[TrustedMemorySnippet], dict[str, tuple[models.MemoryFact, TrustedMemorySnippet]]]:
    """Load ONLY active, permitted, non-tombstoned MemoryFact rows for the selected profile."""

    raw_facts = (
        db.query(models.MemoryFact)
        .filter(
            models.MemoryFact.account_id == account_id,
            models.MemoryFact.profile_id == profile_id,
            models.MemoryFact.is_active.is_(True),
        )
        .order_by(models.MemoryFact.created_at.desc())
        .all()
    )
    permitted = filter_permitted_memory_facts(db, raw_facts)

    record_ids = {fact.source_record_id for fact in permitted if fact.source_record_id is not None}
    active_records: dict[str, models.MedicalRecord] = {}
    tombstoned_record_ids: set[str] = set()
    if record_ids:
        rows = (
            db.query(models.MedicalRecord, models.Ingestion.tombstoned_at)
            .join(models.Ingestion, models.Ingestion.id == models.MedicalRecord.ingestion_id)
            .filter(
                models.MedicalRecord.account_id == account_id,
                models.MedicalRecord.id.in_(record_ids),
            )
            .all()
        )
        for record, tombstoned_at in rows:
            if tombstoned_at is not None:
                tombstoned_record_ids.add(record.id)
            else:
                active_records[record.id] = record

    ref_ids = {
        fact.source_reference_id for fact in permitted if fact.source_reference_id is not None
    }
    refs_by_id: dict[str, models.SourceReference] = {}
    if ref_ids:
        for ref in (
            db.query(models.SourceReference)
            .filter(
                models.SourceReference.account_id == account_id,
                models.SourceReference.id.in_(ref_ids),
            )
            .all()
        ):
            refs_by_id[ref.id] = ref

    snippets: list[TrustedMemorySnippet] = []
    fact_map: dict[str, tuple[models.MemoryFact, TrustedMemorySnippet]] = {}
    for fact in permitted:
        if fact.source_record_id is not None and fact.source_record_id in tombstoned_record_ids:
            continue
        if isinstance(fact.details, dict) and fact.details.get("tombstoned") is True:
            continue
        record = active_records.get(fact.source_record_id) if fact.source_record_id else None
        source_ref = refs_by_id.get(fact.source_reference_id) if fact.source_reference_id else None
        snippet = TrustedMemorySnippet(
            fact_id=fact.id,
            category=fact.category,
            title=fact.title,
            details=dict(fact.details) if isinstance(fact.details, dict) else {},
            provenance=fact.provenance,
            source_record_id=fact.source_record_id,
            source_record_label=record.display_filename if record is not None else None,
            source_reference_id=fact.source_reference_id,
            source_text_span=source_ref.text_span if source_ref is not None else None,
        )
        snippets.append(snippet)
        fact_map[fact.id] = (fact, snippet)
    return snippets, fact_map


def _detect_other_profile_mention(
    message: str,
    *,
    selected_profile: models.Profile,
    all_profiles: list[models.Profile],
    all_aliases: list[models.ProfileAlias],
) -> str | None:
    """Detect references to another owned family member by name, first-name token, or alias."""

    selected_terms: set[str] = set()
    if selected_profile.display_name.strip():
        selected_terms.add(selected_profile.display_name.strip().casefold())
        for part in re.split(r"[\s,]+", selected_profile.display_name.strip()):
            if part.strip():
                selected_terms.add(part.strip().casefold())
    for alias in all_aliases:
        if alias.profile_id == selected_profile.id and alias.name.strip():
            selected_terms.add(alias.name.strip().casefold())
            for part in re.split(r"[\s,]+", alias.name.strip()):
                if part.strip():
                    selected_terms.add(part.strip().casefold())

    aliases_by_profile: dict[str, list[str]] = {}
    for alias in all_aliases:
        if alias.profile_id != selected_profile.id and alias.name.strip():
            aliases_by_profile.setdefault(alias.profile_id, []).append(alias.name.strip())

    # Collect candidate terms mapped to the other profile's display_name, longest first.
    term_candidates: list[tuple[str, str]] = []
    for other in all_profiles:
        if other.id == selected_profile.id:
            continue
        display = other.display_name.strip()
        if not display:
            continue
        candidates: list[str] = [display]
        first_tokens = [tok.strip() for tok in re.split(r"[\s,]+", display) if tok.strip()]
        if first_tokens and len(first_tokens[0]) >= 3:
            candidates.append(first_tokens[0])
        for alias_name in aliases_by_profile.get(other.id, []):
            candidates.append(alias_name)
        for term in candidates:
            if term.casefold() in selected_terms:
                continue
            term_candidates.append((term, display))

    for term, display in sorted(term_candidates, key=lambda pair: len(pair[0]), reverse=True):
        if re.search(rf"(?<!\w){re.escape(term)}(?:'s|’s)?(?!\w)", message, re.IGNORECASE):
            return display
    return None


def _generate_assistant_turn(
    db: Session,
    *,
    account_id: str,
    conversation: models.ChatConversation,
    profile: models.Profile,
    user_message_content: str,
    before_sequence_number: int,
    use_external_retrieval: bool,
    settings: Settings,
    chat_client: ChatModelClient,
    external_client: ExternalRetrievalClient,
    existing_assistant_message: models.ChatMessage | None = None,
) -> models.ChatMessage:
    now = datetime.now(UTC)
    assistant_msg = existing_assistant_message
    if assistant_msg is None:
        assistant_msg = models.ChatMessage(
            account_id=account_id,
            conversation_id=conversation.id,
            sequence_number=_next_sequence_number(
                db, account_id=account_id, conversation_id=conversation.id
            ),
            role="assistant",
            content="",
            status="failed",
        )
        db.add(assistant_msg)
        db.flush()
    else:
        (
            db.query(models.ChatPersonalCitation)
            .filter(
                models.ChatPersonalCitation.account_id == account_id,
                models.ChatPersonalCitation.message_id == assistant_msg.id,
            )
            .delete(synchronize_session=False)
        )
        (
            db.query(models.ChatExternalCitation)
            .filter(
                models.ChatExternalCitation.account_id == account_id,
                models.ChatExternalCitation.message_id == assistant_msg.id,
            )
            .delete(synchronize_session=False)
        )

    all_profiles = db.query(models.Profile).filter(models.Profile.account_id == account_id).all()
    all_aliases = (
        db.query(models.ProfileAlias).filter(models.ProfileAlias.account_id == account_id).all()
    )

    # Provider-neutral cross-profile refusal BEFORE any external retrieval or LLM call.
    mentioned_other = _detect_other_profile_mention(
        user_message_content,
        selected_profile=profile,
        all_profiles=all_profiles,
        all_aliases=all_aliases,
    )
    if mentioned_other is not None:
        assistant_msg.content = (
            f"This conversation is scoped only to {profile.display_name}. "
            f"I cannot access or share private records for {mentioned_other} here. "
            f"Please start or open a separate conversation under {mentioned_other}'s profile."
        )
        assistant_msg.status = "completed"
        assistant_msg.failure_code = None
        assistant_msg.provider_name = "policy"
        assistant_msg.model_id = None
        conversation.updated_at = now
        db.commit()
        db.refresh(assistant_msg)
        return assistant_msg

    trusted_snippets, fact_map = _load_trusted_memory_snippets(
        db, account_id=account_id, profile_id=profile.id
    )

    all_profile_names = [p.display_name for p in all_profiles if p.display_name.strip()]
    alias_names = [a.name for a in all_aliases if a.name.strip()]

    # Only include completed turns strictly preceding the current user turn.
    prior_messages = (
        db.query(models.ChatMessage)
        .filter(
            models.ChatMessage.account_id == account_id,
            models.ChatMessage.conversation_id == conversation.id,
            models.ChatMessage.status == "completed",
            models.ChatMessage.sequence_number < before_sequence_number,
        )
        .order_by(models.ChatMessage.sequence_number.asc())
        .all()
    )
    history = [
        ChatTurn(
            role="user" if msg.role == "user" else "assistant",
            content=msg.content,
        )
        for msg in prior_messages[-12:]
    ]

    external_snippets: list[ExternalSnippet] = []
    external_attempted = False
    external_failed = False
    if use_external_retrieval or settings.chat_external_retrieval_enabled:
        minimized_query = minimize_external_query(
            user_message_content,
            profile_names=all_profile_names,
            aliases=alias_names,
        )
        if minimized_query:
            external_attempted = True
            try:
                raw_snippets = external_client.search(minimized_query)
                external_snippets = [
                    snippet for snippet in raw_snippets if _is_valid_external_url(snippet.url)
                ]
            except Exception:
                external_failed = True
                external_snippets = []

    model_request = ChatModelRequest(
        profile_name=profile.display_name,
        profile_relationship=profile.relationship,
        user_message=user_message_content,
        history=history,
        trusted_memory=trusted_snippets,
        external_snippets=external_snippets,
        external_retrieval_attempted=external_attempted,
        external_retrieval_failed=external_failed,
    )

    try:
        result = chat_client.generate_reply(model_request)
        if not result.content or not result.content.strip():
            raise RuntimeError("Empty assistant response.")
    except Exception:
        raw_provider = getattr(chat_client, "provider_name", settings.chat_provider)
        raw_model = getattr(chat_client, "model_id", settings.chat_model_id)
        assistant_msg.content = ""
        assistant_msg.status = "failed"
        assistant_msg.failure_code = "generation_failed"
        assistant_msg.provider_name = str(raw_provider)[:80] if raw_provider else None
        assistant_msg.model_id = str(raw_model)[:160] if raw_model else None
        conversation.updated_at = now
        db.commit()
        db.refresh(assistant_msg)
        return assistant_msg

    assistant_msg.content = result.content.strip()
    assistant_msg.status = "completed"
    assistant_msg.failure_code = None
    assistant_msg.provider_name = result.provider_name[:80] if result.provider_name else None
    assistant_msg.model_id = result.model_id[:160] if result.model_id else None

    # Validate personal citations strictly against retrieved trusted memory and prefer
    # server-verified labels and source excerpts over model-supplied strings.
    seen_fact_ids: set[str] = set()
    for draft in result.personal_citations:
        entry = fact_map.get(draft.memory_fact_id)
        if entry is None:
            continue
        fact, verified_snippet = entry
        if fact.id in seen_fact_ids:
            continue
        seen_fact_ids.add(fact.id)
        verified_label = (
            f"{fact.title} — {verified_snippet.source_record_label}"
            if verified_snippet.source_record_label
            else f"{fact.title} (user-attested)"
        )
        verified_excerpt = verified_snippet.source_text_span or (
            str(fact.details.get("text")).strip()
            if isinstance(fact.details, dict) and fact.details.get("text")
            else None
        )
        db.add(
            models.ChatPersonalCitation(
                account_id=account_id,
                message_id=assistant_msg.id,
                memory_fact_id=fact.id,
                source_record_id=fact.source_record_id,
                source_reference_id=fact.source_reference_id,
                label=verified_label[:240],
                excerpt=verified_excerpt,
                is_tombstoned=False,
            )
        )

    # Validate external citations strictly against actually fetched external snippets
    # and prefer server-verified title, publisher, snippet, and fetched_at.
    external_by_url = {snippet.url.strip(): snippet for snippet in external_snippets}
    seen_urls: set[str] = set()
    for ext_draft in result.external_citations:
        cleaned_url = ext_draft.url.strip()
        if (
            not _is_valid_external_url(cleaned_url)
            or cleaned_url not in external_by_url
            or cleaned_url in seen_urls
        ):
            continue
        seen_urls.add(cleaned_url)
        matched_snippet = external_by_url[cleaned_url]
        verified_publisher = (
            matched_snippet.publisher.strip()[:200] if matched_snippet.publisher else None
        )
        db.add(
            models.ChatExternalCitation(
                account_id=account_id,
                message_id=assistant_msg.id,
                title=matched_snippet.title.strip()[:300],
                url=cleaned_url,
                publisher=verified_publisher,
                snippet=matched_snippet.snippet,
                fetched_at=matched_snippet.fetched_at,
            )
        )

    conversation.updated_at = now
    db.commit()
    db.refresh(assistant_msg)
    return assistant_msg


def send_conversation_message(
    db: Session,
    *,
    account_id: str,
    conversation_id: str,
    content: str,
    use_external_retrieval: bool,
    settings: Settings,
    chat_client: ChatModelClient,
    external_client: ExternalRetrievalClient,
) -> ChatSendMessageResult:
    """Persist a user message and generate a grounded assistant reply for the scoped profile."""

    conversation = _require_conversation(db, account_id=account_id, conversation_id=conversation_id)
    profile = require_profile(db, account_id=account_id, profile_id=conversation.profile_id)
    cleaned_content = _clean_text(content, max_length=4000, field_name="Message content")

    user_seq = _next_sequence_number(db, account_id=account_id, conversation_id=conversation.id)
    user_msg = models.ChatMessage(
        account_id=account_id,
        conversation_id=conversation.id,
        sequence_number=user_seq,
        role="user",
        content=cleaned_content,
        status="completed",
    )
    db.add(user_msg)
    if conversation.title == DEFAULT_CONVERSATION_TITLE:
        conversation.title = (
            cleaned_content.splitlines()[0][:80].strip() or DEFAULT_CONVERSATION_TITLE
        )
    db.commit()
    db.refresh(user_msg)

    assistant_msg = _generate_assistant_turn(
        db,
        account_id=account_id,
        conversation=conversation,
        profile=profile,
        user_message_content=cleaned_content,
        before_sequence_number=user_msg.sequence_number,
        use_external_retrieval=use_external_retrieval,
        settings=settings,
        chat_client=chat_client,
        external_client=external_client,
    )
    db.refresh(conversation)
    serialized = _serialize_messages(db, account_id=account_id, messages=[user_msg, assistant_msg])
    return ChatSendMessageResult(
        conversation=ChatConversationRead.model_validate(conversation),
        user_message=serialized[0],
        assistant_message=serialized[1],
    )


def retry_conversation_message(
    db: Session,
    *,
    account_id: str,
    conversation_id: str,
    message_id: str,
    use_external_retrieval: bool,
    settings: Settings,
    chat_client: ChatModelClient,
    external_client: ExternalRetrievalClient,
) -> ChatMessageRead:
    """Retry a failed assistant message in place using the preceding user prompt."""

    conversation = _require_conversation(db, account_id=account_id, conversation_id=conversation_id)
    profile = require_profile(db, account_id=account_id, profile_id=conversation.profile_id)
    target = (
        db.query(models.ChatMessage)
        .filter(
            models.ChatMessage.id == message_id,
            models.ChatMessage.conversation_id == conversation.id,
            models.ChatMessage.account_id == account_id,
        )
        .one_or_none()
    )
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Message not found.",
        )
    if target.role != "assistant" or target.status != "failed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only failed assistant messages can be retried.",
        )

    preceding_user = (
        db.query(models.ChatMessage)
        .filter(
            models.ChatMessage.account_id == account_id,
            models.ChatMessage.conversation_id == conversation.id,
            models.ChatMessage.role == "user",
            models.ChatMessage.sequence_number < target.sequence_number,
        )
        .order_by(models.ChatMessage.sequence_number.desc())
        .first()
    )
    if preceding_user is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No user prompt found for this message.",
        )

    updated = _generate_assistant_turn(
        db,
        account_id=account_id,
        conversation=conversation,
        profile=profile,
        user_message_content=preceding_user.content,
        before_sequence_number=preceding_user.sequence_number,
        use_external_retrieval=use_external_retrieval,
        settings=settings,
        chat_client=chat_client,
        external_client=external_client,
        existing_assistant_message=target,
    )
    return _serialize_messages(db, account_id=account_id, messages=[updated])[0]
