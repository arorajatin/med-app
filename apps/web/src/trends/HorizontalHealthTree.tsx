import type {
  TrendsBodySystemNode,
  TrendsMetricLeaf,
  TrendsProfileNode,
  TrendsTree,
} from "../api/trends";

function formatMetricBrief(metric: TrendsMetricLeaf): string {
  if (metric.latest_value === null) return "—";
  const unit = metric.latest_unit ?? metric.canonical_unit ?? "";
  return unit ? `${metric.latest_value} ${unit}` : String(metric.latest_value);
}

function truncateLabel(text: string, maxLen: number): string {
  return text.length > maxLen ? `${text.slice(0, maxLen - 1)}…` : text;
}

function bezierPath(x1: number, y1: number, x2: number, y2: number): string {
  const mx = (x1 + x2) / 2;
  return `M ${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}`;
}

export function HorizontalHealthTree({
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
    profiles.find((entry) => entry.profile.id === selectedProfileId) ?? null;
  const systems: TrendsBodySystemNode[] = activeProfile?.body_systems ?? [];
  const activeSystem: TrendsBodySystemNode | null =
    systems.find((entry) => entry.key === selectedSystemKey) ?? null;
  const metrics: TrendsMetricLeaf[] = activeSystem?.metrics ?? [];
  const activeMetric: TrendsMetricLeaf | null =
    metrics.find((entry) => entry.metric_key === selectedMetricKey) ?? null;

  // Dynamic height so branches never overlap even with many people, systems, or metrics.
  const maxColCount = Math.max(profiles.length, systems.length, metrics.length, 2);
  const rowGap = 64;
  const svgHeight = Math.max(300, maxColCount * rowGap + 64);
  const centerY = svgHeight / 2;

  const colPositions = (count: number) => {
    if (count === 0) return [];
    const total = (count - 1) * rowGap;
    const startY = centerY - total / 2;
    return Array.from({ length: count }, (_, idx) => startY + idx * rowGap);
  };

  const rootX = 82;
  const personX = 258;
  const systemX = 468;
  const metricX = 696;

  const personYs = colPositions(profiles.length);
  const systemYs = colPositions(systems.length);
  const metricYs = colPositions(metrics.length);

  const activeProfileIndex = activeProfile
    ? profiles.findIndex((p) => p.profile.id === activeProfile.profile.id)
    : -1;
  const activeProfileY =
    activeProfileIndex >= 0 ? (personYs[activeProfileIndex] ?? centerY) : centerY;

  const activeSystemIndex = activeSystem
    ? systems.findIndex((s) => s.key === activeSystem.key)
    : -1;
  const activeSystemY =
    activeSystemIndex >= 0 ? (systemYs[activeSystemIndex] ?? centerY) : centerY;

  return (
    <div className="flex flex-col gap-4">
      {/* Accessible breadcrumb & quick-select trail */}
      <nav
        aria-label="Health map breadcrumb"
        className="flex flex-wrap items-center gap-1.5 text-sm"
      >
        <button
          type="button"
          aria-current={!activeProfile ? "location" : undefined}
          className={`cursor-pointer rounded-full px-3 py-1 font-medium transition-colors ${
            !activeProfile
              ? "bg-sage text-on-sage"
              : "bg-surface-sunk text-ink hover:bg-sage-soft"
          }`}
          onClick={() => onSelectProfile(null)}
        >
          {tree.root_label}
        </button>
        {activeProfile ? (
          <>
            <span aria-hidden="true" className="muted">
              ›
            </span>
            <button
              type="button"
              aria-current={!activeSystem ? "location" : undefined}
              className={`cursor-pointer rounded-full px-3 py-1 font-medium transition-colors ${
                !activeSystem
                  ? "bg-sage text-on-sage"
                  : "bg-surface-sunk text-ink hover:bg-sage-soft"
              }`}
              onClick={() => onSelectSystem(null)}
            >
              {activeProfile.profile.display_name}
            </button>
          </>
        ) : null}
        {activeSystem ? (
          <>
            <span aria-hidden="true" className="muted">
              ›
            </span>
            <button
              type="button"
              aria-current={!activeMetric ? "location" : undefined}
              className={`cursor-pointer rounded-full px-3 py-1 font-medium transition-colors ${
                !activeMetric
                  ? "bg-sage text-on-sage"
                  : "bg-surface-sunk text-ink hover:bg-sage-soft"
              }`}
              onClick={() => onSelectMetric(null)}
            >
              {activeSystem.label}
            </button>
          </>
        ) : null}
        {activeMetric ? (
          <>
            <span aria-hidden="true" className="muted">
              ›
            </span>
            <span
              aria-current="location"
              className="bg-sage-soft text-sage rounded-full px-3 py-1 font-semibold"
            >
              {activeMetric.label}
            </span>
          </>
        ) : null}
      </nav>

      {/* Quick-select pills for keyboard & mobile users */}
      <div className="flex flex-wrap gap-2" aria-label="Quick node selection">
        {!activeProfile
          ? profiles.map((entry) => (
              <button
                key={entry.profile.id}
                type="button"
                className="button button--quiet"
                onClick={() => onSelectProfile(entry.profile.id)}
              >
                {entry.profile.display_name} ({entry.body_systems.length}{" "}
                {entry.body_systems.length === 1 ? "system" : "systems"})
              </button>
            ))
          : !activeSystem
            ? systems.map((sys) => (
                <button
                  key={sys.key}
                  type="button"
                  className="button button--quiet"
                  onClick={() => onSelectSystem(sys.key)}
                >
                  {sys.label} ({sys.metric_count})
                </button>
              ))
            : metrics.map((item) => (
                <button
                  key={item.metric_key}
                  type="button"
                  className={
                    item.metric_key === selectedMetricKey
                      ? "button"
                      : "button button--quiet"
                  }
                  aria-pressed={item.metric_key === selectedMetricKey}
                  onClick={() => onSelectMetric(item.metric_key)}
                >
                  {item.label}: {formatMetricBrief(item)}
                </button>
              ))}
      </div>

      {/* Horizontal left-to-right SVG tree */}
      <div className="bg-surface-sunk/60 border-line w-full overflow-x-auto rounded-2xl border p-2">
        <svg
          viewBox={`0 0 820 ${svgHeight}`}
          role="img"
          aria-label="Horizontal family health tree from My Family to family members, body systems, and lab metrics"
          className="h-auto w-full min-w-[680px]"
        >
          {/* Root -> People edges */}
          {profiles.map((entry, idx) => {
            const py = personYs[idx] ?? centerY;
            const isSelected = entry.profile.id === selectedProfileId;
            return (
              <path
                key={`edge-p-${entry.profile.id}`}
                d={bezierPath(rootX + 60, centerY, personX - 66, py)}
                fill="none"
                stroke={isSelected ? "var(--color-sage)" : "var(--color-line)"}
                strokeWidth={isSelected ? 2.5 : 1.5}
              />
            );
          })}

          {/* Selected Person -> Body Systems edges */}
          {activeProfile
            ? systems.map((sys, idx) => {
                const sy = systemYs[idx] ?? centerY;
                const isSelected = sys.key === selectedSystemKey;
                return (
                  <path
                    key={`edge-s-${sys.key}`}
                    d={bezierPath(personX + 66, activeProfileY, systemX - 76, sy)}
                    fill="none"
                    stroke={
                      isSelected
                        ? "var(--color-sage)"
                        : sys.has_abnormal
                          ? "var(--color-clay, #b45309)"
                          : "var(--color-line)"
                    }
                    strokeWidth={isSelected ? 2.5 : 1.5}
                  />
                );
              })
            : null}

          {/* Selected Body System -> Metrics edges */}
          {activeSystem
            ? metrics.map((item, idx) => {
                const my = metricYs[idx] ?? centerY;
                const isSelected = item.metric_key === selectedMetricKey;
                return (
                  <path
                    key={`edge-m-${item.metric_key}`}
                    d={bezierPath(systemX + 76, activeSystemY, metricX - 94, my)}
                    fill="none"
                    stroke={
                      isSelected
                        ? "var(--color-sage)"
                        : item.has_abnormal
                          ? "var(--color-clay, #b45309)"
                          : "var(--color-line)"
                    }
                    strokeWidth={isSelected ? 2.5 : 1.5}
                  />
                );
              })
            : null}

          {/* Primary Root Node */}
          <g
            role="button"
            tabIndex={0}
            aria-label={`${tree.root_label} root node`}
            className="cursor-pointer"
            transform={`translate(${rootX}, ${centerY})`}
            onClick={() => onSelectProfile(null)}
            onKeyDown={(event) => {
              if (event.key === "Enter" || event.key === " ") {
                event.preventDefault();
                onSelectProfile(null);
              }
            }}
          >
            <rect
              x={-60}
              y={-24}
              width={120}
              height={48}
              rx={24}
              fill="var(--color-sage)"
            />
            <text
              y={-2}
              textAnchor="middle"
              fontSize="13"
              fontWeight="700"
              fill="var(--color-on-sage)"
            >
              {truncateLabel(tree.root_label, 14)}
            </text>
            <text
              y={14}
              textAnchor="middle"
              fontSize="11"
              fill="var(--color-on-sage)"
              opacity="0.88"
            >
              {profiles.length} {profiles.length === 1 ? "member" : "members"}
            </text>
          </g>

          {/* Level 1: Family Member Nodes */}
          {profiles.map((entry, idx) => {
            const py = personYs[idx] ?? centerY;
            const isSelected = entry.profile.id === selectedProfileId;
            return (
              <g
                key={entry.profile.id}
                role="button"
                tabIndex={0}
                aria-label={`Select ${entry.profile.display_name}`}
                aria-pressed={isSelected}
                className="cursor-pointer"
                transform={`translate(${personX}, ${py})`}
                onClick={() => onSelectProfile(entry.profile.id)}
                onKeyDown={(event) => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    onSelectProfile(entry.profile.id);
                  }
                }}
              >
                <rect
                  x={-66}
                  y={-24}
                  width={132}
                  height={48}
                  rx={14}
                  fill={
                    isSelected
                      ? "var(--color-sage-soft)"
                      : "var(--color-surface)"
                  }
                  stroke={
                    isSelected ? "var(--color-sage)" : "var(--color-line)"
                  }
                  strokeWidth={isSelected ? 2.2 : 1.2}
                />
                <text
                  y={-2}
                  textAnchor="middle"
                  fontSize="13"
                  fontWeight="600"
                  fill="var(--color-ink)"
                >
                  {truncateLabel(entry.profile.display_name, 15)}
                </text>
                <text
                  y={14}
                  textAnchor="middle"
                  fontSize="11"
                  fill="var(--color-ink-soft)"
                >
                  {entry.body_systems.length}{" "}
                  {entry.body_systems.length === 1 ? "system" : "systems"}
                </text>
              </g>
            );
          })}

          {/* Level 2: Body System Nodes */}
          {activeProfile
            ? systems.map((sys, idx) => {
                const sy = systemYs[idx] ?? centerY;
                const isSelected = sys.key === selectedSystemKey;
                return (
                  <g
                    key={sys.key}
                    role="button"
                    tabIndex={0}
                    aria-label={`Body system ${sys.label}`}
                    aria-pressed={isSelected}
                    className="cursor-pointer"
                    transform={`translate(${systemX}, ${sy})`}
                    onClick={() => onSelectSystem(sys.key)}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" || event.key === " ") {
                        event.preventDefault();
                        onSelectSystem(sys.key);
                      }
                    }}
                  >
                    <rect
                      x={-76}
                      y={-22}
                      width={152}
                      height={44}
                      rx={14}
                      fill={
                        isSelected
                          ? "var(--color-sage)"
                          : sys.has_abnormal
                            ? "var(--color-honey-soft)"
                            : "var(--color-surface)"
                      }
                      stroke={
                        isSelected
                          ? "var(--color-sage)"
                          : sys.has_abnormal
                            ? "var(--color-clay, #b45309)"
                            : "var(--color-line)"
                      }
                      strokeWidth={isSelected ? 2 : 1.2}
                    />
                    <text
                      y={-2}
                      textAnchor="middle"
                      fontSize="12"
                      fontWeight="600"
                      fill={
                        isSelected
                          ? "var(--color-on-sage)"
                          : "var(--color-ink)"
                      }
                    >
                      {truncateLabel(sys.label, 18)}
                    </text>
                    <text
                      y={13}
                      textAnchor="middle"
                      fontSize="10.5"
                      fill={
                        isSelected
                          ? "var(--color-on-sage)"
                          : "var(--color-ink-soft)"
                      }
                      opacity={isSelected ? 0.9 : 1}
                    >
                      {sys.metric_count}{" "}
                      {sys.metric_count === 1 ? "metric" : "metrics"}
                    </text>
                  </g>
                );
              })
            : null}

          {/* Level 3: Metric Leaf Nodes */}
          {activeSystem
            ? metrics.map((item, idx) => {
                const my = metricYs[idx] ?? centerY;
                const isSelected = item.metric_key === selectedMetricKey;
                return (
                  <g
                    key={item.metric_key}
                    role="button"
                    tabIndex={0}
                    aria-label={`Metric ${item.label}`}
                    aria-pressed={isSelected}
                    className="cursor-pointer"
                    transform={`translate(${metricX}, ${my})`}
                    onClick={() => onSelectMetric(item.metric_key)}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" || event.key === " ") {
                        event.preventDefault();
                        onSelectMetric(item.metric_key);
                      }
                    }}
                  >
                    <rect
                      x={-94}
                      y={-24}
                      width={188}
                      height={48}
                      rx={14}
                      fill={
                        isSelected
                          ? "var(--color-sage-soft)"
                          : item.has_abnormal
                            ? "var(--color-honey-soft)"
                            : "var(--color-surface)"
                      }
                      stroke={
                        isSelected
                          ? "var(--color-sage)"
                          : item.has_abnormal
                            ? "var(--color-clay, #b45309)"
                            : "var(--color-line)"
                      }
                      strokeWidth={isSelected ? 2.2 : 1.2}
                    />
                    <text
                      y={-3}
                      textAnchor="middle"
                      fontSize="12"
                      fontWeight="600"
                      fill="var(--color-ink)"
                    >
                      {truncateLabel(item.label, 22)}
                    </text>
                    <text
                      y={14}
                      textAnchor="middle"
                      fontSize="11"
                      fill="var(--color-ink-soft)"
                    >
                      {truncateLabel(formatMetricBrief(item), 22)}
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
