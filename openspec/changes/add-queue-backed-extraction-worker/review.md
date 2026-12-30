# Review Checkpoint

Status: Application implementation and code review complete (live AWS `ap-south-1` provisioning deferred per `ASSUMPTIONS.md`)
Updated: 2026-12-30
Reviewer: Gemini Neon High (all Critical, Important, and Minor findings resolved and verified)
Baseline commit: a27f0d2

## Reviewed Scope

- Implemented persistence models and single-baseline migration (`apps/api/app/models.py`, `apps/api/migrations/versions/20260721_0001_initial_schema.py`) for `ExtractionJob` generations/manifest/retry fields with partial unique active-generation index, `ExtractionAttempt` lease/Textract wait/retry-delay fields, `ExtractionOutboxEvent`, `ExtractionCallbackEvent`, `ExtractionJobTombstone`, and PostgreSQL RLS policies for all new tables.
- Implemented fail-closed production configuration validation in `apps/api/app/config.py` and `.env.example` prohibiting `in_memory` queue dispatch, inline extraction, and non-`ap-south-1` SQS queue URLs in production.
- Implemented `apps/api/app/services/queue_worker.py` covering non-PHI message serialization and telemetry, `InMemoryQueueDispatcher` (blocked in production) + `SqsQueueDispatcher` (lazy `boto3`, `ap-south-1`), immutable manifest validation & transactional outbox, 10-minute lost-dispatch reconciliation, 5-minute renewable phase leases & expired-lease recovery, exact 3-attempt retry policy with persisted jitter (30s/120s bases, `[0.8, 1.2]` factor), async Textract claim-free waiting + validated callbacks + 30-min warning & 60-min timeout reconciliation, explicit linked successor job generation & atomic supersession, and synchronous deletion cancellation + 30d/90d retention purges wired into `drive.py` and `worker.py`.
- Added automated test suite in `apps/api/tests/test_queue_backed_worker.py` and regional operations runbook in `infra/aws/queue_worker.md`.

## Dependencies

- `define-first-release-family-health-experience` must supply authenticated web-upload logical-document/source-part identity, account ownership, report-deletion lifecycle, and observation/review supersession behavior.
- `add-production-extraction-provider` must supply the native-text quality gate, Textract/Bedrock adapter phases, source-reference validation, safe provider errors, ZDR preflight, and normalized result contract.
- `adopt-supabase-data-boundary` must supply the Mumbai Postgres/private-storage boundary, RLS, stable ingestion object keys, and restricted raw-output storage.
- AWS infrastructure and policy work must provide the Mumbai SQS/SNS/KMS/S3/worker resources and Textract service role described by this change before production dispatch can be enabled.

## Resume From

- Provision live AWS `ap-south-1` SQS/SNS/KMS/CloudWatch alarms (tasks 1.3 and 4.7) before enabling `EXTRACTION_QUEUE_BACKEND=sqs` and `PRODUCTION_EXTRACTION_ENABLED=true` in production.

## Tests Run

| Date | Command | Result | Notes |
| --- | --- | --- | --- |
| 2026-08-01 | `git diff --check -- openspec/changes/add-queue-backed-extraction-worker` | Pass | No whitespace errors in revised planning artifacts. |
| 2026-08-01 | `npx --yes @fission-ai/openspec@latest validate add-queue-backed-extraction-worker --strict` | Pass | The queue-worker change is valid. |
| 2026-08-01 | `npx --yes @fission-ai/openspec@latest validate --all --strict` | Pass | All 11 current specs and changes passed; 0 failed. |
| 2026-08-10 | `npx --yes @fission-ai/openspec@1.6.0 validate add-queue-backed-extraction-worker --strict` | Pass | The final web-only queue-worker change is valid. |
| 2026-08-10 | `npx --yes @fission-ai/openspec@1.6.0 validate --all --strict` | Pass | All 11 current specs and changes passed; 0 failed. |
| 2026-12-29 | `.venv/bin/ruff check` + `.venv/bin/mypy` (8 modified modules) | Pass | 0 lint errors, 0 mypy errors across 8 source files. |
| 2026-12-29 | `.venv/bin/pytest tests/test_queue_backed_worker.py tests/test_database_migrations.py tests/test_drive_and_report_management.py tests/test_production_extraction_provider.py tests/test_supabase_data_boundary.py tests/test_backend_flow.py tests/test_api_contract.py -q` | Pass | 135 passed, 0 failed (includes 24 queue-worker tests covering all review findings). |
| 2026-12-29 | `npx --yes @fission-ai/openspec@1.6.0 validate --all --strict` | Pass | All 13 specs and changes passed; 0 failed. |

## Open Findings

- Addressed all Critical, Important, and Minor findings from Gemini Neon High review (live upload/retry/worker wiring, atomic conditional SQL lease/claim guards with `with_for_update()`, due-time `available_at` + `provider_message_id` outbox dispatch, stranded `textract_collecting` continuation reconciliation, PostgreSQL `FORCE RLS` `app_private` worker discovery/purge functions, unique-constraint race handling, `textract_submitting` pre-check & provider-error guard, manifest re-verification on claim, telemetry value validation, and 30-day `ExtractionCallbackEvent` purge).
- Live AWS `ap-south-1` provisioning (tasks 1.3 and 4.7: real SQS dispatch/DLQ/callback queues, SNS topic, KMS policies, and CloudWatch alarms) is deferred to cloud account setup and recorded in `ASSUMPTIONS.md` and `infra/aws/queue_worker.md`.
- Task 4.10 is complete for the local implementation and verification scope.

## Session History

- 2026-08-01: Reconciled the planning artifacts with the approved V1 ingestion/extraction plan, recorded cross-change dependencies, passed strict change/all OpenSpec validation, and left the change ready to begin implementation from task 1.1.
- 2026-08-10: Restricted dispatch to authenticated web uploads, retained report-deletion cancellation, separated public retry status from internal scheduling, and passed strict validation.
