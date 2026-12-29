from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Protocol, runtime_checkable
from uuid import uuid4

from fastapi import UploadFile
from starlette.concurrency import run_in_threadpool

from app.config import MAX_SIGNED_URL_TTL_SECONDS, REQUIRED_PRODUCTION_REGION, Settings
from app.document_inputs import MAX_DOCUMENT_BYTES, UploadValidationError, validate_source

_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_REDACT_PATTERNS = (
    re.compile(r"(token=)[^&\s\"']+", re.IGNORECASE),
    re.compile(r"(signature=)[^&\s\"']+", re.IGNORECASE),
    re.compile(r"(x-amz-signature=)[^&\s\"']+", re.IGNORECASE),
    re.compile(r"(apikey[:=]\s*)[^\s\"',;]+", re.IGNORECASE),
    re.compile(r"(bearer\s+)[^\s\"',;]+", re.IGNORECASE),
)


class PrivateStorageError(RuntimeError):
    """Sanitized private-storage error that never exposes credentials or signed URLs."""


@dataclass(frozen=True)
class StoredFile:
    storage_bucket: str
    object_key: str
    size_bytes: int
    mime_type: str
    filename: str
    sha256: str


@dataclass(frozen=True)
class SignedReadUrl:
    url: str
    expires_in_seconds: int
    object_key: str

    def __repr__(self) -> str:
        return (
            f"SignedReadUrl(object_key={self.object_key!r}, "
            f"expires_in_seconds={self.expires_in_seconds}, url='<redacted>')"
        )

    def __str__(self) -> str:
        return self.__repr__()


def redact_signed_url(value: str) -> str:
    """Strip bearer query tokens and auth headers from any diagnostic string."""

    redacted = value
    for pattern in _REDACT_PATTERNS:
        redacted = pattern.sub(r"\1<redacted>", redacted)
    return redacted


def _validate_key_segment(name: str, value: str) -> str:
    cleaned = value.strip()
    if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"Invalid storage key segment for {name}.")
    if not _SEGMENT_RE.match(cleaned):
        raise ValueError(f"Invalid storage key segment for {name}.")
    return cleaned


def build_source_part_object_key(
    *,
    account_id: str,
    ingestion_id: str,
    part_id: str,
    object_id: str | None = None,
) -> str:
    """Build a stable, profile-free opaque key for a report source part."""

    acc = _validate_key_segment("account_id", account_id)
    ing = _validate_key_segment("ingestion_id", ingestion_id)
    part = _validate_key_segment("part_id", part_id)
    obj = _validate_key_segment("object_id", object_id or str(uuid4()))
    return f"accounts/{acc}/ingestions/{ing}/parts/{part}/{obj}"


def build_raw_output_object_key(
    *,
    account_id: str,
    ingestion_id: str,
    attempt_id: str,
    object_id: str | None = None,
) -> str:
    """Build a stable, profile-free opaque key for retained raw extraction output."""

    acc = _validate_key_segment("account_id", account_id)
    ing = _validate_key_segment("ingestion_id", ingestion_id)
    att = _validate_key_segment("attempt_id", attempt_id)
    obj = _validate_key_segment("object_id", object_id or str(uuid4()))
    return f"accounts/{acc}/ingestions/{ing}/attempts/{att}/{obj}"


def verify_object_key_owner(*, account_id: str, object_key: str) -> None:
    """Enforce that an opaque object key belongs strictly to the owning account."""

    acc = _validate_key_segment("account_id", account_id)
    normalized = object_key.replace("\\", "/")
    if ".." in normalized.split("/") or normalized.startswith("/"):
        raise PermissionError("Cross-account or malformed storage object access denied.")
    if not normalized.startswith(f"accounts/{acc}/"):
        raise PermissionError("Cross-account storage object access denied.")


def _validate_signed_ttl(expires_in_seconds: int | None, default_ttl: int) -> int:
    ttl = default_ttl if expires_in_seconds is None else expires_in_seconds
    if not (1 <= ttl <= MAX_SIGNED_URL_TTL_SECONDS):
        raise ValueError(
            f"Signed read URL lifetime must be between 1 and {MAX_SIGNED_URL_TTL_SECONDS} seconds."
        )
    return ttl


