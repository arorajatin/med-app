## 1. Persistence, Configuration, and Linking

- [ ] 1.1 Add validated configuration and fail-closed startup/route checks for `TELEGRAM_INGESTION_ENABLED`, bot token, and webhook secret token.
- [ ] 1.2 Add migration-backed `telegram_account_links`, `telegram_link_codes`, and `telegram_webhook_updates` tables with account-ownership constraints, uniqueness rules, and `telegram` support in `IngestionSource.channel`.
- [ ] 1.3 Implement authenticated API routes to generate short-lived single-use link codes, inspect link status, and revoke an active Telegram link.

## 2. Webhook Receipt and Media Assembly

- [ ] 2.1 Implement constant-time secret-token webhook authentication, private-chat-only enforcement, and idempotent `update_id` deduplication.
- [ ] 2.2 Implement `/start <code>` link-code verification and binding with safe non-PHI replies.
- [ ] 2.3 Implement private Telegram Bot API file download, content sniffing, and full logical-document limit validation (15 MB, 20 parts, 10 MB image, 10,000 px).
- [ ] 2.4 Implement ordered `media_group_id` album assembly into one atomic logical document with immutable `telegram` provenance, extraction job dispatch, and partial-upload cleanup.
- [ ] 2.5 Ensure all bot acknowledgements, error messages, and logs remain strictly non-PHI and never expose private URLs or storage keys.

## 3. Web Client and Verification

- [ ] 3.1 Add Telegram link/unlink controls and instructions to `apps/web` Profile settings and show `telegram` as a source channel in Feed and report detail.
- [ ] 3.2 Regenerate `contracts/openapi.json` and `contracts/api.ts` and verify contract drift checks pass.
- [ ] 3.3 Add automated tests for linking, expiry/reuse, unlinking, unlinked/group rejection, invalid webhook secret, duplicate `update_id`, single PDF/photo, ordered album assembly, limit/corrupt rejection, non-PHI replies, and two-account isolation.
- [ ] 3.4 Run backend/web test suites and `npx --yes @fission-ai/openspec@1.6.0 validate --all --strict`.
- [ ] 3.5 Complete implementation review and finalize `review.md` with the reviewed commit, executed evidence, findings, and exact resume state.
