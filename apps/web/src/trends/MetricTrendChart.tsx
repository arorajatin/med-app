import { useState, type KeyboardEvent } from "react";
import type { MetricTrendPoint, MetricTrendSeries } from "../api/trends";
import { ErrorBanner } from "../components/ErrorBanner";
import { reportDate } from "../feed/ReportState";

const CHART_WIDTH = 680;
const CHART_HEIGHT = 260;
const PAD_LEFT = 56;
const PAD_RIGHT = 48;
const PAD_TOP = 24;
const PAD_BOTTOM = 44;

function isAbnormalFlag(flag: string | null): boolean {
  if (!flag) return false;
  const normalized = flag.trim().toLowerCase();
  return !["", "normal", "within_range", "in_range"].includes(normalized);
}

function qualityLabel(state: string): string {
  if (state === "user_corrected") return "Corrected";
  if (state === "excluded") return "Excluded";
  return "Unreviewed";
}

function formatNumber(value: number | null): string {
  if (value === null) return "—";
  return Number.isInteger(value)
    ? String(value)
    : value.toFixed(2).replace(/\.?0+$/, "");
}

function formatRawValue(
  value: Record<string, unknown> | null | undefined,
  unit: string | null | undefined,
): string {
  if (!value) return "—";
  const text = Object.values(value)
    .filter((entry) => typeof entry === "string" || typeof entry === "number")
    .join(" · ");
  if (!text) return "—";
  return unit ? `${text} ${unit}` : text;
}

function normalizeUnitForMatch(unit: string | null | undefined): string {
  return (unit ?? "").trim().toLowerCase();
}

function formatPointValue(point: MetricTrendPoint): string {
  if (
    point.canonical_value !== null &&
    Number.isFinite(point.canonical_value)
  ) {
    const formatted = formatNumber(point.canonical_value);
    return point.canonical_unit
      ? `${formatted} ${point.canonical_unit}`
      : formatted;
  }
  return formatRawValue(
    point.corrected_value ?? point.original_value,
    point.corrected_unit ?? point.original_unit,
  );
}

function parseReferenceBounds(
  range: Record<string, unknown> | null | undefined,
): { low: number; high: number; text: string } | null {
  if (!range) return null;
  const rawLow = range.low;
  const rawHigh = range.high;
  const low =
    typeof rawLow === "number" && Number.isFinite(rawLow) ? rawLow : null;
  const high =
    typeof rawHigh === "number" && Number.isFinite(rawHigh) ? rawHigh : null;
  if (low === null || high === null || high <= low) return null;
  const text =
    typeof range.text === "string" && range.text.trim()
      ? range.text.trim()
      : `${low} – ${high}`;
  return { low, high, text };
}

function formatReferenceText(
  range: Record<string, unknown> | null | undefined,
): string {
  if (!range) return "—";
  if (typeof range.text === "string" && range.text.trim()) {
    return range.text.trim();
  }
  const bounds = parseReferenceBounds(range);
  if (bounds) return bounds.text;
  return (
    Object.values(range)
      .filter((entry) => typeof entry === "string" || typeof entry === "number")
      .join(" – ") || "—"
  );
}

function handlePointKey(
  event: KeyboardEvent<SVGGElement>,
  onSelect: () => void,
) {
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    onSelect();
  }
}

