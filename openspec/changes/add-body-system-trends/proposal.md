## Why

Families accumulate lab reports across multiple labs, dates, and unit systems (for example, LDL reported in `mg/dL` by one lab and `mmol/L` by another). Reading raw report lists or individual PDFs makes it hard to see how a specific marker is trending over time for a parent, child, or oneself. Providing an interactive visual map from the household down to each family member, body system, and lab measurement — paired with canonical unit-normalized trend charts and direct drill-down to the exact source report — turns stored observations into an immediately understandable longitudinal view without blurring the boundary between extracted measurements and reviewed medical memory.

## What Changes

- Add a deterministic backend metric catalog and canonical unit normalizer (`metric_catalog.py`) that maps analyte names and common lab aliases (e.g., SGPT -> ALT, SGOT -> AST, ALP -> Alkaline Phosphatase) to canonical metric keys and body-system groups (`Heart & Lipids`, `Liver`, `Kidney`, `Blood`, `Metabolic`, `Thyroid`, with an `Other Measurements` fallback).
- Convert numeric observations into canonical units only when a known, exact unit conversion applies (`unit_normalized=true`), preserving original extracted values and units alongside canonical values and never fabricating conversions for unknown units.
- Add account-scoped `GET /trends/tree` and profile-scoped `GET /profiles/{profile_id}/trends/{metric_key}` endpoints powered strictly by active, non-excluded, assignment-resolved, non-tombstoned `MetricObservation` rows (never medical-memory prose), honoring user-corrected values and units over extracted values while retaining original provenance.
- Extend `MockExtractor` to extract additional common lab analytes (`ldl`, `hdl`, `total cholesterol`, `triglycerides`, `alt`/`sgpt`, `ast`/`sgot`, `hba1c`, `tsh`) with exact source-span and unit matching under the same no-condition-inference safety guarantees.
- Add a **Health Map** tab to `apps/web` featuring:
  - An interactive SVG radial mind-map graph emanating from **My Family** -> family members -> body systems -> metric leaves, paired with an accessible breadcrumb pill bar for keyboard and mobile navigation.
  - An interactive SVG longitudinal trend chart with shaded reference-range bands (when numeric bounds exist), distinct markers for normal, flagged/abnormal, and user-corrected points, an interactive point inspector with source text quote and **Open source report** drill-down (`ReportDetail`), and an accessible values table.

Explicit non-goals for this change:

- Diagnostic scoring, automated risk predictions, or clinical interpretation of trend slopes.
- Mixing reviewed medical memory prose or unverified condition text into trend plots.
- Cross-account sharing or delegated family-member login (tracked separately on the post-V1 roadmap).

## Capabilities

### New Capabilities

- `body-system-trends`: Canonical analyte normalization, body-system grouping, longitudinal trend APIs, interactive radial Health Map navigation, and accessible trend charts with source-report drill-down.

### Modified Capabilities

None. This change builds strictly on the `metric-observations`, `family-profiles`, `access-control`, and `medical-records` contracts established in `define-first-release-family-health-experience`.

## Impact

Affected areas include a new metric catalog and trends service in `apps/api`, new OpenAPI schemas and routes, `MockExtractor` lab-analyte coverage, access-matrix and trends integration tests, regenerated `contracts/openapi.json` and `contracts/api.ts`, and the new `Health Map` tab and radial/chart components in `apps/web`.
