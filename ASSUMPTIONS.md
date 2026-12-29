# Assumptions

## Telegram Ingestion (`add-telegram-ingestion`)

- **Stdlib HTTP client for Telegram Bot API**: `apps/api/pyproject.toml` does not include `httpx` in runtime dependencies (only `httpx2` in dev). `HttpTelegramBotClient` uses Python's standard-library `urllib.request` behind the `TelegramBotClient` protocol so no new runtime dependency or lockfile change is required.
- **Route-level fail-closed configuration**: When `TELEGRAM_INGESTION_ENABLED` is `false`, or when `TELEGRAM_INGESTION_ENABLED=true` without both `TELEGRAM_BOT_TOKEN` and `TELEGRAM_WEBHOOK_SECRET`, all Telegram linking and webhook routes fail closed with `503 Service Unavailable` rather than crashing non-Telegram app startup.
- **Soft-revoked account links**: `telegram_account_links` uses a nullable `revoked_at` column with partial unique indexes (`WHERE revoked_at IS NULL`) on both `account_id` and `telegram_user_id`. This enforces one active link per account and one account per Telegram user while preserving revoke history and allowing re-linking after an unlink.
- **Media-group finalization trigger**: Telegram `media_group_id` photos are staged in `telegram_media_group_parts` ordered by `message_id` and finalized into a single atomic logical document via `finalize_telegram_media_group` / `flush_ready_telegram_media_groups` (also invoked during `apps/api/app/worker.py` `run_once()`).
