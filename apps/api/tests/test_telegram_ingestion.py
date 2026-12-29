"""End-to-end tests for account-linked Telegram ingestion, webhooks, albums, and isolation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from document_fixtures import image_bytes, pdf_bytes
from fastapi.testclient import TestClient

from app import models
from app.ai.mock_provider import MockExtractor
from app.api.deps import get_telegram_client
from app.config import get_settings
from app.database import get_db
from app.services.telegram import (
    REPLY_LINK_CONFLICT,
    REPLY_LINK_INVALID,
    REPLY_LINK_SUCCESS,
    REPLY_RECEIVED,
    REPLY_UNLINKED,
    REPLY_UNSUPPORTED_OR_LIMIT,
    HttpTelegramBotClient,
    TelegramClientError,
    finalize_telegram_media_group,
    flush_ready_telegram_media_groups,
)
from app.storage import LocalPrivateStorage
from app.worker import run_once

SECRET = "test-telegram-webhook-secret"
BOT_TOKEN = "123456:fake-bot-token"
ACCOUNT_A = "account-a-owner"
ACCOUNT_B = "account-b-owner"


def auth(user_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {user_id}"}


def webhook_headers(secret: str | None = SECRET) -> dict[str, str]:
    if secret is None:
        return {}
    return {"X-Telegram-Bot-Api-Secret-Token": secret}


class FakeTelegramBotClient:
    def __init__(self) -> None:
        self.files: dict[str, tuple[bytes, str]] = {}
        self.sent_messages: list[tuple[str, str]] = []

    def register_file(self, file_id: str, content: bytes, filename: str) -> None:
        self.files[file_id] = (content, filename)

    def download_file(self, file_id: str) -> tuple[bytes, str]:
        if file_id not in self.files:
            raise RuntimeError(f"Unknown test file_id: {file_id}")
        return self.files[file_id]

    def send_message(self, chat_id: str, text: str) -> None:
        self.sent_messages.append((chat_id, text))


def make_telegram_client(make_client, **extra_env: str) -> tuple[TestClient, FakeTelegramBotClient]:
    test_client = make_client(
        TELEGRAM_INGESTION_ENABLED="true",
        TELEGRAM_BOT_TOKEN=BOT_TOKEN,
        TELEGRAM_WEBHOOK_SECRET=SECRET,
        TELEGRAM_BOT_USERNAME="medvault_test_bot",
        **extra_env,
    )
    fake_bot = FakeTelegramBotClient()
    test_client.app.dependency_overrides[get_telegram_client] = lambda: fake_bot
    return test_client, fake_bot


def link_account(
    client: TestClient,
    *,
    user_id: str,
    telegram_user_id: int,
    telegram_chat_id: int,
    update_id: int,
) -> str:
    code_resp = client.post("/integrations/telegram/link-code", headers=auth(user_id))
    assert code_resp.status_code == 201, code_resp.text
    code = code_resp.json()["code"]
    webhook_resp = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": update_id,
            "message": {
                "message_id": 1,
                "from": {"id": telegram_user_id, "is_bot": False},
                "chat": {"id": telegram_chat_id, "type": "private"},
                "text": f"/start {code}",
            },
        },
    )
    assert webhook_resp.status_code == 200, webhook_resp.text
    assert webhook_resp.json()["status"] == "linked"
    return code


def test_disabled_and_misconfigured_fail_closed(make_client):
    # Disabled by default
    disabled_client = make_client()
    assert disabled_client.get("/integrations/telegram", headers=auth(ACCOUNT_A)).status_code == 503
    assert (
        disabled_client.post(
            "/integrations/telegram/link-code", headers=auth(ACCOUNT_A)
        ).status_code
        == 503
    )
    assert (
        disabled_client.delete("/integrations/telegram", headers=auth(ACCOUNT_A)).status_code == 503
    )
    assert (
        disabled_client.post(
            "/webhooks/telegram",
            headers=webhook_headers(),
            json={"update_id": 1},
        ).status_code
        == 503
    )

    # Enabled without bot token
    no_token = make_client(
        TELEGRAM_INGESTION_ENABLED="true",
        TELEGRAM_BOT_TOKEN="",
        TELEGRAM_WEBHOOK_SECRET=SECRET,
    )
    assert no_token.get("/integrations/telegram", headers=auth(ACCOUNT_A)).status_code == 503
    assert (
        no_token.post(
            "/webhooks/telegram",
            headers=webhook_headers(),
            json={"update_id": 1},
        ).status_code
        == 503
    )

    # Enabled without webhook secret
    no_secret = make_client(
        TELEGRAM_INGESTION_ENABLED="true",
        TELEGRAM_BOT_TOKEN=BOT_TOKEN,
        TELEGRAM_WEBHOOK_SECRET="",
    )
    assert no_secret.get("/integrations/telegram", headers=auth(ACCOUNT_A)).status_code == 503
    assert (
        no_secret.post(
            "/webhooks/telegram",
            headers=webhook_headers(),
            json={"update_id": 1},
        ).status_code
        == 503
    )


def test_webhook_rejects_missing_or_invalid_secret(make_client):
    client, _ = make_telegram_client(make_client)

    missing = client.post("/webhooks/telegram", json={"update_id": 10})
    assert missing.status_code == 401

    wrong = client.post(
        "/webhooks/telegram",
        headers=webhook_headers("wrong-secret"),
        json={"update_id": 11},
    )
    assert wrong.status_code == 401

    with next(get_db()) as db:
        assert db.query(models.TelegramWebhookUpdate).count() == 0


def test_link_expiry_reuse_invalid_and_unlink(make_client):
    client, bot = make_telegram_client(make_client)

    status_before = client.get("/integrations/telegram", headers=auth(ACCOUNT_A))
    assert status_before.status_code == 200
    assert status_before.json() == {
        "enabled": True,
        "linked": False,
        "linked_at": None,
        "bot_username": "medvault_test_bot",
    }

    # Generate code and verify it is stored hashed, not plaintext
    code_resp = client.post("/integrations/telegram/link-code", headers=auth(ACCOUNT_A))
    assert code_resp.status_code == 201
    code = code_resp.json()["code"]
    assert code_resp.json()["command"] == f"/start {code}"
    with next(get_db()) as db:
        code_row = db.query(models.TelegramLinkCode).one()
        assert code_row.code_hash != code
        assert code not in code_row.code_hash

    # Unknown code is rejected
    bad = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 100,
            "message": {
                "message_id": 1,
                "from": {"id": 5001, "is_bot": False},
                "chat": {"id": 5001, "type": "private"},
                "text": "/start not-a-real-code",
            },
        },
    )
    assert bad.status_code == 200
    assert bad.json()["status"] == "link_rejected"
    assert bot.sent_messages[-1] == ("5001", REPLY_LINK_INVALID)

    # Expired code is rejected
    with next(get_db()) as db:
        code_row = db.query(models.TelegramLinkCode).one()
        code_row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        db.commit()

    expired = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 101,
            "message": {
                "message_id": 2,
                "from": {"id": 5001, "is_bot": False},
                "chat": {"id": 5001, "type": "private"},
                "text": f"/start {code}",
            },
        },
    )
    assert expired.status_code == 200
    assert expired.json()["status"] == "link_rejected"

    # Fresh code links successfully
    fresh_code = link_account(
        client,
        user_id=ACCOUNT_A,
        telegram_user_id=5001,
        telegram_chat_id=5001,
        update_id=102,
    )
    assert bot.sent_messages[-1] == ("5001", REPLY_LINK_SUCCESS)

    status_linked = client.get("/integrations/telegram", headers=auth(ACCOUNT_A)).json()
    assert status_linked["linked"] is True
    assert status_linked["linked_at"] is not None

    # Reusing consumed code fails
    reused = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 103,
            "message": {
                "message_id": 3,
                "from": {"id": 5002, "is_bot": False},
                "chat": {"id": 5002, "type": "private"},
                "text": f"/start {fresh_code}",
            },
        },
    )
    assert reused.status_code == 200
    assert reused.json()["status"] == "link_rejected"

    # Unlink immediately revokes future intake
    unlink_resp = client.delete("/integrations/telegram", headers=auth(ACCOUNT_A))
    assert unlink_resp.status_code == 200
    assert unlink_resp.json()["unlinked"] is True

    bot.register_file("after-unlink", pdf_bytes(b"Lab report"), "after.pdf")
    rejected_after_unlink = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 104,
            "message": {
                "message_id": 4,
                "from": {"id": 5001, "is_bot": False},
                "chat": {"id": 5001, "type": "private"},
                "document": {"file_id": "after-unlink", "file_name": "after.pdf"},
            },
        },
    )
    assert rejected_after_unlink.status_code == 200
    assert rejected_after_unlink.json()["status"] == "unlinked"
    assert bot.sent_messages[-1] == ("5001", REPLY_UNLINKED)
    with next(get_db()) as db:
        assert db.query(models.Ingestion).count() == 0

    # Re-linking the same account and user works after revoke
    link_account(
        client,
        user_id=ACCOUNT_A,
        telegram_user_id=5001,
        telegram_chat_id=5001,
        update_id=105,
    )


def test_unlinked_and_group_chat_rejected(make_client):
    client, bot = make_telegram_client(make_client)
    link_account(
        client,
        user_id=ACCOUNT_A,
        telegram_user_id=6001,
        telegram_chat_id=6001,
        update_id=200,
    )
    bot.register_file("doc-1", pdf_bytes(b"Lab report"), "report.pdf")

    # Group chat message from linked user is ignored silently
    group_resp = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 201,
            "message": {
                "message_id": 10,
                "from": {"id": 6001, "is_bot": False},
                "chat": {"id": -100999, "type": "supergroup"},
                "document": {"file_id": "doc-1", "file_name": "report.pdf"},
            },
        },
    )
    assert group_resp.status_code == 200
    assert group_resp.json()["status"] == "ignored"

    # Unlinked user in private chat is rejected with generic non-PHI message
    unlinked_resp = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 202,
            "message": {
                "message_id": 11,
                "from": {"id": 9999, "is_bot": False},
                "chat": {"id": 9999, "type": "private"},
                "document": {"file_id": "doc-1", "file_name": "report.pdf"},
            },
        },
    )
    assert unlinked_resp.status_code == 200
    assert unlinked_resp.json()["status"] == "unlinked"
    assert bot.sent_messages[-1] == ("9999", REPLY_UNLINKED)

    with next(get_db()) as db:
        assert db.query(models.Ingestion).count() == 0


def test_single_pdf_photo_duplicate_update_and_non_phi_reply(make_client):
    client, bot = make_telegram_client(make_client)

    profile = client.post(
        "/profiles",
        headers=auth(ACCOUNT_A),
        json={"display_name": "Asha Rao", "relationship": "self"},
    ).json()
    link_account(
        client,
        user_id=ACCOUNT_A,
        telegram_user_id=7001,
        telegram_chat_id=7001,
        update_id=300,
    )

    secret_pdf_name = "Asha_Rao_HbA1c_8.4_secret.pdf"
    bot.register_file(
        "pdf-file-1",
        pdf_bytes(b"Patient Name: Asha Rao\nHemoglobin 13.4 g/dL\nHbA1c 8.4 %"),
        secret_pdf_name,
    )
    pdf_update = {
        "update_id": 301,
        "message": {
            "message_id": 20,
            "from": {"id": 7001, "is_bot": False},
            "chat": {"id": 7001, "type": "private"},
            "document": {
                "file_id": "pdf-file-1",
                "file_name": secret_pdf_name,
                "mime_type": "application/pdf",
            },
        },
    }

    resp = client.post("/webhooks/telegram", headers=webhook_headers(), json=pdf_update)
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ingested"
    ingestion_id = body["ingestion_id"]
    assert ingestion_id is not None

    # Reply must be strictly non-PHI
    chat_id, reply = bot.sent_messages[-1]
    assert chat_id == "7001"
    assert reply == REPLY_RECEIVED
    for forbidden in (
        "Asha",
        "Rao",
        "HbA1c",
        "13.4",
        secret_pdf_name,
        "accounts/",
        "local-private",
    ):
        assert forbidden not in reply

    # Duplicate update_id is acknowledged idempotently with no second ingestion/job
    dup = client.post("/webhooks/telegram", headers=webhook_headers(), json=pdf_update)
    assert dup.status_code == 200
    assert dup.json() == {"ok": True, "status": "duplicate", "ingestion_id": None}

    with next(get_db()) as db:
        assert db.query(models.Ingestion).count() == 1
        assert db.query(models.ExtractionJob).count() == 1
        part = db.query(models.IngestionPart).one()
        assert part.authorization_basis == "linked_telegram_bot"
        assert part.object_key.startswith("accounts/")

    # Appears in Feed with source_channel="telegram" and source_label="Telegram"
    feed = client.get("/feed", headers=auth(ACCOUNT_A)).json()
    assert len(feed["items"]) == 1
    assert feed["items"][0]["id"] == ingestion_id
    assert feed["items"][0]["source_channel"] == "telegram"
    assert feed["items"][0]["source_label"] == "Telegram"

    # Assign if needed and verify Drive also shows Telegram
    if feed["items"][0]["assignment_state"] != "resolved":
        assign_resp = client.post(
            f"/ingestions/{ingestion_id}/assignment/{profile['id']}",
            headers=auth(ACCOUNT_A),
        )
        assert assign_resp.status_code == 200
    drive = client.get("/drive", headers=auth(ACCOUNT_A)).json()
    drive_items = [item for group in drive["groups"] for item in group["items"]]
    assert len(drive_items) == 1
    assert drive_items[0]["source_channel"] == "telegram"
    assert drive_items[0]["source_label"] == "Telegram"

    # Single photo intake picks largest PhotoSize
    bot.register_file("photo-small", image_bytes("JPEG", size=(10, 10)), "small.jpg")
    bot.register_file("photo-large", image_bytes("JPEG", size=(120, 160)), "large.jpg")
    photo_resp = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 302,
            "message": {
                "message_id": 21,
                "from": {"id": 7001, "is_bot": False},
                "chat": {"id": 7001, "type": "private"},
                "photo": [
                    {"file_id": "photo-small", "width": 10, "height": 10, "file_size": 200},
                    {"file_id": "photo-large", "width": 120, "height": 160, "file_size": 2000},
                ],
            },
        },
    )
    assert photo_resp.status_code == 200
    assert photo_resp.json()["status"] == "ingested"
    assert len(client.get("/feed", headers=auth(ACCOUNT_A)).json()["items"]) == 2


def test_ordered_media_group_album_assembly_and_cleanup(make_client):
    client, bot = make_telegram_client(make_client)
    link_account(
        client,
        user_id=ACCOUNT_A,
        telegram_user_id=8001,
        telegram_chat_id=8001,
        update_id=400,
    )

    page1 = image_bytes("JPEG", size=(40, 40))
    page2 = image_bytes("PNG", size=(50, 50))
    page3 = image_bytes("JPEG", size=(60, 60))
    bot.register_file("alb-1", page1, "p1.jpg")
    bot.register_file("alb-2", page2, "p2.png")
    bot.register_file("alb-3", page3, "p3.jpg")

    # Deliver out of order: message_id 52, then 50, then 51
    for update_id, message_id, file_id in [
        (401, 52, "alb-3"),
        (402, 50, "alb-1"),
        (403, 51, "alb-2"),
    ]:
        resp = client.post(
            "/webhooks/telegram",
            headers=webhook_headers(),
            json={
                "update_id": update_id,
                "message": {
                    "message_id": message_id,
                    "media_group_id": "mg-100",
                    "from": {"id": 8001, "is_bot": False},
                    "chat": {"id": 8001, "type": "private"},
                    "photo": [{"file_id": file_id, "width": 50, "height": 50, "file_size": 500}],
                },
            },
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "staged_media_group"

    with next(get_db()) as db:
        assert db.query(models.Ingestion).count() == 0
        settings = get_settings()
        storage = LocalPrivateStorage(settings)
        created_ids = flush_ready_telegram_media_groups(
            db,
            settings=settings,
            storage=storage,
            extractor=MockExtractor(),
            client=bot,
            min_age_seconds=0.0,
        )
        assert len(created_ids) == 1
        ingestion = db.query(models.Ingestion).one()
        assert ingestion.id == created_ids[0]
        assert ingestion.source_channel == "telegram"
        assert db.query(models.ExtractionJob).count() == 1
        parts = (
            db.query(models.IngestionPart)
            .filter(models.IngestionPart.ingestion_id == ingestion.id)
            .order_by(models.IngestionPart.ordinal.asc())
            .all()
        )
        assert [part.ordinal for part in parts] == [0, 1, 2]
        assert [part.original_filename for part in parts] == [
            "telegram-photo-50.jpg",
            "telegram-photo-51.jpg",
            "telegram-photo-52.jpg",
        ]
        assert [part.detected_mime_type for part in parts] == [
            "image/jpeg",
            "image/png",
            "image/jpeg",
        ]

    assert bot.sent_messages[-1] == ("8001", REPLY_RECEIVED)

    # Media group with a corrupt second page rolls back and cleans up the first page's stored object
    bot.register_file("good-page", image_bytes("PNG", size=(30, 30)), "good.png")
    bot.register_file("bad-page", b"not-a-valid-image-at-all", "bad.jpg")
    for update_id, message_id, file_id in [(410, 60, "good-page"), (411, 61, "bad-page")]:
        client.post(
            "/webhooks/telegram",
            headers=webhook_headers(),
            json={
                "update_id": update_id,
                "message": {
                    "message_id": message_id,
                    "media_group_id": "mg-bad",
                    "from": {"id": 8001, "is_bot": False},
                    "chat": {"id": 8001, "type": "private"},
                    "photo": [{"file_id": file_id, "width": 30, "height": 30, "file_size": 300}],
                },
            },
        )

    settings = get_settings()
    storage_root = Path(settings.local_storage_root)
    files_before = set(storage_root.rglob("*"))
    with next(get_db()) as db:
        account_id = db.query(models.TelegramAccountLink).one().account_id
        result = finalize_telegram_media_group(
            db,
            account_id=account_id,
            media_group_id="mg-bad",
            settings=settings,
            storage=LocalPrivateStorage(settings),
            extractor=MockExtractor(),
            client=bot,
        )
        assert result is None
        assert db.query(models.Ingestion).count() == 1
    files_after = set(storage_root.rglob("*"))
    new_files = [path for path in files_after - files_before if path.is_file()]
    assert new_files == []
    assert bot.sent_messages[-1] == ("8001", REPLY_UNSUPPORTED_OR_LIMIT)


def test_unsupported_corrupt_and_limit_violations_clean_up(make_client):
    client, bot = make_telegram_client(make_client, MAX_UPLOAD_BYTES="5000")
    link_account(
        client,
        user_id=ACCOUNT_A,
        telegram_user_id=8501,
        telegram_chat_id=8501,
        update_id=500,
    )

    # 1. Corrupt PDF
    bot.register_file("corrupt-pdf", b"%PDF-1.4\nthis is truncated garbage", "broken.pdf")
    r1 = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 501,
            "message": {
                "message_id": 1,
                "from": {"id": 8501, "is_bot": False},
                "chat": {"id": 8501, "type": "private"},
                "document": {"file_id": "corrupt-pdf", "file_name": "broken.pdf"},
            },
        },
    )
    assert r1.status_code == 200
    assert r1.json()["status"] == "rejected_validation"
    assert bot.sent_messages[-1] == ("8501", REPLY_UNSUPPORTED_OR_LIMIT)

    # 2. Unsupported file type (plain text masquerading as .pdf)
    bot.register_file("fake-pdf", b"hello world not a pdf", "notes.pdf")
    r2 = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 502,
            "message": {
                "message_id": 2,
                "from": {"id": 8501, "is_bot": False},
                "chat": {"id": 8501, "type": "private"},
                "document": {"file_id": "fake-pdf", "file_name": "notes.pdf"},
            },
        },
    )
    assert r2.status_code == 200
    assert r2.json()["status"] == "rejected_validation"

    # 3. Exceeds size limit
    bot.register_file("huge-pdf", b"%PDF-1.4\n" + (b"x" * 6000), "huge.pdf")
    r3 = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 503,
            "message": {
                "message_id": 3,
                "from": {"id": 8501, "is_bot": False},
                "chat": {"id": 8501, "type": "private"},
                "document": {"file_id": "huge-pdf", "file_name": "huge.pdf"},
            },
        },
    )
    assert r3.status_code == 200
    assert r3.json()["status"] == "rejected_validation"

    # 4. Unsupported Telegram media type (video)
    r4 = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 504,
            "message": {
                "message_id": 4,
                "from": {"id": 8501, "is_bot": False},
                "chat": {"id": 8501, "type": "private"},
                "video": {"file_id": "vid-1"},
            },
        },
    )
    assert r4.status_code == 200
    assert r4.json()["status"] == "rejected"
    assert bot.sent_messages[-1] == ("8501", REPLY_UNSUPPORTED_OR_LIMIT)

    settings = get_settings()
    storage_root = Path(settings.local_storage_root)
    stored_files = (
        [path for path in storage_root.rglob("*") if path.is_file()]
        if storage_root.exists()
        else []
    )
    assert stored_files == []
    with next(get_db()) as db:
        assert db.query(models.Ingestion).count() == 0


def test_two_account_isolation(make_client):
    client, bot = make_telegram_client(make_client)

    link_account(
        client,
        user_id=ACCOUNT_A,
        telegram_user_id=9001,
        telegram_chat_id=9001,
        update_id=600,
    )

    # Account B sees unlinked status and cannot unlink Account A
    assert client.get("/integrations/telegram", headers=auth(ACCOUNT_B)).json()["linked"] is False
    assert (
        client.delete("/integrations/telegram", headers=auth(ACCOUNT_B)).json()["unlinked"] is False
    )
    assert client.get("/integrations/telegram", headers=auth(ACCOUNT_A)).json()["linked"] is True

    # Account B generates a code, but Telegram user 9001 (already linked to A) cannot bind to B
    code_b = client.post("/integrations/telegram/link-code", headers=auth(ACCOUNT_B)).json()["code"]
    conflict = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 601,
            "message": {
                "message_id": 1,
                "from": {"id": 9001, "is_bot": False},
                "chat": {"id": 9001, "type": "private"},
                "text": f"/start {code_b}",
            },
        },
    )
    assert conflict.status_code == 200
    assert conflict.json()["status"] == "link_conflict"
    assert bot.sent_messages[-1] == ("9001", REPLY_LINK_CONFLICT)

    # A report from Telegram user 9001 is visible only in Account A's Feed
    bot.register_file("iso-pdf", pdf_bytes(b"CBC report\nHemoglobin 12.8 g/dL"), "cbc.pdf")
    ingest = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 602,
            "message": {
                "message_id": 2,
                "from": {"id": 9001, "is_bot": False},
                "chat": {"id": 9001, "type": "private"},
                "document": {"file_id": "iso-pdf", "file_name": "cbc.pdf"},
            },
        },
    )
    assert ingest.status_code == 200
    assert ingest.json()["status"] == "ingested"
    assert len(client.get("/feed", headers=auth(ACCOUNT_A)).json()["items"]) == 1
    assert client.get("/feed", headers=auth(ACCOUNT_B)).json()["items"] == []


def test_webhook_secret_runs_before_extractor_dependency(make_client):
    client = make_client(
        TELEGRAM_INGESTION_ENABLED="true",
        TELEGRAM_BOT_TOKEN=BOT_TOKEN,
        TELEGRAM_WEBHOOK_SECRET=SECRET,
        EXTRACTION_PROVIDER="unimplemented_provider",
    )
    resp = client.post("/webhooks/telegram", json={"update_id": 700})
    assert resp.status_code == 401


def test_link_code_returns_409_when_already_linked(make_client):
    client, _ = make_telegram_client(make_client)
    link_account(
        client,
        user_id=ACCOUNT_A,
        telegram_user_id=9101,
        telegram_chat_id=9101,
        update_id=710,
    )
    conflict = client.post("/integrations/telegram/link-code", headers=auth(ACCOUNT_A))
    assert conflict.status_code == 409


def test_media_group_duplicate_finalization_late_part_and_delete_cleanup(make_client):
    client, bot = make_telegram_client(make_client)
    link_account(
        client,
        user_id=ACCOUNT_A,
        telegram_user_id=9201,
        telegram_chat_id=9201,
        update_id=720,
    )
    bot.register_file("m-1", image_bytes("JPEG", size=(30, 30)), "patient_name_p1.jpg")
    bot.register_file("m-2", image_bytes("PNG", size=(30, 30)), "patient_name_p2.png")
    bot.register_file("m-3", image_bytes("JPEG", size=(30, 30)), "patient_name_p3.jpg")

    for update_id, message_id, file_id in [(721, 1, "m-1"), (722, 2, "m-2")]:
        resp = client.post(
            "/webhooks/telegram",
            headers=webhook_headers(),
            json={
                "update_id": update_id,
                "message": {
                    "message_id": message_id,
                    "media_group_id": "mg-race",
                    "from": {"id": 9201, "is_bot": False},
                    "chat": {"id": 9201, "type": "private"},
                    "photo": [{"file_id": file_id, "width": 30, "height": 30, "file_size": 300}],
                },
            },
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "staged_media_group"

    settings = get_settings()
    with next(get_db()) as db:
        account_id = db.query(models.TelegramAccountLink).one().account_id
        first = finalize_telegram_media_group(
            db,
            account_id=account_id,
            media_group_id="mg-race",
            settings=settings,
            storage=LocalPrivateStorage(settings),
            extractor=MockExtractor(),
            client=bot,
        )
        second = finalize_telegram_media_group(
            db,
            account_id=account_id,
            media_group_id="mg-race",
            settings=settings,
            storage=LocalPrivateStorage(settings),
            extractor=MockExtractor(),
            client=bot,
        )
        assert first is not None
        assert second is None
        assert db.query(models.Ingestion).count() == 1
        staged_rows = db.query(models.TelegramMediaGroupPart).all()
        assert len(staged_rows) == 2
        assert all(row.status == "finalized" for row in staged_rows)
        assert all(row.file_name == "finalized" and row.file_id == "" for row in staged_rows)
        ingestion_id = first.id

    # A late part for the already-finalized media group is ignored, not staged into a split doc
    late = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 723,
            "message": {
                "message_id": 3,
                "media_group_id": "mg-race",
                "from": {"id": 9201, "is_bot": False},
                "chat": {"id": 9201, "type": "private"},
                "photo": [{"file_id": "m-3", "width": 30, "height": 30, "file_size": 300}],
            },
        },
    )
    assert late.status_code == 200
    assert late.json()["status"] == "ignored"
    with next(get_db()) as db:
        assert db.query(models.TelegramMediaGroupPart).count() == 2

    # Deleting the ingestion removes its TelegramMediaGroupPart rows
    delete_resp = client.delete(f"/ingestions/{ingestion_id}", headers=auth(ACCOUNT_A))
    assert delete_resp.status_code == 200
    with next(get_db()) as db:
        assert db.query(models.TelegramMediaGroupPart).count() == 0


def test_media_group_over_20_parts_and_image_pdf_limits(make_client):
    client, bot = make_telegram_client(make_client)
    link_account(
        client,
        user_id=ACCOUNT_A,
        telegram_user_id=9301,
        telegram_chat_id=9301,
        update_id=730,
    )

    # >20-part album is rejected cleanly
    small_img = image_bytes("PNG", size=(10, 10))
    for idx in range(21):
        fid = f"over20-{idx}"
        bot.register_file(fid, small_img, f"p{idx}.png")
        resp = client.post(
            "/webhooks/telegram",
            headers=webhook_headers(),
            json={
                "update_id": 740 + idx,
                "message": {
                    "message_id": idx + 1,
                    "media_group_id": "mg-over20",
                    "from": {"id": 9301, "is_bot": False},
                    "chat": {"id": 9301, "type": "private"},
                    "photo": [{"file_id": fid, "width": 10, "height": 10, "file_size": 100}],
                },
            },
        )
        assert resp.status_code == 200

    settings = get_settings()
    with next(get_db()) as db:
        account_id = db.query(models.TelegramAccountLink).one().account_id
        result = finalize_telegram_media_group(
            db,
            account_id=account_id,
            media_group_id="mg-over20",
            settings=settings,
            storage=LocalPrivateStorage(settings),
            extractor=MockExtractor(),
            client=bot,
        )
        assert result is None
        assert db.query(models.Ingestion).count() == 0

    # >10,000 px image rejected
    wide_png = image_bytes("PNG", size=(10_001, 1))
    bot.register_file("wide-img", wide_png, "wide.png")
    r_wide = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 770,
            "message": {
                "message_id": 100,
                "from": {"id": 9301, "is_bot": False},
                "chat": {"id": 9301, "type": "private"},
                "document": {"file_id": "wide-img", "file_name": "wide.png"},
            },
        },
    )
    assert r_wide.status_code == 200
    assert r_wide.json()["status"] == "rejected_validation"

    # >10 MB image rejected
    huge_png = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 10_000_001)
    bot.register_file("huge-img", huge_png, "huge.png")
    r_huge = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 771,
            "message": {
                "message_id": 101,
                "from": {"id": 9301, "is_bot": False},
                "chat": {"id": 9301, "type": "private"},
                "document": {"file_id": "huge-img", "file_name": "huge.png"},
            },
        },
    )
    assert r_huge.status_code == 200
    assert r_huge.json()["status"] == "rejected_validation"

    # Encrypted PDF rejected
    encrypted_pdf = (
        b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
        b"3 0 obj\n<< /Filter /Standard /V 1 /R 2 /O (0123456789abcdef0123456789abcdef) "
        b"/U (0123456789abcdef0123456789abcdef) /P -4 >>\nendobj\n"
        b"trailer\n<< /Root 1 0 R /Encrypt 3 0 R >>\n%%EOF\n"
    )
    bot.register_file("enc-pdf", encrypted_pdf, "locked.pdf")
    r_enc = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 772,
            "message": {
                "message_id": 102,
                "from": {"id": 9301, "is_bot": False},
                "chat": {"id": 9301, "type": "private"},
                "document": {"file_id": "enc-pdf", "file_name": "locked.pdf"},
            },
        },
    )
    assert r_enc.status_code == 200
    assert r_enc.json()["status"] == "rejected_validation"

    storage_root = Path(settings.local_storage_root)
    stored_files = (
        [path for path in storage_root.rglob("*") if path.is_file()]
        if storage_root.exists()
        else []
    )
    assert stored_files == []


def test_worker_run_once_flushes_ready_media_group(make_client):
    client, bot = make_telegram_client(make_client, EXTRACTION_RUN_INLINE="false")
    link_account(
        client,
        user_id=ACCOUNT_A,
        telegram_user_id=9401,
        telegram_chat_id=9401,
        update_id=780,
    )
    bot.register_file("w-1", image_bytes("JPEG", size=(20, 20)), "w1.jpg")
    resp = client.post(
        "/webhooks/telegram",
        headers=webhook_headers(),
        json={
            "update_id": 781,
            "message": {
                "message_id": 1,
                "media_group_id": "mg-worker",
                "from": {"id": 9401, "is_bot": False},
                "chat": {"id": 9401, "type": "private"},
                "photo": [{"file_id": "w-1", "width": 20, "height": 20, "file_size": 200}],
            },
        },
    )
    assert resp.status_code == 200

    # Age the staged part past the batching window
    with next(get_db()) as db:
        row = db.query(models.TelegramMediaGroupPart).one()
        row.created_at = datetime.now(UTC) - timedelta(seconds=10)
        db.commit()

    with patch("app.worker.HttpTelegramBotClient", return_value=bot):
        processed = run_once()
    assert processed == 2  # 1 flushed media group + 1 queued extraction job
    with next(get_db()) as db:
        assert db.query(models.Ingestion).count() == 1
        assert db.query(models.ExtractionJob).one().status == "ready"


def test_http_telegram_client_blocks_traversal_and_hides_bot_token():
    http_client = HttpTelegramBotClient(bot_token=BOT_TOKEN)
    with pytest.raises(TelegramClientError) as traversal_exc:
        http_client._file_url("../secret/file.pdf")
    assert BOT_TOKEN not in str(traversal_exc.value)
    assert traversal_exc.value.__cause__ is None

    with patch("urllib.request.urlopen", side_effect=OSError(f"boom {BOT_TOKEN}")):
        with pytest.raises(TelegramClientError) as net_exc:
            http_client.send_message("1234", "hi")
    assert BOT_TOKEN not in str(net_exc.value)
    assert net_exc.value.__cause__ is None
