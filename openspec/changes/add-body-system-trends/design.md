## Context

`MetricObservation` rows are already persisted automatically when a logical document finishes extraction and resolves to an owned family profile. Observations remain separate from reviewed `MemoryFact` entries, retain original extracted values/units alongside optional `corrected_value`/`corrected_unit`, and can be excluded by the user or invalidated when a report is tombstoned.

Until now, observations could only be viewed inside an individual report's detail screen or queried as a flat list per profile. Families need a structured, longitudinal exploration experience that reconciles analyte aliases and unit differences across labs without mutating original evidence.

## Goals / Non-Goals

**Goals:**
- Provide a deterministic, zero-hallucination catalog mapping analyte names and aliases to canonical metric keys, human-readable labels, body-system groups, and canonical units.
- Normalize numeric values to canonical units at read time when an exact unit conversion factor is known, and flag `unit_normalized=false` (keeping original value/unit) otherwise.
- Serve two focused, owner-isolated read endpoints: `GET /trends/tree` for the family-to-metric hierarchy and `GET /profiles/{profile_id}/trends/{metric_key}` for a chronological metric series with source provenance.
- Deliver an interactive radial mind-map (`RadialHealthTree`) and longitudinal chart (`MetricTrendChart`) in `apps/web` that are keyboard-accessible, mobile-friendly, and link every data point back to its source report (`ReportDetail`).

**Non-Goals:**
- Database schema migrations: all required fields already exist on `metric_observations`, `medical_records`, `ingestions`, and `source_references`.
- Automated clinical diagnoses or medical-memory generation from trend values.
- Inferring units when a report omits them.

## Decisions

### 1. Deterministic read-time catalog and unit normalization
- **Decision:** Implement `apps/api/app/services/metric_catalog.py` as a pure, deterministic lookup and conversion module rather than rewriting stored `original_value`/`original_unit` columns.
- **Rationale:** Keeping raw extraction data untouched preserves auditability and allows catalog aliases or unit conversions to expand without backfilling or risking loss of source fidelity.
- **Body systems and canonical units:**
  - `lipids` ("Heart & Lipids"): `ldl` (`mg/dL`, `mmol/L` * 38.67), `hdl` (`mg/dL`, `mmol/L` * 38.67), `total_cholesterol` (`mg/dL`, `mmol/L` * 38.67), `triglycerides` (`mg/dL`, `mmol/L` * 88.57), `vldl` (`mg/dL`).
  - `liver` ("Liver"): `alt` / SGPT (`U/L`), `ast` / SGOT (`U/L`), `bilirubin_total` (`mg/dL`, `umol/L` / 17.1), `alkaline_phosphatase` / ALP (`U/L`), `albumin` (`g/dL`, `g/L` / 10).
  - `kidney` ("Kidney"): `creatinine` (`mg/dL`, `umol/L` / 88.4), `bun` (`mg/dL`), `egfr` (`mL/min/1.73m2`), `uric_acid` (`mg/dL`, `umol/L` / 59.48).
  - `blood` ("Blood"): `hemoglobin` (`g/dL`, `g/L` / 10), `wbc` (`10^3/uL`), `platelets` (`10^3/uL`), `rbc` (`10^6/uL`).
  - `metabolic` ("Metabolic"): `hba1c` (`%`), `fasting_glucose` (`mg/dL`, `mmol/L` * 18.018), `postprandial_glucose` (`mg/dL`, `mmol/L` * 18.018).
  - `thyroid` ("Thyroid"): `tsh` (`uIU/mL`), `free_t4` (`ng/dL`, `pmol/L` / 12.87), `free_t3` (`pg/mL`, `pmol/L` / 1.536).
  - Fallback: `other` ("Other Measurements").
- **Safety:** Unknown units are never converted; `unit_normalized` is set to `False` and the active value/unit are returned verbatim.

### 2. Strict observation filtering and precedence
- **Decision:** Both trends endpoints query only `MetricObservation` rows where `account_id == caller_account_id`, `is_active IS TRUE`, `quality_state != 'excluded'`, `record_id IS NOT NULL`, `profile_id IS NOT NULL`, and the joined `Ingestion` has `tombstoned_at IS NULL` and `assignment_state == 'resolved'`.
- **Precedence:** Active value uses `corrected_value ?? original_value`; active unit uses `corrected_unit ?? original_unit`.
- **Chronological ordering:** Points sort ascending by `effective_date = observed_on ?? record.record_date ?? ingestion.completed_at.date()`, then `created_at`, then `id`.

### 3. Radial mind-map + accessible breadcrumb + chart + table in `apps/web`
- **Decision:** Pair an interactive SVG radial tree (`My Family` center -> family ring -> body-system ring -> metric leaf ring) with a synchronized breadcrumb/hierarchy bar and an accessible values table under the SVG line chart.
- **Rationale:** Visual radial exploration makes multi-member body-system discovery intuitive on desktop and tablet, while the breadcrumb pill bar, focusable SVG buttons/nodes, and tabular values ensure full keyboard navigation and screen-reader accessibility on every viewport.

## Risks / Trade-offs

- **Mixed unconvertible units in one series:** If one lab omits a unit or uses an unknown unit, `unit_normalized` is `false` and the UI clearly displays the point's unit and original value so users are not misled.
- **Dense radial layouts with many metrics:** Metric leaves fan along an angular arc around their parent body-system node, and the breadcrumb/list controls guarantee access even when a profile has many metrics.
