"""Profile-scoped ABHA linking, ABDM HIU consent flow, Fidelius/ECDH decryption, and ingestion."""

from __future__ import annotations

import base64
import binascii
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
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from textwrap import wrap
from typing import Any, Protocol

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi import HTTPException, status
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
    AbdmCallbackAck,
    AbdmDataPushAck,
    AbdmDataPushPayload,
    AbdmEncryptedEntry,
    AbdmNotifyPayload,
    AbdmOnInitPayload,
    AbhaConsentStatusRead,
    AbhaProfileStatusRead,
    AbhaSyncRequest,
    AbhaSyncStatusRead,
    AbhaSyncTriggerRead,
    AbhaUnlinkRead,
)
from app.services.common import require_profile
from app.services.extraction import create_extraction_job, run_extraction_job
from app.storage import LocalPrivateStorage

logger = logging.getLogger(__name__)

ABHA_AUTHORIZATION_BASIS = "abdm_hiu_consent"
ABHA_ADDRESS_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,63}@(abdm|sbx|ndhm)$")
KEY_TRANSFER_TTL = timedelta(minutes=30)
DEFAULT_SYNC_LOOKBACK = timedelta(days=365 * 5)
EMBEDDED_ALLOWED_MIMES = {"application/pdf", *IMAGE_MIME_TYPES}
MAX_FHIR_TEXT_LINES = 240
AT_REST_KEY_PREFIX = "enc:v1:"
TERMINAL_SYNC_RUN_STATES = {"completed", "partial", "failed", "expired", "revoked"}


class AbdmGatewayError(RuntimeError):
    """Sanitized operational error communicating with ABDM gateway; never leaks secrets or PHI."""


class AbhaDecryptionError(ValueError):
    """Raised when an ABDM data-push entry fails ECDH/AES-GCM decryption."""


@dataclass(frozen=True)
class AbhaVerificationResult:
    abha_address: str
    verified: bool
    abha_number_last4: str | None = None
    patient_name: str | None = None


@dataclass(frozen=True)
class AbdmConsentSubmission:
    abdm_request_id: str
    consent_request_id: str | None = None


@dataclass(frozen=True)
class AbdmHiFetchSubmission:
    transaction_id: str


class AbdmGatewayClient(Protocol):
    def verify_abha_address(self, abha_address: str) -> AbhaVerificationResult:
        """Verify that an ABHA address exists in the configured ABDM environment."""
        ...

    def request_consent(
        self,
        *,
        abdm_request_id: str,
        abha_address: str,
        hiu_id: str,
        hi_types: list[str],
        date_from: datetime,
        date_to: datetime,
        expires_at: datetime,
    ) -> AbdmConsentSubmission:
        """Submit an ABDM HIU consent request."""
        ...

    def request_health_information(
        self,
        *,
        transaction_id: str,
        consent_artefact_id: str,
        hiu_id: str,
        date_from: datetime,
        date_to: datetime,
        public_key_b64: str,
        nonce_b64: str,
        key_expires_at: datetime,
    ) -> AbdmHiFetchSubmission:
        """Submit an ABDM HIU health-information fetch request with ephemeral key material."""
        ...


class FakeAbdmGatewayClient:
    """Deterministic local/test ABDM gateway adapter; strictly prohibited in production."""

    def __init__(self, *, environment: str, abdm_env: str) -> None:
        if environment.strip().lower() == "production" or abdm_env == "production":
            raise RuntimeError("FakeAbdmGatewayClient cannot be instantiated in production.")
        self.consent_requests: list[dict[str, Any]] = []
        self.hi_fetch_requests: list[dict[str, Any]] = []

    def verify_abha_address(self, abha_address: str) -> AbhaVerificationResult:
        normalized = normalize_abha_address(abha_address)
        local_part = normalized.split("@", 1)[0]
        if local_part.startswith(("invalid", "unknown", "unverified")):
            return AbhaVerificationResult(abha_address=normalized, verified=False)
        last4 = f"{int(hashlib.sha256(normalized.encode()).hexdigest()[:4], 16) % 10000:04d}"
        return AbhaVerificationResult(
            abha_address=normalized,
            verified=True,
            abha_number_last4=last4,
            patient_name=None,
        )

    def request_consent(
        self,
        *,
        abdm_request_id: str,
        abha_address: str,
        hiu_id: str,
        hi_types: list[str],
        date_from: datetime,
        date_to: datetime,
        expires_at: datetime,
    ) -> AbdmConsentSubmission:
        consent_request_id = f"fake-consent-{abdm_request_id[:12]}"
        self.consent_requests.append(
            {
                "abdm_request_id": abdm_request_id,
                "consent_request_id": consent_request_id,
                "abha_address": abha_address,
                "hiu_id": hiu_id,
                "hi_types": list(hi_types),
                "date_from": date_from.isoformat(),
                "date_to": date_to.isoformat(),
                "expires_at": expires_at.isoformat(),
            }
        )
        return AbdmConsentSubmission(
            abdm_request_id=abdm_request_id,
            consent_request_id=consent_request_id,
        )

    def request_health_information(
        self,
        *,
        transaction_id: str,
        consent_artefact_id: str,
        hiu_id: str,
        date_from: datetime,
        date_to: datetime,
        public_key_b64: str,
        nonce_b64: str,
        key_expires_at: datetime,
    ) -> AbdmHiFetchSubmission:
        self.hi_fetch_requests.append(
            {
                "transaction_id": transaction_id,
                "consent_artefact_id": consent_artefact_id,
                "hiu_id": hiu_id,
                "date_from": date_from.isoformat(),
                "date_to": date_to.isoformat(),
                "public_key_b64": public_key_b64,
                "nonce_b64": nonce_b64,
                "key_expires_at": key_expires_at.isoformat(),
            }
        )
        return AbdmHiFetchSubmission(transaction_id=transaction_id)


def _is_valid_abdm_url(url: str | None, *, require_https: bool) -> bool:
    if not url:
        return False
    parsed = urllib.parse.urlparse(url)
    allowed_schemes = ("https",) if require_https else ("https", "http")
    return parsed.scheme in allowed_schemes and bool(parsed.netloc)


