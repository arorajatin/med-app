## 1. Backend Catalog, Normalization, and Trends API

- [x] 1.1 Implement `apps/api/app/services/metric_catalog.py` with canonical body-system groups, analyte aliases, and safe canonical unit conversion (`unit_normalized` flag, no fabricated conversions).
- [x] 1.2 Extend `MockExtractor` in `apps/api/app/ai/mock_provider.py` to extract `ldl`, `hdl`, `total cholesterol`, `triglycerides`, `alt`/`sgpt`, `ast`/`sgot`, `hba1c`, and `tsh` with exact source spans and units while preserving zero condition inference.
- [x] 1.3 Implement `apps/api/app/services/trends.py`, Pydantic schemas in `apps/api/app/schemas.py`, and `GET /trends/tree` + `GET /profiles/{profile_id}/trends/{metric_key}` routes in `apps/api/app/api/routes.py`.
- [x] 1.4 Update `apps/api/tests/test_access_matrix.py` for both new endpoints, add `apps/api/tests/test_body_system_trends.py`, and regenerate `contracts/openapi.json` and `contracts/api.ts`.

## 2. Web Client Health Map and Trend Visualization

- [x] 2.1 Add `apps/web/src/api/trends.ts` typed against `contracts/api.ts`.
- [x] 2.2 Build `apps/web/src/trends/RadialHealthTree.tsx` with the interactive SVG radial mind-map (`My Family` -> family members -> body systems -> metrics) and accessible breadcrumb bar.
- [x] 2.3 Build `apps/web/src/trends/MetricTrendChart.tsx` with SVG trend line, shaded reference-range band, distinct point markers, interactive point detail callout with `Open source report`, and accessible values table.
- [x] 2.4 Build `apps/web/src/trends/HealthMapTab.tsx`, wire the `Health Map` tab into `apps/web/src/navigation/AppShell.tsx`, and add unit tests in `apps/web/src/trends/HealthMapTab.test.tsx`.

## 3. Verification and Review

- [x] 3.1 Run backend (`ruff`, `mypy`, `pytest`), web (`typecheck`, `lint`, `test`, `build`, `contracts:check`), and strict OpenSpec validation (`openspec validate --all --strict`).
- [x] 3.2 Complete Gemini Neon High code review and resolve any review findings before commit.
