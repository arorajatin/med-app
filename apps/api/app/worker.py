import sys

from app.ai.mock_provider import MockExtractor
from app.config import get_settings
from app.database import configure_database, get_db, require_current_database_schema
from app.document_inputs import MAX_DOCUMENT_BYTES
from app.models import ExtractionJob
from app.services.abha import purge_expired_abha_keys
from app.services.extraction import run_extraction_job
from app.services.telegram import (
    HttpTelegramBotClient,
    flush_ready_telegram_media_groups,
    is_telegram_configured,
)
from app.storage import LocalPrivateStorage


def run_once() -> int:
    settings = get_settings()
    configure_database(settings.database_url)
    if settings.environment != "test":
        require_current_database_schema()

    db = next(get_db())
    try:
        storage = LocalPrivateStorage(settings)
        extractor = MockExtractor()
        processed = 0
        purge_expired_abha_keys(db)
        if is_telegram_configured(settings) and settings.telegram_bot_token:
            client = HttpTelegramBotClient(
                bot_token=settings.telegram_bot_token,
                max_download_bytes=min(settings.max_upload_bytes, MAX_DOCUMENT_BYTES),
            )
            processed += len(
                flush_ready_telegram_media_groups(
                    db,
                    settings=settings,
                    storage=storage,
                    extractor=extractor,
                    client=client,
                )
            )
        job = db.query(ExtractionJob).filter(ExtractionJob.status == "queued").first()
        if job is None:
            return processed
        run_extraction_job(db, job_id=job.id, storage=storage, extractor=extractor)
        return processed + 1
    finally:
        db.close()


def main() -> None:
    command = sys.argv[1] if len(sys.argv) > 1 else "once"
    if command != "once":
        raise SystemExit("Usage: python -m app.worker once")
    processed = run_once()
    print(f"processed_jobs={processed}")


if __name__ == "__main__":
    main()