class HttpAbdmGatewayClient:
    """Stdlib HTTP client for the ABDM HIU gateway with sanitized error handling."""

    def __init__(
        self,
        *,
        base_url: str,
        client_id: str,
        client_secret: str,
        hiu_id: str,
        abdm_env: str = "sandbox",
        data_push_url: str,
        timeout_seconds: float = 15.0,
    ) -> None:
        require_https = abdm_env == "production"
        if not _is_valid_abdm_url(base_url, require_https=require_https):
            raise ValueError("Invalid ABDM gateway base URL.")
        if not _is_valid_abdm_url(data_push_url, require_https=require_https):
            raise ValueError("Invalid ABDM dataPushUrl.")
        self._base_url = base_url.rstrip("/")
        self._client_id = client_id
        self._client_secret = client_secret
        self._hiu_id = hiu_id
        self._abdm_env = abdm_env
        self._cm_id = "abdm" if abdm_env == "production" else "sbx"
        self._data_push_url = data_push_url
        self._timeout_seconds = timeout_seconds

    def _acquire_access_token(self) -> str:
        payload = json.dumps(
            {"clientId": self._client_id, "clientSecret": self._client_secret}
        ).encode("utf-8")
        request = urllib.request.Request(
            f"{self._base_url}/v0.5/sessions",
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
            raise AbdmGatewayError("Could not authenticate with ABDM gateway.") from None
        token = body.get("accessToken") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise AbdmGatewayError("ABDM gateway session response did not include an access token.")
        return token

    def _post_json(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        token = self._acquire_access_token()
        request = urllib.request.Request(
            f"{self._base_url}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
                "X-CM-ID": self._cm_id,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout_seconds) as response:
                raw = response.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except (
            urllib.error.URLError,
            http.client.InvalidURL,
            OSError,
            ValueError,
            json.JSONDecodeError,
            UnicodeDecodeError,
        ):
            raise AbdmGatewayError("ABDM gateway request failed.") from None

    def verify_abha_address(self, abha_address: str) -> AbhaVerificationResult:
        normalized = normalize_abha_address(abha_address)
        response = self._post_json(
            "/v0.5/patients/find",
            {
                "requestId": models.new_id(),
                "timestamp": datetime.now(UTC).isoformat(),
                "query": {
                    "patient": {"id": normalized},
                    "requester": {"type": "HIU", "id": self._hiu_id},
                },
            },
        )
        patient = response.get("patient") if isinstance(response, dict) else None
        if isinstance(patient, dict) and patient.get("id"):
            return AbhaVerificationResult(
                abha_address=normalized,
                verified=True,
                patient_name=str(patient.get("name"))[:240] if patient.get("name") else None,
            )
        return AbhaVerificationResult(abha_address=normalized, verified=False)

    def request_consent(
        self,
        *,
        abdm_request_id: str,
        abha_address: str,
        hiu_id: str,
        hi_types: list[str],
        date_from: datetime,
        date_to: datetime,
        expires_at: datetime,
    ) -> AbdmConsentSubmission:
        response = self._post_json(
            "/v0.5/consent-requests/init",
            {
                "requestId": abdm_request_id,
                "timestamp": datetime.now(UTC).isoformat(),
                "consent": {
                    "purpose": {"text": "Care Management", "code": "CAREMGT"},
                    "patient": {"id": abha_address},
                    "hiu": {"id": hiu_id},
                    "requester": {"name": "Family Health Vault"},
                    "hiTypes": hi_types,
                    "permission": {
                        "accessMode": "VIEW",
                        "dateRange": {
                            "from": _utc(date_from).isoformat(),
                            "to": _utc(date_to).isoformat(),
                        },
                        "dataEraseAt": _utc(expires_at).isoformat(),
                        "frequency": {"unit": "HOUR", "value": 1, "repeats": 0},
                    },
                },
            },
        )
        consent_request = response.get("consentRequest") if isinstance(response, dict) else None
        consent_request_id = (
            consent_request.get("id")
            if isinstance(consent_request, dict) and isinstance(consent_request.get("id"), str)
            else None
        )
        return AbdmConsentSubmission(
            abdm_request_id=abdm_request_id,
            consent_request_id=consent_request_id,
        )

    def request_health_information(
        self,
        *,
        transaction_id: str,
        consent_artefact_id: str,
        hiu_id: str,
        date_from: datetime,
        date_to: datetime,
        public_key_b64: str,
        nonce_b64: str,
        key_expires_at: datetime,
    ) -> AbdmHiFetchSubmission:
        self._post_json(
            "/v0.5/health-information/cm/request",
            {
                "requestId": models.new_id(),
                "timestamp": datetime.now(UTC).isoformat(),
                "hiRequest": {
                    "consent": {"id": consent_artefact_id},
                    "dateRange": {
                        "from": _utc(date_from).isoformat(),
                        "to": _utc(date_to).isoformat(),
                    },
                    "dataPushUrl": self._data_push_url,
                    "keyMaterial": {
                        "cryptoAlg": "ECDH",
                        "curve": "Curve25519",
                        "dhPublicKey": {
                            "expiry": _utc(key_expires_at).isoformat(),
                            "parameters": "Curve25519/32byte random key",
                            "keyValue": public_key_b64,
                        },
                        "nonce": nonce_b64,
                    },
                },
            },
        )
        return AbdmHiFetchSubmission(transaction_id=transaction_id)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _is_production(settings: Settings) -> bool:
    return settings.environment.strip().lower() == "production" or settings.abdm_env == "production"


def _safe_filename(name: str | None, fallback: str = "abha-record.pdf") -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "", (name or "").replace("\\", "/").split("/")[-1]).strip()
    if not cleaned:
        return fallback
    return cleaned[:260]


def normalize_abha_address(abha_address: str) -> str:
    cleaned = abha_address.strip().lower()
    if not ABHA_ADDRESS_RE.match(cleaned):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Enter a valid ABHA address such as name@abdm or name@sbx.",
        )
    return cleaned


def is_abha_configured(settings: Settings) -> bool:
    if not settings.abha_integration_enabled:
        return False
    in_prod = _is_production(settings)
    if settings.abha_use_fake_adapter and in_prod:
        return False
    if not settings.abdm_hiu_id or not settings.abdm_callback_secret:
        return False
    if in_prod and not settings.abdm_key_encryption_key:
        return False
    if not settings.abha_use_fake_adapter:
        if not (
            settings.abdm_client_id
            and settings.abdm_client_secret
            and _is_valid_abdm_url(settings.abdm_gateway_base_url, require_https=in_prod)
            and _is_valid_abdm_url(settings.abdm_data_push_url, require_https=in_prod)
        ):
            return False
    return True


def require_abha_enabled(settings: Settings) -> None:
    if settings.abha_use_fake_adapter and _is_production(settings):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ABHA fake adapter is prohibited in production.",
        )
    if not is_abha_configured(settings):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ABHA integration is not enabled.",
        )


def verify_abdm_callback_auth(
    *,
    provided_secret: str | None,
    provided_signature: str | None,
    raw_body: bytes,
    settings: Settings,
) -> None:
    require_abha_enabled(settings)
    assert settings.abdm_callback_secret is not None
    secret_bytes = settings.abdm_callback_secret.encode("utf-8")

    # If a signature header is supplied, always verify it so a bad signature cannot be
    # bypassed by also sending a static secret header.
    if provided_signature is not None:
        candidate = provided_signature.strip()
        if candidate.lower().startswith("sha256="):
            candidate = candidate[7:]
        expected = hmac.new(secret_bytes, raw_body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(candidate.lower().encode("utf-8"), expected.encode("utf-8")):
            return
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid ABDM callback authentication.",
        )

    if provided_secret and hmac.compare_digest(provided_secret.encode("utf-8"), secret_bytes):
        return

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid ABDM callback authentication.",
    )


