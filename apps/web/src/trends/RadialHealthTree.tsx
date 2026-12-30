import type { KeyboardEvent } from "react";
import type {
  TrendsBodySystemNode,
  TrendsMetricLeaf,
  TrendsProfileNode,
  TrendsTree,
} from "../api/trends";

const CENTER_X = 520;
const CENTER_Y = 380;
const PROFILE_RADIUS = 118;
const SYSTEM_RADIUS = 236;
const METRIC_RADIUS = 336;

function polar(angle: number, radius: number): { x: number; y: number } {
  return {
    x: CENTER_X + Math.cos(angle) * radius,
    y: CENTER_Y + Math.sin(angle) * radius,
  };
}

function curvedPath(
  from: { x: number; y: number },
  to: { x: number; y: number },
): string {
  const midX = (from.x + to.x) / 2;
  const midY = (from.y + to.y) / 2;
  const dx = to.x - from.x;
  const dy = to.y - from.y;
  const cx = midX - dy * 0.08;
  const cy = midY + dx * 0.08;
  return `M ${from.x.toFixed(1)} ${from.y.toFixed(1)} Q ${cx.toFixed(1)} ${cy.toFixed(1)} ${to.x.toFixed(1)} ${to.y.toFixed(1)}`;
}

function fanAngles(
  centerAngle: number,
  count: number,
  maxSpreadRadians: number,
  minStepRadians = 0.56,
): number[] {
  if (count <= 0) return [];
  if (count === 1) return [centerAngle];
  const spread = Math.min(maxSpreadRadians, (count - 1) * minStepRadians);
  const start = centerAngle - spread / 2;
  const step = spread / (count - 1);
  return Array.from({ length: count }, (_, idx) => start + idx * step);
}

function staggeredRadius(
  baseRadius: number,
  index: number,
  count: number,
  threshold: number,
  offset: number,
): number {
  if (count < threshold) return baseRadius;
  return index % 2 === 0 ? baseRadius - offset : baseRadius + offset;
}

function shortText(text: string, max = 16): string {
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
}

function formatLeafValue(leaf: TrendsMetricLeaf): string {
  if (leaf.latest_value === null) return "—";
  const val = Number.isInteger(leaf.latest_value)
    ? String(leaf.latest_value)
    : leaf.latest_value.toFixed(1).replace(/\.0$/, "");
  return leaf.latest_unit ? `${val} ${leaf.latest_unit}` : val;
}

function activateOnKey(
  event: KeyboardEvent<SVGGElement>,
  handler: () => void,
) {
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    handler();
  }
}

