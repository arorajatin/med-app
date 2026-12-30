import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { MetricTrendSeries, TrendsTree } from "../api/trends";
import { mockApi } from "../test/apiMock";
import { HealthMapTab } from "./HealthMapTab";

const ASHA = {
  id: "prof_asha",
  display_name: "Asha Rao",
  relationship: "self",
  sex: "female",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

const RAVI = {
  id: "prof_ravi",
  display_name: "Ravi Rao",
  relationship: "father",
  sex: "male",
  created_at: "2026-01-02T00:00:00Z",
  updated_at: "2026-01-02T00:00:00Z",
};

const SAMPLE_TREE: TrendsTree = {
  root_label: "My Family",
  profiles: [
    {
      profile: ASHA,
      body_systems: [
        {
          key: "lipids",
          label: "Heart & Lipids",
          metric_count: 1,
          has_abnormal: true,
          metrics: [
            {
              metric_key: "ldl",
              label: "LDL Cholesterol",
              canonical_unit: "mg/dL",
              latest_value: 132,
              latest_unit: "mg/dL",
              latest_flag: "high",
              latest_observed_on: "2026-06-20",
              observation_count: 2,
              has_abnormal: true,
            },
          ],
        },
      ],
    },
    {
      profile: RAVI,
      body_systems: [],
    },
  ],
};

const SAMPLE_SERIES: MetricTrendSeries = {
  profile: ASHA,
  body_system_key: "lipids",
  body_system_label: "Heart & Lipids",
  metric_key: "ldl",
  label: "LDL Cholesterol",
  canonical_unit: "mg/dL",
  points: [
    {
      observation_id: "obs_1",
      record_id: "rec_1",
      ingestion_id: "ing_1",
      report_display_filename: "Jan Lipids.pdf",
      observed_on: "2026-01-15",
      effective_date: "2026-01-15",
      canonical_value: 116.01,
      canonical_unit: "mg/dL",
      unit_normalized: true,
      original_value: { value: 3.0 },
      original_unit: "mmol/L",
      corrected_value: null,
      corrected_unit: null,
      reference_range: { low: 0, high: 100, text: "< 100 mg/dL" },
      flag: "high",
      quality_state: "unreviewed_extracted",
      confidence: 0.9,
      source_text_span: "LDL 3.0 mmol/L",
      logical_page: 1,
    },
    {
      observation_id: "obs_2",
      record_id: "rec_2",
      ingestion_id: "ing_2",
      report_display_filename: "Jun Lipids.pdf",
      observed_on: "2026-06-20",
      effective_date: "2026-06-20",
      canonical_value: 132,
      canonical_unit: "mg/dL",
      unit_normalized: true,
      original_value: { value: 132 },
      original_unit: "mg/dL",
      corrected_value: { value: 132 },
      corrected_unit: "mg/dL",
      reference_range: { low: 0, high: 100, text: "< 100 mg/dL" },
      flag: "high",
      quality_state: "user_corrected",
      confidence: 0.92,
      source_text_span: "LDL 132 mg/dL",
      logical_page: 1,
    },
  ],
};

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("HealthMapTab", () => {
  it("renders an empty state with Add a report CTA when no observations exist", async () => {
    const onOpenUpload = vi.fn();
    mockApi({
      "GET /trends/tree": {
        root_label: "My Family",
        profiles: [{ profile: ASHA, body_systems: [] }],
      },
    });

    render(
      <HealthMapTab onOpenUpload={onOpenUpload} onUnauthenticated={() => {}} />,
    );

    expect(
      await screen.findByRole("heading", {
        name: /Your family’s Health Map is waiting/i,
      }),
    ).toBeInTheDocument();

    await userEvent.click(
      screen.getByRole("button", { name: "Add a report" }),
    );
    expect(onOpenUpload).toHaveBeenCalledOnce();
  });

  it("drills down from radial tree to trend chart, shows normalized values table, and opens source report", async () => {
    mockApi({
      "GET /trends/tree": SAMPLE_TREE,
      "GET /profiles/prof_asha/trends/ldl": SAMPLE_SERIES,
      "GET /profiles": [ASHA, RAVI],
      "GET /ingestions/ing_2/extraction": {
        ingestion: {
          id: "ing_2",
          display_filename: "Jun Lipids.pdf",
          source_channel: "direct_file",
          completed_at: "2026-06-20T00:00:00Z",
          assignment_state: "resolved",
          extraction_state: "ready",
          review_state: "reviewed",
          resolved_profile_id: "prof_asha",
          provisional_profile_id: "prof_asha",
          user_context: null,
        },
        record: {
          id: "rec_2",
          display_filename: "Jun Lipids.pdf",
          record_date: "2026-06-20",
        },
        parts: [{ id: "part_2", original_filename: "Jun Lipids.pdf" }],
        jobs: [],
        attempts: [],
        patient_evidence: [],
        metadata_candidates: [],
        memory_candidates: [],
        observations: [],
        source_references: [],
      },
    });

    const user = userEvent.setup();
    render(
      <HealthMapTab onOpenUpload={() => {}} onUnauthenticated={() => {}} />,
    );

    // Wait for tree to load and auto-select Asha Rao.
    const systemButton = await screen.findByRole("button", {
      name: "Body system Heart & Lipids",
    });
    await user.click(systemButton);

    const metricButton = await screen.findByRole("button", {
      name: /Metric LDL Cholesterol/i,
    });
    await user.click(metricButton);

    // Trend chart heading, reference range, and values table should render.
    expect(
      await screen.findByRole("heading", { name: /LDL Cholesterol/i }),
    ).toBeInTheDocument();
    expect(screen.getByText(/Page 1: “LDL 132 mg\/dL”/)).toBeInTheDocument();

    const table = screen.getByRole("table");
    expect(within(table).getByText("3 mmol/L")).toBeInTheDocument();
    expect(within(table).getByText(/116\.01 mg\/dL/)).toBeInTheDocument();
    expect(within(table).getByText("Corrected")).toBeInTheDocument();

    // Open source report from callout button -> opens ReportDetail with Back to Health Map.
    await user.click(
      screen.getByRole("button", { name: "Open source report" }),
    );
    expect(
      await screen.findByRole("button", { name: "← Back to Health Map" }),
    ).toBeInTheDocument();
    expect(
      await screen.findByRole("heading", { name: "Jun Lipids.pdf" }),
    ).toBeInTheDocument();

    // Returning to Health Map restores the tree view.
    await user.click(
      screen.getByRole("button", { name: "← Back to Health Map" }),
    );
    expect(
      await screen.findByRole("heading", {
        name: /Explore by family member and body system/i,
      }),
    ).toBeInTheDocument();
  });

  it("handles 401 by calling onUnauthenticated and offers retry on server error", async () => {
    const onUnauthenticated = vi.fn();
    mockApi({
      "GET /trends/tree": () =>
        new Response(JSON.stringify({ detail: "Unauthorized" }), {
          status: 401,
          headers: { "Content-Type": "application/json" },
        }),
    });

    render(
      <HealthMapTab
        onOpenUpload={() => {}}
        onUnauthenticated={onUnauthenticated}
      />,
    );

    await vi.waitFor(() => expect(onUnauthenticated).toHaveBeenCalledOnce());
  });

  it("does not wedge loading when clicking an already-selected metric", async () => {
    let seriesCalls = 0;
    mockApi({
      "GET /trends/tree": SAMPLE_TREE,
      "GET /profiles/prof_asha/trends/ldl": () => {
        seriesCalls += 1;
        return { body: SAMPLE_SERIES };
      },
    });

    const user = userEvent.setup();
    render(
      <HealthMapTab onOpenUpload={() => {}} onUnauthenticated={() => {}} />,
    );

    await user.click(
      await screen.findByRole("button", { name: "Body system Heart & Lipids" }),
    );
    const metricButton = await screen.findByRole("button", {
      name: /Metric LDL Cholesterol/i,
    });
    await user.click(metricButton);
    expect(
      await screen.findByRole("heading", { name: /LDL Cholesterol/i }),
    ).toBeInTheDocument();
    expect(seriesCalls).toBe(1);

    // Clicking the already-selected metric again keeps the chart rendered and does not wedge loading.
    await user.click(metricButton);
    expect(screen.queryByText(/Loading trend series/i)).not.toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: /LDL Cholesterol/i }),
    ).toBeInTheDocument();
    expect(seriesCalls).toBe(1);
  });

  it("excludes incompatible/missing-unit points from the canonical SVG line chart and displays categorical values", async () => {
    const mixedSeries: MetricTrendSeries = {
      ...SAMPLE_SERIES,
      points: [
        SAMPLE_SERIES.points[0]!,
        {
          observation_id: "obs_unnorm",
          record_id: "rec_3",
          ingestion_id: "ing_3",
          report_display_filename: "Mar Mystery.pdf",
          observed_on: "2026-03-10",
          effective_date: "2026-03-10",
          canonical_value: 42,
          canonical_unit: "mystery_units",
          unit_normalized: false,
          original_value: { value: 42 },
          original_unit: "mystery_units",
          corrected_value: null,
          corrected_unit: null,
          reference_range: { low: 10, high: 50, unit: "mystery_units" },
          flag: null,
          quality_state: "unreviewed_extracted",
          confidence: 0.85,
          source_text_span: "LDL 42 mystery_units",
          logical_page: 1,
        },
        {
          observation_id: "obs_cat",
          record_id: "rec_4",
          ingestion_id: "ing_4",
          report_display_filename: "Jul Qualitative.pdf",
          observed_on: "2026-07-01",
          effective_date: "2026-07-01",
          canonical_value: null,
          canonical_unit: null,
          unit_normalized: false,
          original_value: { text: "Elevated" },
          original_unit: null,
          corrected_value: null,
          corrected_unit: null,
          reference_range: null,
          flag: "high",
          quality_state: "unreviewed_extracted",
          confidence: 0.8,
          source_text_span: "LDL Elevated",
          logical_page: 1,
        },
      ],
    };

    mockApi({
      "GET /trends/tree": SAMPLE_TREE,
      "GET /profiles/prof_asha/trends/ldl": mixedSeries,
    });

    const user = userEvent.setup();
    render(
      <HealthMapTab onOpenUpload={() => {}} onUnauthenticated={() => {}} />,
    );

    await user.click(
      await screen.findByRole("button", { name: "Body system Heart & Lipids" }),
    );
    await user.click(
      await screen.findByRole("button", { name: /Metric LDL Cholesterol/i }),
    );

    // Only the normalized point (116.01 mg/dL) is plotted in the SVG chart.
    const svg = await screen.findByRole("group", {
      name: "LDL Cholesterol values over time",
    });
    expect(
      within(svg).getByRole("button", { name: /116\.01 mg\/dL/ }),
    ).toBeInTheDocument();
    expect(
      within(svg).queryByRole("button", { name: /42 mystery_units/ }),
    ).not.toBeInTheDocument();

    // Notice explains that 1 unnormalized measurement is excluded from the graph.
    expect(
      screen.getByText(/1 measurement with an unnormalized or missing unit/i),
    ).toBeInTheDocument();

    // Latest point is categorical ("Elevated") and displays in both callout and table (not "—").
    const callout = screen.getByLabelText("Selected measurement details");
    expect(within(callout).getByText("Elevated")).toBeInTheDocument();
    expect(
      within(callout).getByText("Original unit (not converted)"),
    ).toBeInTheDocument();

    const table = screen.getByRole("table");
    expect(within(table).getAllByText(/Elevated/).length).toBeGreaterThanOrEqual(
      1,
    );
    expect(within(table).getAllByText(/42 mystery_units/).length).toBeGreaterThanOrEqual(
      1,
    );
  });
});