def _derive_at_rest_key(settings: Settings) -> bytes:
    raw_material = (
        settings.abdm_key_encryption_key
        or settings.abdm_client_secret
        or settings.abdm_callback_secret
    )
    if not raw_material:
        raise RuntimeError("Missing server key material for ABHA ephemeral key encryption.")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"med-app-abha-ephemeral-key-v1",
        info=b"aes-256-gcm",
    ).derive(raw_material.encode("utf-8"))


def encrypt_private_key_at_rest(private_pem: str, settings: Settings) -> str:
    """Encrypt an ephemeral X25519 private key PEM for short-lived database storage."""

    key = _derive_at_rest_key(settings)
    nonce = secrets.token_bytes(12)
    ciphertext = AESGCM(key).encrypt(nonce, private_pem.encode("ascii"), None)
    return AT_REST_KEY_PREFIX + base64.b64encode(nonce + ciphertext).decode("ascii")


def decrypt_private_key_at_rest(stored_value: str, settings: Settings) -> str:
    """Decrypt an at-rest encrypted ephemeral X25519 private key PEM."""

    if not stored_value.startswith(AT_REST_KEY_PREFIX):
        raise AbhaDecryptionError("Stored ephemeral private key is not encrypted at rest.")
    try:
        raw = base64.b64decode(stored_value[len(AT_REST_KEY_PREFIX) :], validate=True)
        if len(raw) <= 12:
            raise AbhaDecryptionError("Stored ephemeral private key is malformed.")
        nonce, ciphertext = raw[:12], raw[12:]
        key = _derive_at_rest_key(settings)
        return AESGCM(key).decrypt(nonce, ciphertext, None).decode("ascii")
    except AbhaDecryptionError:
        raise
    except Exception:
        raise AbhaDecryptionError("Could not decrypt stored ephemeral private key.") from None


def purge_expired_abha_keys(db: Session, *, now: datetime | None = None) -> int:
    """Purge expired or orphaned ephemeral ABHA transfer private keys from the database."""

    current_time = now or datetime.now(UTC)
    runs = (
        db.query(models.AbhaSyncRun)
        .filter(models.AbhaSyncRun.ephemeral_private_key_pem.is_not(None))
        .all()
    )
    purged = 0
    for run in runs:
        consent = (
            db.query(models.AbhaConsentRequest)
            .filter(
                models.AbhaConsentRequest.id == run.consent_request_id,
                models.AbhaConsentRequest.account_id == run.account_id,
            )
            .one_or_none()
        )
        key_expired = run.key_expires_at is not None and _utc(run.key_expires_at) <= current_time
        consent_inactive = consent is None or (
            consent.status in {"denied", "expired", "revoked", "failed"}
            or consent.revoked_at is not None
            or _utc(consent.expires_at) <= current_time
        )
        if key_expired or consent_inactive or run.status in TERMINAL_SYNC_RUN_STATES:
            run.ephemeral_private_key_pem = None
            if run.status in {"pending_consent", "fetching"}:
                run.status = "expired"
                run.failure_code = run.failure_code or "transfer_key_expired"
                run.finished_at = current_time
            if (
                consent is not None
                and consent.status in {"requested", "acknowledged", "granted"}
                and _utc(consent.expires_at) <= current_time
            ):
                consent.status = "expired"
            purged += 1
    if purged:
        db.commit()
    return purged


def generate_ephemeral_keypair() -> tuple[str, str, str]:
    """Generate an ephemeral X25519 key pair and 32-byte nonce for one ABDM HI transfer."""

    private_key = X25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    public_raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    public_b64 = base64.b64encode(public_raw).decode("ascii")
    nonce_b64 = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    return private_pem, public_b64, nonce_b64


def _derive_fidelius_key_and_iv(
    shared_secret: bytes, sender_nonce: bytes, receiver_nonce: bytes
) -> tuple[bytes, bytes]:
    if len(sender_nonce) != 32 or len(receiver_nonce) != 32:
        raise AbhaDecryptionError("Invalid nonce length for ABDM payload decryption.")
    xored = bytes(a ^ b for a, b in zip(sender_nonce, receiver_nonce, strict=True))
    salt = xored[:20]
    iv = xored[20:32]
    key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=b"abdm-hi-transfer",
    ).derive(shared_secret)
    return key, iv


def encrypt_hi_payload(
    plaintext: bytes,
    *,
    receiver_public_key_b64: str,
    receiver_nonce_b64: str,
) -> dict[str, str]:
    """Encrypt health information with X25519 ECDH + HKDF-SHA256 + AES-256-GCM."""

    sender_private = X25519PrivateKey.generate()
    sender_public_raw = sender_private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    receiver_public = X25519PublicKey.from_public_bytes(base64.b64decode(receiver_public_key_b64))
    sender_nonce = secrets.token_bytes(32)
    receiver_nonce = base64.b64decode(receiver_nonce_b64)
    shared_secret = sender_private.exchange(receiver_public)
    key, iv = _derive_fidelius_key_and_iv(shared_secret, sender_nonce, receiver_nonce)
    ciphertext = AESGCM(key).encrypt(iv, plaintext, None)
    return {
        "sender_public_key_b64": base64.b64encode(sender_public_raw).decode("ascii"),
        "sender_nonce_b64": base64.b64encode(sender_nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii"),
    }


def decrypt_hi_payload(
    *,
    ciphertext_b64: str,
    sender_public_key_b64: str,
    sender_nonce_b64: str,
    receiver_private_key_pem: str,
    receiver_nonce_b64: str,
    max_decoded_bytes: int = MAX_DOCUMENT_BYTES * 2,
) -> bytes:
    """Decrypt an ABDM health-information payload in memory using the ephemeral private key."""

    # Base64 expands bytes by 4/3; bound string length before allocating decoded buffer.
    if len(ciphertext_b64) > (max_decoded_bytes * 4) // 3 + 1024:
        raise UploadValidationError(
            "document_too_large",
            "The report exceeds the upload size limit (at most 15 MB).",
            413,
        )
    try:
        private_key = serialization.load_pem_private_key(
            receiver_private_key_pem.encode("ascii"), password=None
        )
        if not isinstance(private_key, X25519PrivateKey):
            raise AbhaDecryptionError("Unsupported ephemeral private key type.")
        sender_public = X25519PublicKey.from_public_bytes(
            base64.b64decode(sender_public_key_b64, validate=True)
        )
        sender_nonce = base64.b64decode(sender_nonce_b64, validate=True)
        receiver_nonce = base64.b64decode(receiver_nonce_b64, validate=True)
        ciphertext = base64.b64decode(ciphertext_b64, validate=True)
        if len(ciphertext) > max_decoded_bytes:
            raise UploadValidationError(
                "document_too_large",
                "The report exceeds the upload size limit (at most 15 MB).",
                413,
            )
        shared_secret = private_key.exchange(sender_public)
        key, iv = _derive_fidelius_key_and_iv(shared_secret, sender_nonce, receiver_nonce)
        return AESGCM(key).decrypt(iv, ciphertext, None)
    except (AbhaDecryptionError, UploadValidationError):
        raise
    except Exception:
        raise AbhaDecryptionError("Could not decrypt ABDM health information payload.") from None


def _render_text_to_pdf(text_lines: list[str]) -> bytes:
    """Render clean plain text lines from a FHIR resource into a valid minimal PDF."""

    wrapped: list[str] = []
    for raw_line in text_lines:
        sanitized = "".join(ch if 32 <= ord(ch) < 127 else " " for ch in raw_line).strip()
        if not sanitized:
            continue
        wrapped.extend(wrap(sanitized, 76) or [sanitized])
        if len(wrapped) >= MAX_FHIR_TEXT_LINES:
            wrapped = wrapped[:MAX_FHIR_TEXT_LINES]
            break
    if not wrapped:
        raise UploadValidationError(
            "unsupported_abdm_payload",
            "Decrypted ABDM FHIR payload contains no supported clinical content.",
            422,
        )

    lines_per_page = 40
    page_chunks = [
        wrapped[index : index + lines_per_page] for index in range(0, len(wrapped), lines_per_page)
    ]
    if len(page_chunks) > MAX_LOGICAL_PARTS:
        raise UploadValidationError(
            "too_many_pages", "A PDF must contain no more than 20 pages.", 413
        )

    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",  # Placeholder for /Pages
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    page_object_numbers: list[int] = []
    for chunk in page_chunks:
        escaped = [
            line.encode("latin-1")
            .replace(b"\\", b"\\\\")
            .replace(b"(", b"\\(")
            .replace(b")", b"\\)")
            for line in chunk
        ]
        stream = (
            b"BT /F1 11 Tf 16 TL 40 740 Td "
            + b" T* ".join(b"(" + line + b") Tj" for line in escaped)
            + b" ET"
        )
        content_obj_num = len(objects) + 1
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
        page_obj_num = len(objects) + 1
        page_object_numbers.append(page_obj_num)
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_obj_num} 0 R >>".encode()
        )

    kids = b" ".join(f"{num} 0 R".encode() for num in page_object_numbers)
    objects[1] = (
        f"<< /Type /Pages /Kids [{kids.decode()}] /Count {len(page_object_numbers)} >>".encode()
    )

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


