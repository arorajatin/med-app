from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "Medical Records Backend"
    environment: str = "local"
    database_url: str = "sqlite:///./med_app.db"
    local_storage_root: str = ".local_storage"
    dev_auth_enabled: bool = True
    supabase_url: str | None = None
    supabase_anon_key: str | None = None
    supabase_jwt_audience: str = "authenticated"
    supabase_jwks_url: str | None = None
    supabase_data_boundary_enabled: bool = False
    supabase_region: str | None = None
    supabase_project_ref: str | None = None
    supabase_storage_bucket: str = "private-medical-records"
    supabase_service_storage_key: str | None = None
    supabase_signed_url_ttl_seconds: int = 60
    storage_backend: Literal["local", "supabase"] = "local"
    aws_region: str | None = None
    aws_textract_staging_bucket: str | None = None
    aws_textract_output_bucket: str | None = None
    aws_textract_sns_topic_arn: str | None = None
    aws_textract_sqs_queue_arn: str | None = None
    aws_textract_role_arn: str | None = None
    aws_kms_key_arn: str | None = None
    bedrock_model_id: str = "mistral.mistral-large-3-675b-instruct"
    production_extraction_enabled: bool = False
    bedrock_zdr_verified: bool = False
    extraction_provider: str = "mock"
    extraction_run_inline: bool = True
    extraction_queue_backend: Literal["in_memory", "sqs"] = "in_memory"
    aws_extraction_sqs_queue_url: str | None = None
    aws_extraction_dlq_url: str | None = None
    aws_extraction_callback_sqs_queue_url: str | None = None
    max_upload_bytes: int = 15_000_000
    telegram_ingestion_enabled: bool = False
    telegram_bot_token: str | None = None
    telegram_webhook_secret: str | None = None
    telegram_bot_username: str | None = None
    abha_integration_enabled: bool = False
    abdm_env: Literal["sandbox", "production"] = "sandbox"
    abdm_gateway_base_url: str | None = None
    abdm_client_id: str | None = None
    abdm_client_secret: str | None = None
    abdm_hiu_id: str | None = None
    abdm_callback_secret: str | None = None
    abdm_data_push_url: str | None = None
    abdm_key_encryption_key: str | None = None
    abha_use_fake_adapter: bool = False
    chat_provider: str = "local"
    chat_model_id: str | None = None
    chat_external_retrieval_enabled: bool = False
    chat_external_retrieval_provider: str = "noop"

    @field_validator(
        "supabase_url",
        "supabase_region",
        "supabase_project_ref",
        "supabase_storage_bucket",
        "supabase_service_storage_key",
        "aws_region",
        "aws_textract_staging_bucket",
        "aws_textract_output_bucket",
        "aws_textract_sns_topic_arn",
        "aws_textract_sqs_queue_arn",
        "aws_textract_role_arn",
        "aws_kms_key_arn",
        "aws_extraction_sqs_queue_url",
        "aws_extraction_dlq_url",
        "aws_extraction_callback_sqs_queue_url",
        "telegram_bot_token",
        "telegram_webhook_secret",
        "abdm_gateway_base_url",
        "abdm_client_id",
        "abdm_client_secret",
        "abdm_hiu_id",
        "abdm_callback_secret",
        "abdm_data_push_url",
        "abdm_key_encryption_key",
        "chat_model_id",
        mode="before",
    )
    @classmethod
    def _strip_optional_secret(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @field_validator("telegram_bot_username", mode="before")
    @classmethod
    def _normalize_bot_username(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip().lstrip("@").strip()
            return cleaned or None
        return value

    @model_validator(mode="after")
    def _validate_abha_production_safety(self) -> "Settings":
        if self.abha_use_fake_adapter and (
            self.environment.strip().lower() == "production" or self.abdm_env == "production"
        ):
            raise ValueError("ABHA_USE_FAKE_ADAPTER cannot be enabled in production.")
        return self

    @model_validator(mode="after")
    def _validate_production_data_boundary(self) -> "Settings":
        validate_production_data_boundary(self)
        return self

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


REQUIRED_PRODUCTION_REGION = "ap-south-1"
REQUIRED_BEDROCK_MODEL_ID = "mistral.mistral-large-3-675b-instruct"
MAX_SIGNED_URL_TTL_SECONDS = 60
PROHIBITED_PRODUCTION_DB_USERS = frozenset(
    {"postgres", "supabase_admin", "service_role", "rdsadmin"}
)


def is_valid_aws_arn(
    arn: str | None,
    *,
    service: str,
    region: str | None,
    resource_prefix: str = "",
) -> bool:
    """Validate a strict 6-segment commercial AWS ARN (arn:aws:<service>:<region>:<account>:<res>)."""

    if not arn:
        return False
    parts = arn.strip().split(":", 5)
    if len(parts) != 6:
        return False
    prefix, partition, arn_service, arn_region, account_id, resource = parts
    if prefix != "arn" or partition != "aws" or arn_service != service:
        return False
    expected_region = "" if region is None else region
    if arn_region != expected_region:
        return False
    if not (account_id.isdigit() and len(account_id) == 12):
        return False
    if not resource or (resource_prefix and not resource.startswith(resource_prefix)):
        return False
    return True


def is_valid_mumbai_sqs_queue_url(url: str | None) -> bool:
    """Validate an HTTPS Amazon SQS queue URL pinned strictly to ap-south-1."""

    if not url:
        return False
    parsed = urlparse(url.strip())
    if (
        parsed.scheme != "https"
        or parsed.netloc != f"sqs.{REQUIRED_PRODUCTION_REGION}.amazonaws.com"
    ):
        return False
    if parsed.query or parsed.fragment or parsed.params:
        return False
    segments = [segment for segment in parsed.path.split("/") if segment]
    if len(segments) != 2:
        return False
    account_id, queue_name = segments
    if not (account_id.isdigit() and len(account_id) == 12):
        return False
    if not queue_name or len(queue_name) > 80:
        return False
    return True


def validate_production_data_boundary(settings: Settings) -> None:
    """Enforce fail-closed Mumbai Postgres, private Storage, and extraction boundary rules."""

    if not (1 <= settings.supabase_signed_url_ttl_seconds <= MAX_SIGNED_URL_TTL_SECONDS):
        raise ValueError(
            f"SUPABASE_SIGNED_URL_TTL_SECONDS must be between 1 and {MAX_SIGNED_URL_TTL_SECONDS}."
        )

    is_production = settings.environment.strip().lower() == "production"
    boundary_required = (
        is_production
        or settings.supabase_data_boundary_enabled
        or settings.production_extraction_enabled
    )

    if is_production and settings.dev_auth_enabled:
        raise ValueError("DEV_AUTH_ENABLED must be false in production.")

    for env_name, queue_url in (
        ("AWS_EXTRACTION_SQS_QUEUE_URL", settings.aws_extraction_sqs_queue_url),
        ("AWS_EXTRACTION_DLQ_URL", settings.aws_extraction_dlq_url),
        ("AWS_EXTRACTION_CALLBACK_SQS_QUEUE_URL", settings.aws_extraction_callback_sqs_queue_url),
    ):
        if queue_url is not None and not is_valid_mumbai_sqs_queue_url(queue_url):
            raise ValueError(
                f"{env_name} must be a valid HTTPS SQS queue URL in "
                f"'{REQUIRED_PRODUCTION_REGION}' "
                f"(https://sqs.{REQUIRED_PRODUCTION_REGION}.amazonaws.com/<account>/<queue>)."
            )

    if is_production or settings.production_extraction_enabled:
        if settings.extraction_queue_backend == "in_memory":
            raise ValueError(
                "EXTRACTION_QUEUE_BACKEND cannot be 'in_memory' in production; 'sqs' is required."
            )
        if settings.extraction_queue_backend == "sqs" and (
            settings.aws_region != REQUIRED_PRODUCTION_REGION
        ):
            raise ValueError(
                f"AWS_REGION must be '{REQUIRED_PRODUCTION_REGION}' when "
                "EXTRACTION_QUEUE_BACKEND is 'sqs' in production."
            )
        if settings.extraction_run_inline:
            raise ValueError("EXTRACTION_RUN_INLINE must be false in production.")
        if not is_valid_mumbai_sqs_queue_url(settings.aws_extraction_sqs_queue_url):
            raise ValueError(
                "AWS_EXTRACTION_SQS_QUEUE_URL is required and must reference "
                f"'{REQUIRED_PRODUCTION_REGION}' in production."
            )
        if not is_valid_mumbai_sqs_queue_url(settings.aws_extraction_dlq_url):
            raise ValueError(
                "AWS_EXTRACTION_DLQ_URL is required and must reference "
                f"'{REQUIRED_PRODUCTION_REGION}' in production."
            )
        if not is_valid_mumbai_sqs_queue_url(settings.aws_extraction_callback_sqs_queue_url):
            raise ValueError(
                "AWS_EXTRACTION_CALLBACK_SQS_QUEUE_URL is required and must reference "
                f"'{REQUIRED_PRODUCTION_REGION}' in production."
            )

    if boundary_required:
        if settings.supabase_region != REQUIRED_PRODUCTION_REGION:
            raise ValueError(
                f"SUPABASE_REGION must be '{REQUIRED_PRODUCTION_REGION}' when production data "
                "boundary is active."
            )
        normalized_db = settings.database_url.strip().lower()
        if normalized_db.startswith("sqlite") or not normalized_db.startswith(
            ("postgresql://", "postgres://", "postgresql+psycopg://")
        ):
            raise ValueError(
                "DATABASE_URL must be a PostgreSQL connection URL in production; "
                "SQLite fallback is prohibited."
            )
        if is_production:
            parsed_db = urlparse(settings.database_url.strip())
            db_user = (parsed_db.username or "").strip().lower()
            if db_user in PROHIBITED_PRODUCTION_DB_USERS:
                raise ValueError(
                    f"Privileged database role '{db_user}' is prohibited in production runtime "
                    "DATABASE_URL."
                )
        if settings.storage_backend != "supabase":
            raise ValueError(
                "STORAGE_BACKEND must be 'supabase' when production data boundary is active; "
                "local filesystem fallback is prohibited."
            )
        if not settings.supabase_project_ref:
            raise ValueError(
                "SUPABASE_PROJECT_REF is required when production data boundary is active."
            )
        if not settings.supabase_url:
            raise ValueError("SUPABASE_URL is required when production data boundary is active.")
        parsed_supa = urlparse(settings.supabase_url.strip())
        if parsed_supa.scheme != "https" or not parsed_supa.netloc:
            raise ValueError("SUPABASE_URL must be a valid https:// URL in production.")
        if settings.supabase_project_ref not in parsed_supa.netloc:
            raise ValueError("SUPABASE_URL host must match the configured SUPABASE_PROJECT_REF.")
        if not settings.supabase_storage_bucket:
            raise ValueError(
                "SUPABASE_STORAGE_BUCKET is required when production data boundary is active."
            )
        if not settings.supabase_service_storage_key:
            raise ValueError(
                "SUPABASE_SERVICE_STORAGE_KEY is required when production data boundary is active."
            )

    if settings.production_extraction_enabled:
        if settings.extraction_provider.strip().lower() == "mock":
            raise ValueError(
                "EXTRACTION_PROVIDER cannot be 'mock' when PRODUCTION_EXTRACTION_ENABLED is true."
            )
        if settings.aws_region != REQUIRED_PRODUCTION_REGION:
            raise ValueError(
                f"AWS_REGION must be '{REQUIRED_PRODUCTION_REGION}' when "
                "PRODUCTION_EXTRACTION_ENABLED is true."
            )
        if settings.bedrock_model_id.strip() != REQUIRED_BEDROCK_MODEL_ID:
            raise ValueError(
                f"BEDROCK_MODEL_ID must be '{REQUIRED_BEDROCK_MODEL_ID}' when "
                "PRODUCTION_EXTRACTION_ENABLED is true; cross-region inference profiles and "
                "alternate models are prohibited."
            )
        if not settings.aws_kms_key_arn:
            raise ValueError(
                "AWS_KMS_KEY_ARN is required when PRODUCTION_EXTRACTION_ENABLED is true."
            )
        if not is_valid_aws_arn(
            settings.aws_kms_key_arn,
            service="kms",
            region=REQUIRED_PRODUCTION_REGION,
            resource_prefix="key/",
        ):
            raise ValueError(
                f"AWS_KMS_KEY_ARN must reference a key in '{REQUIRED_PRODUCTION_REGION}'."
            )
        if not settings.aws_textract_staging_bucket:
            raise ValueError(
                "AWS_TEXTRACT_STAGING_BUCKET is required when "
                "PRODUCTION_EXTRACTION_ENABLED is true."
            )
        if settings.aws_textract_sns_topic_arn and not is_valid_aws_arn(
            settings.aws_textract_sns_topic_arn,
            service="sns",
            region=REQUIRED_PRODUCTION_REGION,
        ):
            raise ValueError(
                "AWS_TEXTRACT_SNS_TOPIC_ARN must reference a topic in "
                f"'{REQUIRED_PRODUCTION_REGION}'."
            )
        if settings.aws_textract_sqs_queue_arn and not is_valid_aws_arn(
            settings.aws_textract_sqs_queue_arn,
            service="sqs",
            region=REQUIRED_PRODUCTION_REGION,
        ):
            raise ValueError(
                "AWS_TEXTRACT_SQS_QUEUE_ARN must reference a queue in "
                f"'{REQUIRED_PRODUCTION_REGION}'."
            )
        if settings.aws_textract_role_arn and not is_valid_aws_arn(
            settings.aws_textract_role_arn,
            service="iam",
            region=None,
            resource_prefix="role/",
        ):
            raise ValueError(
                "AWS_TEXTRACT_ROLE_ARN must be a valid IAM role ARN (arn:aws:iam::<account>:role/...)."
            )
        if settings.extraction_provider.strip().lower() == "production":
            if not settings.aws_textract_output_bucket:
                raise ValueError(
                    "AWS_TEXTRACT_OUTPUT_BUCKET is required when "
                    "EXTRACTION_PROVIDER is 'production'."
                )
            if not settings.aws_textract_sns_topic_arn:
                raise ValueError(
                    "AWS_TEXTRACT_SNS_TOPIC_ARN is required when "
                    "EXTRACTION_PROVIDER is 'production'."
                )
            if not settings.aws_textract_sqs_queue_arn:
                raise ValueError(
                    "AWS_TEXTRACT_SQS_QUEUE_ARN is required when "
                    "EXTRACTION_PROVIDER is 'production'."
                )
            if not settings.aws_textract_role_arn:
                raise ValueError(
                    "AWS_TEXTRACT_ROLE_ARN is required when EXTRACTION_PROVIDER is 'production'."
                )
        if not settings.bedrock_zdr_verified:
            raise ValueError(
                "BEDROCK_ZDR_VERIFIED must be true when PRODUCTION_EXTRACTION_ENABLED is true."
            )


# decorator to indicate a cached function
@lru_cache
def get_settings() -> Settings:
    return Settings()
