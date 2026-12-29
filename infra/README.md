# Infrastructure & Private Data Boundary Runbook

This directory holds versioned Supabase and AWS infrastructure definitions and operational runbooks for the India-resident (`ap-south-1`, Mumbai) private medical data boundary.

## Directory Layout

- [supabase/rls_and_storage.sql](supabase/rls_and_storage.sql): Non-`BYPASSRLS` PostgreSQL workload roles (`app_authenticated`, `app_extraction_worker`, `app_cleanup_worker`), private Storage bucket definition (`private-medical-records`, `public = false`), direct-to-storage client denial policies, and account-scoped storage policies.
- [aws/extraction_boundary.md](aws/extraction_boundary.md): AWS `ap-south-1` customer-KMS-encrypted Textract staging bucket, 24-hour S3 lifecycle backstop, SNS/SQS non-PHI payload rules, and Bedrock ZDR gate.

## Roles & Credential Scope

- **Normal API traffic**: Connects with a non-privileged login and switches via `SET LOCAL ROLE app_authenticated` after JWT verification, setting transaction-local `request.jwt.claim.sub`, `request.jwt.claim.role`, and `app.account_id`. Connection pool reset clears role and claims (`RESET ROLE`).
- **Extraction & cleanup workers**: Use `app_extraction_worker` and `app_cleanup_worker` (`NOBYPASSRLS`). Account context is derived solely from persisted work IDs via locked-down `SECURITY DEFINER` functions (`app_private.set_extraction_worker_context`, `app_private.set_cleanup_worker_context`).
- **Migrations & audited break-glass**: Database-owner and Supabase `service_role` credentials are strictly prohibited from normal API and worker runtime configs. They are reserved for Alembic migrations (`uv run alembic upgrade head`), initial provisioning, and audited break-glass administration.

## Rollout Capability Gates

1. **Base Data Boundary (`SUPABASE_DATA_BOUNDARY_ENABLED=true` or `ENVIRONMENT=production`)**:
   - Required before enabling: Alembic schema at head (`20260721_0001`), Mumbai `ap-south-1` Supabase project attestation (`SUPABASE_REGION=ap-south-1`, `SUPABASE_PROJECT_REF`, `SUPABASE_URL`), PostgreSQL `DATABASE_URL` (SQLite prohibited), `STORAGE_BACKEND=supabase` (local filesystem prohibited), `SUPABASE_SIGNED_URL_TTL_SECONDS <= 60`, two-account RLS & storage isolation verification, and backup/restore + deletion reconciliation drill.
2. **Production Extraction (`PRODUCTION_EXTRACTION_ENABLED=true`)**:
   - Requires all base boundary gates plus `AWS_REGION=ap-south-1`, `AWS_KMS_KEY_ARN`, `AWS_TEXTRACT_STAGING_BUCKET`, and `BEDROCK_ZDR_VERIFIED=true`.

## Backup, Restore, Retention, and Rollback

- **Retention**: Report deletion atomically tombstones the ingestion, cancels active work, and persists a `DeletionCleanupJob` for idempotent object/derivative purge. Safe non-PHI failure envelopes (`safe_failure_envelopes`) expire automatically after 30 days via `purge_expired_failure_envelopes()` in `app.worker`.
- **Backup/Restore**: Enable Supabase PITR in `ap-south-1`. Before enabling the base boundary, restore a disposable snapshot into a staging Mumbai project and verify row counts, RLS policies, and tombstoned reports remain inaccessible.
- **Rollback**: Disabling new upload/extraction entry points must preserve the Mumbai Supabase Postgres/Storage boundary, RLS policies, tombstones, and in-progress `DeletionCleanupJob` retries. Never fall back to SQLite or local files once production data exists.