export function RadialHealthTree({
  tree,
  selectedProfileId,
  selectedSystemKey,
  selectedMetricKey,
  onSelectProfile,
  onSelectSystem,
  onSelectMetric,
}: {
  tree: TrendsTree;
  selectedProfileId: string | null;
  selectedSystemKey: string | null;
  selectedMetricKey: string | null;
  onSelectProfile: (profileId: string | null) => void;
  onSelectSystem: (systemKey: string | null) => void;
  onSelectMetric: (metricKey: string | null) => void;
}) {
  const profiles: TrendsProfileNode[] = tree.profiles;
  const selectedProfile =
    profiles.find((node) => node.profile.id === selectedProfileId) ?? null;
  const selectedSystem: TrendsBodySystemNode | null =
    selectedProfile?.body_systems.find(
      (system) => system.key === selectedSystemKey,
    ) ?? null;
  const selectedMetric: TrendsMetricLeaf | null =
    selectedSystem?.metrics.find(
      (metric) => metric.metric_key === selectedMetricKey,
    ) ?? null;

  const profileAngles = profiles.map((_, index) => {
    if (profiles.length === 1) return -Math.PI / 6;
    return -Math.PI / 2 + (index * 2 * Math.PI) / profiles.length;
  });

  const selectedProfileIndex = profiles.findIndex(
    (node) => node.profile.id === selectedProfileId,
  );
  const selectedProfileAngle =
    selectedProfileIndex >= 0 ? (profileAngles[selectedProfileIndex] ?? 0) : 0;

  const bodySystems = selectedProfile?.body_systems ?? [];
  const systemAngles = fanAngles(
    selectedProfileAngle,
    bodySystems.length,
    Math.PI * 1.5,
    0.58,
  );

  const selectedSystemIndex = bodySystems.findIndex(
    (system) => system.key === selectedSystemKey,
  );
  const selectedSystemAngle =
    selectedSystemIndex >= 0
      ? (systemAngles[selectedSystemIndex] ?? selectedProfileAngle)
      : selectedProfileAngle;
  const selectedSystemRadius =
    selectedSystemIndex >= 0
      ? staggeredRadius(
          SYSTEM_RADIUS,
          selectedSystemIndex,
          bodySystems.length,
          5,
          12,
        )
      : SYSTEM_RADIUS;

  const metrics = selectedSystem?.metrics ?? [];
  const metricAngles = fanAngles(
    selectedSystemAngle,
    metrics.length,
    Math.PI * 1.45,
    0.44,
  );

  return (
    <div className="panel flex flex-col gap-4">
      <div className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <p className="eyebrow">Radial Health Map</p>
            <h2 className="text-xl">Explore by family member and body system</h2>
          </div>
          <span className="muted text-xs">
            Click a node or use the trail below to drill down
          </span>
        </div>

        {/* Accessible breadcrumb trail */}
        <nav
          aria-label="Health map hierarchy"
          className="bg-surface-sunk flex flex-wrap items-center gap-1.5 rounded-2xl px-3 py-2 text-sm"
        >
          <button
            type="button"
            aria-current={selectedProfile === null ? "location" : undefined}
            className={`cursor-pointer rounded-full px-2.5 py-1 font-medium transition-colors ${
              selectedProfile === null
                ? "bg-sage text-on-sage"
                : "text-ink-soft hover:bg-surface hover:text-ink"
            }`}
            onClick={() => onSelectProfile(null)}
          >
            {tree.root_label}
          </button>
          {selectedProfile ? (
            <>
              <span aria-hidden="true" className="muted">
                ›
              </span>
              <button
                type="button"
                aria-current={selectedSystem === null ? "location" : undefined}
                className={`cursor-pointer rounded-full px-2.5 py-1 font-medium transition-colors ${
                  selectedSystem === null
                    ? "bg-sage text-on-sage"
                    : "text-ink-soft hover:bg-surface hover:text-ink"
                }`}
                onClick={() => onSelectSystem(null)}
              >
                {selectedProfile.profile.display_name}
              </button>
            </>
          ) : null}
          {selectedSystem ? (
            <>
              <span aria-hidden="true" className="muted">
                ›
              </span>
              <button
                type="button"
                aria-current={selectedMetric === null ? "location" : undefined}
                className={`cursor-pointer rounded-full px-2.5 py-1 font-medium transition-colors ${
                  selectedMetric === null
                    ? "bg-sage text-on-sage"
                    : "text-ink-soft hover:bg-surface hover:text-ink"
                }`}
                onClick={() => onSelectMetric(null)}
              >
                {selectedSystem.label}
              </button>
            </>
          ) : null}
          {selectedMetric ? (
            <>
              <span aria-hidden="true" className="muted">
                ›
              </span>
              <span
                aria-current="location"
                className="bg-sage-soft text-sage rounded-full px-2.5 py-1 font-semibold"
              >
                {selectedMetric.label}
              </span>
            </>
          ) : null}
        </nav>

        {/* Accessible quick-selection pills for keyboard & mobile users */}
        <div className="flex flex-wrap items-center gap-2 text-xs">
          {!selectedProfile ? (
            profiles.map((node) => (
              <button
                key={node.profile.id}
                type="button"
                className="border-line bg-surface hover:border-sage cursor-pointer rounded-full border px-3 py-1.5 font-medium transition-colors"
                onClick={() => onSelectProfile(node.profile.id)}
              >
                {node.profile.display_name} ({node.body_systems.length}{" "}
                {node.body_systems.length === 1 ? "system" : "systems"})
              </button>
            ))
          ) : !selectedSystem ? (
            bodySystems.length ? (
              bodySystems.map((system) => (
                <button
                  key={system.key}
                  type="button"
                  className={`cursor-pointer rounded-full border px-3 py-1.5 font-medium transition-colors ${
                    system.has_abnormal
                      ? "border-clay/40 bg-honey-soft text-ink hover:border-clay"
                      : "border-line bg-surface hover:border-sage"
                  }`}
                  onClick={() => onSelectSystem(system.key)}
                >
                  {system.label} ({system.metric_count})
                </button>
              ))
            ) : (
              <p className="muted text-sm">
                No lab measurements recorded for{" "}
                {selectedProfile.profile.display_name} yet.
              </p>
            )
          ) : (
            metrics.map((metric) => {
              const active = metric.metric_key === selectedMetricKey;
              return (
                <button
                  key={metric.metric_key}
                  type="button"
                  aria-pressed={active}
                  className={`cursor-pointer rounded-full border px-3 py-1.5 font-medium transition-colors ${
                    active
                      ? "border-sage bg-sage text-on-sage"
                      : metric.has_abnormal
                        ? "border-clay/40 bg-honey-soft text-ink hover:border-clay"
                        : "border-line bg-surface hover:border-sage"
                  }`}
                  onClick={() => onSelectMetric(metric.metric_key)}
                >
                  {metric.label}: {formatLeafValue(metric)}
                </button>
              );
            })
          )}
        </div>
      </div>

      {/* Interactive SVG radial mind-map */}
      <div className="bg-surface-sunk/60 border-line overflow-x-auto rounded-2xl border p-2">
        <svg
          viewBox="0 0 1040 760"
          className="mx-auto h-auto w-full max-w-[820px]"
          role="group"
          aria-label="Interactive family health map"
        >
          {/* Concentric guide rings */}
          <circle
            cx={CENTER_X}
            cy={CENTER_Y}
            r={PROFILE_RADIUS}
            fill="none"
            stroke="var(--color-line)"
            strokeDasharray="4 6"
          />
          {selectedProfile ? (
            <circle
              cx={CENTER_X}
              cy={CENTER_Y}
              r={SYSTEM_RADIUS}
              fill="none"
              stroke="var(--color-line)"
              strokeDasharray="4 6"
            />
          ) : null}
          {selectedSystem ? (
            <circle
              cx={CENTER_X}
              cy={CENTER_Y}
              r={METRIC_RADIUS}
              fill="none"
              stroke="var(--color-line)"
              strokeDasharray="4 6"
            />
          ) : null}

          {/* Level 1 edges: Center -> Profiles */}
          {profiles.map((node, index) => {
            const angle = profileAngles[index] ?? 0;
            const pos = polar(angle, PROFILE_RADIUS);
            const isSelected = node.profile.id === selectedProfileId;
            return (
              <path
                key={`edge-profile-${node.profile.id}`}
                d={curvedPath({ x: CENTER_X, y: CENTER_Y }, pos)}
                fill="none"
                stroke={
                  isSelected
                    ? "var(--color-sage)"
                    : "var(--color-line-strong)"
                }
                strokeWidth={isSelected ? 2.5 : 1.5}
              />
            );
          })}

          {/* Level 2 edges: Selected Profile -> Body Systems */}
          {selectedProfile
            ? bodySystems.map((system, index) => {
                const from = polar(selectedProfileAngle, PROFILE_RADIUS);
                const radius = staggeredRadius(
                  SYSTEM_RADIUS,
                  index,
                  bodySystems.length,
                  5,
                  12,
                );
                const to = polar(systemAngles[index] ?? 0, radius);
                const isSelected = system.key === selectedSystemKey;
                return (
                  <path
                    key={`edge-system-${system.key}`}
                    d={curvedPath(from, to)}
                    fill="none"
                    stroke={
                      isSelected
                        ? "var(--color-sage)"
                        : system.has_abnormal
                          ? "var(--color-clay)"
                          : "var(--color-line-strong)"
                    }
                    strokeWidth={isSelected ? 2.4 : 1.5}
                    strokeOpacity={isSelected ? 1 : 0.75}
                  />
                );
              })
            : null}

          {/* Level 3 edges: Selected Body System -> Metrics */}
          {selectedSystem
            ? metrics.map((metric, index) => {
                const from = polar(selectedSystemAngle, selectedSystemRadius);
                const radius = staggeredRadius(
                  METRIC_RADIUS,
                  index,
                  metrics.length,
                  6,
                  16,
                );
                const to = polar(metricAngles[index] ?? 0, radius);
                const isSelected = metric.metric_key === selectedMetricKey;
                return (
                  <path
                    key={`edge-metric-${metric.metric_key}`}
                    d={curvedPath(from, to)}
                    fill="none"
                    stroke={
                      isSelected
                        ? "var(--color-sage)"
                        : metric.has_abnormal
                          ? "var(--color-clay)"
                          : "var(--color-line-strong)"
                    }
                    strokeWidth={isSelected ? 2.2 : 1.3}
                  />
                );
              })
            : null}

          {/* Center Root Node: My Family */}
          <g
            role="button"
            tabIndex={0}
            aria-label={`${tree.root_label} root node`}
            className="cursor-pointer"
            onClick={() => onSelectProfile(null)}
            onKeyDown={(event) =>
              activateOnKey(event, () => onSelectProfile(null))
            }
          >
            <circle
              cx={CENTER_X}
              cy={CENTER_Y}
              r={44}
              fill="var(--color-sage)"
              stroke="var(--color-surface)"
              strokeWidth={3}
            />
            <text
              x={CENTER_X}
              y={CENTER_Y - 2}
              textAnchor="middle"
              dominantBaseline="central"
              fill="var(--color-on-sage)"
              fontSize="13"
              fontWeight="700"
            >
              {tree.root_label}
            </text>
            <text
              x={CENTER_X}
              y={CENTER_Y + 15}
              textAnchor="middle"
              dominantBaseline="central"
              fill="var(--color-on-sage)"
              fontSize="10"
              opacity="0.88"
            >
              {profiles.length}{" "}
              {profiles.length === 1 ? "member" : "members"}
            </text>
          </g>

          {/* Level 1 Nodes: Family Members */}
          {profiles.map((node, index) => {
            const angle = profileAngles[index] ?? 0;
            const pos = polar(angle, PROFILE_RADIUS);
            const isSelected = node.profile.id === selectedProfileId;
            return (
              <g
                key={node.profile.id}
                role="button"
                tabIndex={0}
                aria-label={`Family member ${node.profile.display_name}`}
                aria-pressed={isSelected}
                className="cursor-pointer"
                onClick={() => onSelectProfile(node.profile.id)}
                onKeyDown={(event) =>
                  activateOnKey(event, () => onSelectProfile(node.profile.id))
                }
              >
                <circle
                  cx={pos.x}
                  cy={pos.y}
                  r={34}
                  fill={
                    isSelected
                      ? "var(--color-sage-soft)"
                      : "var(--color-surface)"
                  }
                  stroke={
                    isSelected
                      ? "var(--color-sage)"
                      : "var(--color-line-strong)"
                  }
                  strokeWidth={isSelected ? 2.5 : 1.5}
                />
                <text
                  x={pos.x}
                  y={pos.y - 4}
                  textAnchor="middle"
                  dominantBaseline="central"
                  fill="var(--color-ink)"
                  fontSize="11.5"
                  fontWeight={isSelected ? "700" : "600"}
                >
                  {shortText(node.profile.display_name, 12)}
                </text>
                <text
                  x={pos.x}
                  y={pos.y + 11}
                  textAnchor="middle"
                  dominantBaseline="central"
                  fill="var(--color-ink-soft)"
                  fontSize="9.5"
                >
                  {node.body_systems.length}{" "}
                  {node.body_systems.length === 1 ? "system" : "systems"}
                </text>
              </g>
            );
          })}

          {/* Level 2 Nodes: Body Systems */}
          {selectedProfile
            ? bodySystems.map((system, index) => {
                const radius = staggeredRadius(
                  SYSTEM_RADIUS,
                  index,
                  bodySystems.length,
                  5,
                  12,
                );
                const pos = polar(systemAngles[index] ?? 0, radius);
                const isSelected = system.key === selectedSystemKey;
                return (
                  <g
                    key={system.key}
                    role="button"
                    tabIndex={0}
                    aria-label={`Body system ${system.label}`}
                    aria-pressed={isSelected}
                    className="cursor-pointer"
                    onClick={() => onSelectSystem(system.key)}
                    onKeyDown={(event) =>
                      activateOnKey(event, () => onSelectSystem(system.key))
                    }
                  >
                    <rect
                      x={pos.x - 56}
                      y={pos.y - 20}
                      width={112}
                      height={40}
                      rx={20}
                      fill={
                        isSelected
                          ? "var(--color-sage)"
                          : system.has_abnormal
                            ? "var(--color-honey-soft)"
                            : "var(--color-surface)"
                      }
                      stroke={
                        isSelected
                          ? "var(--color-sage-deep)"
                          : system.has_abnormal
                            ? "var(--color-clay)"
                            : "var(--color-line-strong)"
                      }
                      strokeWidth={isSelected ? 2 : 1.4}
                    />
                    <text
                      x={pos.x}
                      y={pos.y - 4}
                      textAnchor="middle"
                      dominantBaseline="central"
                      fill={
                        isSelected
                          ? "var(--color-on-sage)"
                          : "var(--color-ink)"
                      }
                      fontSize="11"
                      fontWeight="600"
                    >
                      {shortText(system.label, 15)}
                    </text>
                    <text
                      x={pos.x}
                      y={pos.y + 10}
                      textAnchor="middle"
                      dominantBaseline="central"
                      fill={
                        isSelected
                          ? "var(--color-on-sage)"
                          : "var(--color-ink-soft)"
                      }
                      fontSize="9.5"
                      opacity={isSelected ? "0.9" : "1"}
                    >
                      {system.metric_count}{" "}
                      {system.metric_count === 1 ? "metric" : "metrics"}
                    </text>
                  </g>
                );
              })
            : null}

          {/* Level 3 Nodes: Metrics */}
          {selectedSystem
            ? metrics.map((metric, index) => {
                const radius = staggeredRadius(
                  METRIC_RADIUS,
                  index,
                  metrics.length,
                  6,
                  16,
                );
                const pos = polar(metricAngles[index] ?? 0, radius);
                const isSelected = metric.metric_key === selectedMetricKey;
                return (
                  <g
                    key={metric.metric_key}
                    role="button"
                    tabIndex={0}
                    aria-label={`Metric ${metric.label} ${formatLeafValue(metric)}`}
                    aria-pressed={isSelected}
                    className="cursor-pointer"
                    onClick={() => onSelectMetric(metric.metric_key)}
                    onKeyDown={(event) =>
                      activateOnKey(event, () =>
                        onSelectMetric(metric.metric_key),
                      )
                    }
                  >
                    <rect
                      x={pos.x - 62}
                      y={pos.y - 21}
                      width={124}
                      height={42}
                      rx={14}
                      fill={
                        isSelected
                          ? "var(--color-sage-soft)"
                          : "var(--color-surface)"
                      }
                      stroke={
                        isSelected
                          ? "var(--color-sage)"
                          : metric.has_abnormal
                            ? "var(--color-clay)"
                            : "var(--color-line-strong)"
                      }
                      strokeWidth={isSelected ? 2.2 : 1.4}
                    />
                    <text
                      x={pos.x}
                      y={pos.y - 5}
                      textAnchor="middle"
                      dominantBaseline="central"
                      fill="var(--color-ink)"
                      fontSize="10.5"
                      fontWeight="700"
                    >
                      {shortText(metric.label, 16)}
                    </text>
                    <text
                      x={pos.x}
                      y={pos.y + 10}
                      textAnchor="middle"
                      dominantBaseline="central"
                      fill={
                        metric.has_abnormal
                          ? "var(--color-clay)"
                          : "var(--color-sage)"
                      }
                      fontSize="10"
                      fontWeight="600"
                    >
                      {shortText(formatLeafValue(metric), 18)}
                    </text>
                  </g>
                );
              })
            : null}
        </svg>
      </div>
    </div>
  );
}