export function MetricTrendChart({
  series,
  loading,
  error,
  onRetry,
  onOpenReport,
}: {
  series: MetricTrendSeries | null;
  loading: boolean;
  error: string | null;
  onRetry: () => void;
  onOpenReport: (point: MetricTrendPoint) => void;
}) {
  const [selectedId, setSelectedId] = useState<string | null>(null);

  if (loading) {
    return (
      <section className="panel" aria-label="Metric trend">
        <p role="status" className="muted">
          Loading trend series…
        </p>
      </section>
    );
  }

  if (error) {
    return (
      <section className="panel" aria-label="Metric trend">
        <ErrorBanner message={error} />
        <button
          type="button"
          className="button button--quiet self-start"
          onClick={onRetry}
        >
          Retry trend
        </button>
      </section>
    );
  }

  if (!series) {
    return (
      <section className="panel" aria-label="Metric trend">
        <p className="muted text-sm">
          Select a metric from the Health Map above to view its timeline,
          reference range, and source reports.
        </p>
      </section>
    );
  }

  const points = series.points;
  const numericPoints = points.filter(
    (point): point is MetricTrendPoint & { canonical_value: number } =>
      point.canonical_value !== null && Number.isFinite(point.canonical_value),
  );

  let plottedPoints: (MetricTrendPoint & { canonical_value: number })[] = [];
  let chartUnit: string | null = null;
  let chartNotice: string | null = null;

  if (series.canonical_unit !== null) {
    plottedPoints = numericPoints.filter((point) => point.unit_normalized);
    chartUnit = series.canonical_unit;
    const excludedNumericCount = numericPoints.length - plottedPoints.length;
    if (excludedNumericCount > 0) {
      chartNotice = `${excludedNumericCount} ${
        excludedNumericCount === 1 ? "measurement" : "measurements"
      } with an unnormalized or missing unit ${
        excludedNumericCount === 1 ? "is" : "are"
      } excluded from the graph and shown in the values table below.`;
    }
  } else if (numericPoints.length > 0) {
    const distinctUnits = new Set(
      numericPoints.map((point) => normalizeUnitForMatch(point.canonical_unit)),
    );
    if (distinctUnits.size <= 1) {
      plottedPoints = numericPoints;
      chartUnit = numericPoints[0]?.canonical_unit?.trim() || null;
    } else {
      plottedPoints = [];
      chartUnit = null;
      chartNotice =
        "Measurements use mixed or missing units and cannot be plotted on a single line chart. Review each value in the values table below.";
    }
  }

  const selectedPoint =
    points.find((point) => point.observation_id === selectedId) ??
    points[points.length - 1] ??
    null;

  // Only shade the reference band from a plotted point whose unit matches the chart's plotted unit.
  let refBounds: { low: number; high: number; text: string } | null = null;
  const expectedUnitKey = normalizeUnitForMatch(chartUnit);
  for (let i = plottedPoints.length - 1; i >= 0; i -= 1) {
    const candidate = plottedPoints[i];
    if (!candidate) continue;
    if (normalizeUnitForMatch(candidate.canonical_unit) !== expectedUnitKey) {
      continue;
    }
    const rawRange = candidate.reference_range;
    if (
      rawRange &&
      typeof rawRange.unit === "string" &&
      rawRange.unit.trim() &&
      expectedUnitKey &&
      normalizeUnitForMatch(rawRange.unit) !== expectedUnitKey
    ) {
      continue;
    }
    const parsed = parseReferenceBounds(rawRange);
    if (parsed) {
      refBounds = parsed;
      break;
    }
  }

  const plotWidth = CHART_WIDTH - PAD_LEFT - PAD_RIGHT;
  const plotHeight = CHART_HEIGHT - PAD_TOP - PAD_BOTTOM;

  const yValues = plottedPoints.map((point) => point.canonical_value);
  if (refBounds) {
    yValues.push(refBounds.low, refBounds.high);
  }
  const rawMin = yValues.length ? Math.min(...yValues) : 0;
  const rawMax = yValues.length ? Math.max(...yValues) : 10;
  const span = rawMax - rawMin || Math.max(Math.abs(rawMax) * 0.2, 1);
  const yMin = rawMin - span * 0.15;
  const yMax = rawMax + span * 0.15;

  function xFor(index: number, total: number): number {
    if (total <= 1) return PAD_LEFT + plotWidth / 2;
    return PAD_LEFT + (index / (total - 1)) * plotWidth;
  }

  function yFor(value: number): number {
    const ratio = (value - yMin) / (yMax - yMin || 1);
    return PAD_TOP + plotHeight - ratio * plotHeight;
  }

  const yTicks = [0, 0.25, 0.5, 0.75, 1].map((t) => ({
    value: yMin + t * (yMax - yMin),
    y: PAD_TOP + plotHeight - t * plotHeight,
  }));

  const polylinePoints = plottedPoints
    .map(
      (point, idx) =>
        `${xFor(idx, plottedPoints.length).toFixed(1)},${yFor(point.canonical_value).toFixed(1)}`,
    )
    .join(" ");

  const labelStep =
    plottedPoints.length > 5
      ? Math.ceil((plottedPoints.length - 1) / 4)
      : 1;

  const showOriginalOnSelected =
    selectedPoint !== null &&
    (selectedPoint.corrected_value !== null ||
      (selectedPoint.unit_normalized &&
        selectedPoint.original_unit !== null &&
        selectedPoint.original_unit !== selectedPoint.canonical_unit));

  return (
    <section
      className="panel flex flex-col gap-5"
      aria-label={`${series.label} trend for ${series.profile.display_name}`}
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <p className="eyebrow">
            {series.profile.display_name} · {series.body_system_label}
          </p>
          <h2 className="text-2xl">
            {series.label}
            {series.canonical_unit ? (
              <span className="muted ml-2 text-base font-normal">
                ({series.canonical_unit})
              </span>
            ) : null}
          </h2>
        </div>
        <div className="flex flex-wrap items-center gap-3 text-xs">
          <span className="inline-flex items-center gap-1.5">
            <span
              className="bg-sage inline-block h-2.5 w-2.5 rounded-full"
              aria-hidden="true"
            />
            Normal
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span
              className="bg-clay inline-block h-2.5 w-2.5 rounded-full"
              aria-hidden="true"
            />
            Flagged
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span
              className="border-honey bg-surface inline-block h-2.5 w-2.5 rounded-full border-2"
              aria-hidden="true"
            />
            Corrected
          </span>
        </div>
      </div>

      {points.length === 0 ? (
        <p className="muted text-sm">
          No active observations recorded for {series.label}.
        </p>
      ) : (
        <>
          {plottedPoints.length > 0 ? (
            <div className="bg-surface-sunk/50 border-line overflow-x-auto rounded-2xl border p-3">
              <svg
                viewBox={`0 0 ${CHART_WIDTH} ${CHART_HEIGHT}`}
                className="h-auto w-full"
                role="group"
                aria-label={`${series.label} values over time`}
              >
                {/* Horizontal gridlines & Y ticks */}
                {yTicks.map((tick, idx) => (
                  <g key={`ytick-${idx}`}>
                    <line
                      x1={PAD_LEFT}
                      x2={CHART_WIDTH - PAD_RIGHT}
                      y1={tick.y}
                      y2={tick.y}
                      stroke="var(--color-line)"
                      strokeWidth={1}
                    />
                    <text
                      x={PAD_LEFT - 8}
                      y={tick.y}
                      textAnchor="end"
                      dominantBaseline="central"
                      fill="var(--color-ink-soft)"
                      fontSize="10.5"
                    >
                      {formatNumber(tick.value)}
                    </text>
                  </g>
                ))}

                {/* Shaded reference range band */}
                {refBounds ? (
                  <g aria-label={`Reference range ${refBounds.text}`}>
                    <rect
                      x={PAD_LEFT}
                      y={yFor(refBounds.high)}
                      width={plotWidth}
                      height={Math.max(
                        1,
                        yFor(refBounds.low) - yFor(refBounds.high),
                      )}
                      fill="var(--color-sage-soft)"
                      opacity="0.7"
                    />
                    <line
                      x1={PAD_LEFT}
                      x2={CHART_WIDTH - PAD_RIGHT}
                      y1={yFor(refBounds.high)}
                      y2={yFor(refBounds.high)}
                      stroke="var(--color-sage)"
                      strokeDasharray="4 4"
                      strokeOpacity="0.6"
                    />
                    <line
                      x1={PAD_LEFT}
                      x2={CHART_WIDTH - PAD_RIGHT}
                      y1={yFor(refBounds.low)}
                      y2={yFor(refBounds.low)}
                      stroke="var(--color-sage)"
                      strokeDasharray="4 4"
                      strokeOpacity="0.6"
                    />
                    <text
                      x={CHART_WIDTH - PAD_RIGHT - 4}
                      y={yFor(refBounds.high) + 12}
                      textAnchor="end"
                      fill="var(--color-sage)"
                      fontSize="10"
                      fontWeight="600"
                    >
                      Ref: {refBounds.text}
                    </text>
                  </g>
                ) : null}

                {/* Connecting line */}
                {plottedPoints.length > 1 ? (
                  <polyline
                    fill="none"
                    stroke="var(--color-sage)"
                    strokeWidth={2.5}
                    strokeLinejoin="round"
                    strokeLinecap="round"
                    points={polylinePoints}
                  />
                ) : null}

                {/* Data point markers & X-axis labels */}
                {plottedPoints.map((point, index) => {
                  const cx = xFor(index, plottedPoints.length);
                  const cy = yFor(point.canonical_value);
                  const selected =
                    selectedPoint?.observation_id === point.observation_id;
                  const abnormal = isAbnormalFlag(point.flag);
                  const corrected = point.quality_state === "user_corrected";
                  const fill = abnormal
                    ? "var(--color-clay)"
                    : "var(--color-sage)";
                  const stroke = corrected
                    ? "var(--color-honey)"
                    : "var(--color-surface)";
                  const showDateLabel =
                    index === 0 ||
                    index === plottedPoints.length - 1 ||
                    (index % labelStep === 0 &&
                      plottedPoints.length - 1 - index >=
                        Math.ceil(labelStep / 2));
                  const dateAnchor =
                    plottedPoints.length <= 1
                      ? "middle"
                      : index === 0
                        ? "start"
                        : index === plottedPoints.length - 1
                          ? "end"
                          : "middle";
                  return (
                    <g
                      key={point.observation_id}
                      role="button"
                      tabIndex={0}
                      aria-label={`${reportDate(point.effective_date)}: ${formatNumber(point.canonical_value)} ${point.canonical_unit ?? ""}`}
                      aria-pressed={selected}
                      className="cursor-pointer"
                      onClick={() => setSelectedId(point.observation_id)}
                      onFocus={() => setSelectedId(point.observation_id)}
                      onKeyDown={(event) =>
                        handlePointKey(event, () =>
                          setSelectedId(point.observation_id),
                        )
                      }
                    >
                      {selected ? (
                        <circle
                          cx={cx}
                          cy={cy}
                          r={11}
                          fill={fill}
                          opacity="0.18"
                        />
                      ) : null}
                      <circle
                        cx={cx}
                        cy={cy}
                        r={selected ? 6.5 : 5}
                        fill={fill}
                        stroke={stroke}
                        strokeWidth={corrected ? 2.8 : 2}
                      />
                      {showDateLabel ? (
                        <text
                          x={cx}
                          y={CHART_HEIGHT - 16}
                          textAnchor={dateAnchor}
                          fill="var(--color-ink-soft)"
                          fontSize="10"
                        >
                          {reportDate(point.effective_date)}
                        </text>
                      ) : null}
                    </g>
                  );
                })}
              </svg>
            </div>
          ) : null}

          {chartNotice ? (
            <p
              role="note"
              className="border-line bg-surface-sunk/70 text-ink-soft rounded-xl border px-3.5 py-2.5 text-xs"
            >
              {chartNotice}
            </p>
          ) : null}

          {/* Selected point detail callout */}
          {selectedPoint ? (
            <div
              className="bg-surface-sunk flex flex-col gap-3 rounded-2xl p-4 text-sm"
              aria-label="Selected measurement details"
            >
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <p className="muted text-xs">
                    {reportDate(selectedPoint.effective_date)} ·{" "}
                    {selectedPoint.report_display_filename}
                  </p>
                  <p className="mt-1 text-lg font-semibold">
                    {formatPointValue(selectedPoint)}
                    {selectedPoint.flag ? (
                      <span
                        className={`ml-2 rounded-full px-2 py-0.5 text-xs font-semibold ${
                          isAbnormalFlag(selectedPoint.flag)
                            ? "bg-clay-soft text-clay"
                            : "bg-sage-soft text-sage"
                        }`}
                      >
                        {selectedPoint.flag}
                      </span>
                    ) : null}
                  </p>
                  {series.canonical_unit && !selectedPoint.unit_normalized ? (
                    <p className="muted mt-0.5 text-xs">
                      Original unit (not converted)
                    </p>
                  ) : null}
                  {showOriginalOnSelected ? (
                    <p className="muted mt-0.5 text-xs">
                      Original extracted:{" "}
                      {formatRawValue(
                        selectedPoint.original_value,
                        selectedPoint.original_unit,
                      )}
                      {selectedPoint.unit_normalized
                        ? " (normalized to canonical unit)"
                        : ""}
                    </p>
                  ) : null}
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <span className="border-line bg-surface rounded-full border px-2.5 py-0.5 text-xs font-medium">
                    {qualityLabel(selectedPoint.quality_state)}
                  </span>
                  <button
                    type="button"
                    className="button"
                    onClick={() => onOpenReport(selectedPoint)}
                  >
                    Open source report
                  </button>
                </div>
              </div>
              {selectedPoint.reference_range ? (
                <p className="muted text-xs">
                  Reference range:{" "}
                  {formatReferenceText(selectedPoint.reference_range)}
                </p>
              ) : null}
              {selectedPoint.source_text_span ? (
                <blockquote className="border-line text-ink-soft m-0 border-l-2 pl-3 text-xs [overflow-wrap:anywhere]">
                  {selectedPoint.logical_page
                    ? `Page ${selectedPoint.logical_page}: `
                    : ""}
                  “{selectedPoint.source_text_span}”
                </blockquote>
              ) : null}
            </div>
          ) : null}

          {/* Accessible values table */}
          <div className="flex flex-col gap-2">
            <h3 className="text-base">Values table</h3>
            <div className="border-line overflow-x-auto rounded-2xl border">
              <table className="w-full border-collapse text-left text-sm">
                <thead>
                  <tr className="border-line bg-surface-sunk/60 text-ink-soft border-b text-xs font-semibold">
                    <th scope="col" className="px-3.5 py-2.5">
                      Date
                    </th>
                    <th scope="col" className="px-3.5 py-2.5">
                      Value
                    </th>
                    <th scope="col" className="px-3.5 py-2.5">
                      Original value
                    </th>
                    <th scope="col" className="px-3.5 py-2.5">
                      Reference range
                    </th>
                    <th scope="col" className="px-3.5 py-2.5">
                      Status
                    </th>
                    <th scope="col" className="px-3.5 py-2.5">
                      Source
                    </th>
                  </tr>
                </thead>
                <tbody className="divide-line divide-y">
                  {points.map((point) => {
                    const isSelected =
                      selectedPoint?.observation_id === point.observation_id;
                    return (
                      <tr
                        key={point.observation_id}
                        className={
                          isSelected ? "bg-sage-soft/50" : "hover:bg-surface-sunk/50"
                        }
                      >
                        <td className="px-3.5 py-2.5 whitespace-nowrap">
                          {reportDate(point.effective_date)}
                        </td>
                        <td className="px-3.5 py-2.5 font-medium whitespace-nowrap">
                          {formatPointValue(point)}
                          {point.flag ? (
                            <span className="muted ml-1.5 text-xs">
                              ({point.flag})
                            </span>
                          ) : null}
                        </td>
                        <td className="muted px-3.5 py-2.5 whitespace-nowrap text-xs">
                          {formatRawValue(
                            point.original_value,
                            point.original_unit,
                          )}
                        </td>
                        <td className="muted px-3.5 py-2.5 whitespace-nowrap text-xs">
                          {formatReferenceText(point.reference_range)}
                        </td>
                        <td className="px-3.5 py-2.5 whitespace-nowrap text-xs">
                          {qualityLabel(point.quality_state)}
                        </td>
                        <td className="px-3.5 py-2.5 whitespace-nowrap">
                          <button
                            type="button"
                            className="button button--quiet min-h-0 px-3 py-1 text-xs"
                            onClick={() => onOpenReport(point)}
                          >
                            Open report
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </div>
        </>
      )}
    </section>
  );
}
