from fastapi import Depends, HTTPException, Request, status

from app.ai.base import Extractor
from app.ai.mock_provider import MockExtractor
from app.config import Settings, get_settings
from app.document_inputs import MAX_DOCUMENT_BYTES
from app.services.telegram import (
    HttpTelegramBotClient,
    TelegramBotClient,
    require_telegram_enabled,
    verify_webhook_secret,
)
from app.storage import LocalPrivateStorage


def get_storage(settings: Settings = Depends(get_settings)) -> LocalPrivateStorage:
    return LocalPrivateStorage(settings)


def get_extractor(settings: Settings = Depends(get_settings)) -> Extractor:
    if settings.extraction_provider == "mock":
        return MockExtractor()
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail=f"Extraction provider is not implemented: {settings.extraction_provider}",
    )


def require_telegram_webhook_secret(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> None:
    verify_webhook_secret(request.headers.get("x-telegram-bot-api-secret-token"), settings)


def get_telegram_client(settings: Settings = Depends(get_settings)) -> TelegramBotClient:
    require_telegram_enabled(settings)
    assert settings.telegram_bot_token is not None
    return HttpTelegramBotClient(
        bot_token=settings.telegram_bot_token,
        max_download_bytes=min(settings.max_upload_bytes, MAX_DOCUMENT_BYTES),
    )
