from fastapi import Depends, HTTPException, Request, status

from app.ai.base import Extractor
from app.ai.chat_provider import (
    ChatModelClient,
    ChatProviderConfigurationError,
    ExternalRetrievalClient,
    build_chat_client,
    build_external_retrieval_client,
)
from app.ai.mock_provider import MockExtractor
from app.ai.production_provider import (
    ProviderConfigurationError,
    build_production_extractor,
    validate_production_extraction_config,
)
from app.config import Settings, get_settings
from app.document_inputs import MAX_DOCUMENT_BYTES
from app.services.abha import (
    AbdmGatewayClient,
    FakeAbdmGatewayClient,
    HttpAbdmGatewayClient,
    is_abha_configured,
    verify_abdm_callback_auth,
)
from app.services.telegram import (
    HttpTelegramBotClient,
    TelegramBotClient,
    require_telegram_enabled,
    verify_webhook_secret,
)
from app.storage import PrivateStorage, build_storage


def get_storage(settings: Settings = Depends(get_settings)) -> PrivateStorage:
    return build_storage(settings)


MOCK_ALLOWED_ENVIRONMENTS = frozenset({"local", "test"})


def build_extractor(settings: Settings) -> Extractor:
    provider = settings.extraction_provider.strip().lower()
    if provider == "mock":
        env = settings.environment.strip().lower()
        if settings.production_extraction_enabled or env not in MOCK_ALLOWED_ENVIRONMENTS:
            raise RuntimeError(
                "MockExtractor is permitted only when ENVIRONMENT is 'local' or 'test' "
                "and PRODUCTION_EXTRACTION_ENABLED is false."
            )
        return MockExtractor()
    if provider == "production":
        config = validate_production_extraction_config(settings)
        return build_production_extractor(config)
    raise NotImplementedError(
        f"Extraction provider is not implemented: {settings.extraction_provider}"
    )


def get_extractor(settings: Settings = Depends(get_settings)) -> Extractor:
    try:
        return build_extractor(settings)
    except NotImplementedError as exc:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=str(exc),
        ) from exc
    except (ProviderConfigurationError, RuntimeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


def get_chat_client(settings: Settings = Depends(get_settings)) -> ChatModelClient:
    try:
        return build_chat_client(settings)
    except ChatProviderConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


def get_external_retrieval_client(
    settings: Settings = Depends(get_settings),
) -> ExternalRetrievalClient:
    try:
        return build_external_retrieval_client(settings)
    except ChatProviderConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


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


async def require_abdm_callback_auth(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> None:
    raw_body = await request.body()
    verify_abdm_callback_auth(
        provided_secret=request.headers.get("x-abdm-callback-secret"),
        provided_signature=request.headers.get("x-abdm-signature"),
        raw_body=raw_body,
        settings=settings,
    )


def get_abdm_gateway_client(
    settings: Settings = Depends(get_settings),
) -> AbdmGatewayClient | None:
    if not is_abha_configured(settings):
        return None
    if settings.abha_use_fake_adapter:
        return FakeAbdmGatewayClient(
            environment=settings.environment,
            abdm_env=settings.abdm_env,
        )
    assert settings.abdm_gateway_base_url is not None
    assert settings.abdm_client_id is not None
    assert settings.abdm_client_secret is not None
    assert settings.abdm_hiu_id is not None
    assert settings.abdm_data_push_url is not None
    return HttpAbdmGatewayClient(
        base_url=settings.abdm_gateway_base_url,
        client_id=settings.abdm_client_id,
        client_secret=settings.abdm_client_secret,
        hiu_id=settings.abdm_hiu_id,
        abdm_env=settings.abdm_env,
        data_push_url=settings.abdm_data_push_url,
    )