def _clean_filename(raw_name: str | None) -> str:
    filename = re.sub(
        r"[\x00-\x1f\x7f]", "", (raw_name or "upload").replace("\\", "/").split("/")[-1]
    )
    if not filename.strip() or len(filename) > 260:
        raise UploadValidationError(
            "invalid_filename", "Use a filename between 1 and 260 characters."
        )
    return filename


@runtime_checkable
class PrivateStorage(Protocol):
    async def save_upload(
        self,
        *,
        account_id: str,
        ingestion_id: str,
        part_id: str,
        upload: UploadFile,
    ) -> StoredFile: ...

    def save_bytes(
        self,
        *,
        account_id: str,
        ingestion_id: str,
        part_id: str,
        filename: str,
        content: bytes,
    ) -> StoredFile: ...

    def save_raw_output(
        self,
        *,
        account_id: str,
        ingestion_id: str,
        attempt_id: str,
        payload: bytes,
    ) -> tuple[str, str]: ...

    def read_bytes(self, object_key: str) -> bytes: ...

    def delete_object(self, object_key: str) -> None: ...

    def create_signed_read_url(
        self,
        *,
        account_id: str,
        object_key: str,
        expires_in_seconds: int | None = None,
    ) -> SignedReadUrl: ...


class LocalPrivateStorage:
    def __init__(self, settings: Settings):
        self.root = Path(settings.local_storage_root)
        self.max_upload_bytes = min(settings.max_upload_bytes, MAX_DOCUMENT_BYTES)
        self.signed_url_ttl_seconds = min(
            settings.supabase_signed_url_ttl_seconds, MAX_SIGNED_URL_TTL_SECONDS
        )
        self._signing_secret = secrets.token_bytes(32)

    async def save_upload(
        self,
        *,
        account_id: str,
        ingestion_id: str,
        part_id: str,
        upload: UploadFile,
    ) -> StoredFile:
        filename = _clean_filename(upload.filename)
        object_key = build_source_part_object_key(
            account_id=account_id,
            ingestion_id=ingestion_id,
            part_id=part_id,
        )
        target = self.root / Path(object_key)
        target_dir = target.parent
        size = 0
        digest = sha256()
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            with target.open("wb") as out:
                while chunk := await upload.read(1024 * 1024):
                    size += len(chunk)
                    if size > self.max_upload_bytes:
                        raise UploadValidationError(
                            "document_too_large",
                            "The report exceeds the upload size limit (at most 15 MB).",
                            413,
                        )
                    out.write(chunk)
                    digest.update(chunk)
            # Decoding images and parsing PDF pages is slow and CPU-bound; keep it off
            # the event loop so one upload cannot stall every other in-flight request.
            mime_type = await run_in_threadpool(validate_source, target, size_bytes=size)
        except Exception:
            target.unlink(missing_ok=True)
            raise

        return StoredFile(
            storage_bucket="local-private",
            object_key=object_key,
            size_bytes=size,
            mime_type=mime_type,
            filename=filename,
            sha256=digest.hexdigest(),
        )

    def save_bytes(
        self,
        *,
        account_id: str,
        ingestion_id: str,
        part_id: str,
        filename: str,
        content: bytes,
    ) -> StoredFile:
        cleaned_filename = _clean_filename(filename)
        size = len(content)
        if size > self.max_upload_bytes:
            raise UploadValidationError(
                "document_too_large",
                "The report exceeds the upload size limit (at most 15 MB).",
                413,
            )
        object_key = build_source_part_object_key(
            account_id=account_id,
            ingestion_id=ingestion_id,
            part_id=part_id,
        )
        target = self.root / Path(object_key)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            mime_type = validate_source(target, size_bytes=size)
        except Exception:
            target.unlink(missing_ok=True)
            raise

        return StoredFile(
            storage_bucket="local-private",
            object_key=object_key,
            size_bytes=size,
            mime_type=mime_type,
            filename=cleaned_filename,
            sha256=sha256(content).hexdigest(),
        )

    def save_raw_output(
        self, *, account_id: str, ingestion_id: str, attempt_id: str, payload: bytes
    ) -> tuple[str, str]:
        object_key = build_raw_output_object_key(
            account_id=account_id,
            ingestion_id=ingestion_id,
            attempt_id=attempt_id,
        )
        target = self.root / Path(object_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            target.write_bytes(payload)
        except Exception:
            target.unlink(missing_ok=True)
            raise
        return "local-private", object_key

    def _resolve_safe_path(self, object_key: str) -> Path:
        normalized = object_key.replace("\\", "/")
        if not normalized or normalized.startswith("/") or ".." in normalized.split("/"):
            raise PermissionError("Storage path traversal denied.")
        root_resolved = self.root.resolve()
        target_resolved = (root_resolved / Path(normalized)).resolve()
        try:
            target_resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise PermissionError("Storage path traversal denied.") from exc
        return target_resolved

    def read_bytes(self, object_key: str) -> bytes:
        path = self._resolve_safe_path(object_key)
        if not path.exists():
            raise FileNotFoundError(object_key)
        return path.read_bytes()

    def delete_object(self, object_key: str) -> None:
        self._resolve_safe_path(object_key).unlink(missing_ok=True)

    def create_signed_read_url(
        self,
        *,
        account_id: str,
        object_key: str,
        expires_in_seconds: int | None = None,
    ) -> SignedReadUrl:
        verify_object_key_owner(account_id=account_id, object_key=object_key)
        ttl = _validate_signed_ttl(expires_in_seconds, self.signed_url_ttl_seconds)
        path = self._resolve_safe_path(object_key)
        if not path.exists():
            raise FileNotFoundError(object_key)
        expires_at = int((datetime.now(UTC) + timedelta(seconds=ttl)).timestamp())
        payload = f"{account_id}:{object_key}:{expires_at}".encode()
        sig = hmac.new(self._signing_secret, payload, hashlib.sha256).hexdigest()
        quoted_key = urllib.parse.quote(object_key, safe="/")
        return SignedReadUrl(
            url=f"local-private://signed/{quoted_key}?exp={expires_at}&token={sig}",
            expires_in_seconds=ttl,
            object_key=object_key,
        )


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    body: bytes


HttpTransport = Callable[[str, str, dict[str, str], bytes | None], HttpResponse]


def _default_urllib_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
) -> HttpResponse:
    req = urllib.request.Request(url=url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return HttpResponse(status_code=resp.status, body=resp.read())
    except urllib.error.HTTPError as exc:
        err_body = exc.read() if exc.fp is not None else b""
        return HttpResponse(status_code=exc.code, body=err_body)
    except urllib.error.URLError:
        raise PrivateStorageError("Supabase Storage transport failed.") from None


class SupabasePrivateStorage:
    """Private Supabase Storage adapter pinned to ap-south-1 (Mumbai)."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: HttpTransport | None = None,
    ):
        if settings.supabase_region != REQUIRED_PRODUCTION_REGION:
            raise PrivateStorageError(
                f"Supabase Storage requires region '{REQUIRED_PRODUCTION_REGION}'."
            )
        if not settings.supabase_url:
            raise PrivateStorageError("SUPABASE_URL is required for SupabasePrivateStorage.")
        if not settings.supabase_storage_bucket:
            raise PrivateStorageError(
                "SUPABASE_STORAGE_BUCKET is required for SupabasePrivateStorage."
            )
        if not settings.supabase_service_storage_key:
            raise PrivateStorageError(
                "SUPABASE_SERVICE_STORAGE_KEY is required for SupabasePrivateStorage."
            )
        self.base_url = settings.supabase_url.rstrip("/")
        self.bucket = settings.supabase_storage_bucket
        self._storage_key = settings.supabase_service_storage_key
        self.max_upload_bytes = min(settings.max_upload_bytes, MAX_DOCUMENT_BYTES)
        self.signed_url_ttl_seconds = _validate_signed_ttl(
            settings.supabase_signed_url_ttl_seconds, MAX_SIGNED_URL_TTL_SECONDS
        )
        self._transport = transport or _default_urllib_transport

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._storage_key}",
            "apikey": self._storage_key,
        }
        if extra:
            headers.update(extra)
        return headers

    def _object_url(self, object_key: str) -> str:
        quoted_bucket = urllib.parse.quote(self.bucket, safe="")
        quoted_key = urllib.parse.quote(object_key, safe="/")
        return f"{self.base_url}/storage/v1/object/{quoted_bucket}/{quoted_key}"

    def _upload_object(self, *, object_key: str, content: bytes, content_type: str) -> None:
        try:
            response = self._transport(
                "POST",
                self._object_url(object_key),
                self._auth_headers(
                    {
                        "Content-Type": content_type,
                        "x-upsert": "false",
                    }
                ),
                content,
            )
        except PrivateStorageError:
            raise
        except Exception:
            raise PrivateStorageError("Failed to upload object to Supabase Storage.") from None
        if response.status_code not in (200, 201):
            raise PrivateStorageError(
                f"Supabase Storage upload failed with status {response.status_code}."
            ) from None

    async def save_upload(
        self,
        *,
        account_id: str,
        ingestion_id: str,
        part_id: str,
        upload: UploadFile,
    ) -> StoredFile:
        filename = _clean_filename(upload.filename)
        chunks: list[bytes] = []
        size = 0
        digest = sha256()
        while chunk := await upload.read(1024 * 1024):
            size += len(chunk)
            if size > self.max_upload_bytes:
                raise UploadValidationError(
                    "document_too_large",
                    "The report exceeds the upload size limit (at most 15 MB).",
                    413,
                )
            chunks.append(chunk)
            digest.update(chunk)
        content = b"".join(chunks)
        mime_type = await run_in_threadpool(self._validate_content_bytes, content)
        object_key = build_source_part_object_key(
            account_id=account_id,
            ingestion_id=ingestion_id,
            part_id=part_id,
        )
        await run_in_threadpool(
            self._upload_object,
            object_key=object_key,
            content=content,
            content_type=mime_type,
        )
        return StoredFile(
            storage_bucket=self.bucket,
            object_key=object_key,
            size_bytes=size,
            mime_type=mime_type,
            filename=filename,
            sha256=digest.hexdigest(),
        )

    def _validate_content_bytes(self, content: bytes) -> str:
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(delete=False) as tmp:
                tmp.write(content)
                tmp_path = Path(tmp.name)
            return validate_source(tmp_path, size_bytes=len(content))
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def save_bytes(
        self,
        *,
        account_id: str,
        ingestion_id: str,
        part_id: str,
        filename: str,
        content: bytes,
    ) -> StoredFile:
        cleaned_filename = _clean_filename(filename)
        size = len(content)
        if size > self.max_upload_bytes:
            raise UploadValidationError(
                "document_too_large",
                "The report exceeds the upload size limit (at most 15 MB).",
                413,
            )
        mime_type = self._validate_content_bytes(content)
        object_key = build_source_part_object_key(
            account_id=account_id,
            ingestion_id=ingestion_id,
            part_id=part_id,
        )
        self._upload_object(object_key=object_key, content=content, content_type=mime_type)
        return StoredFile(
            storage_bucket=self.bucket,
            object_key=object_key,
            size_bytes=size,
            mime_type=mime_type,
            filename=cleaned_filename,
            sha256=sha256(content).hexdigest(),
        )

    def save_raw_output(
        self, *, account_id: str, ingestion_id: str, attempt_id: str, payload: bytes
    ) -> tuple[str, str]:
        object_key = build_raw_output_object_key(
            account_id=account_id,
            ingestion_id=ingestion_id,
            attempt_id=attempt_id,
        )
        self._upload_object(
            object_key=object_key,
            content=payload,
            content_type="application/octet-stream",
        )
        return self.bucket, object_key

    def read_bytes(self, object_key: str) -> bytes:
        quoted_bucket = urllib.parse.quote(self.bucket, safe="")
        quoted_key = urllib.parse.quote(object_key, safe="/")
        url = f"{self.base_url}/storage/v1/object/authenticated/{quoted_bucket}/{quoted_key}"
        try:
            response = self._transport("GET", url, self._auth_headers(), None)
        except PrivateStorageError:
            raise
        except Exception:
            raise PrivateStorageError("Failed to read object from Supabase Storage.") from None
        if response.status_code == 404:
            raise FileNotFoundError(object_key)
        if response.status_code != 200:
            raise PrivateStorageError(
                f"Supabase Storage read failed with status {response.status_code}."
            ) from None
        return response.body

    def delete_object(self, object_key: str) -> None:
        try:
            response = self._transport(
                "DELETE",
                self._object_url(object_key),
                self._auth_headers(),
                None,
            )
        except PrivateStorageError:
            raise
        except Exception:
            raise PrivateStorageError("Failed to delete object from Supabase Storage.") from None
        # 200/204/404 are all idempotent success states for deletion.
        if response.status_code not in (200, 204, 404):
            raise PrivateStorageError(
                f"Supabase Storage delete failed with status {response.status_code}."
            ) from None

    def create_signed_read_url(
        self,
        *,
        account_id: str,
        object_key: str,
        expires_in_seconds: int | None = None,
    ) -> SignedReadUrl:
        verify_object_key_owner(account_id=account_id, object_key=object_key)
        ttl = _validate_signed_ttl(expires_in_seconds, self.signed_url_ttl_seconds)
        quoted_bucket = urllib.parse.quote(self.bucket, safe="")
        quoted_key = urllib.parse.quote(object_key, safe="/")
        sign_url = f"{self.base_url}/storage/v1/object/sign/{quoted_bucket}/{quoted_key}"
        payload = json.dumps({"expiresIn": ttl}).encode("utf-8")
        try:
            response = self._transport(
                "POST",
                sign_url,
                self._auth_headers({"Content-Type": "application/json"}),
                payload,
            )
        except PrivateStorageError:
            raise
        except Exception:
            raise PrivateStorageError("Failed to sign private object read URL.") from None
        if response.status_code == 404:
            raise FileNotFoundError(object_key)
        if response.status_code != 200:
            raise PrivateStorageError(
                f"Supabase Storage sign request failed with status {response.status_code}."
            ) from None
        try:
            parsed = json.loads(response.body.decode("utf-8"))
        except Exception:
            raise PrivateStorageError("Invalid JSON response from Supabase Storage sign.") from None
        signed_path = parsed.get("signedURL") or parsed.get("signedUrl")
        if not isinstance(signed_path, str) or not signed_path:
            raise PrivateStorageError("Supabase Storage sign response omitted signedURL.") from None
        if "/object/public/" in signed_path:
            raise PrivateStorageError("Public object URLs are prohibited.") from None
        if signed_path.startswith("http://") or signed_path.startswith("https://"):
            parsed_signed = urllib.parse.urlparse(signed_path)
            parsed_base = urllib.parse.urlparse(self.base_url)
            if (
                parsed_signed.scheme != "https"
                or parsed_signed.netloc.lower() != parsed_base.netloc.lower()
            ):
                raise PrivateStorageError(
                    "Signed URL must use https and match the configured Supabase origin."
                ) from None
            full_url = signed_path
        elif signed_path.startswith("/storage/v1/"):
            full_url = f"{self.base_url}{signed_path}"
        else:
            full_url = f"{self.base_url}/storage/v1/{signed_path.lstrip('/')}"
        if "/object/public/" in full_url:
            raise PrivateStorageError("Public object URLs are prohibited.") from None
        return SignedReadUrl(url=full_url, expires_in_seconds=ttl, object_key=object_key)


def build_storage(settings: Settings) -> PrivateStorage:
    """Build the configured PrivateStorage adapter, failing closed in production."""

    if settings.storage_backend == "supabase":
        return SupabasePrivateStorage(settings)
    if (
        settings.environment.strip().lower() == "production"
        or settings.supabase_data_boundary_enabled
        or settings.production_extraction_enabled
    ):
        raise PrivateStorageError(
            "Local filesystem storage is prohibited when production data boundary is active."
        )
    return LocalPrivateStorage(settings)
