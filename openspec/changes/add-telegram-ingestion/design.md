## Context

The first-release ingestion pipeline accepts authenticated `direct_file` and `camera` uploads from `apps/web`, validates content and limits, stores private ordered parts under stable account/ingestion keys, runs extraction, and resolves patient assignment via account-local exact name/alias matching.

Caregivers frequently receive lab reports and prescriptions on mobile messaging apps. Adding Telegram as the first messaging intake channel reduces upload friction while keeping WhatsApp and email deferred until their provider, approval, and residency requirements are separately designed.

## Goals / Non-Goals

**Goals:**

- Bind one Telegram user identity to an authenticated application account through an explicit, revocable link code initiated from `apps/web`.
- Verify webhook authenticity and deduplicate Telegram `update_id` deliveries so retries never create duplicate ingestions.
- Assemble single files, single photos, and Telegram `media_group_id` multi-photo albums into one immutable logical document stamped with source channel `telegram`.
- Reuse existing MIME sniffing, size/page/dimension limits, private storage, extraction dispatch, exact patient matching, Feed visibility, and cascading deletion.
- Keep Telegram replies strictly free of medical content (non-PHI acknowledgements only).

**Non-Goals:**

- Accepting messages from Telegram group chats, channels, or unlinked users.
- Allowing family members without their own account to link separate Telegram accounts (deferred until delegated family-member access).
- Answering medical questions, displaying extracted results, or performing review inside Telegram.
- Replacing or modifying the web upload routes or bypassing Mumbai storage once receipt completes.

## Decisions

### Link Telegram accounts with short-lived, single-use codes

An authenticated account manager requests a link code from `apps/api` (via `apps/web` Profile settings). The server stores a salted hash of the code with a 10-minute expiry and single-use flag. The user sends `/start <code>` to the bot in a private chat. On match, the server persists the `telegram_user_id` and `telegram_chat_id` bound to the `account_id`, marks the code consumed, and rejects reuse. Only one active Telegram link per account and one account per `telegram_user_id` are allowed. Unlinking revokes the binding immediately.

### Authenticate webhooks and deduplicate updates

Webhook requests must carry the configured `X-Telegram-Bot-Api-Secret-Token` header verified with constant-time comparison. Missing or invalid tokens fail closed with 401/403 before touching application state. Every processed `update_id` is recorded idempotently so Telegram retries do not create duplicate ingestions or duplicate jobs.

### Assemble media groups before finalizing a logical document

Telegram delivers multi-photo albums as separate webhook updates sharing a `media_group_id`. The service stages each photo in order under a pending Telegram intake batch and finalizes one logical document once the short batching window closes (or immediately for single PDFs/photos). Every part is fetched from Telegram's Bot API using the server-side bot token, content-sniffed, checked against the 15 MB / 20-part / 10 MB-image / 10,000-pixel ceilings, and written to private storage under `accounts/{account_id}/ingestions/{ingestion_id}/parts/{part_id}/{object_id}` with immutable channel `telegram`.

### Route through existing assignment and keep replies non-PHI

Telegram intake has no provisional profile selection unless the user explicitly sends a later supported command; extraction resolves the owned profile through exact name/alias matching, or places the report in `needs_assignment` in All Family Feed. Bot replies confirm only safe operational status (for example: "Report received. Open the app to view or assign it." or a generic unsupported-file/limit error) and never include filenames with clinical text, patient names, or extracted values.

### Migration and rollback

Add `telegram_account_links`, `telegram_link_codes`, and `telegram_webhook_updates` tables (and allow `telegram` in `IngestionSource.channel`) in the sole undeployed baseline `20260721_0001` before first deployment, or as an additive forward migration after first deployment. Keep Telegram intake behind an explicit feature flag (`TELEGRAM_INGESTION_ENABLED=false` by default) so disabling the flag halts webhook intake without affecting existing stored reports or web uploads.
