## ADDED Requirements

### Requirement: Canonical analyte catalog and safe unit normalization
The service SHALL map extracted measurement identities and common laboratory aliases to canonical metric keys and body-system groups (`Heart & Lipids`, `Liver`, `Kidney`, `Blood`, `Metabolic`, `Thyroid`, or `Other Measurements`), and SHALL normalize numeric values to canonical units only when an exact unit conversion is defined.

#### Scenario: Normalize multi-lab units for the same analyte
- **WHEN** a profile has an LDL observation recorded in `mmol/L` and another recorded in `mg/dL`
- **THEN** both observations SHALL resolve to metric key `ldl` under body system `lipids` ("Heart & Lipids")
- **AND** the `mmol/L` value SHALL convert to `mg/dL` with `unit_normalized` set to `true` while preserving `original_value` and `original_unit`

#### Scenario: Preserve unknown or missing units without fabrication
- **WHEN** an observation has an unrecognized unit or no unit
- **THEN** the service SHALL NOT fabricate a unit conversion
- **AND** it SHALL return the active value and unit unchanged with `unit_normalized` set to `false`

#### Scenario: Map lab aliases to canonical metrics
- **WHEN** observations are stored under aliases such as `SGPT`, `SGOT`, or `ALP`
- **THEN** they SHALL group under canonical metrics `alt`, `ast`, and `alkaline_phosphatase` in the `liver` ("Liver") body system

### Requirement: Family-to-body-system-to-metric trends tree
The service SHALL provide an authenticated, account-scoped `GET /trends/tree` endpoint returning the `My Family` root with every owned profile, its populated body systems, and its canonical metric leaves with latest value summaries.

#### Scenario: Build tree strictly from active resolved observations
- **WHEN** an authenticated account manager requests `GET /trends/tree`
- **THEN** the response SHALL include only active, non-excluded, assignment-resolved, non-tombstoned `MetricObservation` rows owned by that account
- **AND** excluded observations, deleted reports, unassigned reports, and reviewed medical-memory prose SHALL NOT appear in the tree

#### Scenario: Reflect user corrections in latest summary
- **WHEN** an observation has a user-corrected value or unit
- **THEN** the tree leaf summary SHALL compute its latest canonical value and unit from the corrected value/unit rather than the overwritten extracted value

### Requirement: Chronological metric trend series with source provenance
The service SHALL provide an authenticated, owner-isolated `GET /profiles/{profile_id}/trends/{metric_key}` endpoint returning chronological points ordered ascending by effective date (`observed_on`, falling back to `record.record_date`, then `ingestion.completed_at` date) with canonical values, original provenance, reference range, quality state, source text span, and source report identifiers.

#### Scenario: Return chronological series with source drill-down metadata
- **WHEN** an authenticated account manager requests `GET /profiles/{profile_id}/trends/{metric_key}` for an owned profile
- **THEN** the response SHALL return all active, non-excluded observations for that canonical metric ordered ascending by effective date, `created_at`, and `id`
- **AND** each point SHALL include `record_id`, `ingestion_id`, `report_display_filename`, `source_text_span`, `logical_page`, `quality_state`, and both canonical and original values/units

#### Scenario: Enforce two-account isolation
- **WHEN** an authenticated caller requests `GET /profiles/{profile_id}/trends/{metric_key}` for a profile belonging to another account
- **THEN** the service SHALL respond with `404 Not Found` without disclosing any data
- **AND** `GET /trends/tree` SHALL never include another account's profiles or observations

### Requirement: Interactive Health Map and accessible trend visualization
The web client SHALL provide a `Health Map` tab that lets users explore `My Family` -> family members -> body systems -> metrics through both an interactive radial mind-map and a keyboard-accessible breadcrumb bar, view a longitudinal trend chart with reference-range shading and an accessible values table, and open the exact source report from any data point.

#### Scenario: Drill down from radial Health Map to trend chart and source report
- **WHEN** a user opens `Health Map`, expands a family member and body system, and selects a metric
- **THEN** the client SHALL render the metric's longitudinal trend chart and values table
- **AND** selecting a data point and activating `Open source report` SHALL open `ReportDetail` with a back control returning to `Health Map`

#### Scenario: Empty state and keyboard accessibility
- **WHEN** an account has no active observations yet
- **THEN** `Health Map` SHALL render a clear empty state with an `Add a report` action
- **AND** all navigation controls, breadcrumb pills, chart points, and table actions SHALL be operable via keyboard with accessible labels
