"""Provider-neutral conversational assistant and external-retrieval interfaces."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol

from app.config import Settings

CHAT_LOCAL_ALLOWED_ENVIRONMENTS = frozenset({"local", "test"})

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_ABHA_RE = re.compile(r"\b[A-Za-z0-9._-]+@(?:abdm|sbx)\b", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{1,2}-\d{1,2}\b")
_SLASH_DATE_RE = re.compile(r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b")
_MONTH_NAMES = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_MONTH_DATE_RE = re.compile(
    rf"\b(?:\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH_NAMES}(?:,?\s+\d{{2,4}})?|"
    rf"{_MONTH_NAMES}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{2,4}})?)\b",
    re.IGNORECASE,
)
_LABELLED_ID_RE = re.compile(
    r"\b(?:mrn|uhid|abha|patient\s*id|dob|id|phone|mobile|tel)(?:[\s:#-]+|(?=\d))[A-Za-z0-9-]{3,}\b",
    re.IGNORECASE,
)
_PHONE_OR_ID_NUM_RE = re.compile(r"\b\+?\d[\d\s-]{6,}\d\b")
_LONG_DIGITS_RE = re.compile(r"\b\d{4,}\b")
_WHITESPACE_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[a-z0-9]{3,}")

_STOP_WORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "have",
        "has",
        "what",
        "which",
        "about",
        "are",
        "was",
        "were",
        "does",
        "did",
        "can",
        "could",
        "would",
        "should",
        "any",
        "show",
        "tell",
        "please",
        "my",
        "our",
        "their",
        "his",
        "her",
    }
)


class ChatProviderConfigurationError(RuntimeError):
    """Raised when no supported Chat provider is configured for the active environment."""


class ChatProviderError(RuntimeError):
    """Raised when a configured Chat provider fails during answer generation."""


@dataclass(frozen=True)
class TrustedMemorySnippet:
    fact_id: str
    category: str
    title: str
    details: dict
    provenance: str
    source_record_id: str | None = None
    source_record_label: str | None = None
    source_reference_id: str | None = None
    source_text_span: str | None = None


@dataclass(frozen=True)
class ExternalSnippet:
    title: str
    url: str
    publisher: str | None
    snippet: str | None
    fetched_at: datetime


@dataclass(frozen=True)
class ChatTurn:
    role: Literal["user", "assistant"]
    content: str


@dataclass(frozen=True)
class ChatPersonalCitationDraft:
    memory_fact_id: str
    label: str
    excerpt: str | None = None


@dataclass(frozen=True)
class ChatExternalCitationDraft:
    title: str
    url: str
    publisher: str | None = None
    snippet: str | None = None
    fetched_at: datetime | None = None


@dataclass(frozen=True)
class ChatModelRequest:
    profile_name: str
    profile_relationship: str
    user_message: str
    history: list[ChatTurn]
    trusted_memory: list[TrustedMemorySnippet]
    external_snippets: list[ExternalSnippet] = field(default_factory=list)
    external_retrieval_attempted: bool = False
    external_retrieval_failed: bool = False


@dataclass(frozen=True)
class ChatModelResult:
    content: str
    provider_name: str
    model_id: str
    personal_citations: list[ChatPersonalCitationDraft] = field(default_factory=list)
    external_citations: list[ChatExternalCitationDraft] = field(default_factory=list)


class ChatModelClient(Protocol):
    def generate_reply(self, request: ChatModelRequest) -> ChatModelResult: ...


class ExternalRetrievalClient(Protocol):
    def search(self, minimized_query: str) -> list[ExternalSnippet]: ...


def minimize_external_query(
    user_message: str,
    *,
    profile_names: Iterable[str] = (),
    aliases: Iterable[str] = (),
    extra_identifiers: Iterable[str] = (),
) -> str:
    """Strip direct personal identifiers, names, dates, and emails before external search."""

    cleaned = user_message.strip()
    if not cleaned:
        return ""

    cleaned = _EMAIL_RE.sub(" ", cleaned)
    cleaned = _ABHA_RE.sub(" ", cleaned)
    cleaned = _LABELLED_ID_RE.sub(" ", cleaned)
    cleaned = _ISO_DATE_RE.sub(" ", cleaned)
    cleaned = _SLASH_DATE_RE.sub(" ", cleaned)
    cleaned = _MONTH_DATE_RE.sub(" ", cleaned)
    cleaned = _PHONE_OR_ID_NUM_RE.sub(" ", cleaned)
    cleaned = _LONG_DIGITS_RE.sub(" ", cleaned)

    candidates: set[str] = set()
    for raw in (*profile_names, *aliases, *extra_identifiers):
        text = raw.strip()
        if not text:
            continue
        candidates.add(text)
        for part in re.split(r"[\s,]+", text):
            part_clean = part.strip()
            if len(part_clean) >= 2:
                candidates.add(part_clean)

    for term in sorted(candidates, key=len, reverse=True):
        pattern = re.compile(rf"(?<!\w){re.escape(term)}(?:'s|’s)?(?!\w)", re.IGNORECASE)
        cleaned = pattern.sub(" ", cleaned)

    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" ,.;:?!-")
    return cleaned[:240]


class NoopExternalRetrievalClient:
    """Default external retrieval client returning no snippets when external search is disabled."""

    def search(self, minimized_query: str) -> list[ExternalSnippet]:
        return []


def _tokenize(text: str) -> set[str]:
    return {tok for tok in _TOKEN_RE.findall(text.casefold()) if tok not in _STOP_WORDS}


def _select_relevant_memory(
    user_message: str,
    trusted_memory: list[TrustedMemorySnippet],
) -> list[TrustedMemorySnippet]:
    if not trusted_memory:
        return []
    query_tokens = _tokenize(user_message)
    matched: list[TrustedMemorySnippet] = []
    for fact in trusted_memory:
        haystack = " ".join(
            [
                fact.category,
                fact.title,
                " ".join(str(v) for v in fact.details.values() if v is not None),
                fact.source_text_span or "",
            ]
        )
        fact_tokens = _tokenize(haystack)
        if query_tokens & fact_tokens:
            matched.append(fact)
    if matched:
        return matched

    general_cues = (
        "summary",
        "overview",
        "record",
        "records",
        "history",
        "condition",
        "conditions",
        "medication",
        "medications",
        "medicine",
        "medicines",
        "taking",
        "diagnosis",
        "diagnosed",
        "follow",
    )
    lowered = user_message.casefold()
    if any(cue in lowered for cue in general_cues):
        return trusted_memory
    return []


class LocalDeterministicChatClient:
    """Deterministic local/test chat client grounded strictly in provided trusted memory."""

    provider_name = "local"

    def __init__(self, *, model_id: str = "local-deterministic-v1") -> None:
        self.model_id = model_id

    def generate_reply(self, request: ChatModelRequest) -> ChatModelResult:
        sections: list[str] = []
        personal_citations: list[ChatPersonalCitationDraft] = []
        external_citations: list[ChatExternalCitationDraft] = []

        relevant_facts = _select_relevant_memory(request.user_message, request.trusted_memory)
        if relevant_facts:
            fact_lines: list[str] = []
            for fact in relevant_facts:
                source_note = (
                    f" (source: {fact.source_record_label})"
                    if fact.source_record_label
                    else " (user-attested)"
                )
                fact_lines.append(f"- [{fact.category}] {fact.title}{source_note}")
                label = (
                    f"{fact.title} — {fact.source_record_label}"
                    if fact.source_record_label
                    else f"{fact.title} (user-attested)"
                )
                excerpt = fact.source_text_span or (
                    str(fact.details.get("text")) if fact.details.get("text") else None
                )
                personal_citations.append(
                    ChatPersonalCitationDraft(
                        memory_fact_id=fact.fact_id,
                        label=label[:240],
                        excerpt=excerpt,
                    )
                )
            sections.append(
                f"From reviewed records for {request.profile_name}:\n" + "\n".join(fact_lines)
            )
        else:
            sections.append(
                f"From reviewed records for {request.profile_name}: "
                "The reviewed personal records do not provide evidence to answer this question."
            )

        if request.external_snippets:
            ext_lines: list[str] = []
            for snippet in request.external_snippets:
                publisher_suffix = f" ({snippet.publisher})" if snippet.publisher else ""
                summary = f": {snippet.snippet}" if snippet.snippet else ""
                ext_lines.append(f"- {snippet.title}{publisher_suffix}{summary}")
                external_citations.append(
                    ChatExternalCitationDraft(
                        title=snippet.title,
                        url=snippet.url,
                        publisher=snippet.publisher,
                        snippet=snippet.snippet,
                        fetched_at=snippet.fetched_at,
                    )
                )
            sections.append("From external medical references:\n" + "\n".join(ext_lines))
        elif request.external_retrieval_failed:
            sections.append(
                "From external medical references: External reference retrieval is currently "
                "unavailable, so no external sources could be verified."
            )
        elif request.external_retrieval_attempted:
            sections.append(
                "From external medical references: No supporting external references were found "
                "for this query."
            )

        return ChatModelResult(
            content="\n\n".join(sections),
            provider_name=self.provider_name,
            model_id=self.model_id,
            personal_citations=personal_citations,
            external_citations=external_citations,
        )


def build_chat_client(settings: Settings) -> ChatModelClient:
    """Resolve the configured Chat model client, failing closed when misconfigured."""

    provider = settings.chat_provider.strip().lower()
    env = settings.environment.strip().lower()
    if provider == "local":
        if env not in CHAT_LOCAL_ALLOWED_ENVIRONMENTS:
            raise ChatProviderConfigurationError(
                "Local deterministic chat provider is permitted only in 'local' or 'test' "
                "environments. Configure a supported production chat provider."
            )
        return LocalDeterministicChatClient(
            model_id=settings.chat_model_id or "local-deterministic-v1"
        )
    raise ChatProviderConfigurationError(
        f"Chat provider is not configured or unsupported: {settings.chat_provider}"
    )


def build_external_retrieval_client(settings: Settings) -> ExternalRetrievalClient:
    """Resolve the configured external retrieval client, failing closed when misconfigured."""

    provider = settings.chat_external_retrieval_provider.strip().lower()
    env = settings.environment.strip().lower()
    if provider == "noop":
        if settings.chat_external_retrieval_enabled and env not in CHAT_LOCAL_ALLOWED_ENVIRONMENTS:
            raise ChatProviderConfigurationError(
                "External retrieval is enabled in production without a configured "
                "external retrieval provider."
            )
        return NoopExternalRetrievalClient()
    raise ChatProviderConfigurationError(
        "External retrieval provider is not configured or unsupported: "
        f"{settings.chat_external_retrieval_provider}"
    )
