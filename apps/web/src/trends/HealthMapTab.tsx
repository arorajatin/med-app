import { useEffect, useRef, useState } from "react";
import { ApiError } from "../api/client";
import type { FeedItem } from "../api/feed";
import {
  getMetricTrendSeries,
  getTrendsTree,
  type MetricTrendPoint,
  type MetricTrendSeries,
  type TrendsTree,
} from "../api/trends";
import { ErrorBanner } from "../components/ErrorBanner";
import { ReportDetail } from "../feed/ReportDetail";
import { BodySilhouetteMap } from "./BodySilhouetteMap";
import { HorizontalHealthTree } from "./HorizontalHealthTree";
import { MetricTrendChart } from "./MetricTrendChart";

type HealthMapView = "horizontal" | "body";

function toFeedItem(
  point: MetricTrendPoint,
  series: MetricTrendSeries,
): FeedItem {
  return {
    id: point.ingestion_id,
    record_id: point.record_id,
    profile: series.profile,
    display_filename: point.report_display_filename,
    source_channel: "direct_file",
    source_label: "File upload",
    completed_at: `${point.effective_date}T00:00:00Z`,
    report_date: point.observed_on ?? point.effective_date,
    assignment_state: "resolved",
    extraction_state: "ready",
    review_state: "reviewed",
    metadata_review_pending: false,
    attention_required: false,
  };
}

