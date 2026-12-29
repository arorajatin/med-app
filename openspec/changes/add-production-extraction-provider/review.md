# Review Checkpoint

Status: Implementation complete (local verification passed; live AWS provisioning & ZDR sign-off deferred)
Updated: 2026-12-29
Reviewer: Gemini Neon High (implementation review)
Baseline commit: 66e8382799534ed3acc8c0f87eae210f417a8d57

## Reviewed Scope

- Planning artifacts now select the V1 production pipeline: `pdfplumber`, Amazon Textract, and Bedrock Mistral Large 3 in `ap-south-1`.
- The specification now fixes authenticated `direct_file`/`camera` logical-document limits and routing, four extraction trust classes, literal source-cited documented-condition output, mandatory source references, exact account-local matching, atomic attempts, ZDR and retention controls, and rollout quality gates.
- Condition candidates require the condition's own cited source text, never derive from medication/lab/symptom associations, and remain pending for `confirm`, `edit`, or `ignore` under the first-release review contract.
- Implementation completed across `apps/api/app/config.py`, `apps/api/app/api/deps.py`, `apps/api/app/ai/native_pdf_gate.py`, `apps/api/app/ai/production_provider.py`, `apps/api/app/ai/condition_safety.py`, `apps/api/app/services/extraction.py`, `.env.example`, `ASSUMPTIONS.md`, `apps/api/tests/fixtures/evaluation_corpus.json`, and `apps/api/tests/test_production_extraction_provider.py`.

## Resume From

- Provision live Mumbai (`ap-south-1`) AWS resources (KMS key, private Textract staging & `OutputConfig` S3 buckets with 24-hour lifecycle backstop, SNS topic, SQS queue, and Textract IAM publish role `AWS_TEXTRACT_ROLE_ARN`).
- Apply IAM/SCP policy locking Bedrock invocations to `ap-south-1`, `mistral.mistral-large-3-675b-instruct`, and `data_retention_mode: none`, and record formal ZDR/privacy sign-off (`BEDROCK_ZDR_VERIFIED=true`).
- Run live Mumbai smoke & corpus verification before enabling `PRODUCTION_EXTRACTION_ENABLED=true` and `EXTRACTION_PROVIDER=production`.

## Tests Run

| Date | Command | Result | Notes |
| --- | --- | --- | --- |
| 2026-08-01 | `git diff --check -- openspec/changes/add-production-extraction-provider` | Pass | No whitespace errors. |
| 2026-08-01 | `npx --yes @fission-ai/openspec@1.6.0 validate --all --strict` | Pass | All 11 current specs and changes passed; 0 failed after cross-change reconciliation. |
| 2026-08-10 | `npx --yes @fission-ai/openspec@1.6.0 validate add-production-extraction-provider --strict` | Pass | The final web-only, literal-condition provider change is valid. |
| 2026-08-10 | `npx --yes @fission-ai/openspec@1.6.0 validate --all --strict` | Pass | All 11 current specs and changes passed; 0 failed. |
| 2026-12-29 | `uv run ruff format --check && uv run ruff check && uv run mypy` | Pass | 0 formatting, lint, or type errors across all 7 modified/added app modules and 2 test files. |
| 2026-12-29 | `uv run pytest tests/test_production_extraction_provider.py tests/test_condition_safety.py tests/test_normalized_extraction.py tests/test_supabase_data_boundary.py tests/test_backend_flow.py` | Pass | 166 passed (51 production extraction, 19 condition safety, 51 normalized extraction, 29 Supabase boundary, 16 backend flow). |
| 2026-12-29 | `npx --yes @fission-ai/openspec@1.6.0 validate --all --strict` | Pass | 13 passed, 0 failed. |

## Open Findings

- None in application code. All 15 Gemini Neon High review findings (dedicated `aws_textract_role_arn`, Textract `OutputConfig` prefix cleanup, blank-page preservation in Textract layout, fail-closed web-upload `source_channel` & `authorization_basis` checks, failed-attempt routing/provenance preservation, `MockExtractor` allowlist to `local`/`test`, bounded Textract polling & rejecting `PARTIAL_SUCCESS`, exact-type check for `ProductionExtractor`, image format + `picture.load()` verification, strict 6-segment ARN validation, preserving `extraction_state == "ready"` on failed retry, post-pipeline failed telemetry, strict Bedrock JSON schema parsing & `output_schema`, expanded transient AWS error classification, `provider_output_persisted=True`, and `/webhooks/*` auth test) are resolved and regression-tested.
- Production enablement remains disabled (`PRODUCTION_EXTRACTION_ENABLED=false`) until live Mumbai AWS provisioning, IAM/SCP ZDR enforcement, and privacy/RLS sign-off are completed (tracked in `ASSUMPTIONS.md`).

## Session History

- 2026-08-01: Reconciled the extraction-provider planning artifacts with the approved V1 ingestion and extraction plan; implementation remains pending.
- 2026-08-01: Completed cross-change reconciliation and strict all-change validation.
- 2026-08-10: Reconciled authenticated web ingress, literal documented conditions, canonical retries, and the `apps/api/app/ai/` implementation path; strict validation passed.
- 2026-12-29: Implemented the production extraction provider, all-pages `pdfplumber` native-text gate, inverted validation gate, content-free telemetry, and de-identified evaluation corpus; resolved all 15 Gemini Neon High review findings and verified with ruff, mypy, 166 passing pytest tests, and strict OpenSpec validation.