def _extract_fhir_attachments_and_lines(
    document: Any,
    *,
    max_bytes: int,
) -> tuple[list[tuple[bytes, str]], list[str]]:
    """Extract embedded PDF/image attachments and readable clinical lines from a FHIR payload."""

    attachments: list[tuple[bytes, str]] = []
    lines: list[str] = []
    cumulative_attachment_bytes = 0

    def visit(node: Any) -> None:
        nonlocal cumulative_attachment_bytes
        if isinstance(node, list):
            for item in node:
                visit(item)
            return
        if not isinstance(node, dict):
            return

        resource_type = node.get("resourceType")
        if isinstance(resource_type, str):
            if resource_type == "Patient":
                names = node.get("name")
                if isinstance(names, list) and names:
                    first_name = names[0]
                    if isinstance(first_name, dict):
                        text_name = first_name.get("text")
                        if isinstance(text_name, str) and text_name.strip():
                            lines.append(f"Patient: {text_name.strip()}")
            elif resource_type in {"DiagnosticReport", "Composition", "DocumentReference"}:
                title = node.get("title") or (
                    node.get("code", {}).get("text") if isinstance(node.get("code"), dict) else None
                )
                if isinstance(title, str) and title.strip():
                    lines.append(f"{resource_type}: {title.strip()}")
                effective = node.get("effectiveDateTime") or node.get("date")
                if isinstance(effective, str) and effective.strip():
                    lines.append(f"Report Date: {effective.strip()[:10]}")
                conclusion = node.get("conclusion")
                if isinstance(conclusion, str) and conclusion.strip():
                    lines.append(f"Conclusion: {conclusion.strip()}")
            elif resource_type == "Observation":
                label = (
                    node.get("code", {}).get("text") if isinstance(node.get("code"), dict) else None
                )
                val_qty = node.get("valueQuantity")
                val_str = node.get("valueString")
                if isinstance(label, str) and isinstance(val_qty, dict):
                    val = val_qty.get("value")
                    unit = val_qty.get("unit") or ""
                    if val is not None:
                        lines.append(f"{label.strip()}: {val} {unit}".strip())
                elif isinstance(label, str) and isinstance(val_str, str):
                    lines.append(f"{label.strip()}: {val_str.strip()}")
            elif resource_type == "MedicationRequest":
                med = node.get("medicationCodeableConcept")
                med_text = med.get("text") if isinstance(med, dict) else None
                if isinstance(med_text, str) and med_text.strip():
                    lines.append(f"Prescription: {med_text.strip()}")
            elif resource_type == "Condition":
                cond = node.get("code")
                cond_text = cond.get("text") if isinstance(cond, dict) else None
                if isinstance(cond_text, str) and cond_text.strip():
                    lines.append(f"Documented Condition: {cond_text.strip()}")

        # Check for FHIR Attachment objects (`presentedForm` entries or `content[].attachment`).
        content_type = node.get("contentType")
        raw_data = node.get("data")
        if isinstance(content_type, str) and isinstance(raw_data, str) and raw_data.strip():
            mime = content_type.lower().split(";")[0].strip()
            if mime not in EMBEDDED_ALLOWED_MIMES:
                raise UploadValidationError(
                    "unsupported_file_type",
                    "Embedded ABDM attachment must be PDF, JPEG, or PNG.",
                    415,
                )
            if len(attachments) >= MAX_LOGICAL_PARTS:
                raise UploadValidationError(
                    "too_many_parts",
                    "A logical document must contain between 1 and 20 source parts.",
                    413,
                )
            estimated_bytes = (len(raw_data) * 3) // 4
            if cumulative_attachment_bytes + estimated_bytes > max_bytes + 64:
                raise UploadValidationError(
                    "document_too_large",
                    "The report exceeds the upload size limit (at most 15 MB).",
                    413,
                )
            try:
                decoded = base64.b64decode(raw_data, validate=True)
            except (binascii.Error, ValueError):
                raise UploadValidationError(
                    "invalid_attachment_encoding",
                    "Embedded ABDM attachment is not valid base64.",
                    422,
                ) from None
            cumulative_attachment_bytes += len(decoded)
            if cumulative_attachment_bytes > max_bytes:
                raise UploadValidationError(
                    "document_too_large",
                    "The report exceeds the upload size limit (at most 15 MB).",
                    413,
                )
            ext = ".pdf" if mime == "application/pdf" else ".png" if mime == "image/png" else ".jpg"
            title = node.get("title") if isinstance(node.get("title"), str) else None
            attachments.append((decoded, _safe_filename(title, fallback=f"abha-attachment{ext}")))

        for value in node.values():
            if isinstance(value, (dict, list)):
                visit(value)

    visit(document)
    return attachments, lines


