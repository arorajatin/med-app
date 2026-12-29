import sys

from app.api.deps import build_extractor
from app.config import get_settings, validate_production_data_boundary
from app.database import configure_database, get_db, require_current_database_schema
from app.document_inputs import MAX_DOCUMENT_BYTES
from app.services.abha import purge_expired_abha_keys
from app.services.extraction import run_extraction_job
from app.services.queue_worker import (
    build_queue_dispatcher,
    dispatch_pending_outbox_events,
    purge_expired_queue_records,
    reconcile_lost_dispatches,
    reconcile_textract_waits,
    recover_expired_leases,
)
from app.services.retention import (
    process_deletion_cleanup_jobs,
    purge_expired_failure_envelopes,
)
from app.services.rls import claim_next_extraction_job_id
from app.services.telegram import (
    HttpTelegramBotClient,
    flush_ready_telegram_media_groups,
    is_telegram_configured,
)
from app.storage import build_storage


def run_once() -> int:
    settings = get_settings()
    validate_production_data_boundary(settings)
    configure_database(settings.database_url)
    if settings.environment != "test":
        require_current_database_schema()

    db = next(get_db())
    try:
        storage = build_storage(settings)
        extractor = build_extractor(settings)
        processed = 0
        purge_expired_abha_keys(db)
        purge_expired_failure_envelopes(db)
        purge_expired_queue_records(db)
        recover_expired_leases(db)
        reconcile_lost_dispatches(db)
        reconcile_textract_waits(db)
        dispatch_pending_outbox_events(db, dispatcher=build_queue_dispatcher(settings))
        processed += process_deletion_cleanup_jobs(db, storage=storage)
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
        job_id = claim_next_extraction_job_id(db)
        if job_id is None:
            return processed
        run_extraction_job(
            db,
            job_id=job_id,
            storage=storage,
            extractor=extractor,
            use_worker_rls=True,
        )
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
