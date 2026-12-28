## Why

Most medical reports in India arrive on messaging apps rather than through a desktop browser. Requiring caregivers to download files and manually upload them through `apps/web` adds friction that causes families to abandon their health vault. Telegram offers a low-friction, webhook-based bot channel that lets an authenticated account manager forward PDFs, photos, and multi-photo albums straight into the existing staged ingestion, extraction, and patient-assignment pipeline.

## What Changes

- Add an account-linking flow where an authenticated account manager generates a short-lived, single-use link code in `apps/web` and sends it to the application's Telegram bot to bind one Telegram user identity to their application account.
- Allow the account manager to view linked Telegram status and unlink it at any time, immediately revoking future intake from that Telegram identity.
- Authenticate Telegram webhook deliveries with a server-configured secret token and enforce idempotent handling of duplicate or replayed updates.
- Accept forwarded or sent PDFs, single JPEG/PNG photos, and Telegram media groups (ordered multi-photo albums) from a linked Telegram user, download them privately via the Telegram Bot API into the existing staged ingestion boundary, and stamp an immutable `telegram` source channel.
- Enforce the same logical-document limits (15,000,000-byte total, 20 parts, 10,000,000-byte image, 10,000-pixel image dimension, content-sniffed PDF/JPEG/PNG) and reject unsupported files with a safe, content-free reply.
- Route completed Telegram ingestions into the existing extraction and account-local exact patient-matching pipeline so reports appear in Feed (or `needs_assignment` when unmatched/ambiguous) without bypassing any review or trust boundary.
- Send only safe, non-PHI receipt and error acknowledgements back to Telegram (never echo medical text, extracted values, diagnoses, or patient names in bot replies).

Explicit non-goals for this change:

- WhatsApp or email ingestion; both remain deferred on the post-V1 roadmap.
- Conversational medical Q&A, Chat, or extraction review inside Telegram; Telegram is an intake-only channel in this change.
- Group-chat ingestion or unlinked/delegated family-member Telegram senders; only the account manager's linked one-to-one chat is accepted.
- Public file links, storing Telegram bot tokens in client code, or bypassing the existing review and trust boundaries.

This change affects medical-data privacy, authentication boundaries, and intake provenance. It preserves owner isolation, private storage, and `ap-south-1` Mumbai data residency for stored documents while documenting that Telegram's own transport operates outside Mumbai before receipt.

## Capabilities

### New Capabilities

- `telegram-ingestion`: Account-linked Telegram bot intake for PDFs, photos, and ordered photo albums with authenticated webhooks, replay protection, and non-PHI replies.

### Modified Capabilities

None. This change reuses the staged logical-document ingestion, extraction, assignment, Feed, and deletion contracts defined by `define-first-release-family-health-experience` and `adopt-supabase-data-boundary`.

## Impact

Affected areas include Telegram link persistence and migrations, webhook verification and replay tracking, Telegram Bot API media download and media-group assembly, immutable `telegram` source-channel support, non-PHI bot acknowledgements, `apps/web` Profile settings for linking/unlinking Telegram, and automated authorization, replay, limit, and isolation tests.