def _extract_source_parts_from_decrypted(
    plaintext: bytes,
    *,
    media_type: str,
    fallback_filename: str,
    max_bytes: int,
) -> list[tuple[bytes, str]]:
    """Turn decrypted ABDM payload bytes into validated (bytes, filename) source part(s)."""

    normalized_mime = media_type.lower().split(";")[0].strip()
    if normalized_mime in EMBEDDED_ALLOWED_MIMES:
        if len(plaintext) > max_bytes:
            raise UploadValidationError(
                "document_too_large",
                "The report exceeds the upload size limit (at most 15 MB).",
                413,
            )
        return [(plaintext, _safe_filename(fallback_filename))]

    try:
        parsed = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise UploadValidationError(
            "unsupported_abdm_payload",
            "Decrypted ABDM payload is not supported FHIR JSON, PDF, JPEG, or PNG.",
            415,
        ) from None

    if not isinstance(parsed, dict) or not isinstance(parsed.get("resourceType"), str):
        raise UploadValidationError(
            "unsupported_abdm_payload",
            "Decrypted ABDM JSON payload must be a FHIR resource object.",
            422,
        )

    attachments, lines = _extract_fhir_attachments_and_lines(parsed, max_bytes=max_bytes)
    if attachments:
        return attachments

    if not lines:
        raise UploadValidationError(
            "unsupported_abdm_payload",
            "Decrypted ABDM FHIR payload contains no supported clinical content.",
            422,
        )

    pdf_name = _safe_filename(fallback_filename, fallback="abha-fhir-record.pdf")
    if not pdf_name.lower().endswith(".pdf"):
        pdf_name = f"{pdf_name}.pdf"
    return [(_render_text_to_pdf(lines), pdf_name)]


def _active_link_for_profile(
    db: Session, *, account_id: str, profile_id: str
) -> models.ProfileAbhaLink | None:
    return (
        db.query(models.ProfileAbhaLink)
        .filter(
            models.ProfileAbhaLink.account_id == account_id,
            models.ProfileAbhaLink.profile_id == profile_id,
            models.ProfileAbhaLink.revoked_at.is_(None),
        )
        .one_or_none()
    )


def get_profile_abha_status(
    db: Session,
    *,
    account_id: str,
    profile_id: str,
    settings: Settings,
) -> AbhaProfileStatusRead:
    require_profile(db, account_id=account_id, profile_id=profile_id)
    require_abha_enabled(settings)
    purge_expired_abha_keys(db)

    link = _active_link_for_profile(db, account_id=account_id, profile_id=profile_id)
    latest_consent = (
        db.query(models.AbhaConsentRequest)
        .filter(
            models.AbhaConsentRequest.account_id == account_id,
            models.AbhaConsentRequest.profile_id == profile_id,
        )
        .order_by(models.AbhaConsentRequest.created_at.desc())
        .first()
    )
    latest_sync = (
        db.query(models.AbhaSyncRun)
        .filter(
            models.AbhaSyncRun.account_id == account_id,
            models.AbhaSyncRun.profile_id == profile_id,
        )
        .order_by(models.AbhaSyncRun.started_at.desc())
        .first()
    )
    return AbhaProfileStatusRead(
        enabled=True,
        environment=settings.abdm_env,
        linked=link is not None,
        abha_address=link.abha_address if link is not None else None,
        abha_number_last4=link.abha_number_last4 if link is not None else None,
        linked_at=_utc(link.linked_at) if link is not None else None,
        latest_consent=(
            AbhaConsentStatusRead.model_validate(latest_consent)
            if latest_consent is not None
            else None
        ),
        latest_sync=(
            AbhaSyncStatusRead.model_validate(latest_sync) if latest_sync is not None else None
        ),
    )


def link_profile_abha(
    db: Session,
    *,
    account_id: str,
    profile_id: str,
    identity_id: str,
    abha_address: str,
    settings: Settings,
    gateway: AbdmGatewayClient,
) -> AbhaProfileStatusRead:
    require_profile(db, account_id=account_id, profile_id=profile_id)
    require_abha_enabled(settings)
    normalized = normalize_abha_address(abha_address)

    if _active_link_for_profile(db, account_id=account_id, profile_id=profile_id) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This profile already has a linked ABHA address. Unlink it first.",
        )

    # Scoped to this account so another account's ABHA links are never enumerated or blocked.
    existing_address_link = (
        db.query(models.ProfileAbhaLink)
        .filter(
            models.ProfileAbhaLink.account_id == account_id,
            models.ProfileAbhaLink.normalized_abha_address == normalized,
            models.ProfileAbhaLink.revoked_at.is_(None),
        )
        .one_or_none()
    )
    if existing_address_link is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This ABHA address is already linked to another profile in your account.",
        )

    try:
        verification = gateway.verify_abha_address(normalized)
    except AbdmGatewayError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not verify ABHA address with ABDM gateway.",
        ) from None

    if not verification.verified:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="ABHA address could not be verified.",
        )

    now = datetime.now(UTC)
    link = models.ProfileAbhaLink(
        account_id=account_id,
        profile_id=profile_id,
        abha_address=verification.abha_address,
        normalized_abha_address=normalized,
        abha_number_last4=verification.abha_number_last4,
        patient_name=verification.patient_name,
        verified_at=now,
        linked_by_identity_id=identity_id,
        linked_at=now,
    )
    db.add(link)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This profile or ABHA address is already linked.",
        ) from None

    return get_profile_abha_status(
        db, account_id=account_id, profile_id=profile_id, settings=settings
    )


def unlink_profile_abha(
    db: Session,
    *,
    account_id: str,
    profile_id: str,
    settings: Settings,
) -> AbhaUnlinkRead:
    require_profile(db, account_id=account_id, profile_id=profile_id)
    require_abha_enabled(settings)

    link = _active_link_for_profile(db, account_id=account_id, profile_id=profile_id)
    if link is None:
        return AbhaUnlinkRead(unlinked=False, revoked_at=None)

    now = datetime.now(UTC)
    link.revoked_at = now

    # Revoke any in-flight consents for this link.
    active_consents = (
        db.query(models.AbhaConsentRequest)
        .filter(
            models.AbhaConsentRequest.account_id == account_id,
            models.AbhaConsentRequest.link_id == link.id,
            models.AbhaConsentRequest.status.in_(("requested", "acknowledged", "granted")),
        )
        .all()
    )
    consent_ids = [consent.id for consent in active_consents]
    for consent in active_consents:
        consent.status = "revoked"
        consent.revoked_at = now

    if consent_ids:
        active_runs = (
            db.query(models.AbhaSyncRun)
            .filter(
                models.AbhaSyncRun.account_id == account_id,
                models.AbhaSyncRun.consent_request_id.in_(consent_ids),
                models.AbhaSyncRun.status.in_(("pending_consent", "fetching")),
            )
            .all()
        )
        for run in active_runs:
            run.status = "revoked"
            run.ephemeral_private_key_pem = None
            run.finished_at = now

    # Belt-and-suspenders: purge any remaining ephemeral private key on any run for this profile.
    (
        db.query(models.AbhaSyncRun)
        .filter(
            models.AbhaSyncRun.account_id == account_id,
            models.AbhaSyncRun.profile_id == profile_id,
            models.AbhaSyncRun.ephemeral_private_key_pem.is_not(None),
        )
        .update({models.AbhaSyncRun.ephemeral_private_key_pem: None}, synchronize_session=False)
    )

    db.commit()
    return AbhaUnlinkRead(unlinked=True, revoked_at=now)


