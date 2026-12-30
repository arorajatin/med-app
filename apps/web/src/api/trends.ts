import type { components } from "../../../../contracts/api";
import { request } from "./client";

export type TrendsTree = components["schemas"]["TrendsTreeRead"];
export type TrendsProfileNode = components["schemas"]["TrendsProfileNodeRead"];
export type TrendsBodySystemNode =
  components["schemas"]["TrendsBodySystemNodeRead"];
export type TrendsMetricLeaf = components["schemas"]["TrendsMetricLeafRead"];
export type MetricTrendSeries = components["schemas"]["MetricTrendSeriesRead"];
export type MetricTrendPoint = components["schemas"]["MetricTrendPointRead"];

export function getTrendsTree() {
  return request<TrendsTree>("/trends/tree");
}

export function getMetricTrendSeries(profileId: string, metricKey: string) {
  return request<MetricTrendSeries>(
    `/profiles/${encodeURIComponent(profileId)}/trends/${encodeURIComponent(metricKey)}`,
  );
}
