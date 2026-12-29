"""Account-linked Telegram bot intake, webhook verification, and media-group assembly."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import logging
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import Any, Protocol

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models
from app.ai.base import Extractor
from app.config import Settings
from app.document_inputs import (
    IMAGE_MIME_TYPES,
    MAX_DOCUMENT_BYTES,
    MAX_LOGICAL_PARTS,
    UploadValidationError,
)
from app.schemas import (
    TelegramLinkCodeRead,
    TelegramLinkStatusRead,
    TelegramUnlinkRead,
    TelegramWebhookAck,
)
from app.services.extraction import create_extraction_job, run_extraction_job
from app.storage import LocalPrivateStorage

logger = logging.getLogger(__name__)

LINK_CODE_TTL = timedelta(minutes=10)
TELEGRAM_AUTHORIZATION_BASIS = "linked_telegram_bot"

# Strictly non-PHI operational replies. Never interpolate patient names, filenames, or clinical text.
REPLY_LINK_SUCCESS = "Your Telegram account is now linked. Forward PDFs or report photos here."
REPLY_LINK_INVALID = "That link code is invalid or expired. Generate a new code in the app."
REPLY_LINK_CONFLICT = (
    "This Telegram account or app account is already linked. Unlink first in the app."
)
REPLY_UNLINKED = "This Telegram account is not linked. Open the app to connect Telegram."
REPLY_RECEIVED = "Report received. Open the app to view or assign it."
REPLY_UNSUPPORTED_OR_LIMIT = (
    "That file could not be accepted. Send an unencrypted PDF or JPEG/PNG photos "
    "within the size and page limits."
)
REPLY_PROCESSING_ERROR = "Could not save your report right now. Please try again later."
REPLY_NO_MEDIA = "Send a PDF or photo of a medical report to add it to your app."


class TelegramClientError(RuntimeError):
    """Operational error talking to Telegram Bot API; never includes tokens or PHI."""


class TelegramBotClient(Protocol):
    def download_file(self, file_id: str) -> tuple[bytes, str]:
        """Download a private file by Telegram file_id, returning (bytes, filename)."""
        ...

    def send_message(self, chat_id: str, text: str) -> None:
        """Send a plain text operational acknowledgement to a private Telegram chat."""
        ...


class HttpTelegramBotClient:
    """Stdlib HTTP client for the Telegram Bot API."""

    def __init__(
        self,
        *,
        bot_token: str,
        timeout_seconds: float = 15.0,
        max_download_bytes: int = MAX_DOCUMENT_BYTES,
    ) -> None:
        self._bot_token = bot_token
        self._timeout_seconds = timeout_seconds
        self._max_download_bytes = max_download_bytes

    def _api_url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self._bot_token}/{method}"

    def _file_url(self, file_path: str) -> str:
        normalized = file_path.replace("\\", "/").lstrip("/")
        if not normalized or any(part == ".." for part in PurePosixPath(normalized).parts):
            raise TelegramClientError("Invalid Telegram file path.")
        encoded = urllib.parse.quote(normalized, safe="/")
        return f"https://api.telegram.org/file/bot{self._bot_token}/{encoded}"

    def download_file(self, file_id: str) -> tuple[bytes, str]:
        payload = json.dumps({"file_id": file_id}).encode("utf-8")
        request = urllib.request.Request(
            self._api_url("getFile"),
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout_seconds) as response:
                body = json.loads(response.read().decode("utf-8"))
        except (
            urllib.error.URLError,
            http.client.InvalidURL,
            OSError,
            ValueError,
            json.JSONDecodeError,
            UnicodeDecodeError,
        ):
            raise TelegramClientError("Could not resolve file metadata from Telegram.") from None

        if not isinstance(body, dict) or not body.get("ok"):
            raise TelegramClientError("Telegram getFile returned an error.")
        result = body.get("result")
        if not isinstance(result, dict):
            raise TelegramClientError("Telegram getFile response was missing result.")
        file_path = result.get("file_path")
        if not isinstance(file_path, str) or not file_path.strip():
            raise TelegramClientError("Telegram getFile response was missing file_path.")
        file_size = result.get("file_size")
        if isinstance(file_size, int) and file_size > self._max_download_bytes:
            raise UploadValidationError(
                "document_too_large",
                "The report exceeds the upload size limit (at most 15 MB).",
                413,
            )

        download_request = urllib.request.Request(self._file_url(file_path), method="GET")
        chunks: list[bytes] = []
        total = 0
        try:
            with urllib.request.urlopen(
                download_request, timeout=self._timeout_seconds
            ) as response:
                while chunk := response.read(65_536):
                    total += len(chunk)
                    if total > self._max_download_bytes:
                        raise UploadValidationError(
                            "document_too_large",
                            "The report exceeds the upload size limit (at most 15 MB).",
                            413,
                        )
                    chunks.append(chunk)
        except UploadValidationError:
            raise
        except (urllib.error.URLError, http.client.InvalidURL, OSError, ValueError):
            raise TelegramClientError("Could not download file bytes from Telegram.") from None

        basename = PurePosixPath(file_path).name or "telegram-report"
        return b"".join(chunks), _safe_filename(basename)

    def send_message(self, chat_id: str, text: str) -> None:
        payload = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
        request = urllib.request.Request(
            self._api_url("sendMessage"),
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout_seconds) as response:
                response.read()
        except (urllib.error.URLError, http.client.InvalidURL, OSError, ValueError):
            raise TelegramClientError("Could not send Telegram reply.") from None


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _safe_filename(name: str | None, fallback: str = "telegram-report") -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "", (name or "").replace("\\", "/").split("/")[-1]).strip()
    if not cleaned:
        return fallback
    return cleaned[:260]


def _hash_code(salt: str, code: str) -> str:
    return hashlib.sha256(f"{salt}:{code}".encode()).hexdigest()


def is_telegram_configured(settings: Settings) -> bool:
    return bool(
        settings.telegram_ingestion_enabled
        and settings.telegram_bot_token
        and settings.telegram_bot_token.strip()
        and settings.telegram_webhook_secret
        and settings.telegram_webhook_secret.strip()
    )


def require_telegram_enabled(settings: Settings) -> None:
    if not is_telegram_configured(settings):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram ingestion is not enabled.",
        )


def verify_webhook_secret(provided_secret: str | None, settings: Settings) -> None:
    require_telegram_enabled(settings)
    assert settings.telegram_webhook_secret is not None
    if not provided_secret or not hmac.compare_digest(
        provided_secret, settings.telegram_webhook_secret
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Telegram webhook secret.",
        )


def _safe_send(client: TelegramBotClient, chat_id: str, text: str) -> None:
    try:
        client.send_message(chat_id, text)
    except Exception:
        logger.warning("telegram_reply_failed")


def get_telegram_status(
    db: Session,
    *,
    account_id: str,
    settings: Settings,
) -> TelegramLinkStatusRead:
    require_telegram_enabled(settings)
    link = (
        db.query(models.TelegramAccountLink)
        .filter(
            models.TelegramAccountLink.account_id == account_id,
            models.TelegramAccountLink.revoked_at.is_(None),
        )
        .one_or_none()
    )
    return TelegramLinkStatusRead(
        enabled=True,
        linked=link is not None,
        linked_at=_utc(link.linked_at) if link is not None else None,
        bot_username=settings.telegram_bot_username,
    )


def create_telegram_link_code(
    db: Session,
    *,
    account_id: str,
    identity_id: str,
    settings: Settings,
) -> TelegramLinkCodeRead:
    require_telegram_enabled(settings)
    active_link = (
        db.query(models.TelegramAccountLink)
        .filter(
            models.TelegramAccountLink.account_id == account_id,
            models.TelegramAccountLink.revoked_at.is_(None),
        )
        .one_or_none()
    )
    if active_link is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Telegram is already linked to this account. Unlink it first.",
        )
    now = datetime.now(UTC)
    # Invalidate any prior unconsumed codes for this account so only the newest code is live.
    (
        db.query(models.TelegramLinkCode)
        .filter(
            models.TelegramLinkCode.account_id == account_id,
            models.TelegramLinkCode.consumed_at.is_(None),
        )
        .update({models.TelegramLinkCode.consumed_at: now}, synchronize_session=False)
    )
    raw_code = secrets.token_hex(12)
    salt = secrets.token_hex(16)
    expires_at = now + LINK_CODE_TTL
    row = models.TelegramLinkCode(
        account_id=account_id,
        created_by_identity_id=identity_id,
        code_salt=salt,
        code_hash=_hash_code(salt, raw_code),
        expires_at=expires_at,
        created_at=now,
    )
    db.add(row)
    db.commit()
    return TelegramLinkCodeRead(
        code=raw_code,
        expires_at=expires_at,
        bot_username=settings.telegram_bot_username,
        command=f"/start {raw_code}",
    )


def unlink_telegram_account(
    db: Session,
    *,
    account_id: str,
    settings: Settings,
) -> TelegramUnlinkRead:
    require_telegram_enabled(settings)
    now = datetime.now(UTC)
    link = (
        db.query(models.TelegramAccountLink)
        .filter(
            models.TelegramAccountLink.account_id == account_id,
            models.TelegramAccountLink.revoked_at.is_(None),
        )
        .one_or_none()
    )
    if link is None:
        return TelegramUnlinkRead(unlinked=False, revoked_at=None)
    link.revoked_at = now
    (
        db.query(models.TelegramMediaGroupPart)
        .filter(
            models.TelegramMediaGroupPart.account_id == account_id,
            models.TelegramMediaGroupPart.finalized_ingestion_id.is_(None),
        )
        .delete(synchronize_session=False)
    )
    db.commit()
    return TelegramUnlinkRead(unlinked=True, revoked_at=now)


def handle_telegram_webhook(
    db: Session,
    *,
    payload: dict[str, Any],
    settings: Settings,
    storage: LocalPrivateStorage,
    extractor: Extractor,
    client: TelegramBotClient,
) -> TelegramWebhookAck:
    require_telegram_enabled(settings)
    update_id = payload.get("update_id")
    if isinstance(update_id, bool) or not isinstance(update_id, int):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Telegram update payload.",
        )

    now = datetime.now(UTC)
    update_row = models.TelegramWebhookUpdate(
        update_id=update_id,
        received_at=now,
        status="processing",
    )
    db.add(update_row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return TelegramWebhookAck(ok=True, status="duplicate")

    message = payload.get("message")
    if not isinstance(message, dict):
        update_row.status = "ignored_non_message"
        db.commit()
        return TelegramWebhookAck(ok=True, status="ignored")

    chat = message.get("chat")
    sender = message.get("from")
    if not isinstance(chat, dict) or not isinstance(sender, dict):
        update_row.status = "ignored_invalid_message"
        db.commit()
        return TelegramWebhookAck(ok=True, status="ignored")

    if chat.get("type") != "private" or sender.get("is_bot") is True:
        update_row.status = "ignored_non_private"
        db.commit()
        return TelegramWebhookAck(ok=True, status="ignored")

    raw_user_id = sender.get("id")
    raw_chat_id = chat.get("id")
    if raw_user_id is None or raw_chat_id is None:
        update_row.status = "ignored_missing_ids"
        db.commit()
        return TelegramWebhookAck(ok=True, status="ignored")

    telegram_user_id = str(raw_user_id)
    telegram_chat_id = str(raw_chat_id)
    raw_message_id = message.get("message_id")
    message_id = (
        raw_message_id
        if isinstance(raw_message_id, int) and not isinstance(raw_message_id, bool)
        else 0
    )

    text = message.get("text")
    if isinstance(text, str) and text.strip().startswith("/start"):
        return _handle_start_command(
            db,
            update_row=update_row,
            text=text.strip(),
            telegram_user_id=telegram_user_id,
            telegram_chat_id=telegram_chat_id,
            client=client,
        )

    link = (
        db.query(models.TelegramAccountLink)
        .filter(
            models.TelegramAccountLink.telegram_user_id == telegram_user_id,
            models.TelegramAccountLink.revoked_at.is_(None),
        )
        .one_or_none()
    )
    if link is None:
        update_row.status = "rejected_unlinked"
        db.commit()
        _safe_send(client, telegram_chat_id, REPLY_UNLINKED)
        return TelegramWebhookAck(ok=True, status="unlinked")

    if link.telegram_chat_id != telegram_chat_id:
        link.telegram_chat_id = telegram_chat_id

    extracted_media = _extract_supported_media(message, message_id=message_id)
    if isinstance(extracted_media, str):
        update_row.status = "rejected_unsupported"
        db.commit()
        _safe_send(client, telegram_chat_id, REPLY_UNSUPPORTED_OR_LIMIT)
        return TelegramWebhookAck(ok=True, status="rejected")
    if extracted_media is None:
        update_row.status = "ignored_no_media"
        db.commit()
        _safe_send(client, telegram_chat_id, REPLY_NO_MEDIA)
        return TelegramWebhookAck(ok=True, status="ignored")

    file_id, file_name, mime_type = extracted_media
    raw_media_group_id = message.get("media_group_id")
    media_group_id = (
        str(raw_media_group_id).strip()
        if raw_media_group_id is not None and str(raw_media_group_id).strip()
        else None
    )

    if media_group_id is not None:
        group_key = media_group_id[:128]
        already_closed = (
            db.query(models.TelegramMediaGroupPart.id)
            .filter(
                models.TelegramMediaGroupPart.account_id == link.account_id,
                models.TelegramMediaGroupPart.media_group_id == group_key,
                models.TelegramMediaGroupPart.status != "staged",
            )
            .first()
        )
        if already_closed is not None:
            update_row.status = "ignored_late_media_group_part"
            db.commit()
            return TelegramWebhookAck(ok=True, status="ignored")

        staged = models.TelegramMediaGroupPart(
            account_id=link.account_id,
            telegram_user_id=telegram_user_id,
            telegram_chat_id=telegram_chat_id,
            media_group_id=group_key,
            message_id=message_id,
            file_id=file_id[:256],
            file_name=_safe_filename(file_name),
            mime_type=mime_type[:160] if isinstance(mime_type, str) else None,
            status="staged",
            created_at=now,
        )
        db.add(staged)
        update_row.status = "staged_media_group"
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            update_row_ref = (
                db.query(models.TelegramWebhookUpdate)
                .filter(models.TelegramWebhookUpdate.update_id == update_id)
                .one_or_none()
            )
            if update_row_ref is not None:
                update_row_ref.status = "duplicate_media_group_part"
                db.commit()
            return TelegramWebhookAck(ok=True, status="duplicate")
        return TelegramWebhookAck(ok=True, status="staged_media_group")

    ingestion, outcome_status, reply_text = _ingest_telegram_file_refs(
        db,
        link=link,
        file_refs=[(file_id, file_name)],
        settings=settings,
        storage=storage,
        extractor=extractor,
        client=client,
    )
    update_row_ref = (
        db.query(models.TelegramWebhookUpdate)
        .filter(models.TelegramWebhookUpdate.update_id == update_id)
        .one()
    )
    update_row_ref.status = outcome_status
    db.commit()
    _safe_send(client, telegram_chat_id, reply_text)
    return TelegramWebhookAck(
        ok=True,
        status=outcome_status,
        ingestion_id=ingestion.id if ingestion is not None else None,
    )


def _handle_start_command(
    db: Session,
    *,
    update_row: models.TelegramWebhookUpdate,
    text: str,
    telegram_user_id: str,
    telegram_chat_id: str,
    client: TelegramBotClient,
) -> TelegramWebhookAck:
    parts = text.split(maxsplit=1)
    code = parts[1].strip() if len(parts) == 2 else ""
    now = datetime.now(UTC)

    matched_code: models.TelegramLinkCode | None = None
    if code:
        candidates = (
            db.query(models.TelegramLinkCode)
            .filter(
                models.TelegramLinkCode.consumed_at.is_(None),
                models.TelegramLinkCode.expires_at > now,
            )
            .all()
        )
        for candidate in candidates:
            if _utc(candidate.expires_at) <= now:
                continue
            if hmac.compare_digest(_hash_code(candidate.code_salt, code), candidate.code_hash):
                matched_code = candidate
                break

    if matched_code is None:
        update_row.status = "link_invalid"
        db.commit()
        _safe_send(client, telegram_chat_id, REPLY_LINK_INVALID)
        return TelegramWebhookAck(ok=True, status="link_rejected")

    existing_account_link = (
        db.query(models.TelegramAccountLink)
        .filter(
            models.TelegramAccountLink.account_id == matched_code.account_id,
            models.TelegramAccountLink.revoked_at.is_(None),
        )
        .one_or_none()
    )
    existing_user_link = (
        db.query(models.TelegramAccountLink)
        .filter(
            models.TelegramAccountLink.telegram_user_id == telegram_user_id,
            models.TelegramAccountLink.revoked_at.is_(None),
        )
        .one_or_none()
    )
    if existing_account_link is not None or existing_user_link is not None:
        update_row.status = "link_conflict"
        db.commit()
        _safe_send(client, telegram_chat_id, REPLY_LINK_CONFLICT)
        return TelegramWebhookAck(ok=True, status="link_conflict")

    link = models.TelegramAccountLink(
        account_id=matched_code.account_id,
        telegram_user_id=telegram_user_id,
        telegram_chat_id=telegram_chat_id,
        linked_by_identity_id=matched_code.created_by_identity_id,
        linked_at=now,
    )
    matched_code.consumed_at = now
    db.add(link)
    update_row.status = "linked"
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        ref = (
            db.query(models.TelegramWebhookUpdate)
            .filter(models.TelegramWebhookUpdate.id == update_row.id)
            .one_or_none()
        )
        if ref is not None:
            ref.status = "link_conflict"
            db.commit()
        _safe_send(client, telegram_chat_id, REPLY_LINK_CONFLICT)
        return TelegramWebhookAck(ok=True, status="link_conflict")

    _safe_send(client, telegram_chat_id, REPLY_LINK_SUCCESS)
    return TelegramWebhookAck(ok=True, status="linked")


def _photo_sort_key(item: dict[str, Any]) -> tuple[int, int]:
    raw_size = item.get("file_size")
    raw_width = item.get("width")
    raw_height = item.get("height")
    file_size = raw_size if isinstance(raw_size, int) and not isinstance(raw_size, bool) else 0
    width = raw_width if isinstance(raw_width, int) and not isinstance(raw_width, bool) else 0
    height = raw_height if isinstance(raw_height, int) and not isinstance(raw_height, bool) else 0
    return file_size, width * height


def _extract_supported_media(
    message: dict[str, Any], *, message_id: int
) -> tuple[str, str, str | None] | str | None:
    document = message.get("document")
    if (
        isinstance(document, dict)
        and isinstance(document.get("file_id"), str)
        and document["file_id"].strip()
    ):
        file_name = _safe_filename(document.get("file_name"), fallback="telegram-report.pdf")
        mime_type = document.get("mime_type")
        return (
            document["file_id"].strip(),
            file_name,
            mime_type if isinstance(mime_type, str) else None,
        )

    photos = message.get("photo")
    if isinstance(photos, list) and photos:
        valid_photos = [
            photo
            for photo in photos
            if isinstance(photo, dict)
            and isinstance(photo.get("file_id"), str)
            and photo["file_id"].strip()
        ]
        if valid_photos:
            largest = max(valid_photos, key=_photo_sort_key)
            file_name = f"telegram-photo-{message_id or 1}.jpg"
            return largest["file_id"].strip(), file_name, "image/jpeg"

    unsupported_keys = ("video", "audio", "voice", "video_note", "sticker", "animation")
    if any(message.get(key) is not None for key in unsupported_keys):
        return "unsupported"
    return None


def _ingest_telegram_file_refs(
    db: Session,
    *,
    link: models.TelegramAccountLink,
    file_refs: list[tuple[str, str]],
    settings: Settings,
    storage: LocalPrivateStorage,
    extractor: Extractor,
    client: TelegramBotClient,
    media_group_part_ids: list[str] | None = None,
) -> tuple[models.Ingestion | None, str, str]:
    if not file_refs or len(file_refs) > MAX_LOGICAL_PARTS:
        return None, "rejected_validation", REPLY_UNSUPPORTED_OR_LIMIT

    max_bytes = min(settings.max_upload_bytes, MAX_DOCUMENT_BYTES)
    now = datetime.now(UTC)
    ingestion = models.Ingestion(
        account_id=link.account_id,
        provisional_profile_id=None,
        source_channel="telegram",
        display_filename=None,
        user_renamed=False,
        user_context=None,
    )
    db.add(ingestion)
    db.flush()

    stored_keys: list[str] = []
    parts: list[models.IngestionPart] = []
    total_size = 0
    try:
        for ordinal, (file_id, preferred_filename) in enumerate(file_refs):
            content, downloaded_name = client.download_file(file_id)
            filename = _safe_filename(preferred_filename or downloaded_name)
            part_id = models.new_id()
            stored = storage.save_bytes(
                account_id=link.account_id,
                ingestion_id=ingestion.id,
                part_id=part_id,
                filename=filename,
                content=content,
            )
            stored_keys.append(stored.object_key)
            total_size += stored.size_bytes
            if total_size > max_bytes:
                raise UploadValidationError(
                    "document_too_large",
                    "The report exceeds the upload size limit (at most 15 MB).",
                    413,
                )
            if stored.mime_type not in IMAGE_MIME_TYPES and len(file_refs) > 1:
                raise UploadValidationError(
                    "invalid_document_group",
                    "Upload one PDF or a set of JPEG/PNG pages for one report.",
                    415,
                )
            part = models.IngestionPart(
                id=part_id,
                account_id=link.account_id,
                ingestion_id=ingestion.id,
                actor_identity_id=link.linked_by_identity_id,
                ordinal=ordinal,
                original_filename=stored.filename,
                detected_mime_type=stored.mime_type,
                size_bytes=stored.size_bytes,
                sha256=stored.sha256,
                storage_bucket=stored.storage_bucket,
                object_key=stored.object_key,
                authorization_basis=TELEGRAM_AUTHORIZATION_BASIS,
                received_at=now,
            )
            db.add(part)
            parts.append(part)

        ingestion.upload_state = "complete"
        ingestion.completed_at = now
        ingestion.display_filename = parts[0].original_filename
        job = create_extraction_job(db, ingestion=ingestion)
        if media_group_part_ids:
            (
                db.query(models.TelegramMediaGroupPart)
                .filter(models.TelegramMediaGroupPart.id.in_(media_group_part_ids))
                .update(
                    {
                        models.TelegramMediaGroupPart.finalized_ingestion_id: ingestion.id,
                        models.TelegramMediaGroupPart.status: "finalized",
                        models.TelegramMediaGroupPart.file_name: "finalized",
                        models.TelegramMediaGroupPart.file_id: "",
                    },
                    synchronize_session=False,
                )
            )
        db.commit()
    except UploadValidationError:
        db.rollback()
        for object_key in stored_keys:
            storage.delete_object(object_key)
        return None, "rejected_validation", REPLY_UNSUPPORTED_OR_LIMIT
    except Exception:
        db.rollback()
        for object_key in stored_keys:
            storage.delete_object(object_key)
        logger.warning("telegram_ingestion_failed")
        return None, "failed", REPLY_PROCESSING_ERROR

    if settings.extraction_run_inline:
        run_extraction_job(db, job_id=job.id, storage=storage, extractor=extractor)

    db.refresh(ingestion)
    return ingestion, "ingested", REPLY_RECEIVED


def finalize_telegram_media_group(
    db: Session,
    *,
    account_id: str,
    media_group_id: str,
    settings: Settings,
    storage: LocalPrivateStorage,
    extractor: Extractor,
    client: TelegramBotClient,
) -> models.Ingestion | None:
    """Assemble staged photos for a Telegram media group into one atomic logical document."""

    require_telegram_enabled(settings)
    claim_token = models.new_id()
    claimed = (
        db.query(models.TelegramMediaGroupPart)
        .filter(
            models.TelegramMediaGroupPart.account_id == account_id,
            models.TelegramMediaGroupPart.media_group_id == media_group_id,
            models.TelegramMediaGroupPart.status == "staged",
            models.TelegramMediaGroupPart.finalized_ingestion_id.is_(None),
        )
        .update(
            {
                models.TelegramMediaGroupPart.status: "processing",
                models.TelegramMediaGroupPart.claim_token: claim_token,
            },
            synchronize_session=False,
        )
    )
    db.commit()
    if claimed == 0:
        return None

    staged_parts = (
        db.query(models.TelegramMediaGroupPart)
        .filter(
            models.TelegramMediaGroupPart.account_id == account_id,
            models.TelegramMediaGroupPart.media_group_id == media_group_id,
            models.TelegramMediaGroupPart.claim_token == claim_token,
        )
        .order_by(
            models.TelegramMediaGroupPart.message_id.asc(),
            models.TelegramMediaGroupPart.created_at.asc(),
            models.TelegramMediaGroupPart.id.asc(),
        )
        .all()
    )
    if not staged_parts:
        return None

    chat_id = staged_parts[0].telegram_chat_id
    telegram_user_id = staged_parts[0].telegram_user_id
    part_ids = [part.id for part in staged_parts]

    link = (
        db.query(models.TelegramAccountLink)
        .filter(
            models.TelegramAccountLink.account_id == account_id,
            models.TelegramAccountLink.telegram_user_id == telegram_user_id,
            models.TelegramAccountLink.revoked_at.is_(None),
        )
        .one_or_none()
    )
    if link is None:
        (
            db.query(models.TelegramMediaGroupPart)
            .filter(models.TelegramMediaGroupPart.id.in_(part_ids))
            .update(
                {
                    models.TelegramMediaGroupPart.status: "failed",
                    models.TelegramMediaGroupPart.file_name: "revoked",
                    models.TelegramMediaGroupPart.file_id: "",
                },
                synchronize_session=False,
            )
        )
        db.commit()
        return None

    file_refs = [(part.file_id, part.file_name) for part in staged_parts]
    ingestion, _, reply_text = _ingest_telegram_file_refs(
        db,
        link=link,
        file_refs=file_refs,
        settings=settings,
        storage=storage,
        extractor=extractor,
        client=client,
        media_group_part_ids=part_ids,
    )
    if ingestion is None:
        (
            db.query(models.TelegramMediaGroupPart)
            .filter(models.TelegramMediaGroupPart.id.in_(part_ids))
            .update(
                {
                    models.TelegramMediaGroupPart.status: "failed",
                    models.TelegramMediaGroupPart.file_name: "failed",
                    models.TelegramMediaGroupPart.file_id: "",
                },
                synchronize_session=False,
            )
        )
        db.commit()

    _safe_send(client, chat_id, reply_text)
    return ingestion


def flush_ready_telegram_media_groups(
    db: Session,
    *,
    settings: Settings,
    storage: LocalPrivateStorage,
    extractor: Extractor,
    client: TelegramBotClient,
    min_age_seconds: float = 3.0,
) -> list[str]:
    """Finalize every pending Telegram media group whose batching window has elapsed."""

    require_telegram_enabled(settings)
    cutoff = datetime.now(UTC) - timedelta(seconds=min_age_seconds)
    ready_groups = (
        db.query(
            models.TelegramMediaGroupPart.account_id,
            models.TelegramMediaGroupPart.media_group_id,
        )
        .filter(
            models.TelegramMediaGroupPart.status == "staged",
            models.TelegramMediaGroupPart.finalized_ingestion_id.is_(None),
        )
        .group_by(
            models.TelegramMediaGroupPart.account_id,
            models.TelegramMediaGroupPart.media_group_id,
        )
        .having(func.max(models.TelegramMediaGroupPart.created_at) <= cutoff)
        .all()
    )
    created_ids: list[str] = []
    for account_id, media_group_id in ready_groups:
        ingestion = finalize_telegram_media_group(
            db,
            account_id=account_id,
            media_group_id=media_group_id,
            settings=settings,
            storage=storage,
            extractor=extractor,
            client=client,
        )
        if ingestion is not None:
            created_ids.append(ingestion.id)
    return created_ids
