"""Comprehensive tests for profile-scoped ABHA linking, ABDM HIU sync, crypto, and privacy."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import pytest
from document_fixtures import image_bytes, pdf_bytes
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import models
from app.config import Settings
from app.database import get_db
from app.services.abha import (
    FakeAbdmGatewayClient,
    HttpAbdmGatewayClient,
    encrypt_hi_payload,
    verify_abdm_callback_auth,
)
from app.worker import run_once

OWNER = "abha-owner"
INTRUDER = "abha-intruder"
CALLBACK_SECRET = "abdm-test-callback-secret-32chars"


def auth(user_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {user_id}"}


def abdm_headers(raw_body: bytes | None = None, *, use_hmac: bool = False) -> dict[str, str]:
    if use_hmac:
        assert raw_body is not None
        digest = hmac.new(CALLBACK_SECRET.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return {"X-ABDM-Signature": f"sha256={digest}", "Content-Type": "application/json"}
    return {"X-ABDM-Callback-Secret": CALLBACK_SECRET}


@pytest.fixture()
def abha_client(make_client) -> TestClient:
    return make_client(
        ABHA_INTEGRATION_ENABLED="true",
        ABDM_ENV="sandbox",
        ABDM_HIU_ID="med-app-hiu-sbx",
        ABDM_CALLBACK_SECRET=CALLBACK_SECRET,
        ABHA_USE_FAKE_ADAPTER="true",
    )


def _create_profile(client: TestClient, *, user: str = OWNER, name: str = "Asha") -> dict:
    resp = client.post(
        "/profiles",
        headers=auth(user),
        json={"display_name": name, "relationship": "self"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _link_and_grant_consent(
    client: TestClient,
    *,
    profile_id: str,
    abha_address: str = "asha.rao@abdm",
    user: str = OWNER,
) -> tuple[dict, dict, str, str, str]:
    link_resp = client.put(
        f"/profiles/{profile_id}/abha",
        headers=auth(user),
        json={"abha_address": abha_address},
    )
    assert link_resp.status_code == 200, link_resp.text

    sync_resp = client.post(
        f"/profiles/{profile_id}/abha/sync",
        headers=auth(user),
        json={"hi_types": ["DiagnosticReport", "Prescription"]},
    )
    assert sync_resp.status_code == 201, sync_resp.text
    sync_body = sync_resp.json()
    abdm_request_id = sync_body["consent"]["abdm_request_id"]
    consent_request_id = sync_body["consent"]["consent_request_id"]

    on_init = client.post(
        "/webhooks/abdm/on-init",
        headers=abdm_headers(),
        json={
            "abdm_request_id": abdm_request_id,
            "consent_request_id": consent_request_id,
        },
    )
    assert on_init.status_code == 200, on_init.text

    notify = client.post(
        "/webhooks/abdm/notify",
        headers=abdm_headers(),
        json={
            "consent_request_id": consent_request_id,
            "status": "GRANTED",
            "consent_artefact_id": f"artefact-{profile_id[:8]}",
        },
    )
    assert notify.status_code == 200, notify.text
    transaction_id = notify.json()["transaction_id"]
    assert transaction_id

    with next(get_db()) as db:
        run = (
            db.query(models.AbhaSyncRun)
            .filter(models.AbhaSyncRun.transaction_id == transaction_id)
            .one()
        )
        assert run.ephemeral_public_key_b64 is not None
        assert run.ephemeral_nonce_b64 is not None
        assert run.ephemeral_private_key_pem is not None
        assert run.ephemeral_private_key_pem.startswith("enc:v1:")
        assert "BEGIN PRIVATE KEY" not in run.ephemeral_private_key_pem
        pub_b64 = run.ephemeral_public_key_b64
        nonce_b64 = run.ephemeral_nonce_b64

    return link_resp.json(), sync_body, transaction_id, pub_b64, nonce_b64


def test_fail_closed_when_disabled_or_missing_credentials(make_client):
    disabled_client = make_client(ABHA_INTEGRATION_ENABLED="false")
    profile = _create_profile(disabled_client)
    assert (
        disabled_client.get(f"/profiles/{profile['id']}/abha", headers=auth(OWNER)).status_code
        == 503
    )
    assert (
        disabled_client.put(
            f"/profiles/{profile['id']}/abha",
            headers=auth(OWNER),
            json={"abha_address": "asha@abdm"},
        ).status_code
        == 503
    )
    assert (
        disabled_client.post(
            "/webhooks/abdm/on-init",
            json={"abdm_request_id": "req-1"},
        ).status_code
        == 503
    )

    missing_creds_client = make_client(
        ABHA_INTEGRATION_ENABLED="true",
        ABDM_ENV="sandbox",
        ABHA_USE_FAKE_ADAPTER="false",
        ABDM_HIU_ID="hiu-1",
        ABDM_CALLBACK_SECRET=CALLBACK_SECRET,
        # Missing ABDM_GATEWAY_BASE_URL, ABDM_CLIENT_ID, ABDM_CLIENT_SECRET
    )
    profile2 = _create_profile(missing_creds_client)
    assert (
        missing_creds_client.get(
            f"/profiles/{profile2['id']}/abha", headers=auth(OWNER)
        ).status_code
        == 503
    )


def test_production_prohibits_fake_adapter():
    with pytest.raises(
        ValidationError, match="ABHA_USE_FAKE_ADAPTER cannot be enabled in production"
    ):
        Settings(
            environment="production",
            abha_integration_enabled=True,
            abha_use_fake_adapter=True,
            abdm_hiu_id="hiu-prod",
            abdm_callback_secret=CALLBACK_SECRET,
        )

    with pytest.raises(
        ValidationError, match="ABHA_USE_FAKE_ADAPTER cannot be enabled in production"
    ):
        Settings(
            environment="local",
            abdm_env="production",
            abha_integration_enabled=True,
            abha_use_fake_adapter=True,
            abdm_hiu_id="hiu-prod",
            abdm_callback_secret=CALLBACK_SECRET,
        )

    with pytest.raises(RuntimeError, match="cannot be instantiated in production"):
        FakeAbdmGatewayClient(environment="production", abdm_env="sandbox")


def test_profile_linking_verification_conflict_unlinking_and_cross_account_denial(abha_client):
    profile = _create_profile(abha_client, user=OWNER, name="Asha")
    _create_profile(abha_client, user=INTRUDER, name="Ravi")

    # Invalid syntax rejected
    bad_syntax = abha_client.put(
        f"/profiles/{profile['id']}/abha",
        headers=auth(OWNER),
        json={"abha_address": "not-an-abha"},
    )
    assert bad_syntax.status_code == 422

    # Unverified ABHA rejected
    unverified = abha_client.put(
        f"/profiles/{profile['id']}/abha",
        headers=auth(OWNER),
        json={"abha_address": "unknown.user@abdm"},
    )
    assert unverified.status_code == 422

    # Valid link succeeds
    linked = abha_client.put(
        f"/profiles/{profile['id']}/abha",
        headers=auth(OWNER),
        json={"abha_address": "Asha.Rao@ABDM"},
    )
    assert linked.status_code == 200, linked.text
    assert linked.json()["linked"] is True
    assert linked.json()["abha_address"] == "asha.rao@abdm"

    # Cross-account inspect, link, sync, unlink all denied with 404
    assert (
        abha_client.get(f"/profiles/{profile['id']}/abha", headers=auth(INTRUDER)).status_code
        == 404
    )
    assert (
        abha_client.put(
            f"/profiles/{profile['id']}/abha",
            headers=auth(INTRUDER),
            json={"abha_address": "ravi@abdm"},
        ).status_code
        == 404
    )
    assert (
        abha_client.post(f"/profiles/{profile['id']}/abha/sync", headers=auth(INTRUDER)).status_code
        == 404
    )
    assert (
        abha_client.delete(f"/profiles/{profile['id']}/abha", headers=auth(INTRUDER)).status_code
        == 404
    )

    # Another profile cannot link the same active ABHA address
    second_profile = abha_client.post(
        "/profiles",
        headers=auth(OWNER),
        json={"display_name": "Meera", "relationship": "mother"},
    ).json()
    conflict = abha_client.put(
        f"/profiles/{second_profile['id']}/abha",
        headers=auth(OWNER),
        json={"abha_address": "asha.rao@abdm"},
    )
    assert conflict.status_code == 409

    # Unlink revokes immediately and blocks new syncs
    unlinked = abha_client.delete(f"/profiles/{profile['id']}/abha", headers=auth(OWNER))
    assert unlinked.status_code == 200
    assert unlinked.json()["unlinked"] is True
    assert (
        abha_client.post(f"/profiles/{profile['id']}/abha/sync", headers=auth(OWNER)).status_code
        == 409
    )


def test_consented_pull_end_to_end_v1_trust_boundaries_and_key_purge(abha_client):
    profile = _create_profile(abha_client, user=OWNER, name="Asha")
    _, _, transaction_id, pub_b64, nonce_b64 = _link_and_grant_consent(
        abha_client, profile_id=profile["id"]
    )

    # Build a FHIR DiagnosticReport with an embedded valid PDF attachment
    embedded_pdf = pdf_bytes(
        b"Apollo Diagnostics\nPatient: Asha\nReport Date: 2026-07-01\n"
        b"Hemoglobin 13.4 g/dL\nCreatinine 0.9 mg/dL\n"
        b"Tablet Metformin 500 mg\nFollow-up in 4 weeks"
    )
    fhir_bundle = {
        "resourceType": "Bundle",
        "type": "document",
        "entry": [
            {
                "resource": {
                    "resourceType": "DiagnosticReport",
                    "code": {"text": "Complete Blood Count"},
                    "presentedForm": [
                        {
                            "contentType": "application/pdf",
                            "title": "apollo-cbc-july.pdf",
                            "data": base64.b64encode(embedded_pdf).decode("ascii"),
                        }
                    ],
                }
            }
        ],
    }
    encrypted = encrypt_hi_payload(
        json.dumps(fhir_bundle).encode("utf-8"),
        receiver_public_key_b64=pub_b64,
        receiver_nonce_b64=nonce_b64,
    )
    push_body = json.dumps(
        {
            "transaction_id": transaction_id,
            "entries": [
                {
                    "care_context_ref": "apollo-visit-2026-07",
                    "external_document_ref": "doc-apollo-cbc-001",
                    "media_type": "application/fhir+json",
                    "filename": "apollo-cbc-july.pdf",
                    **encrypted,
                }
            ],
        }
    ).encode("utf-8")

    # Verify HMAC signature auth also works
    push_resp = abha_client.post(
        "/webhooks/abdm/data-push",
        content=push_body,
        headers=abdm_headers(push_body, use_hmac=True),
    )
    assert push_resp.status_code == 200, push_resp.text
    ack = push_resp.json()
    assert ack["status"] == "completed"
    assert ack["imported_count"] == 1
    assert ack["deduplicated_count"] == 0
    assert ack["failed_count"] == 0
    ingestion_id = ack["ingestion_ids"][0]

    # Ephemeral private key MUST be purged immediately
    with next(get_db()) as db:
        run = (
            db.query(models.AbhaSyncRun)
            .filter(models.AbhaSyncRun.transaction_id == transaction_id)
            .one()
        )
        assert run.ephemeral_private_key_pem is None
        part = (
            db.query(models.IngestionPart)
            .filter(models.IngestionPart.ingestion_id == ingestion_id)
            .one()
        )
        assert part.authorization_basis == "abdm_hiu_consent"

    # Surfaces in Feed and Drive with source_channel="abha" and source_label="ABHA"
    feed = abha_client.get("/feed", headers=auth(OWNER)).json()
    assert len(feed["items"]) == 1
    assert feed["items"][0]["id"] == ingestion_id
    assert feed["items"][0]["source_channel"] == "abha"
    assert feed["items"][0]["source_label"] == "ABHA"
    assert feed["items"][0]["profile"]["id"] == profile["id"]

    drive = abha_client.get("/drive", headers=auth(OWNER)).json()
    drive_items = [item for group in drive["groups"] for item in group["items"]]
    assert len(drive_items) == 1
    assert drive_items[0]["source_channel"] == "abha"
    assert drive_items[0]["source_label"] == "ABHA"

    # V1 trust boundaries: observations are unreviewed_extracted; memory/metadata pending review;
    # ZERO trusted MemoryFacts exist before explicit review!
    extraction = abha_client.get(
        f"/ingestions/{ingestion_id}/extraction", headers=auth(OWNER)
    ).json()
    assert extraction["observations"]
    assert all(obs["quality_state"] == "unreviewed_extracted" for obs in extraction["observations"])
    assert extraction["metadata_candidates"]
    assert all(cand["review_status"] == "pending" for cand in extraction["metadata_candidates"])
    assert extraction["memory_candidates"]
    assert all(cand["review_status"] == "pending" for cand in extraction["memory_candidates"])

    memory = abha_client.get(f"/profiles/{profile['id']}/memory", headers=auth(OWNER)).json()
    assert memory["facts"] == []


def test_fhir_json_without_attachment_renders_to_valid_pdf(abha_client):
    profile = _create_profile(abha_client, user=OWNER, name="Asha")
    _, _, transaction_id, pub_b64, nonce_b64 = _link_and_grant_consent(
        abha_client, profile_id=profile["id"]
    )
    fhir_only = {
        "resourceType": "Bundle",
        "entry": [
            {"resource": {"resourceType": "Patient", "name": [{"text": "Asha"}]}},
            {
                "resource": {
                    "resourceType": "DiagnosticReport",
                    "code": {"text": "Lipid Panel"},
                    "effectiveDateTime": "2026-07-02",
                }
            },
            {
                "resource": {
                    "resourceType": "Observation",
                    "code": {"text": "Hemoglobin"},
                    "valueQuantity": {"value": 13.5, "unit": "g/dL"},
                }
            },
            {
                "resource": {
                    "resourceType": "MedicationRequest",
                    "medicationCodeableConcept": {"text": "Atorvastatin 10 mg"},
                }
            },
        ],
    }
    encrypted = encrypt_hi_payload(
        json.dumps(fhir_only).encode("utf-8"),
        receiver_public_key_b64=pub_b64,
        receiver_nonce_b64=nonce_b64,
    )
    resp = abha_client.post(
        "/webhooks/abdm/data-push",
        headers=abdm_headers(),
        json={
            "transaction_id": transaction_id,
            "entries": [
                {
                    "care_context_ref": "visit-fhir-only",
                    "external_document_ref": "doc-fhir-only-001",
                    "media_type": "application/fhir+json",
                    "filename": "lipid-panel",
                    **encrypted,
                }
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["imported_count"] == 1


def test_idempotent_deduplication_and_local_deletion_without_resurrection(abha_client):
    profile = _create_profile(abha_client, user=OWNER, name="Asha")
    _, _, tx1, pub1, nonce1 = _link_and_grant_consent(abha_client, profile_id=profile["id"])

    raw_png = image_bytes("PNG")
    enc1 = encrypt_hi_payload(raw_png, receiver_public_key_b64=pub1, receiver_nonce_b64=nonce1)
    push1 = abha_client.post(
        "/webhooks/abdm/data-push",
        headers=abdm_headers(),
        json={
            "transaction_id": tx1,
            "entries": [
                {
                    "care_context_ref": "cc-1",
                    "external_document_ref": "doc-unique-100",
                    "media_type": "image/png",
                    "filename": "scan.png",
                    **enc1,
                }
            ],
        },
    )
    assert push1.status_code == 200
    assert push1.json()["imported_count"] == 1
    first_ingestion_id = push1.json()["ingestion_ids"][0]

    # Second sync with the SAME external_document_ref deduplicates idempotently
    sync2 = abha_client.post(f"/profiles/{profile['id']}/abha/sync", headers=auth(OWNER)).json()
    notify2 = abha_client.post(
        "/webhooks/abdm/notify",
        headers=abdm_headers(),
        json={
            "consent_request_id": sync2["consent"]["consent_request_id"],
            "status": "GRANTED",
            "consent_artefact_id": "artefact-2",
        },
    ).json()
    tx2 = notify2["transaction_id"]
    with next(get_db()) as db:
        run2 = db.query(models.AbhaSyncRun).filter(models.AbhaSyncRun.transaction_id == tx2).one()
        pub2, nonce2 = run2.ephemeral_public_key_b64, run2.ephemeral_nonce_b64
        assert pub2 and nonce2

    enc2 = encrypt_hi_payload(raw_png, receiver_public_key_b64=pub2, receiver_nonce_b64=nonce2)
    push2 = abha_client.post(
        "/webhooks/abdm/data-push",
        headers=abdm_headers(),
        json={
            "transaction_id": tx2,
            "entries": [
                {
                    "care_context_ref": "cc-1",
                    "external_document_ref": "doc-unique-100",
                    "media_type": "image/png",
                    "filename": "scan.png",
                    **enc2,
                }
            ],
        },
    )
    assert push2.status_code == 200
    assert push2.json()["imported_count"] == 0
    assert push2.json()["deduplicated_count"] == 1

    # Delete the report locally; verify tombstone and NO resurrection on a 3rd sync!
    delete_resp = abha_client.delete(f"/ingestions/{first_ingestion_id}", headers=auth(OWNER))
    assert delete_resp.status_code == 200
    assert delete_resp.json()["purged_objects"] >= 1
    assert abha_client.get("/feed", headers=auth(OWNER)).json()["items"] == []

    sync3 = abha_client.post(f"/profiles/{profile['id']}/abha/sync", headers=auth(OWNER)).json()
    notify3 = abha_client.post(
        "/webhooks/abdm/notify",
        headers=abdm_headers(),
        json={
            "consent_request_id": sync3["consent"]["consent_request_id"],
            "status": "GRANTED",
            "consent_artefact_id": "artefact-3",
        },
    ).json()
    tx3 = notify3["transaction_id"]
    with next(get_db()) as db:
        run3 = db.query(models.AbhaSyncRun).filter(models.AbhaSyncRun.transaction_id == tx3).one()
        pub3, nonce3 = run3.ephemeral_public_key_b64, run3.ephemeral_nonce_b64
        assert pub3 and nonce3

    enc3 = encrypt_hi_payload(raw_png, receiver_public_key_b64=pub3, receiver_nonce_b64=nonce3)
    push3 = abha_client.post(
        "/webhooks/abdm/data-push",
        headers=abdm_headers(),
        json={
            "transaction_id": tx3,
            "entries": [
                {
                    "care_context_ref": "cc-1",
                    "external_document_ref": "doc-unique-100",
                    "media_type": "image/png",
                    "filename": "scan.png",
                    **enc3,
                }
            ],
        },
    )
    assert push3.status_code == 200
    assert push3.json()["imported_count"] == 0
    assert push3.json()["deduplicated_count"] == 1
    assert abha_client.get("/feed", headers=auth(OWNER)).json()["items"] == []


def test_callback_auth_unknown_ids_expired_and_revoked_consents(abha_client):
    profile = _create_profile(abha_client, user=OWNER, name="Asha")
    abha_client.put(
        f"/profiles/{profile['id']}/abha",
        headers=auth(OWNER),
        json={"abha_address": "asha@abdm"},
    )

    # Missing or wrong callback auth -> 401
    assert (
        abha_client.post("/webhooks/abdm/on-init", json={"abdm_request_id": "unknown"}).status_code
        == 401
    )
    assert (
        abha_client.post(
            "/webhooks/abdm/on-init",
            headers={"X-ABDM-Callback-Secret": "wrong-secret"},
            json={"abdm_request_id": "unknown"},
        ).status_code
        == 401
    )

    # Unknown request/transaction IDs -> 404
    assert (
        abha_client.post(
            "/webhooks/abdm/on-init",
            headers=abdm_headers(),
            json={"abdm_request_id": "does-not-exist"},
        ).status_code
        == 404
    )
    assert (
        abha_client.post(
            "/webhooks/abdm/notify",
            headers=abdm_headers(),
            json={"consent_request_id": "does-not-exist", "status": "GRANTED"},
        ).status_code
        == 404
    )
    assert (
        abha_client.post(
            "/webhooks/abdm/data-push",
            headers=abdm_headers(),
            json={
                "transaction_id": "does-not-exist",
                "entries": [
                    {
                        "care_context_ref": "c",
                        "external_document_ref": "d",
                        "ciphertext_b64": "AA==",
                        "sender_public_key_b64": "AA==",
                        "sender_nonce_b64": "AA==",
                    }
                ],
            },
        ).status_code
        == 404
    )

    # Expired consent rejected on notify
    sync_exp = abha_client.post(f"/profiles/{profile['id']}/abha/sync", headers=auth(OWNER)).json()
    expired_notify = abha_client.post(
        "/webhooks/abdm/notify",
        headers=abdm_headers(),
        json={
            "consent_request_id": sync_exp["consent"]["consent_request_id"],
            "status": "GRANTED",
            "expires_at": (datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
        },
    )
    assert expired_notify.status_code == 409

    # Revoked consent purges key and rejects data-push
    sync_rev = abha_client.post(f"/profiles/{profile['id']}/abha/sync", headers=auth(OWNER)).json()
    cr_id = sync_rev["consent"]["consent_request_id"]
    grant = abha_client.post(
        "/webhooks/abdm/notify",
        headers=abdm_headers(),
        json={"consent_request_id": cr_id, "status": "GRANTED", "consent_artefact_id": "art-rev"},
    )
    tx_rev = grant.json()["transaction_id"]

    revoke = abha_client.post(
        "/webhooks/abdm/notify",
        headers=abdm_headers(),
        json={"consent_request_id": cr_id, "status": "REVOKED"},
    )
    assert revoke.status_code == 200
    assert revoke.json()["status"] == "revoked"

    with next(get_db()) as db:
        run_rev = (
            db.query(models.AbhaSyncRun).filter(models.AbhaSyncRun.transaction_id == tx_rev).one()
        )
        assert run_rev.ephemeral_private_key_pem is None

    push_after_revoke = abha_client.post(
        "/webhooks/abdm/data-push",
        headers=abdm_headers(),
        json={
            "transaction_id": tx_rev,
            "entries": [
                {
                    "care_context_ref": "c",
                    "external_document_ref": "d",
                    "ciphertext_b64": "AA==",
                    "sender_public_key_b64": "AA==",
                    "sender_nonce_b64": "AA==",
                }
            ],
        },
    )
    assert push_after_revoke.status_code == 409


def test_decryption_and_validation_failures_purge_ephemeral_key_and_store_nothing(abha_client):
    profile = _create_profile(abha_client, user=OWNER, name="Asha")
    _, _, tx1, pub1, nonce1 = _link_and_grant_consent(abha_client, profile_id=profile["id"])

    # Corrupt ciphertext fails decryption cleanly and purges key
    bad_crypto_push = abha_client.post(
        "/webhooks/abdm/data-push",
        headers=abdm_headers(),
        json={
            "transaction_id": tx1,
            "entries": [
                {
                    "care_context_ref": "cc-bad",
                    "external_document_ref": "doc-bad-crypto",
                    "ciphertext_b64": base64.b64encode(b"tampered-bytes").decode("ascii"),
                    "sender_public_key_b64": pub1,
                    "sender_nonce_b64": nonce1,
                }
            ],
        },
    )
    assert bad_crypto_push.status_code == 200
    assert bad_crypto_push.json()["status"] == "failed"
    assert bad_crypto_push.json()["failed_count"] == 1
    assert bad_crypto_push.json()["imported_count"] == 0

    with next(get_db()) as db:
        run1 = db.query(models.AbhaSyncRun).filter(models.AbhaSyncRun.transaction_id == tx1).one()
        assert run1.ephemeral_private_key_pem is None
        assert run1.failure_code == "decryption_failed"

    # Unsupported/corrupt PDF bytes fail validation cleanly and store no ingestion
    sync2 = abha_client.post(f"/profiles/{profile['id']}/abha/sync", headers=auth(OWNER)).json()
    tx2 = abha_client.post(
        "/webhooks/abdm/notify",
        headers=abdm_headers(),
        json={
            "consent_request_id": sync2["consent"]["consent_request_id"],
            "status": "GRANTED",
            "consent_artefact_id": "art-bad-pdf",
        },
    ).json()["transaction_id"]
    with next(get_db()) as db:
        run2 = db.query(models.AbhaSyncRun).filter(models.AbhaSyncRun.transaction_id == tx2).one()
        pub2, nonce2 = run2.ephemeral_public_key_b64, run2.ephemeral_nonce_b64
        assert pub2 and nonce2

    enc_bad = encrypt_hi_payload(
        b"not-a-valid-pdf-or-image",
        receiver_public_key_b64=pub2,
        receiver_nonce_b64=nonce2,
    )
    bad_pdf_push = abha_client.post(
        "/webhooks/abdm/data-push",
        headers=abdm_headers(),
        json={
            "transaction_id": tx2,
            "entries": [
                {
                    "care_context_ref": "cc-bad-pdf",
                    "external_document_ref": "doc-bad-pdf",
                    "media_type": "application/pdf",
                    "filename": "broken.pdf",
                    **enc_bad,
                }
            ],
        },
    )
    assert bad_pdf_push.status_code == 200
    assert bad_pdf_push.json()["status"] == "failed"
    assert bad_pdf_push.json()["failed_count"] == 1
    assert abha_client.get("/feed", headers=auth(OWNER)).json()["items"] == []


def test_unauthenticated_malformed_json_and_bad_signature_precedence(abha_client):
    # Unauthenticated malformed JSON must fail with 401 BEFORE JSON parsing/validation.
    for path in ("/webhooks/abdm/on-init", "/webhooks/abdm/notify", "/webhooks/abdm/data-push"):
        resp = abha_client.post(
            path,
            content=b"{not-valid-json",
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 401, f"{path} -> {resp.status_code}"

    # Non-ASCII secret/signature values must fail cleanly with 401 (never TypeError).
    test_settings = Settings(
        abha_integration_enabled=True,
        abha_use_fake_adapter=True,
        abdm_hiu_id="hiu-sbx",
        abdm_callback_secret=CALLBACK_SECRET,
    )
    with pytest.raises(HTTPException) as exc_info:
        verify_abdm_callback_auth(
            provided_secret="secret-✓",
            provided_signature=None,
            raw_body=b"{}",
            settings=test_settings,
        )
    assert exc_info.value.status_code == 401

    # Bad X-ABDM-Signature must NOT be bypassed by also providing X-ABDM-Callback-Secret.
    bad_sig = abha_client.post(
        "/webhooks/abdm/on-init",
        headers={
            "X-ABDM-Callback-Secret": CALLBACK_SECRET,
            "X-ABDM-Signature": "sha256=deadbeef",
        },
        json={"abdm_request_id": "req-1"},
    )
    assert bad_sig.status_code == 401


def test_account_scoped_abha_uniqueness_prevents_cross_account_enumeration(abha_client):
    owner_profile = _create_profile(abha_client, user=OWNER, name="Asha")
    intruder_profile = _create_profile(abha_client, user=INTRUDER, name="Asha Other")

    resp1 = abha_client.put(
        f"/profiles/{owner_profile['id']}/abha",
        headers=auth(OWNER),
        json={"abha_address": "shared.test@abdm"},
    )
    assert resp1.status_code == 200

    # A different account can link the same ABHA address without cross-account enumeration.
    resp2 = abha_client.put(
        f"/profiles/{intruder_profile['id']}/abha",
        headers=auth(INTRUDER),
        json={"abha_address": "shared.test@abdm"},
    )
    assert resp2.status_code == 200


def test_replayed_data_push_and_late_revoke_do_not_mutate_completed_run(abha_client):
    profile = _create_profile(abha_client, user=OWNER, name="Asha")
    _, sync_body, tx1, pub1, nonce1 = _link_and_grant_consent(abha_client, profile_id=profile["id"])
    cr_id = sync_body["consent"]["consent_request_id"]

    # Re-granting an already granted consent fails closed with 409.
    double_grant = abha_client.post(
        "/webhooks/abdm/notify",
        headers=abdm_headers(),
        json={"consent_request_id": cr_id, "status": "GRANTED"},
    )
    assert double_grant.status_code == 409

    enc = encrypt_hi_payload(
        image_bytes("PNG"), receiver_public_key_b64=pub1, receiver_nonce_b64=nonce1
    )
    push_payload = {
        "transaction_id": tx1,
        "entries": [
            {
                "care_context_ref": "cc-1",
                "external_document_ref": "doc-replay-1",
                "media_type": "image/png",
                "filename": "scan.png",
                **enc,
            }
        ],
    }
    first_push = abha_client.post(
        "/webhooks/abdm/data-push", headers=abdm_headers(), json=push_payload
    )
    assert first_push.status_code == 200
    assert first_push.json()["status"] == "completed"

    # Replaying the exact same push returns 409 and preserves completed status/counts.
    replay = abha_client.post("/webhooks/abdm/data-push", headers=abdm_headers(), json=push_payload)
    assert replay.status_code == 409

    # Late REVOKED notify marks consent revoked without clobbering the completed run.
    late_revoke = abha_client.post(
        "/webhooks/abdm/notify",
        headers=abdm_headers(),
        json={"consent_request_id": cr_id, "status": "REVOKED"},
    )
    assert late_revoke.status_code == 200

    with next(get_db()) as db:
        run = db.query(models.AbhaSyncRun).filter(models.AbhaSyncRun.transaction_id == tx1).one()
        assert run.status == "completed"
        assert run.imported_count == 1
        assert run.ephemeral_private_key_pem is None


def test_empty_fhir_unsupported_attachment_and_part_limit_rejected(abha_client):
    profile = _create_profile(abha_client, user=OWNER, name="Asha")
    _, _, tx1, pub1, nonce1 = _link_and_grant_consent(abha_client, profile_id=profile["id"])

    empty_fhir = encrypt_hi_payload(
        json.dumps({"resourceType": "Bundle"}).encode("utf-8"),
        receiver_public_key_b64=pub1,
        receiver_nonce_b64=nonce1,
    )
    unsupported_attachment = encrypt_hi_payload(
        json.dumps(
            {
                "resourceType": "DiagnosticReport",
                "presentedForm": [
                    {
                        "contentType": "application/octet-stream",
                        "data": base64.b64encode(b"binary").decode("ascii"),
                    }
                ],
            }
        ).encode("utf-8"),
        receiver_public_key_b64=pub1,
        receiver_nonce_b64=nonce1,
    )
    too_many_parts = encrypt_hi_payload(
        json.dumps(
            {
                "resourceType": "DiagnosticReport",
                "presentedForm": [
                    {
                        "contentType": "image/png",
                        "data": base64.b64encode(image_bytes("PNG")).decode("ascii"),
                    }
                    for _ in range(21)
                ],
            }
        ).encode("utf-8"),
        receiver_public_key_b64=pub1,
        receiver_nonce_b64=nonce1,
    )

    resp = abha_client.post(
        "/webhooks/abdm/data-push",
        headers=abdm_headers(),
        json={
            "transaction_id": tx1,
            "entries": [
                {
                    "care_context_ref": "c1",
                    "external_document_ref": "doc-empty-fhir",
                    "media_type": "application/fhir+json",
                    **empty_fhir,
                },
                {
                    "care_context_ref": "c2",
                    "external_document_ref": "doc-bad-mime",
                    "media_type": "application/fhir+json",
                    **unsupported_attachment,
                },
                {
                    "care_context_ref": "c3",
                    "external_document_ref": "doc-too-many-parts",
                    "media_type": "application/fhir+json",
                    **too_many_parts,
                },
            ],
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "failed"
    assert resp.json()["imported_count"] == 0
    assert resp.json()["failed_count"] == 3


def test_worker_purges_expired_encrypted_abha_keys(abha_client):
    profile = _create_profile(abha_client, user=OWNER, name="Asha")
    _, _, tx1, _, _ = _link_and_grant_consent(abha_client, profile_id=profile["id"])

    with next(get_db()) as db:
        run = db.query(models.AbhaSyncRun).filter(models.AbhaSyncRun.transaction_id == tx1).one()
        assert run.ephemeral_private_key_pem is not None
        assert run.ephemeral_private_key_pem.startswith("enc:v1:")
        run.key_expires_at = datetime.now(UTC) - timedelta(minutes=1)
        db.commit()

    assert run_once() == 0

    with next(get_db()) as db:
        run = db.query(models.AbhaSyncRun).filter(models.AbhaSyncRun.transaction_id == tx1).one()
        assert run.ephemeral_private_key_pem is None
        assert run.status == "expired"


def test_http_abdm_gateway_client_cm_id_and_https_validation():
    sandbox_client = HttpAbdmGatewayClient(
        base_url="http://localhost:8090",
        client_id="cid",
        client_secret="csec",
        hiu_id="hiu-sbx",
        abdm_env="sandbox",
        data_push_url="http://localhost:8000/webhooks/abdm/data-push",
    )
    assert sandbox_client._cm_id == "sbx"

    prod_client = HttpAbdmGatewayClient(
        base_url="https://live.abdm.gov.in/gateway",
        client_id="cid",
        client_secret="csec",
        hiu_id="hiu-prod",
        abdm_env="production",
        data_push_url="https://api.example.in/webhooks/abdm/data-push",
    )
    assert prod_client._cm_id == "abdm"

    with pytest.raises(ValueError, match="Invalid ABDM gateway base URL"):
        HttpAbdmGatewayClient(
            base_url="http://live.abdm.gov.in/gateway",
            client_id="cid",
            client_secret="csec",
            hiu_id="hiu-prod",
            abdm_env="production",
            data_push_url="https://api.example.in/webhooks/abdm/data-push",
        )

    with pytest.raises(ValueError, match="Invalid ABDM dataPushUrl"):
        HttpAbdmGatewayClient(
            base_url="https://live.abdm.gov.in/gateway",
            client_id="cid",
            client_secret="csec",
            hiu_id="hiu-prod",
            abdm_env="production",
            data_push_url="/webhooks/abdm/data-push",
        )
