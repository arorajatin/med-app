## Context

In India, ABDM connects hospitals, labs, and clinics to patients through ABHA addresses and a consent-manager architecture. Today, our application accepts authenticated web uploads (`direct_file`, `camera`) and is adding Telegram intake (`telegram`). Adding an ABDM Health Information User (HIU) pull path lets families sync structured and PDF hospital/lab records directly into owned family profiles without manual downloads.

## Goals / Non-Goals

**Goals:**

- Bind a verified ABHA address to a specific owned family profile with explicit unlink support and strict two-account isolation.
- Implement ABDM HIU consent requests, signed/authenticated gateway callbacks, and time-bounded pull sessions.
- Decrypt pushed FHIR health-information bundles server-side inside `ap-south-1` (Mumbai), store immutable source payloads privately under stable account/ingestion keys with channel `abha`, and deduplicate repeated pulls.
- Preserve every V1 trust boundary: deterministic lab metrics become unreviewed observations, while metadata, prescriptions, and literal conditions require explicit review before entering trusted medical memory.
- Support local/test fake ABDM gateway adapters while prohibiting fake adapters in production.

**Non-Goals:**

- Implementing HIP (outbound sharing to hospitals) or ABHA creation/Aadhaar eKYC flows.
- Bypassing ABDM consent approval or pulling records after consent expiry or revocation.
- Allowing one account to link or query another account's profile or ABHA consent artefacts.
- Exposing raw ABDM keys, consent tokens, or decrypted FHIR bundles in logs or routine API responses.

## Decisions

### Bind ABHA addresses to owned family profiles

Each owned family profile (`self` or managed member) may link at most one active ABHA address (`profile_abha_links`). Linking requires verifying the ABHA address through the ABDM gateway (or configured sandbox) and confirming ownership before any consent request is issued. Unlinking revokes future syncs immediately while preserving already-pulled local reports until the manager chooses to delete them.

### Use ABDM HIU consent artefacts with authenticated callbacks

The account manager initiates a pull for a linked profile by requesting an ABDM consent artefact with explicit date range and health-information types (for example `DiagnosticReport`, `Prescription`, `DischargeSummary`, `OPConsultation`). All ABDM gateway callbacks (`/on-init`, `/notify`, `/data-push`) are authenticated against ABDM gateway credentials/signatures and correlated strictly to persisted, account-owned request IDs. Unknown, expired, revoked, or cross-account callbacks fail closed.

### Decrypt in Mumbai, store privately, and deduplicate by care-context provenance

ABDM data pushes arrive encrypted with per-request ephemeral ECDH key pairs generated on the server. Private keys are stored encrypted only for the active transfer window and purged immediately after decryption or expiry. Decrypted FHIR bundles and embedded PDF/image attachments are validated against logical-document size/format limits, stored privately under `accounts/{account_id}/ingestions/{ingestion_id}/parts/{part_id}/{object_id}` with immutable source channel `abha`, and keyed by `(account_id, profile_id, external_document_ref)` so repeated syncs never create duplicate Feed entries or duplicate observations.

### Keep pulled records inside the V1 trust boundary

Even when ABDM records arrive in structured FHIR format, they are external clinical records that may contain formatting errors, stale items, or lab-specific units. Pulled reports assign directly to the linked profile (recording `abha` provenance), store deterministic measurements as `unreviewed_extracted` observations, and present document metadata, prescriptions, and literal documented conditions through the same explicit review flow before updating trusted medical memory or Chat evidence.

### Migration and rollback

Add `profile_abha_links`, `abha_consent_requests`, `abha_sync_runs`, and `abha_external_documents` tables (and allow `abha` in `IngestionSource.channel`) in the sole undeployed baseline `20260721_0001` before first deployment, or as an additive forward migration after first deployment. Gate all ABHA routes and callbacks behind `ABHA_INTEGRATION_ENABLED=false` by default and require explicit `ABDM_ENV` (`sandbox` or `production`) plus gateway credentials so disabling the flag halts new syncs without affecting existing local records.
