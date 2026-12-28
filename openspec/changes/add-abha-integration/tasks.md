## 1. Configuration, Persistence, and Profile Linking

- [ ] 1.1 Add validated configuration and fail-closed startup/route checks for `ABHA_INTEGRATION_ENABLED`, `ABDM_ENV` (`sandbox`/`production`), gateway credentials, and key handling, prohibiting fake adapters in production.
- [ ] 1.2 Add migration-backed `profile_abha_links`, `abha_consent_requests`, `abha_sync_runs`, and `abha_external_documents` tables with account/profile ownership constraints and `abha` support in `IngestionSource.channel`.
- [ ] 1.3 Implement authenticated API routes to verify/link an ABHA address to an owned profile, view link and sync status, and unlink it.

## 2. ABDM HIU Consent Flow and Private Ingestion

- [ ] 2.1 Implement the ABDM HIU gateway adapter (plus a local/test fake adapter) for consent-request submission and health-information fetch requests.
- [ ] 2.2 Implement authenticated ABDM callback endpoints (`/on-init`, `/notify`, `/data-push`) that reject invalid signatures, unknown request IDs, and expired/revoked consents.
- [ ] 2.3 Implement server-side ephemeral key generation, payload decryption in `ap-south-1`, immediate private-key purge after transfer/expiry, and content/limit validation for FHIR bundles and embedded PDF/image attachments.
- [ ] 2.4 Store decrypted payloads privately under stable account/ingestion keys with immutable `abha` provenance, deduplicate by external document reference, and dispatch extraction/observation/review pipelines while preserving all V1 trust boundaries.
- [ ] 2.5 Ensure deleting an ABHA-pulled report cascades through local private storage and derived data cleanly without resurrecting content on later callbacks.

## 3. Web Client and Verification

- [ ] 3.1 Add per-profile ABHA link/unlink, sync trigger, and consent-status UI to `apps/web` Profile settings and show `abha` as a source channel in Feed and report detail.
- [ ] 3.2 Regenerate `contracts/openapi.json` and `contracts/api.ts` and verify contract drift checks pass.
- [ ] 3.3 Add automated tests for profile linking/unlinking, cross-account denial, consent approval/expiry/revocation, invalid callback authentication, decryption/limit failures, deduplicated incremental sync, V1 review-boundary enforcement, local deletion, and fail-closed configuration.
- [ ] 3.4 Run backend/web test suites and `npx --yes @fission-ai/openspec@1.6.0 validate --all --strict`.
- [ ] 3.5 Complete implementation review and finalize `review.md` with the reviewed commit, executed evidence, findings, and exact resume state.
