# AWS Mumbai (`ap-south-1`) Extraction Staging Boundary

Production Textract and Bedrock processing is strictly isolated from durable Supabase Storage and pinned to AWS `ap-south-1` (Mumbai).

## Required Resources

1. **Customer-Managed KMS Key (`AWS_KMS_KEY_ARN`)**
   - Region: `ap-south-1`
   - Automatic key rotation enabled.
   - Key policy grants encrypt/decrypt only to the named extraction worker IAM role, Textract service principal (scoped to `aws:SourceAccount`), and SNS/SQS service principals.

2. **Transient Textract Staging Bucket (`AWS_TEXTRACT_STAGING_BUCKET`)**
   - Region: `ap-south-1`
   - Block Public Access: all 4 settings enabled (`BlockPublicAcls`, `IgnorePublicAcls`, `BlockPublicPolicy`, `RestrictPublicBuckets`).
   - Bucket policy enforces TLS (`aws:SecureTransport = true`) and denies access outside the named extraction/cleanup workload roles.
   - Default encryption: `SSE-KMS` with `AWS_KMS_KEY_ARN`.
   - Lifecycle rule (24-hour backstop):

```json
{
  "Rules": [
    {
      "ID": "expire-transient-textract-staging-24h",
      "Status": "Enabled",
      "Filter": { "Prefix": "" },
      "Expiration": { "Days": 1 },
      "AbortIncompleteMultipartUpload": { "DaysAfterInitiation": 1 }
    }
  ]
}
```

3. **SNS / SQS Extraction Queues**
   - Region: `ap-south-1`
   - Encrypted with `AWS_KMS_KEY_ARN`.
   - Payloads contain only opaque internal IDs (`job_id`, `attempt_id`, opaque staging key) — never document bytes, extracted text, patient names, or contact info.

4. **Bedrock Zero-Data-Retention Gate (`BEDROCK_ZDR_VERIFIED`)**
   - `PRODUCTION_EXTRACTION_ENABLED=true` fails closed unless `AWS_REGION=ap-south-1`, `AWS_KMS_KEY_ARN` is set, `AWS_TEXTRACT_STAGING_BUCKET` is set, and `BEDROCK_ZDR_VERIFIED=true`.
   - Immediate idempotent deletion runs after durable persistence or terminal failure; surviving objects older than the cleanup window trigger an operational alert and retry.
