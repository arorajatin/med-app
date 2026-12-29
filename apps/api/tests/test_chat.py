"""Tests for the provider-neutral, profile-scoped conversational assistant."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from document_fixtures import pdf_bytes
from fastapi.testclient import TestClient

from app import models
from app.ai.chat_provider import (
    ChatExternalCitationDraft,
    ChatModelRequest,
    ChatModelResult,
    ChatPersonalCitationDraft,
    ChatProviderConfigurationError,
    ExternalSnippet,
    build_chat_client,
    build_external_retrieval_client,
    minimize_external_query,
)
from app.api.deps import get_chat_client, get_external_retrieval_client
from app.config import Settings, get_settings
from app.database import get_db

OWNER = "chat-owner"
OTHER_ACCOUNT = "chat-other"


def auth(user_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {user_id}"}


def _create_profile(client: TestClient, user_id: str, name: str, relationship: str) -> dict:
    resp = client.post(
        "/profiles",
        headers=auth(user_id),
        json={"display_name": name, "relationship": relationship},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _upload_and_assign_report(
    client: TestClient,
    user_id: str,
    profile_id: str,
    filename: str,
    body_text: bytes,
) -> tuple[dict, dict, dict]:
    upload = client.post(
        "/ingestions/direct-file",
        headers=auth(user_id),
        files={"uploads": (filename, pdf_bytes(body_text), "application/pdf")},
        data={"provisional_profile_id": profile_id},
    )
    assert upload.status_code == 201, upload.text
    ingestion = upload.json()["ingestion"]
    record = upload.json()["record"]
    if record is None:
        assign = client.post(
            f"/ingestions/{ingestion['id']}/assignment/{profile_id}",
            headers=auth(user_id),
        )
        assert assign.status_code == 200, assign.text
        record = assign.json()
    extraction = client.get(f"/records/{record['id']}/extraction", headers=auth(user_id)).json()
    return ingestion, record, extraction


def _seed_documented_condition_candidate(
    *,
    account_id: str,
    profile_id: str,
    ingestion_id: str,
    record_id: str,
    attempt_id: str,
    part_id: str,
    condition_text: str,
) -> str:
    with next(get_db()) as db:
        candidate = models.MemoryCandidate(
            account_id=account_id,
            ingestion_id=ingestion_id,
            record_id=record_id,
            profile_id=profile_id,
            attempt_id=attempt_id,
            subtype="documented_condition_candidate",
            label="Documented condition",
            original_value={"text": condition_text},
            exact_condition_text=condition_text,
            confidence=0.95,
            review_status="pending",
        )
        db.add(candidate)
        db.flush()
        db.add(
            models.SourceReference(
                account_id=account_id,
                part_id=part_id,
                memory_candidate_id=candidate.id,
                logical_page=1,
                text_span=f"Diagnosis: {condition_text}",
                bounding_polygon=[[0.1, 0.1], [0.5, 0.1], [0.5, 0.2], [0.1, 0.2]],
            )
        )
        db.commit()
        return candidate.id


def test_profile_scoped_conversation_lifecycle_and_cross_account_isolation(client: TestClient):
    asha = _create_profile(client, OWNER, "Asha", "self")
    _create_profile(client, OTHER_ACCOUNT, "Vikram", "self")

    created = client.post(
        f"/profiles/{asha['id']}/conversations",
        headers=auth(OWNER),
        json={"title": "Asha check-in"},
    )
    assert created.status_code == 201, created.text
    conv = created.json()
    assert conv["profile_id"] == asha["id"]
    assert conv["title"] == "Asha check-in"
    assert conv["status"] == "active"

    listed = client.get(f"/profiles/{asha['id']}/conversations", headers=auth(OWNER))
    assert listed.status_code == 200
    assert [c["id"] for c in listed.json()] == [conv["id"]]

    # Foreign profile & foreign conversation return 404
    assert (
        client.post(
            f"/profiles/{asha['id']}/conversations", headers=auth(OTHER_ACCOUNT)
        ).status_code
        == 404
    )
    assert (
        client.get(f"/profiles/{asha['id']}/conversations", headers=auth(OTHER_ACCOUNT)).status_code
        == 404
    )
    assert (
        client.get(f"/conversations/{conv['id']}", headers=auth(OTHER_ACCOUNT)).status_code == 404
    )
    assert (
        client.post(
            f"/conversations/{conv['id']}/messages",
            headers=auth(OTHER_ACCOUNT),
            json={"content": "hello"},
        ).status_code
        == 404
    )


def test_cross_profile_isolation_and_no_evidence_graceful_reply(client: TestClient):
    asha = _create_profile(client, OWNER, "Asha", "self")
    ravi = _create_profile(client, OWNER, "Ravi", "spouse")

    # Add user-attested condition ONLY for Ravi
    resp = client.put(
        f"/profiles/{ravi['id']}/attested-conditions",
        headers=auth(OWNER),
        json={"entries": [{"title": "Hypertension"}]},
    )
    assert resp.status_code == 200

    # Start conversation scoped to Asha (who has NO trusted memory)
    conv = client.post(f"/profiles/{asha['id']}/conversations", headers=auth(OWNER)).json()

    # 1. Asking about Asha with no trusted memory -> graceful no-evidence reply, no citations
    no_ev = client.post(
        f"/conversations/{conv['id']}/messages",
        headers=auth(OWNER),
        json={"content": "What conditions are in my records?"},
    )
    assert no_ev.status_code == 201, no_ev.text
    assistant_msg = no_ev.json()["assistant_message"]
    assert assistant_msg["status"] == "completed"
    assert "do not provide evidence" in assistant_msg["content"].lower()
    assert "Hypertension" not in assistant_msg["content"]
    assert assistant_msg["personal_citations"] == []

    # 2. Asking about Ravi inside Asha's conversation -> refuses cross-profile leak
    cross = client.post(
        f"/conversations/{conv['id']}/messages",
        headers=auth(OWNER),
        json={"content": "What conditions does Ravi have?"},
    )
    assert cross.status_code == 201, cross.text
    cross_msg = cross.json()["assistant_message"]
    assert "Hypertension" not in cross_msg["content"]
    assert "Asha" in cross_msg["content"]
    assert "Ravi" in cross_msg["content"]
    assert cross_msg["personal_citations"] == []

    # 3. Reopening conversation preserves order and immutable profile scope
    detail = client.get(f"/conversations/{conv['id']}", headers=auth(OWNER)).json()
    assert detail["conversation"]["profile_id"] == asha["id"]
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant", "user", "assistant"]


def test_excludes_unreviewed_observations_and_pending_or_ignored_candidates_and_cites_confirmed(
    client: TestClient,
):
    asha = _create_profile(client, OWNER, "Asha", "self")
    account_id = client.get("/account", headers=auth(OWNER)).json()["id"]

    ingestion, record, extraction = _upload_and_assign_report(
        client,
        OWNER,
        asha["id"],
        "asha-labs.pdf",
        b"Lab report for Asha\nHemoglobin 13.2 g/dL\nRx: Metformin 500 mg daily",
    )
    # Confirm there is an unreviewed metric observation (Hemoglobin)
    assert len(extraction["observations"]) >= 1
    attempt_id = extraction["attempts"][0]["id"]
    part_id = extraction["parts"][0]["id"]

    pending_cond_id = _seed_documented_condition_candidate(
        account_id=account_id,
        profile_id=asha["id"],
        ingestion_id=ingestion["id"],
        record_id=record["id"],
        attempt_id=attempt_id,
        part_id=part_id,
        condition_text="Type 2 Diabetes",
    )
    ignored_cond_id = _seed_documented_condition_candidate(
        account_id=account_id,
        profile_id=asha["id"],
        ingestion_id=ingestion["id"],
        record_id=record["id"],
        attempt_id=attempt_id,
        part_id=part_id,
        condition_text="Hypothyroidism",
    )

    # Ignore the second condition candidate
    ignore_resp = client.patch(
        f"/records/{record['id']}/review",
        headers=auth(OWNER),
        json={
            "decisions": [
                {
                    "candidate_type": "memory",
                    "candidate_id": ignored_cond_id,
                    "action": "ignore",
                }
            ]
        },
    )
    assert ignore_resp.status_code == 200, ignore_resp.text

    conv = client.post(f"/profiles/{asha['id']}/conversations", headers=auth(OWNER)).json()

    # Ask about Hemoglobin (unreviewed observation), Type 2 Diabetes (pending), Hypothyroidism (ignored)
    before = client.post(
        f"/conversations/{conv['id']}/messages",
        headers=auth(OWNER),
        json={"content": "What does my record say about Hemoglobin, Diabetes, or Hypothyroidism?"},
    )
    assert before.status_code == 201
    before_msg = before.json()["assistant_message"]
    assert "Hemoglobin" not in before_msg["content"]
    assert "Type 2 Diabetes" not in before_msg["content"]
    assert "Hypothyroidism" not in before_msg["content"]
    assert before_msg["personal_citations"] == []

    # Now confirm the Type 2 Diabetes documented condition candidate
    confirm_resp = client.patch(
        f"/records/{record['id']}/review",
        headers=auth(OWNER),
        json={
            "decisions": [
                {
                    "candidate_type": "memory",
                    "candidate_id": pending_cond_id,
                    "action": "confirm",
                }
            ]
        },
    )
    assert confirm_resp.status_code == 200, confirm_resp.text

    # Ask again -> now Type 2 Diabetes is trusted and cited with memory fact, source record, and source reference
    after = client.post(
        f"/conversations/{conv['id']}/messages",
        headers=auth(OWNER),
        json={"content": "What does my record say about Diabetes?"},
    )
    assert after.status_code == 201
    after_msg = after.json()["assistant_message"]
    assert "Type 2 Diabetes" in after_msg["content"]
    assert "Hypothyroidism" not in after_msg["content"]
    assert len(after_msg["personal_citations"]) == 1
    citation = after_msg["personal_citations"][0]
    assert citation["source_record_id"] == record["id"]
    assert citation["source_reference_id"] is not None
    assert citation["memory_fact_id"] is not None
    assert citation["source_available"] is True
    assert citation["is_tombstoned"] is False

    # Delete the report -> citation becomes non-PHI tombstone
    deleted = client.delete(f"/ingestions/{ingestion['id']}", headers=auth(OWNER))
    assert deleted.status_code == 200, deleted.text

    reopened = client.get(f"/conversations/{conv['id']}", headers=auth(OWNER)).json()
    reopened_assistant = [m for m in reopened["messages"] if m["id"] == after_msg["id"]][0]
    assert len(reopened_assistant["personal_citations"]) == 1
    tomb = reopened_assistant["personal_citations"][0]
    assert tomb["source_available"] is False
    assert tomb["is_tombstoned"] is True
    assert tomb["label"] == "Source report is no longer available"
    assert tomb["excerpt"] is None
    assert tomb["source_record_id"] is None
    assert tomb["source_reference_id"] is None


def test_external_retrieval_deidentification_attribution_and_failure_handling(client: TestClient):
    asha = _create_profile(client, OWNER, "Asha Rao", "self")
    client.put(
        f"/profiles/{asha['id']}/aliases",
        headers=auth(OWNER),
        json={"aliases": ["Asha R"]},
    )
    client.put(
        f"/profiles/{asha['id']}/attested-conditions",
        headers=auth(OWNER),
        json={"entries": [{"title": "Asthma"}]},
    )

    recorded_queries: list[str] = []

    class FakeExternalClient:
        def search(self, minimized_query: str) -> list[ExternalSnippet]:
            recorded_queries.append(minimized_query)
            return [
                ExternalSnippet(
                    title="WHO Asthma Fact Sheet",
                    url="https://www.who.int/news-room/fact-sheets/detail/asthma",
                    publisher="WHO",
                    snippet="Asthma is a chronic lung condition.",
                    fetched_at=datetime.now(UTC),
                )
            ]

    client.app.dependency_overrides[get_external_retrieval_client] = lambda: FakeExternalClient()
    try:
        conv = client.post(f"/profiles/{asha['id']}/conversations", headers=auth(OWNER)).json()
        resp = client.post(
            f"/conversations/{conv['id']}/messages",
            headers=auth(OWNER),
            json={
                "content": (
                    "What is asthma guidance for Asha Rao (asha@example.com, "
                    "ABHA asha@abdm, DOB 1990-04-12, MRN 998877)?"
                ),
                "use_external_retrieval": True,
            },
        )
        assert resp.status_code == 201, resp.text
        assert len(recorded_queries) == 1
        sent_query = recorded_queries[0]
        assert "Asha" not in sent_query
        assert "Rao" not in sent_query
        assert "asha@example.com" not in sent_query
        assert "asha@abdm" not in sent_query
        assert "1990-04-12" not in sent_query
        assert "998877" not in sent_query
        assert "asthma" in sent_query.lower()

        msg = resp.json()["assistant_message"]
        assert "From reviewed records" in msg["content"]
        assert "From external medical references" in msg["content"]
        assert len(msg["personal_citations"]) == 1
        assert len(msg["external_citations"]) == 1
        assert msg["external_citations"][0]["url"] == (
            "https://www.who.int/news-room/fact-sheets/detail/asthma"
        )
    finally:
        client.app.dependency_overrides.pop(get_external_retrieval_client, None)

    # External retrieval failure states limitation and never fabricates links
    class FailingExternalClient:
        def search(self, minimized_query: str) -> list[ExternalSnippet]:
            raise RuntimeError("Upstream search timeout")

    client.app.dependency_overrides[get_external_retrieval_client] = lambda: FailingExternalClient()
    try:
        resp_fail = client.post(
            f"/conversations/{conv['id']}/messages",
            headers=auth(OWNER),
            json={"content": "Any asthma updates?", "use_external_retrieval": True},
        )
        assert resp_fail.status_code == 201
        msg_fail = resp_fail.json()["assistant_message"]
        assert msg_fail["status"] == "completed"
        assert "unavailable" in msg_fail["content"].lower()
        assert msg_fail["external_citations"] == []
    finally:
        client.app.dependency_overrides.pop(get_external_retrieval_client, None)


def test_fabricated_citations_are_rejected_and_provider_failure_is_retryable(client: TestClient):
    asha = _create_profile(client, OWNER, "Asha", "self")
    client.put(
        f"/profiles/{asha['id']}/attested-conditions",
        headers=auth(OWNER),
        json={"entries": [{"title": "Migraine"}]},
    )
    conv = client.post(f"/profiles/{asha['id']}/conversations", headers=auth(OWNER)).json()

    class FabricatingChatClient:
        provider_name = "test-rogue"
        model_id = "rogue-1"

        def generate_reply(self, request: ChatModelRequest) -> ChatModelResult:
            real_fact_id = request.trusted_memory[0].fact_id
            return ChatModelResult(
                content="Migraine noted.",
                provider_name=self.provider_name,
                model_id=self.model_id,
                personal_citations=[
                    ChatPersonalCitationDraft(memory_fact_id=real_fact_id, label="Migraine"),
                    ChatPersonalCitationDraft(
                        memory_fact_id="fabricated-fact-id", label="Fake Cancer"
                    ),
                ],
                external_citations=[
                    ChatExternalCitationDraft(
                        title="Fabricated Link",
                        url="https://fake.example.com/not-fetched",
                    )
                ],
            )

    client.app.dependency_overrides[get_chat_client] = lambda: FabricatingChatClient()
    try:
        resp = client.post(
            f"/conversations/{conv['id']}/messages",
            headers=auth(OWNER),
            json={"content": "Tell me about migraine"},
        )
        assert resp.status_code == 201
        msg = resp.json()["assistant_message"]
        assert len(msg["personal_citations"]) == 1
        assert msg["personal_citations"][0]["label"] == "Migraine (user-attested)"
        assert msg["external_citations"] == []
    finally:
        client.app.dependency_overrides.pop(get_chat_client, None)

    # Provider failure -> safe failed state with no partial output, then retry succeeds
    class FlakyChatClient:
        provider_name = "test-flaky"
        model_id = "flaky-1"

        def __init__(self) -> None:
            self.calls = 0

        def generate_reply(self, request: ChatModelRequest) -> ChatModelResult:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("Model timed out mid-stream")
            return ChatModelResult(
                content="Recovered grounded answer.",
                provider_name=self.provider_name,
                model_id=self.model_id,
            )

    flaky = FlakyChatClient()
    client.app.dependency_overrides[get_chat_client] = lambda: flaky
    try:
        failed_resp = client.post(
            f"/conversations/{conv['id']}/messages",
            headers=auth(OWNER),
            json={"content": "Summarize my migraine history"},
        )
        assert failed_resp.status_code == 201
        failed_msg = failed_resp.json()["assistant_message"]
        assert failed_msg["status"] == "failed"
        assert failed_msg["content"] == ""
        assert failed_msg["failure_code"] == "generation_failed"

        retried = client.post(
            f"/conversations/{conv['id']}/messages/{failed_msg['id']}/retry",
            headers=auth(OWNER),
            json={},
        )
        assert retried.status_code == 200, retried.text
        retried_msg = retried.json()
        assert retried_msg["id"] == failed_msg["id"]
        assert retried_msg["status"] == "completed"
        assert retried_msg["content"] == "Recovered grounded answer."
        assert retried_msg["failure_code"] is None

        # Retrying a completed message returns 409
        second_retry = client.post(
            f"/conversations/{conv['id']}/messages/{failed_msg['id']}/retry",
            headers=auth(OWNER),
            json={},
        )
        assert second_retry.status_code == 409
    finally:
        client.app.dependency_overrides.pop(get_chat_client, None)


def test_chat_provider_fails_closed_in_production_and_when_unconfigured(
    client: TestClient, monkeypatch
):
    prod_settings = Settings.model_construct(
        environment="production",
        chat_provider="local",
        chat_model_id=None,
    )
    with pytest.raises(ChatProviderConfigurationError, match="local"):
        build_chat_client(prod_settings)

    unknown_settings = Settings.model_construct(
        environment="local",
        chat_provider="unknown-provider",
        chat_model_id=None,
    )
    with pytest.raises(ChatProviderConfigurationError, match="unsupported"):
        build_chat_client(unknown_settings)

    prod_ext_settings = Settings.model_construct(
        environment="production",
        chat_external_retrieval_enabled=True,
        chat_external_retrieval_provider="noop",
    )
    with pytest.raises(ChatProviderConfigurationError, match="External retrieval"):
        build_external_retrieval_client(prod_ext_settings)

    bad_ext_settings = Settings.model_construct(
        environment="local",
        chat_external_retrieval_enabled=True,
        chat_external_retrieval_provider="unsupported-search",
    )
    with pytest.raises(ChatProviderConfigurationError, match="unsupported"):
        build_external_retrieval_client(bad_ext_settings)

    # Misconfigured chat_provider fails closed at the HTTP route with 503
    asha = _create_profile(client, OWNER, "Asha", "self")
    conv = client.post(f"/profiles/{asha['id']}/conversations", headers=auth(OWNER)).json()
    monkeypatch.setenv("CHAT_PROVIDER", "unconfigured-provider")
    get_settings.cache_clear()
    try:
        resp = client.post(
            f"/conversations/{conv['id']}/messages",
            headers=auth(OWNER),
            json={"content": "Hello"},
        )
        assert resp.status_code == 503
    finally:
        monkeypatch.delenv("CHAT_PROVIDER", raising=False)
        get_settings.cache_clear()


def test_minimize_external_query_strips_pii_and_preserves_clinical_terms():
    minimized = minimize_external_query(
        "Asha Rao born 12 Jan 1988 email asha.rao@gmail.com phone +91 9876543210 "
        "asks about telmisartan, idiopathic hypertension, and dobutamine",
        profile_names=["Asha Rao"],
        aliases=["Asha R"],
    )
    assert "Asha" not in minimized
    assert "Rao" not in minimized
    assert "12 Jan 1988" not in minimized
    assert "1988" not in minimized
    assert "gmail" not in minimized
    assert "9876543210" not in minimized
    assert "telmisartan" in minimized
    assert "idiopathic" in minimized
    assert "dobutamine" in minimized


def test_edited_documented_condition_citation_and_cross_profile_alias_blocks_external_search(
    client: TestClient,
):
    asha = _create_profile(client, OWNER, "Asha Rao", "self")
    ravi = _create_profile(client, OWNER, "Ravi Kumar", "spouse")
    client.put(
        f"/profiles/{ravi['id']}/aliases",
        headers=auth(OWNER),
        json={"aliases": ["Ravinder"]},
    )
    account_id = client.get("/account", headers=auth(OWNER)).json()["id"]

    ingestion, record, extraction = _upload_and_assign_report(
        client,
        OWNER,
        asha["id"],
        "asha-clinic.pdf",
        b"Clinic note for Asha Rao\nHemoglobin 13.0 g/dL",
    )
    cond_id = _seed_documented_condition_candidate(
        account_id=account_id,
        profile_id=asha["id"],
        ingestion_id=ingestion["id"],
        record_id=record["id"],
        attempt_id=extraction["attempts"][0]["id"],
        part_id=extraction["parts"][0]["id"],
        condition_text="T2DM",
    )
    edit_resp = client.patch(
        f"/records/{record['id']}/review",
        headers=auth(OWNER),
        json={
            "decisions": [
                {
                    "candidate_type": "memory",
                    "candidate_id": cond_id,
                    "action": "edit",
                    "value": {"text": "Type 2 Diabetes Mellitus"},
                }
            ]
        },
    )
    assert edit_resp.status_code == 200, edit_resp.text

    conv = client.post(f"/profiles/{asha['id']}/conversations", headers=auth(OWNER)).json()
    reply = client.post(
        f"/conversations/{conv['id']}/messages",
        headers=auth(OWNER),
        json={"content": "What does my record say about Diabetes?"},
    )
    assert reply.status_code == 201
    msg = reply.json()["assistant_message"]
    assert "Type 2 Diabetes Mellitus" in msg["content"]
    assert len(msg["personal_citations"]) == 1
    cite = msg["personal_citations"][0]
    assert cite["source_record_id"] == record["id"]
    assert cite["source_reference_id"] is not None
    assert cite["excerpt"] == "Diagnosis: T2DM"

    # Cross-profile mention by alias or first-name token refuses BEFORE external search
    search_calls: list[str] = []

    class TrackingExternalClient:
        def search(self, minimized_query: str) -> list[ExternalSnippet]:
            search_calls.append(minimized_query)
            return []

    client.app.dependency_overrides[get_external_retrieval_client] = lambda: (
        TrackingExternalClient()
    )
    try:
        alias_resp = client.post(
            f"/conversations/{conv['id']}/messages",
            headers=auth(OWNER),
            json={
                "content": "What medications does Ravinder take?",
                "use_external_retrieval": True,
            },
        )
        assert alias_resp.status_code == 201
        alias_msg = alias_resp.json()["assistant_message"]
        assert "Ravi Kumar" in alias_msg["content"]
        assert search_calls == []

        first_name_resp = client.post(
            f"/conversations/{conv['id']}/messages",
            headers=auth(OWNER),
            json={
                "content": "What conditions does Ravi have?",
                "use_external_retrieval": True,
            },
        )
        assert first_name_resp.status_code == 201
        assert "Ravi Kumar" in first_name_resp.json()["assistant_message"]["content"]
        assert search_calls == []
    finally:
        client.app.dependency_overrides.pop(get_external_retrieval_client, None)