def trigger_profile_abha_sync(
    db: Session,
    *,
    account_id: str,
    profile_id: str,
    identity_id: str,
    payload: AbhaSyncRequest,
    settings: Settings,
    gateway: AbdmGatewayClient,
) -> AbhaSyncTriggerRead:
    require_profile(db, account_id=account_id, profile_id=profile_id)
    require_abha_enabled(settings)
    purge_expired_abha_keys(db)
    assert settings.abdm_hiu_id is not None

    link = _active_link_for_profile(db, account_id=account_id, profile_id=profile_id)
    if link is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Link a verified ABHA address to this profile before starting a sync.",
        )

    now = datetime.now(UTC)
    date_to = _utc(payload.date_to) if payload.date_to is not None else now
    date_from = (
        _utc(payload.date_from)
        if payload.date_from is not None
        else date_to - DEFAULT_SYNC_LOOKBACK
    )
    if date_from >= date_to:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="date_from must be earlier than date_to.",
        )
    expires_at = now + timedelta(hours=payload.expires_in_hours)
    abdm_request_id = models.new_id()

    try:
        submission = gateway.request_consent(
            abdm_request_id=abdm_request_id,
            abha_address=link.abha_address,
            hiu_id=settings.abdm_hiu_id,
            hi_types=list(payload.hi_types),
            date_from=date_from,
            date_to=date_to,
            expires_at=expires_at,
        )
    except AbdmGatewayError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not submit ABDM consent request.",
        ) from None

    consent = models.AbhaConsentRequest(
        account_id=account_id,
        profile_id=profile_id,
        link_id=link.id,
        requested_by_identity_id=identity_id,
        abdm_request_id=submission.abdm_request_id,
        consent_request_id=submission.consent_request_id,
        status="requested",
        hi_types=list(payload.hi_types),
        date_from=date_from,
        date_to=date_to,
        expires_at=expires_at,
        created_at=now,
        updated_at=now,
    )
    db.add(consent)
    db.flush()

    sync_run = models.AbhaSyncRun(
        account_id=account_id,
        profile_id=profile_id,
        consent_request_id=consent.id,
        status="pending_consent",
        started_at=now,
    )
    db.add(sync_run)
    db.commit()
    db.refresh(consent)
    db.refresh(sync_run)
    return AbhaSyncTriggerRead(
        consent=AbhaConsentStatusRead.model_validate(consent),
        sync_run=AbhaSyncStatusRead.model_validate(sync_run),
    )


def handle_abdm_on_init(
    db: Session,
    *,
    payload: AbdmOnInitPayload,
    settings: Settings,
) -> AbdmCallbackAck:
    require_abha_enabled(settings)
    consent = (
        db.query(models.AbhaConsentRequest)
        .filter(models.AbhaConsentRequest.abdm_request_id == payload.abdm_request_id)
        .one_or_none()
    )
    if consent is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Unknown ABDM consent request.",
        )

    now = datetime.now(UTC)
    if consent.status in {"revoked", "expired", "denied"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="ABDM consent request is no longer active.",
        )
    if _utc(consent.expires_at) <= now:
        consent.status = "expired"
        for run in (
            db.query(models.AbhaSyncRun)
            .filter(
                models.AbhaSyncRun.consent_request_id == consent.id,
                models.AbhaSyncRun.account_id == consent.account_id,
            )
            .all()
        ):
            run.ephemeral_private_key_pem = None
            if run.status in {"pending_consent", "fetching"}:
                run.status = "expired"
                run.failure_code = "consent_expired"
                run.finished_at = now
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="ABDM consent request has expired.",
        )

    if payload.error_code:
        consent.status = "failed"
        for run in (
            db.query(models.AbhaSyncRun)
            .filter(
                models.AbhaSyncRun.consent_request_id == consent.id,
                models.AbhaSyncRun.account_id == consent.account_id,
            )
            .all()
        ):
            run.ephemeral_private_key_pem = None
            if run.status in {"pending_consent", "fetching"}:
                run.status = "failed"
                run.failure_code = payload.error_code[:80]
                run.finished_at = now
        db.commit()
        return AbdmCallbackAck(
            ok=True,
            status="failed",
            consent_request_id=consent.consent_request_id,
        )

    if payload.consent_request_id:
        consent.consent_request_id = payload.consent_request_id
    if consent.status == "requested":
        consent.status = "acknowledged"
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="ABDM consent_request_id is already assigned to another request.",
        ) from None
    return AbdmCallbackAck(
        ok=True,
        status=consent.status,
        consent_request_id=consent.consent_request_id,
    )


