import type {
  TrendsBodySystemNode,
  TrendsMetricLeaf,
  TrendsProfileNode,
  TrendsTree,
} from "../api/trends";

const HOTSPOTS: Record<
  string,
  { x: number; y: number; side: "left" | "right" }
> = {
  thyroid: { x: 130, y: 78, side: "right" },
  lipids: { x: 142, y: 126, side: "right" },
  blood: { x: 96, y: 128, side: "left" },
  liver: { x: 112, y: 162, side: "left" },
  kidney: { x: 146, y: 184, side: "right" },
  metabolic: { x: 130, y: 210, side: "left" },
};

function formatMetricBrief(metric: TrendsMetricLeaf): string {
  if (metric.latest_value === null) return "—";
  const unit = metric.latest_unit ?? metric.canonical_unit ?? "";
  return unit ? `${metric.latest_value} ${unit}` : String(metric.latest_value);
}

export function BodySilhouetteMap({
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
  const profiles = tree.profiles;
  const activeProfile: TrendsProfileNode | null =
    profiles.find((entry) => entry.profile.id === selectedProfileId) ??
    profiles[0] ??
    null;
  const systems: TrendsBodySystemNode[] = activeProfile?.body_systems ?? [];
  const activeSystem: TrendsBodySystemNode | null =
    systems.find((entry) => entry.key === selectedSystemKey) ??
    systems[0] ??
    null;
  const metrics: TrendsMetricLeaf[] = activeSystem?.metrics ?? [];

  const mappedSystems = systems.filter((sys) => sys.key in HOTSPOTS);
  const otherSystems = systems.filter((sys) => !(sys.key in HOTSPOTS));

  return (
    <div className="flex flex-col gap-5">
      {/* Person selector */}
      <div
        className="flex flex-wrap items-center gap-2"
        role="group"
        aria-label="Select family member"
      >
        {profiles.map((entry) => {
          const isSelected = activeProfile?.profile.id === entry.profile.id;
          return (
            <button
              key={entry.profile.id}
              type="button"
              className={isSelected ? "button" : "button button--quiet"}
              aria-pressed={isSelected}
              onClick={() => onSelectProfile(entry.profile.id)}
            >
              {entry.profile.display_name} ({entry.profile.relationship})
            </button>
          );
        })}
      </div>

      {!activeProfile || systems.length === 0 ? (
        <p className="muted text-sm">
          No lab measurements recorded for this family member yet.
        </p>
      ) : (
        <div className="grid grid-cols-1 items-start gap-6 md:grid-cols-2">
          {/* Interactive Body Silhouette */}
          <div className="bg-surface-sunk/60 border-line flex flex-col items-center gap-4 rounded-2xl border p-4">
            <svg
              viewBox="0 0 260 285"
              role="img"
              aria-label={`Interactive body map for ${activeProfile.profile.display_name}`}
              className="h-auto w-full max-w-[260px]"
            >
              {/* Clean, calm anatomical silhouette */}
              <circle
                cx="130"
                cy="38"
                r="22"
                fill="var(--color-surface)"
                stroke="var(--color-line)"
                strokeWidth="1.6"
              />
              <path
                d="M 94 74 C 94 64, 166 64, 166 74 L 178 156 C 180 170, 166 174, 162 164 L 158 262 L 136 262 L 130 208 L 124 262 L 102 262 L 98 164 C 94 174, 80 170, 82 156 Z"
                fill="var(--color-surface)"
                stroke="var(--color-line)"
                strokeWidth="1.6"
              />

              {/* Interactive body-system hotspots */}
              {mappedSystems.map((sys) => {
                const spot = HOTSPOTS[sys.key]!;
                const isSelected = activeSystem?.key === sys.key;
                const labelX = spot.side === "right" ? spot.x + 18 : spot.x - 18;
                return (
                  <g
                    key={sys.key}
                    role="button"
                    tabIndex={0}
                    aria-label={`Body system ${sys.label}`}
                    aria-pressed={isSelected}
                    className="cursor-pointer"
                    onClick={() => onSelectSystem(sys.key)}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" || event.key === " ") {
                        event.preventDefault();
                        onSelectSystem(sys.key);
                      }
                    }}
                  >
                    {isSelected ? (
                      <circle
                        cx={spot.x}
                        cy={spot.y}
                        r={17}
                        fill="var(--color-sage)"
                        opacity="0.18"
                      />
                    ) : null}
                    <circle
                      cx={spot.x}
                      cy={spot.y}
                      r={isSelected ? 11 : 8.5}
                      fill={
                        sys.has_abnormal
                          ? "var(--color-clay, #b45309)"
                          : "var(--color-sage)"
                      }
                      opacity={isSelected ? 1 : 0.78}
                      stroke="var(--color-surface)"
                      strokeWidth="2.2"
                    />
                    <text
                      x={labelX}
                      y={spot.y + 4}
                      textAnchor={spot.side === "right" ? "start" : "end"}
                      fontSize="12"
                      fontWeight={isSelected ? "700" : "600"}
                      fill="var(--color-ink)"
                    >
                      {sys.label.split(" ")[0]}
                    </text>
                  </g>
                );
              })}
            </svg>

            {/* Other / non-anatomical body systems */}
            {otherSystems.length > 0 ? (
              <div className="flex flex-wrap justify-center gap-2">
                {otherSystems.map((sys) => {
                  const isSelected = activeSystem?.key === sys.key;
                  return (
                    <button
                      key={sys.key}
                      type="button"
                      className={isSelected ? "button" : "button button--quiet"}
                      aria-pressed={isSelected}
                      onClick={() => onSelectSystem(sys.key)}
                    >
                      {sys.label} ({sys.metric_count})
                    </button>
                  );
                })}
              </div>
            ) : null}
          </div>

          {/* Metrics panel for the selected body system */}
          <div className="flex flex-col gap-3">
            <div>
              <p className="eyebrow">
                {activeProfile.profile.display_name} · {activeSystem?.label}
              </p>
              <p className="muted mt-1 text-xs">
                Tap a body area on the silhouette or pick a measurement below to
                inspect its trend over time.
              </p>
            </div>
            <div className="flex flex-col gap-2">
              {metrics.map((item) => {
                const isSelected = item.metric_key === selectedMetricKey;
                return (
                  <button
                    key={item.metric_key}
                    type="button"
                    aria-pressed={isSelected}
                    className={`flex w-full cursor-pointer items-center justify-between gap-3 rounded-xl border p-3.5 text-left transition-colors ${
                      isSelected
                        ? "bg-sage-soft border-sage"
                        : item.has_abnormal
                          ? "bg-honey-soft/60 border-line hover:border-sage/50"
                          : "bg-surface-sunk/60 border-line hover:border-sage/50"
                    }`}
                    onClick={() => onSelectMetric(item.metric_key)}
                  >
                    <div className="min-w-0">
                      <strong className="block truncate text-sm">
                        {item.label}
                      </strong>
                      <span className="muted text-xs">
                        {item.observation_count}{" "}
                        {item.observation_count === 1 ? "report" : "reports"}
                        {item.latest_observed_on
                          ? ` · Latest ${item.latest_observed_on}`
                          : ""}
                      </span>
                    </div>
                    <span className="font-mono text-sm font-semibold whitespace-nowrap">
                      {formatMetricBrief(item)}
                    </span>
                  </button>
                );
              })}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
