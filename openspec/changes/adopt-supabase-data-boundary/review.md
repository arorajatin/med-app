# Review Checkpoint

Status: Application implementation and code review complete (live cloud provisioning deferred per `ASSUMPTIONS.md`)
Updated: 2026-12-30
Reviewer: Gemini Neon High (all Critical, Important, and Minor findings resolved and verified)
Baseline commit: 0276234

## Reviewed Scope

- **Mumbai production boundary & fail-closed configuration** (`apps/api/app/config.py`, `apps/api/app/main.py`, `apps/api/app/api/deps.py`, `apps/api/app/worker.py`, `.env.example`):
  - Enforced fail-closed checks rejecting `dev_auth_enabled=True` in production, privileged DB usernames (`postgres`, `supabase_admin`, `service_role`, `rdsadmin`) in production `DATABASE_URL`, missing/non-`ap-south-1` Supabase region, SQLite fallback, local filesystem fallback (including when `production_extraction_enabled=True`), non-`https://` or project-ref-mismatched `SUPABASE_URL`, missing `SUPABASE_SERVICE_STORAGE_KEY`, TTL > 60s, `extraction_provider == "mock"` when `production_extraction_enabled=True`, and non-`ap-south-1` `AWS_KMS_KEY_ARN` or unverified `BEDROCK_ZDR_VERIFIED`.
  - Replaced hardcoded `MockExtractor()` in `worker.py` with `build_extractor(settings)` and `claim_next_extraction_job_id(db)`.
- **Request & worker RLS session context and pool hygiene** (`apps/api/app/services/rls.py`, `apps/api/app/database.py`, `apps/api/app/api/routes.py`, `apps/api/app/services/drive.py`, `apps/api/app/services/extraction.py`, `apps/api/app/services/retention.py`):
  - `apply_request_rls_context` sets verified transaction-local `request.jwt.claim.sub`/`role` + `SET LOCAL ROLE app_authenticated` (never a user-writable `app.account_id`) and attaches a session `after_begin` hook so multi-commit requests keep RLS active.
  - `delete_ingestion` runs immediate cleanup under the caller's already-authorized request context (`apply_worker_rls=False`); background `process_deletion_cleanup_jobs` and `run_extraction_job(..., use_worker_rls=True)` use `app_cleanup_worker` / `app_extraction_worker` and `SECURITY DEFINER` work-discovery functions (`claim_next_extraction_job_id`, `claim_pending_cleanup_job_ids`).
  - `_on_pool_reset` skips `reset_state.terminate_only`, runs shared `RLS_RESET_STATEMENTS`, and commits when `not autocommit` so psycopg 3 connections never return `IDLE IN TRANSACTION`.
- **PostgreSQL RLS DDL & Storage policies** (`apps/api/migrations/versions/20260721_0001_initial_schema.py`, `infra/supabase/rls_and_storage.sql`):
  - Made `app_private.current_account_id()` `SECURITY DEFINER SET search_path = pg_catalog, public` reading `app_private.worker_account_id` for worker roles and `request.jwt.claim.sub` -> `public.auth_identities` for `app_authenticated`.
  - Added explicit `GRANT USAGE ON SCHEMA public` and task-appropriate table `GRANT`s, plus clean `downgrade()` ordering (drop tables before `DROP SCHEMA IF EXISTS app_private CASCADE`).
  - Replaced permissive `storage.objects` policies with `AS RESTRICTIVE` direct-client deny policies and restricted `app_authenticated` strictly to `.../parts/...` (raw extraction `.../attempts/...` is worker-only).
- **SafeFailureEnvelope wiring & storage safety** (`apps/api/app/models.py`, `apps/api/app/services/retention.py`, `apps/api/app/api/routes.py`, `apps/api/app/services/extraction.py`, `apps/api/app/storage.py`):
  - Wired `record_safe_failure_envelope(...)` on terminal upload failures in `_receive_ingestion` and terminal extraction failures in `run_extraction_job`, with `source_channel` allowlist (`direct_file`, `camera`, `telegram`, `abha`, or `None`) enforced in both Python and SQL `CheckConstraint`.
  - Added path-traversal resolution checks in `LocalPrivateStorage` and `https://` + same-origin verification for absolute signed URLs in `SupabasePrivateStorage`.

## Resume From

- Before enabling `SUPABASE_DATA_BOUNDARY_ENABLED=true` or `PRODUCTION_EXTRACTION_ENABLED=true` in a deployed environment, complete deferred live cloud tasks `1.1`, `3.2`, `4.4`, and the live disposable Supabase/AWS portion of `6.4` (details in `ASSUMPTIONS.md` and `infra/README.md`). Task `4.5` is now implemented and checked off via `add-production-extraction-provider` (`2bf5f8a`).

## Tests Run

| Date | Command | Result | Notes |
| --- | --- | --- | --- |
| 2026-12-29 | `../../.venv/bin/ruff format --check ...` | Pass | All touched Python files formatted cleanly. |
| 2026-12-29 | `../../.venv/bin/ruff check app/ tests/ migrations/` | Pass | 0 lint issues. |
| 2026-12-29 | `../../.venv/bin/mypy app/` | Pass | 0 issues across 36 source files. |
| 2026-12-29 | `../../.venv/bin/pytest tests/test_supabase_data_boundary.py tests/test_database_migrations.py tests/test_drive_and_report_management.py tests/test_access_matrix.py tests/test_api_contract.py tests/test_abha_integration.py -q` | Pass | 85 passed. |
| 2026-12-29 | `npx --yes @fission-ai/openspec@1.6.0 validate --all --strict` | Pass | 13 passed, 0 failed. |

## Open Findings

- Live Supabase (`ap-south-1`) and AWS (`ap-south-1`) provisioning and live disposable integration runs remain deferred because this local environment has no cloud admin credentials (tracked explicitly in `tasks.md` and `ASSUMPTIONS.md`).
- Task `4.5` (immediate idempotent Textract staging deletion and orphan reconciliation) is now implemented and verified in `add-production-extraction-provider` (`2bf5f8a`).

## Session History

- 2026-08-01: Reconciled planning artifacts for the complete V1 data boundary.
- 2026-08-10: Removed email/SES connector storage from V1 and defined authenticated API-mediated uploads with direct-to-storage denial.
- 2026-09-09: Renamed added capability to `private-data-boundary`.
- 2026-12-29: Implemented local application boundary, fail-closed Mumbai config, RLS session/pool helpers, PostgreSQL Alembic RLS DDL, `PrivateStorage` + `SupabasePrivateStorage`, `DeletionCleanupJob` + `SafeFailureEnvelope` retention, `infra/` SQL/runbooks, and automated tests.
- 2026-12-29: Applied all Critical, Important, and Minor fixes from Gemini Neon High review (`AS RESTRICTIVE` storage policies, `SECURITY DEFINER` `current_account_id()`, explicit PostgreSQL `GRANT`s, clean downgrade ordering, `after_begin` RLS hook, pool reset `terminate_only` + `commit()`, `SafeFailureEnvelope` wiring & `source_channel` constraint, signed-URL origin check, local path-traversal guard, and stricter production config guards).