def handle_abdm_notify(
    db: Session,
    *,
    payload: AbdmNotifyPayload,
    settings: Settings,
    gateway: AbdmGatewayClient,
) -> AbdmCallbackAck:
    require_abha_enabled(settings)
    assert settings.abdm_hiu_id is not None

    consent: models.AbhaConsentRequest | None = None
    if payload.consent_request_id:
        consent = (
            db.query(models.AbhaConsentRequest)
            .filter(models.AbhaConsentRequest.consent_request_id == payload.consent_request_id)
            .one_or_none()
        )
    if consent is None and payload.abdm_request_id:
        consent = (
            db.query(models.AbhaConsentRequest)
            .filter(models.AbhaConsentRequest.abdm_request_id == payload.abdm_request_id)
            .one_or_none()
        )
    if consent is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Unknown ABDM consent request.",
        )

    link = (
        db.query(models.ProfileAbhaLink)
        .filter(
            models.ProfileAbhaLink.id == consent.link_id,
            models.ProfileAbhaLink.account_id == consent.account_id,
        )
        .one_or_none()
    )
    all_runs = (
        db.query(models.AbhaSyncRun)
        .filter(
            models.AbhaSyncRun.consent_request_id == consent.id,
            models.AbhaSyncRun.account_id == consent.account_id,
        )
        .order_by(models.AbhaSyncRun.started_at.desc())
        .all()
    )
    sync_run = all_runs[0] if all_runs else None
    now = datetime.now(UTC)

    if payload.status in {"DENIED", "EXPIRED", "REVOKED"}:
        mapped = payload.status.lower()
        consent.status = mapped
        if mapped == "revoked":
            consent.revoked_at = now
        for run in all_runs:
            run.ephemeral_private_key_pem = None
            if run.status in {"pending_consent", "fetching"}:
                run.status = "failed" if mapped == "denied" else mapped
                run.failure_code = f"consent_{mapped}"
                run.finished_at = now
        db.commit()
        return AbdmCallbackAck(
            ok=True,
            status=mapped,
            consent_request_id=consent.consent_request_id,
        )

    # GRANTED path: only allow transition from requested/acknowledged, and fail closed if unlinked.
    if link is None or link.revoked_at is not None or consent.status in {"revoked", "denied"}:
        for run in all_runs:
            run.ephemeral_private_key_pem = None
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="ABHA binding or consent artefact is revoked.",
        )

    if consent.status not in {"requested", "acknowledged"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"ABDM consent cannot be granted from status: {consent.status}.",
        )

    # Never let a callback extend consent expiry beyond the requested expiry window.
    requested_expiry = _utc(consent.expires_at)
    effective_expiry = (
        min(_utc(payload.expires_at), requested_expiry)
        if payload.expires_at is not None
        else requested_expiry
    )
    if effective_expiry <= now:
        consent.status = "expired"
        for run in all_runs:
            run.ephemeral_private_key_pem = None
            if run.status in {"pending_consent", "fetching"}:
                run.status = "expired"
                run.failure_code = "consent_expired"
                run.finished_at = now
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="ABDM consent artefact has expired.",
        )

    artefact_id = payload.consent_artefact_id or f"artefact-{models.new_id()[:12]}"
    consent.status = "granted"
    consent.consent_artefact_id = artefact_id
    consent.granted_at = now
    consent.expires_at = effective_expiry

    if sync_run is None or sync_run.status in TERMINAL_SYNC_RUN_STATES:
        sync_run = models.AbhaSyncRun(
            account_id=consent.account_id,
            profile_id=consent.profile_id,
            consent_request_id=consent.id,
            status="pending_consent",
            started_at=now,
        )
        db.add(sync_run)
        db.flush()

    private_pem, public_b64, nonce_b64 = generate_ephemeral_keypair()
    transaction_id = models.new_id()
    key_expires_at = min(effective_expiry, now + KEY_TRANSFER_TTL)

    try:
        fetch = gateway.request_health_information(
            transaction_id=transaction_id,
            consent_artefact_id=artefact_id,
            hiu_id=settings.abdm_hiu_id,
            date_from=_utc(consent.date_from),
            date_to=_utc(consent.date_to),
            public_key_b64=public_b64,
            nonce_b64=nonce_b64,
            key_expires_at=key_expires_at,
        )
    except AbdmGatewayError:
        sync_run.status = "failed"
        sync_run.failure_code = "hi_fetch_request_failed"
        sync_run.ephemeral_private_key_pem = None
        sync_run.finished_at = now
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not initiate ABDM health information fetch.",
        ) from None

    sync_run.transaction_id = fetch.transaction_id
    sync_run.ephemeral_public_key_b64 = public_b64
    sync_run.ephemeral_nonce_b64 = nonce_b64
    sync_run.ephemeral_private_key_pem = encrypt_private_key_at_rest(private_pem, settings)
    sync_run.key_expires_at = key_expires_at
    sync_run.status = "fetching"
    db.commit()

    return AbdmCallbackAck(
        ok=True,
        status="fetching",
        consent_request_id=consent.consent_request_id,
        transaction_id=sync_run.transaction_id,
    )


def handle_abdm_data_push(
    db: Session,
    *,
    payload: AbdmDataPushPayload,
    settings: Settings,
    storage: LocalPrivateStorage,
    extractor: Extractor,
) -> AbdmDataPushAck:
    require_abha_enabled(settings)

    sync_run = (
        db.query(models.AbhaSyncRun)
        .filter(models.AbhaSyncRun.transaction_id == payload.transaction_id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
    if sync_run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Unknown ABDM data-push transaction.",
        )

    # Reject replayed pushes against terminal runs without mutating their recorded state.
    if sync_run.status in TERMINAL_SYNC_RUN_STATES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="ABDM data-push transaction has already finished.",
        )

    consent = (
        db.query(models.AbhaConsentRequest)
        .filter(
            models.AbhaConsentRequest.id == sync_run.consent_request_id,
            models.AbhaConsentRequest.account_id == sync_run.account_id,
        )
        .one_or_none()
    )
    link = (
        db.query(models.ProfileAbhaLink)
        .filter(
            models.ProfileAbhaLink.id == consent.link_id,
            models.ProfileAbhaLink.account_id == sync_run.account_id,
        )
        .one_or_none()
        if consent is not None
        else None
    )

    now = datetime.now(UTC)

    if (
        consent is None
        or link is None
        or link.revoked_at is not None
        or consent.status != "granted"
        or consent.revoked_at is not None
    ):
        sync_run.ephemeral_private_key_pem = None
        sync_run.status = "revoked"
        sync_run.failure_code = "consent_revoked"
        sync_run.finished_at = now
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="ABDM consent artefact or ABHA link is no longer active.",
        )

    if _utc(consent.expires_at) <= now:
        consent.status = "expired"
        sync_run.ephemeral_private_key_pem = None
        sync_run.status = "expired"
        sync_run.failure_code = "consent_expired"
        sync_run.finished_at = now
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="ABDM consent artefact has expired.",
        )

    if (
        sync_run.ephemeral_private_key_pem is None
        or sync_run.ephemeral_nonce_b64 is None
        or (sync_run.key_expires_at is not None and _utc(sync_run.key_expires_at) <= now)
    ):
        sync_run.ephemeral_private_key_pem = None
        sync_run.status = "expired"
        sync_run.failure_code = "transfer_key_expired"
        sync_run.finished_at = now
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ephemeral transfer key is missing or expired.",
        )

    # Atomically claim and purge the encrypted ephemeral private key before processing entries
    # so concurrent or replayed pushes cannot read the key again.
    encrypted_private_key = sync_run.ephemeral_private_key_pem
    receiver_nonce_b64 = sync_run.ephemeral_nonce_b64
    sync_run_id = sync_run.id
    account_id = sync_run.account_id
    profile_id = sync_run.profile_id
    actor_identity_id = consent.requested_by_identity_id
    consent_artefact_id = consent.consent_artefact_id

    sync_run.ephemeral_private_key_pem = None
    db.commit()

    try:
        private_key_pem = decrypt_private_key_at_rest(encrypted_private_key, settings)
    except AbhaDecryptionError:
        run_ref = db.query(models.AbhaSyncRun).filter(models.AbhaSyncRun.id == sync_run_id).one()
        run_ref.status = "failed"
        run_ref.failure_code = "key_unwrap_failed"
        run_ref.finished_at = datetime.now(UTC)
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not unwrap ephemeral transfer key.",
        ) from None

    imported_ids: list[str] = []
    imported_count = 0
    deduplicated_count = 0
    failed_count = 0
    last_failure_code: str | None = None

    try:
        for entry in payload.entries:
            outcome, ingestion_id, failure_code = _process_data_push_entry(
                db,
                entry=entry,
                account_id=account_id,
                profile_id=profile_id,
                sync_run_id=sync_run_id,
                actor_identity_id=actor_identity_id,
                consent_artefact_id=consent_artefact_id,
                receiver_private_key_pem=private_key_pem,
                receiver_nonce_b64=receiver_nonce_b64,
                settings=settings,
                storage=storage,
                extractor=extractor,
            )
            if outcome == "imported":
                imported_count += 1
                if ingestion_id is not None:
                    imported_ids.append(ingestion_id)
            elif outcome == "deduplicated":
                deduplicated_count += 1
            else:
                failed_count += 1
                last_failure_code = failure_code
    finally:
        run_ref = db.query(models.AbhaSyncRun).filter(models.AbhaSyncRun.id == sync_run_id).one()
        run_ref.ephemeral_private_key_pem = None
        run_ref.imported_count += imported_count
        run_ref.deduplicated_count += deduplicated_count
        run_ref.failed_count += failed_count
        if failed_count > 0 and imported_count == 0 and deduplicated_count == 0:
            run_ref.status = "failed"
            run_ref.failure_code = last_failure_code or "data_push_failed"
        elif failed_count > 0:
            run_ref.status = "partial"
            run_ref.failure_code = last_failure_code or "partial_data_push_failure"
        else:
            run_ref.status = "completed"
            run_ref.failure_code = None
        run_ref.finished_at = datetime.now(UTC)
        db.commit()

    return AbdmDataPushAck(
        ok=True,
        status=run_ref.status,
        transaction_id=payload.transaction_id,
        imported_count=imported_count,
        deduplicated_count=deduplicated_count,
        failed_count=failed_count,
        ingestion_ids=imported_ids,
    )


