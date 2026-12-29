# Review Checkpoint

Status: Complete (ready to commit)
Updated: 2026-12-29
Reviewer: Gemini Neon (High)
Baseline commit: `4c00d34` (working tree ready for commit)

## Reviewed Scope

- Backend configuration (`apps/api/app/config.py`, `.env.example`), schema and baseline migration (`apps/api/app/models.py`, `apps/api/migrations/versions/20260721_0001_initial_schema.py`), Pydantic schemas (`apps/api/app/schemas.py`), ABDM HIU gateway client / Fidelius-compatible X25519+HKDF+AES-GCM crypto / consent & data-push service (`apps/api/app/services/abha.py`), Feed/Drive `abha` provenance and non-PHI deletion tombstones (`apps/api/app/services/feed.py`, `apps/api/app/services/drive.py`), worker expired-key purge (`apps/api/app/worker.py`), and routes/dependencies (`apps/api/app/api/routes.py`, `apps/api/app/api/deps.py`).
- OpenAPI and TypeScript contracts (`contracts/openapi.json`, `contracts/api.ts`).
- Web client ABHA API (`apps/web/src/api/abha.ts`), per-profile ABHA card (`apps/web/src/family/FamilySpace.tsx`), ReportDetail ABHA source label (`apps/web/src/feed/ReportDetail.tsx`), and web unit tests (`apps/web/src/family/FamilySpace.test.tsx`).
- Automated backend tests (`apps/api/tests/test_abha_integration.py`, `apps/api/tests/test_access_matrix.py`).

## Resume From

- All tasks (1.1–3.5) and all Gemini Neon (High) review findings are resolved and verified. Ready to commit.

## Tests Run

| Date | Command | Result | Notes |
| --- | --- | --- | --- |
| 2026-12-29 | `uv run --frozen --package med-app-backend ruff check apps/api/app apps/api/tests/test_abha_integration.py apps/api/tests/test_access_matrix.py apps/api/migrations/versions/20260721_0001_initial_schema.py` | Pass | 0 issues |
| 2026-12-29 | `uv run --frozen --package med-app-backend mypy apps/api/app` | Pass | 0 issues in 34 source files |
| 2026-12-29 | `uv run --frozen --package med-app-backend pytest apps/api/tests/test_abha_integration.py apps/api/tests/test_access_matrix.py apps/api/tests/test_api_contract.py apps/api/tests/test_database_migrations.py apps/api/tests/test_feed.py apps/api/tests/test_drive_and_report_management.py` | Pass | 90 passed (14 ABHA tests) |
| 2026-12-29 | `npm --prefix apps/web run typecheck && npm --prefix apps/web run lint && npm --prefix apps/web run test && npm --prefix apps/web run build && npm --prefix apps/web run contracts:check` | Pass | 16 test files, 123 tests passed; build and contract check green |
| 2026-12-29 | `npx --yes @fission-ai/openspec@1.6.0 validate --all --strict` | Pass | 13 passed, 0 failed |

## Open Findings

- None. All findings from the Gemini Neon (High) review were fixed and covered by regression tests:
  1. ABDM callback routes (`/on-init`, `/notify`, `/data-push`) parse raw `Request` JSON inside the handler after `require_abdm_callback_auth` succeeds, ensuring unauthenticated malformed payloads always return `401` before parsing/validation.
  2. Active ABHA address uniqueness (`uq_profile_abha_links_active_address`) and conflict checks are scoped to `(account_id, normalized_abha_address)` to eliminate cross-account enumeration and squatting.
  3. Ephemeral X25519 private keys are encrypted at rest with AES-256-GCM (`enc:v1:...`), purged immediately on transfer/failure/revoke/unlink, and swept on silent expiry via `purge_expired_abha_keys` (invoked by `worker.run_once()`, status/sync endpoints, and `on-init` expiry).
  4. `HttpAbdmGatewayClient` selects `X-CM-ID` (`abdm` vs `sbx`) from `abdm_env`, uses configured absolute `abdm_data_push_url`, and enforces `https://` in production.
  5. `/data-push` locks `AbhaSyncRun` (`with_for_update()`), rejects terminal states (`409`) without mutating them, and atomically claims/clears the ephemeral key before processing entries.
  6. `/notify` restricts `GRANTED` transitions to `requested`/`acknowledged`, clamps expiry to `consent.expires_at`, and purges keys on `REVOKED`/`EXPIRED`/`DENIED` without clobbering already-completed sync runs.
  7. Bounded `ciphertext_b64` and cumulative attachment size/part counts before decoding; rejected unsupported attachment `contentType` and empty/non-FHIR JSON objects.
  8. UTF-8 byte encoding before `hmac.compare_digest`, strict `X-ABDM-Signature` verification whenever provided, and case-insensitive `environment.strip().lower() == "production"` checks.
  9. Unique `abha_consent_requests.consent_request_id` and composite `(sync_run_id, account_id)` foreign key on `abha_external_documents`.
  10. Frontend `ProfileAbhaCard` uses per-action `pendingAction` state, semantic `<article>`, profile-scoped refresh `aria-label`, detailed `failed`/`partial`/`deduplicated` status reporting, and `autoComplete="off"` / `autoCapitalize="none"` / `spellCheck={false}`.
  11. Narrowed `IntegrityError` handling in `_process_data_push_entry` to confirm duplicate `AbhaExternalDocument` before reporting `"deduplicated"`.

## Session History

- 2026-12-29: Implemented tasks 1.1–3.4, completed Gemini Neon (High) code review, resolved all critical/important/minor findings, re-verified backend/web/contracts/OpenSpec suites, and closed task 3.5.