export function HealthMapTab({
  onOpenUpload,
  onUnauthenticated,
}: {
  onOpenUpload: () => void;
  onUnauthenticated: () => void;
}) {
  const [viewMode, setViewMode] = useState<HealthMapView>("horizontal");
  const [tree, setTree] = useState<TrendsTree | null>(null);
  const [treeLoading, setTreeLoading] = useState(true);
  const [treeError, setTreeError] = useState<string | null>(null);
  const [treeRevision, setTreeRevision] = useState(0);

  const [selectedProfileId, setSelectedProfileId] = useState<string | null>(
    null,
  );
  const [selectedSystemKey, setSelectedSystemKey] = useState<string | null>(
    null,
  );
  const [selectedMetricKey, setSelectedMetricKey] = useState<string | null>(
    null,
  );

  const [series, setSeries] = useState<MetricTrendSeries | null>(null);
  const [seriesLoading, setSeriesLoading] = useState(false);
  const [seriesError, setSeriesError] = useState<string | null>(null);
  const [seriesRevision, setSeriesRevision] = useState(0);
  const seriesVersion = useRef(0);
  const selectionRef = useRef<{
    profileId: string | null;
    systemKey: string | null;
    metricKey: string | null;
  }>({
    profileId: null,
    systemKey: null,
    metricKey: null,
  });

  const [selectedReport, setSelectedReport] = useState<FeedItem | null>(null);

  useEffect(() => {
    selectionRef.current = {
      profileId: selectedProfileId,
      systemKey: selectedSystemKey,
      metricKey: selectedMetricKey,
    };
  }, [selectedProfileId, selectedSystemKey, selectedMetricKey]);

  useEffect(() => {
    let cancelled = false;
    async function loadTree() {
      try {
        const response = await getTrendsTree();
        if (cancelled) return;
        setTree(response);
        setTreeError(null);

        const current = selectionRef.current;
        const nextProfileNode =
          (current.profileId
            ? response.profiles.find(
                (node) => node.profile.id === current.profileId,
              )
            : null) ??
          response.profiles.find((node) => node.body_systems.length > 0) ??
          response.profiles[0] ??
          null;
        const nextProfileId = nextProfileNode?.profile.id ?? null;

        const nextSystemNode =
          nextProfileId === current.profileId && current.systemKey
            ? (nextProfileNode?.body_systems.find(
                (system) => system.key === current.systemKey,
              ) ?? null)
            : null;
        const nextSystemKey = nextSystemNode?.key ?? null;

        const nextMetricNode =
          nextSystemKey !== null && current.metricKey
            ? (nextSystemNode?.metrics.find(
                (metric) => metric.metric_key === current.metricKey,
              ) ?? null)
            : null;
        const nextMetricKey = nextMetricNode?.metric_key ?? null;

        setSelectedProfileId(nextProfileId);
        setSelectedSystemKey(nextSystemKey);
        setSelectedMetricKey(nextMetricKey);
        if (nextMetricKey === null) {
          seriesVersion.current += 1;
          setSeries(null);
          setSeriesError(null);
          setSeriesLoading(false);
        }
      } catch (cause) {
        if (cancelled) return;
        if (cause instanceof ApiError && cause.status === 401) {
          onUnauthenticated();
        } else {
          setTreeError(
            cause instanceof ApiError
              ? cause.message
              : "Could not load Health Map right now.",
          );
        }
      } finally {
        if (!cancelled) setTreeLoading(false);
      }
    }
    void loadTree();
    return () => {
      cancelled = true;
    };
  }, [treeRevision, onUnauthenticated]);

  useEffect(() => {
    if (!selectedProfileId || !selectedMetricKey) {
      return;
    }
    let cancelled = false;
    const version = ++seriesVersion.current;
    const profileId = selectedProfileId;
    const metricKey = selectedMetricKey;

    async function loadSeries() {
      try {
        const response = await getMetricTrendSeries(profileId, metricKey);
        if (cancelled || version !== seriesVersion.current) return;
        setSeries(response);
        setSeriesError(null);
      } catch (cause) {
        if (cancelled || version !== seriesVersion.current) return;
        if (cause instanceof ApiError && cause.status === 401) {
          onUnauthenticated();
        } else {
          setSeries(null);
          setSeriesError(
            cause instanceof ApiError
              ? cause.message
              : "Could not load this metric trend.",
          );
        }
      } finally {
        if (!cancelled && version === seriesVersion.current) {
          setSeriesLoading(false);
        }
      }
    }
    void loadSeries();
    return () => {
      cancelled = true;
    };
  }, [selectedProfileId, selectedMetricKey, seriesRevision, onUnauthenticated]);

  function handleSelectProfile(profileId: string | null) {
    setSelectedProfileId(profileId);
    setSelectedSystemKey(null);
    setSelectedMetricKey(null);
    setSeries(null);
    setSeriesError(null);
    setSeriesLoading(false);
  }

  function handleSelectSystem(systemKey: string | null) {
    setSelectedSystemKey(systemKey);
    setSelectedMetricKey(null);
    setSeries(null);
    setSeriesError(null);
    setSeriesLoading(false);
  }

  function handleSelectMetric(metricKey: string | null) {
    if (metricKey === selectedMetricKey) {
      if (metricKey !== null && seriesError) {
        setSeriesError(null);
        setSeriesLoading(true);
        setSeriesRevision((value) => value + 1);
      }
      return;
    }
    setSelectedMetricKey(metricKey);
    setSeriesError(null);
    if (metricKey === null) {
      setSeries(null);
      setSeriesLoading(false);
    } else {
      setSeriesLoading(true);
    }
  }

  if (selectedReport) {
    return (
      <ReportDetail
        item={selectedReport}
        backLabel="← Back to Health Map"
        onBack={() => {
          setSelectedReport(null);
          setTreeError(null);
          setTreeLoading(true);
          setTreeRevision((value) => value + 1);
          if (selectedProfileId && selectedMetricKey) {
            setSeriesError(null);
            setSeriesLoading(true);
            setSeriesRevision((value) => value + 1);
          }
        }}
        onUnauthenticated={onUnauthenticated}
      />
    );
  }

  const hasAnyMeasurements =
    tree?.profiles.some((node) => node.body_systems.length > 0) ?? false;

  return (
    <section aria-label="Health map" className="flex flex-col gap-5">
      {treeLoading && !tree ? (
        <div className="panel">
          <p role="status" className="muted">
            Loading Health Map…
          </p>
        </div>
      ) : null}

      {treeError ? (
        <div className="panel">
          <ErrorBanner message={treeError} />
          <button
            type="button"
            className="button button--quiet self-start"
            onClick={() => {
              setTreeError(null);
              setTreeLoading(true);
              setTreeRevision((value) => value + 1);
            }}
          >
            Retry Health Map
          </button>
        </div>
      ) : null}

      {!treeLoading && !treeError && tree && !hasAnyMeasurements ? (
        <div className="panel items-start">
          <h2>Your family’s Health Map is waiting</h2>
          <p className="muted">
            Upload and assign a lab report to see body-system trends across your
            family, with automatic unit normalization and direct links back to
            each source report.
          </p>
          <button type="button" className="button" onClick={onOpenUpload}>
            Add a report
          </button>
        </div>
      ) : null}

      {tree && hasAnyMeasurements ? (
        <>
          <div className="panel flex flex-col gap-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <p className="eyebrow">Health map</p>
                <h2 className="text-xl">
                  Explore by family member and body system
                </h2>
              </div>
              <div
                className="flex items-center gap-1.5"
                role="group"
                aria-label="Health map view"
              >
                <button
                  type="button"
                  className={
                    viewMode === "horizontal"
                      ? "button"
                      : "button button--quiet"
                  }
                  aria-pressed={viewMode === "horizontal"}
                  onClick={() => setViewMode("horizontal")}
                >
                  Horizontal tree
                </button>
                <button
                  type="button"
                  className={
                    viewMode === "body" ? "button" : "button button--quiet"
                  }
                  aria-pressed={viewMode === "body"}
                  onClick={() => setViewMode("body")}
                >
                  Body silhouette
                </button>
              </div>
            </div>
            {viewMode === "horizontal" ? (
              <HorizontalHealthTree
                tree={tree}
                selectedProfileId={selectedProfileId}
                selectedSystemKey={selectedSystemKey}
                selectedMetricKey={selectedMetricKey}
                onSelectProfile={handleSelectProfile}
                onSelectSystem={handleSelectSystem}
                onSelectMetric={handleSelectMetric}
              />
            ) : (
              <BodySilhouetteMap
                tree={tree}
                selectedProfileId={selectedProfileId}
                selectedSystemKey={selectedSystemKey}
                selectedMetricKey={selectedMetricKey}
                onSelectProfile={handleSelectProfile}
                onSelectSystem={handleSelectSystem}
                onSelectMetric={handleSelectMetric}
              />
            )}
          </div>
          <MetricTrendChart
            series={series}
            loading={seriesLoading}
            error={seriesError}
            onRetry={() => {
              setSeriesError(null);
              setSeriesLoading(true);
              setSeriesRevision((value) => value + 1);
            }}
            onOpenReport={(point) => {
              if (series) setSelectedReport(toFeedItem(point, series));
            }}
          />
        </>
      ) : null}
    </section>
  );
}