def _process_data_push_entry(
    db: Session,
    *,
    entry: AbdmEncryptedEntry,
    account_id: str,
    profile_id: str,
    sync_run_id: str,
    actor_identity_id: str,
    consent_artefact_id: str | None,
    receiver_private_key_pem: str,
    receiver_nonce_b64: str,
    settings: Settings,
    storage: LocalPrivateStorage,
    extractor: Extractor,
) -> tuple[str, str | None, str | None]:
    existing = (
        db.query(models.AbhaExternalDocument)
        .filter(
            models.AbhaExternalDocument.account_id == account_id,
            models.AbhaExternalDocument.profile_id == profile_id,
            models.AbhaExternalDocument.external_document_ref == entry.external_document_ref,
        )
        .one_or_none()
    )
    if existing is not None:
        # Both active documents and tombstoned (deleted_at IS NOT NULL) documents are skipped.
        return "deduplicated", None, None

    max_bytes = min(settings.max_upload_bytes, MAX_DOCUMENT_BYTES)
    try:
        plaintext = decrypt_hi_payload(
            ciphertext_b64=entry.ciphertext_b64,
            sender_public_key_b64=entry.sender_public_key_b64,
            sender_nonce_b64=entry.sender_nonce_b64,
            receiver_private_key_pem=receiver_private_key_pem,
            receiver_nonce_b64=receiver_nonce_b64,
            max_decoded_bytes=max_bytes * 2,
        )
    except UploadValidationError as exc:
        logger.warning("abha_data_push_size_limit_failed code=%s", exc.code)
        return "failed", None, exc.code
    except AbhaDecryptionError:
        logger.warning("abha_data_push_decryption_failed")
        return "failed", None, "decryption_failed"

    fallback_name = _safe_filename(entry.filename, fallback="abha-record.pdf")
    try:
        source_parts = _extract_source_parts_from_decrypted(
            plaintext,
            media_type=entry.media_type,
            fallback_filename=fallback_name,
            max_bytes=max_bytes,
        )
    except UploadValidationError as exc:
        logger.warning("abha_data_push_validation_failed code=%s", exc.code)
        return "failed", None, exc.code

    now = datetime.now(UTC)
    ingestion = models.Ingestion(
        account_id=account_id,
        provisional_profile_id=profile_id,
        resolved_profile_id=profile_id,
        resolved_by_identity_id=actor_identity_id,
        source_channel="abha",
        display_filename=None,
        user_renamed=False,
        user_context=None,
        assignment_state="resolved",
        resolved_at=now,
    )
    db.add(ingestion)
    db.flush()

    stored_keys: list[str] = []
    parts: list[models.IngestionPart] = []
    total_size = 0
    try:
        for ordinal, (part_bytes, part_filename) in enumerate(source_parts):
            part_id = models.new_id()
            stored = storage.save_bytes(
                account_id=account_id,
                ingestion_id=ingestion.id,
                part_id=part_id,
                filename=part_filename,
                content=part_bytes,
            )
            stored_keys.append(stored.object_key)
            total_size += stored.size_bytes
            if total_size > max_bytes:
                raise UploadValidationError(
                    "document_too_large",
                    "The report exceeds the upload size limit (at most 15 MB).",
                    413,
                )
            if stored.mime_type not in IMAGE_MIME_TYPES and len(source_parts) > 1:
                raise UploadValidationError(
                    "invalid_document_group",
                    "Upload one PDF or a set of JPEG/PNG pages for one report.",
                    415,
                )
            part = models.IngestionPart(
                id=part_id,
                account_id=account_id,
                ingestion_id=ingestion.id,
                actor_identity_id=actor_identity_id,
                ordinal=ordinal,
                original_filename=stored.filename,
                detected_mime_type=stored.mime_type,
                size_bytes=stored.size_bytes,
                sha256=stored.sha256,
                storage_bucket=stored.storage_bucket,
                object_key=stored.object_key,
                authorization_basis=ABHA_AUTHORIZATION_BASIS,
                received_at=now,
            )
            db.add(part)
            parts.append(part)

        display_name = parts[0].original_filename
        ingestion.upload_state = "complete"
        ingestion.completed_at = now
        ingestion.display_filename = display_name

        record = models.MedicalRecord(
            account_id=account_id,
            profile_id=profile_id,
            ingestion_id=ingestion.id,
            display_filename=display_name,
        )
        db.add(record)

        ext_doc = models.AbhaExternalDocument(
            account_id=account_id,
            profile_id=profile_id,
            sync_run_id=sync_run_id,
            consent_artefact_id=consent_artefact_id,
            care_context_ref=entry.care_context_ref[:255],
            external_document_ref=entry.external_document_ref[:255],
            ingestion_id=ingestion.id,
            imported_at=now,
        )
        db.add(ext_doc)

        job = create_extraction_job(db, ingestion=ingestion)
        db.commit()
    except IntegrityError:
        db.rollback()
        for object_key in stored_keys:
            storage.delete_object(object_key)
        duplicate = (
            db.query(models.AbhaExternalDocument.id)
            .filter(
                models.AbhaExternalDocument.account_id == account_id,
                models.AbhaExternalDocument.profile_id == profile_id,
                models.AbhaExternalDocument.external_document_ref == entry.external_document_ref,
            )
            .first()
        )
        if duplicate is not None:
            return "deduplicated", None, None
        logger.warning("abha_data_push_integrity_error")
        return "failed", None, "ingestion_failed"
    except UploadValidationError as exc:
        db.rollback()
        for object_key in stored_keys:
            storage.delete_object(object_key)
        logger.warning("abha_data_push_part_validation_failed code=%s", exc.code)
        return "failed", None, exc.code
    except Exception:
        db.rollback()
        for object_key in stored_keys:
            storage.delete_object(object_key)
        logger.warning("abha_data_push_ingestion_failed")
        return "failed", None, "ingestion_failed"

    if settings.extraction_run_inline:
        run_extraction_job(db, job_id=job.id, storage=storage, extractor=extractor)

    return "imported", ingestion.id, None
