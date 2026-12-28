## Why

Over one billion health records in India are now linked through the Ayushman Bharat Digital Mission (ABDM) and Ayushman Bharat Health Accounts (ABHA). Hospitals and diagnostic labs increasingly publish lab reports, prescriptions, and discharge summaries directly to a patient's ABHA address. Supporting consent-based ABHA record pulls eliminates manual file hunting for families managing multiple members' care while keeping all pulled records inside the app's private, Mumbai-resident vault and review boundaries.

## What Changes

- Allow an authenticated account manager to link and verify an ABHA address against a specific owned family profile (`self` or a managed family member) and unlink it at any time.
- Implement the ABDM Health Information User (HIU) consent-request and callback flow so the account manager can request time-bounded, purpose-scoped pulls of health records (Diagnostic Reports, Prescriptions, Discharge Summaries, OP Consultations) from ABDM-connected providers.
- Receive encrypted ABDM health-information bundles, decrypt them server-side in `ap-south-1` (Mumbai), validate supported payloads and embedded PDF/image attachments against logical-document limits, and store immutable copies privately with source channel `abha` and auditable ABDM consent/care-context provenance.
- Route pulled records into the linked family profile's collection while preserving all V1 trust boundaries: deterministic measurements become unreviewed `metric_observation` rows, and extracted document metadata, prescriptions, and literal documented conditions still require explicit account-manager review before becoming trusted medical memory.
- Support idempotent incremental syncs (deduplicating previously pulled ABDM care contexts/documents), safe failure handling, and full local deletion/tombstoning without modifying upstream hospital records.
- Keep ABHA integration behind an explicit configuration and sandbox/production feature gate so missing or unverified ABDM credentials fail closed.

Explicit non-goals for this change:

- Acting as an ABDM Health Information Provider (HIP) to share local vault records out to external hospitals or clinicians.
- Creating new ABHA numbers/addresses from scratch using Aadhaar/demographic eKYC; this change links existing ABHA addresses.
- Delegated family-member logins or cross-account ABHA sharing.
- Treating pulled FHIR/ABDM clinical statements as pre-reviewed medical memory or inferring conditions beyond literal documented text.

This change affects medical-data privacy, regulatory consent (ABDM consent artefacts), and AI trust boundaries. It preserves strict two-account isolation, private Mumbai storage, and explicit human review before trusted memory use.

## Capabilities

### New Capabilities

- `abha-integration`: Profile-level ABHA address linking, ABDM HIU consent-based record pull, private decryption/storage, and deduplicated sync into the family vault.

### Modified Capabilities

None. This change reuses the family-profile ownership, staged ingestion, extraction, observation, reviewed-memory, Feed, Drive, and deletion contracts defined by `define-first-release-family-health-experience` and `adopt-supabase-data-boundary`.

## Impact

Affected areas include ABHA profile-link and consent-artefact persistence and migrations, ABDM gateway/HIU client and callback endpoints, server-side Fidelius/ECDH decryption for ABDM data-push bundles, immutable `abha` source-channel support, `apps/web` Profile settings and sync status UI, and automated authorization, consent-expiry, deduplication, decryption-failure, and two-account isolation tests.
