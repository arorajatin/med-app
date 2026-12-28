## ADDED Requirements

### Requirement: Profile-scoped ABHA address linking and revocation
The service SHALL allow an authenticated account manager to link a verified ABHA address to an owned family profile and SHALL allow unlinking it at any time without affecting other profiles or accounts.

#### Scenario: Link an ABHA address to an owned profile
- **WHEN** an authenticated account manager completes ABHA address verification for an owned family profile
- **THEN** the service SHALL store the verified ABHA binding on that profile
- **AND** the manager SHALL be able to initiate consent-based record pulls for that profile

#### Scenario: Cross-account profile link attempt
- **WHEN** an authenticated user attempts to link, inspect, sync, or unlink an ABHA address on a profile owned by another account
- **THEN** the service SHALL deny the operation without disclosing profile or ABHA state

#### Scenario: Unlink an ABHA address
- **WHEN** an authenticated account manager unlinks an ABHA address from an owned profile
- **THEN** the service SHALL stop future sync requests for that binding immediately
- **AND** previously pulled local reports SHALL remain accessible until explicitly deleted

### Requirement: Consent-based ABDM HIU record pull
The service SHALL pull health records from ABDM only under an active, approved, time-bounded consent artefact scoped to the linked profile and SHALL authenticate every gateway callback before processing.

#### Scenario: Request and complete a consented pull
- **WHEN** an authenticated account manager requests a record sync for a linked profile and the ABDM consent request is approved
- **THEN** the service SHALL accept authenticated ABDM data-push payloads, decrypt them server-side, validate supported documents and limits, store them privately with immutable source channel `abha`, and surface completed records in Feed and Drive for that profile

#### Scenario: Unauthenticated, unknown, or revoked callback
- **WHEN** an ABDM callback arrives with invalid authentication, an unknown request identifier, or an expired or revoked consent artefact
- **THEN** the service SHALL fail closed and reject the payload without creating ingestions or disclosing private data

#### Scenario: Idempotent incremental sync
- **WHEN** a subsequent ABHA sync delivers a care-context document that was already imported for that profile
- **THEN** the service SHALL deduplicate it idempotently without creating duplicate reports, observations, or review candidates

### Requirement: Trust boundary and privacy for ABHA-pulled records
Records pulled from ABHA SHALL preserve all V1 privacy, Mumbai storage, review, and deletion boundaries.

#### Scenario: Pulled record enters review and observation boundaries
- **WHEN** an ABHA-pulled report is processed
- **THEN** deterministic measurements SHALL be stored as unreviewed `metric_observation` rows
- **AND** document metadata, prescriptions, and literal documented conditions SHALL require explicit review before becoming trusted medical memory or Chat evidence

#### Scenario: Delete an ABHA-pulled report
- **WHEN** the account manager deletes a report originally pulled from ABHA
- **THEN** the service SHALL immediately tombstone the report and purge local private files and derived data without modifying upstream hospital records

#### Scenario: Missing or disabled ABDM configuration
- **WHEN** ABHA integration is disabled or required ABDM gateway credentials or keys are missing
- **THEN** ABHA linking, sync, and callback endpoints SHALL fail closed without falling back to unauthenticated or fake production adapters
