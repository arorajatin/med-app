## ADDED Requirements

### Requirement: Explicit account-to-Telegram linking and revocation
The service SHALL allow an authenticated account manager to bind at most one Telegram user identity to their application account using a short-lived, single-use link code, and SHALL allow immediate unlinking at any time.

#### Scenario: Link a Telegram account
- **WHEN** an authenticated account manager generates a link code and sends it to the bot from a private Telegram chat before expiry
- **THEN** the service SHALL bind that Telegram user identity to the account and mark the code consumed
- **AND** subsequent valid reports from that Telegram user SHALL be owned by that account

#### Scenario: Expired, invalid, or reused link code
- **WHEN** a Telegram user submits an expired, unknown, or already-used link code
- **THEN** the service SHALL reject the link attempt without modifying any account binding

#### Scenario: Unlink Telegram
- **WHEN** an authenticated account manager unlinks their Telegram integration
- **THEN** the service SHALL revoke the binding immediately
- **AND** any later Telegram messages from that user SHALL be rejected without creating an ingestion

#### Scenario: Unlinked or group-chat sender
- **WHEN** the webhook receives a message from an unlinked Telegram user or from a group chat or channel
- **THEN** the service SHALL ignore or reject the message without creating any ingestion or disclosing account data

### Requirement: Authenticated, idempotent Telegram webhook receipt
The service SHALL authenticate every Telegram webhook request using a server-configured secret token and SHALL deduplicate deliveries by Telegram update identifier.

#### Scenario: Invalid or missing webhook secret
- **WHEN** a request reaches the Telegram webhook endpoint without a valid configured secret token
- **THEN** the service SHALL fail closed and reject the request without reading or writing private data

#### Scenario: Duplicate webhook delivery
- **WHEN** Telegram redelivers an `update_id` that has already been accepted
- **THEN** the service SHALL acknowledge the update idempotently without creating a duplicate ingestion or extraction job

### Requirement: Validated logical-document intake from Telegram
The service SHALL accept PDFs, single JPEG/PNG images, and ordered Telegram photo albums (`media_group_id`) from a linked account manager, enforce all logical-document content and size limits, stamp immutable `telegram` source provenance, and dispatch extraction only after private storage completes.

#### Scenario: Forward a single PDF or photo
- **WHEN** a linked account manager sends a valid PDF or JPEG/PNG photo in a private chat with the bot
- **THEN** the service SHALL download the file privately, validate its content and limits, store it under private account-owned storage with source channel `telegram`, and enqueue one extraction job
- **AND** the completed upload SHALL appear in All Family Feed

#### Scenario: Forward a multi-photo album
- **WHEN** a linked account manager sends multiple ordered photos in one Telegram media group
- **THEN** the service SHALL assemble them in order into one logical document with source channel `telegram` and enqueue one extraction job

#### Scenario: Unsupported file type or limit violation
- **WHEN** a linked account manager sends an unsupported format, encrypted/corrupt PDF, or file exceeding size, page, part, or image-dimension limits
- **THEN** the service SHALL reject the intake cleanly, clean up any partial private objects, and send a safe generic error reply

### Requirement: Non-PHI Telegram acknowledgements and privacy boundary
Telegram bot replies, webhook logs, and error responses SHALL NOT disclose medical content, extracted values, patient names, or private storage URLs.

#### Scenario: Receipt acknowledgement
- **WHEN** a Telegram report is accepted or fails validation
- **THEN** the bot reply SHALL contain only a generic operational status message and no clinical or patient-identifying text

#### Scenario: Feature disabled or misconfigured
- **WHEN** Telegram ingestion is disabled or its bot token or webhook secret is missing
- **THEN** the webhook and linking routes SHALL fail closed without falling back to unauthenticated intake
