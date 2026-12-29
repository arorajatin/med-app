# Queue-Backed Extraction Worker Runbook (`ap-south-1`)

All production extraction orchestration resources run exclusively in AWS `ap-south-1` (Mumbai) alongside the Mumbai Supabase PostgreSQL database. Production startup fails closed if `EXTRACTION_QUEUE_BACKEND=in_memory`, `EXTRACTION_RUN_INLINE=true`, or any queue/topic/KMS/bucket/region setting points outside `ap-south-1`.

## 1. Regional AWS Resources (`ap-south-1` Only)

| Resource | Environment Variable | Retention / Encryption |
| --- | --- | --- |
| Extraction Dispatch SQS Standard Queue | `AWS_EXTRACTION_SQS_QUEUE_URL` | 4-day message retention, 5-min visibility timeout, SSE-KMS (`AWS_KMS_KEY_ARN`) |
| Extraction Dispatch DLQ | `AWS_EXTRACTION_DLQ_URL` | 14-day retention, SSE-KMS (`AWS_KMS_KEY_ARN`) |
| Textract Completion SNS Topic | `AWS_TEXTRACT_SNS_TOPIC_ARN` | SSE-KMS (`AWS_KMS_KEY_ARN`); publish restricted to `AWS_TEXTRACT_ROLE_ARN` |
| Textract Callback SQS Queue + DLQ | `AWS_EXTRACTION_CALLBACK_SQS_QUEUE_URL` | 4-day queue / 14-day DLQ, SSE-KMS; accept messages only from `AWS_TEXTRACT_SNS_TOPIC_ARN` |
| Transient Textract Staging & Output Buckets | `AWS_TEXTRACT_STAGING_BUCKET`, `AWS_TEXTRACT_OUTPUT_BUCKET` | SSE-KMS, TLS-only, 24-hour S3 lifecycle backstop |

## 2. Deployment & Scaling

- Deploy stateless worker replicas, outbox dispatcher, callback consumer, and reconciler inside `ap-south-1`.
- Scale worker replicas based on `ApproximateAgeOfOldestMessage` and `ApproximateNumberOfMessagesVisible` on the dispatch queue.
- Each worker holds a 5-minute conditional database lease (`lease_expires_at`) renewed every 60 seconds alongside SQS visibility timeout.
- Asynchronous PDF Textract jobs enter claim-free `textract_waiting`; workers do not hold leases or slots while Textract executes.

## 3. CloudWatch Alerts (Non-PHI Aggregate Signals Only)

Configure CloudWatch alarms in `ap-south-1`:

1. **Outbox Backlog > 2 minutes**: Alert when the oldest `pending` row in `extraction_outbox_events` exceeds 120 seconds.
2. **Dispatch Queue Delay > 5 minutes**: Alert when `ApproximateAgeOfOldestMessage` on `AWS_EXTRACTION_SQS_QUEUE_URL` exceeds 300 seconds.
3. **Any DLQ Message**: Alert immediately when `ApproximateNumberOfMessagesVisible >= 1` on either `AWS_EXTRACTION_DLQ_URL` or the callback DLQ.
4. **Textract Wait > 30 minutes**: Alert when `textract_wait_warning_30m` telemetry count >= 1 (reconciler automatically resolves or times out at 60 minutes).
5. **Failure Rate >= 5% over 15 minutes**: Alert when terminal + retryable attempt failures are >= 5% of total attempts over a 15-minute window with >= 20 total attempts.

Dashboards and logs contain only opaque IDs (`job_id`, `attempt_id`), phase names, safe failure codes, durations, and aggregate counts — never document bytes, filenames, patient names, or raw provider payloads.

## 4. Pause, Drain, and DLQ Redrive (Without Inspecting PHI)

### Pause & Drain
1. Stop the outbox dispatcher and reconciler first so no new SQS messages are published.
2. Stop the callback consumer and worker replicas gracefully; wait up to 60 seconds for in-flight synchronous phases to commit.
3. Any interrupted synchronous phase automatically recovers after its 5-minute lease expires (`interrupted_claim`) once workers resume.

### DLQ Inspection & Redrive
- SQS and DLQ messages contain ONLY opaque control IDs (`event_id`, `job_id`, `attempt_id`, `ingestion_id`, `phase`, `generation`). Never inspect raw S3 objects or database PHI to triage a DLQ message.
- Query aggregate failure counts by `failure_code` from `safe_failure_envelopes` or structured logs.
- After fixing a regional dependency outage, redrive the DLQ back to the source `ap-south-1` queue using SQS StartMessageMoveTask. Conditional claiming and `extraction_job_tombstones` make redriving already-completed or deleted jobs completely harmless.

## 5. Deletion Cleanup & Retention

- Deleting a report synchronously cancels pending/dispatched `extraction_outbox_events`, active/waiting attempts, and jobs, and writes a 90-day non-PHI `extraction_job_tombstones` row.
- Periodic worker maintenance (`purge_expired_queue_records` + `purge_expired_failure_envelopes`) removes:
  - Delivered/cancelled `extraction_outbox_events` after 30 days.
  - `safe_failure_envelopes` after 30 days.
  - `extraction_job_tombstones` after 90 days.

## 6. Rollback Procedure

1. Pause outbox dispatcher, callback consumer, reconciler, and worker replicas.
2. Roll back the application/worker deployment to the previous release image while preserving all database rows (`extraction_jobs`, `extraction_attempts`, `extraction_outbox_events`, active results).
3. **Never** enable `EXTRACTION_RUN_INLINE=true`, `EXTRACTION_QUEUE_BACKEND=in_memory`, `EXTRACTION_PROVIDER=mock`, or cross-region failover during rollback.
4. Resume workers once healthy; pending outbox rows and lost dispatches (> 10 min) will automatically reconcile.
