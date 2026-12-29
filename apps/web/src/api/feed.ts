import type { components } from "../../../../contracts/api";
import { request } from "./client";

export type FeedItem = components["schemas"]["FeedItemRead"];
export type FeedPage = components["schemas"]["FeedRead"];
export type FeedOrder = "upload_date" | "report_date";
export type ReportExtraction = components["schemas"]["ExtractionRead"];
export type MetadataCandidate =
  components["schemas"]["DocumentMetadataCandidateRead"];
export type MemoryCandidate = components["schemas"]["MemoryCandidateRead"];
export type MetricObservation = components["schemas"]["MetricObservationRead"];
export type SourceReference = components["schemas"]["SourceReferenceRead"];
export type ReviewDecision = components["schemas"]["ReviewCandidateDecision"];
export type ObservationUpdate =
  components["schemas"]["MetricObservationUpdate"];
export type ProfileObservations =
  components["schemas"]["ProfileObservationsRead"];

/** The largest page `GET /feed` will serve in one request. */
export const FEED_MAX_LIMIT = 100;

export function listFeed(
  order: FeedOrder,
  cursor: string | null = null,
  limit?: number,
  profileId: string | null = null,
) {
  const query = new URLSearchParams({ order });
  if (cursor) query.set("cursor", cursor);
  if (limit !== undefined) query.set("limit", String(limit));
  if (profileId !== null) query.set("profile_id", profileId);
  return request<FeedPage>(`/feed?${query}`);
}

export function getReport(ingestionId: string) {
  return request<ReportExtraction>(
    `/ingestions/${encodeURIComponent(ingestionId)}/extraction`,
  );
}

export function assignReport(ingestionId: string, profileId: string) {
  return request<components["schemas"]["MedicalRecordRead"]>(
    `/ingestions/${encodeURIComponent(ingestionId)}/assignment/${encodeURIComponent(profileId)}`,
    { method: "POST" },
  );
}

export function retryReport(jobId: string) {
  return request<components["schemas"]["ExtractionJobRead"]>(
    `/extraction/jobs/${encodeURIComponent(jobId)}/retry`,
    { method: "POST" },
  );
}

export function submitRecordReview(
  recordId: string,
  decisions: ReviewDecision[],
) {
  return request<ReportExtraction>(
    `/records/${encodeURIComponent(recordId)}/review`,
    {
      method: "PATCH",
      body: JSON.stringify({ decisions }),
    },
  );
}

export function updateObservation(
  observationId: string,
  payload: ObservationUpdate,
) {
  return request<MetricObservation>(
    `/observations/${encodeURIComponent(observationId)}`,
    {
      method: "PATCH",
      body: JSON.stringify(payload),
    },
  );
}

export function listProfileObservations(
  profileId: string,
  options?: {
    metricIdentity?: string;
    bodySystem?: string;
    includeExcluded?: boolean;
  },
) {
  const query = new URLSearchParams();
  if (options?.metricIdentity)
    query.set("metric_identity", options.metricIdentity);
  if (options?.bodySystem) query.set("body_system", options.bodySystem);
  if (options?.includeExcluded) query.set("include_excluded", "true");
  const suffix = query.toString() ? `?${query}` : "";
  return request<ProfileObservations>(
    `/profiles/${encodeURIComponent(profileId)}/observations${suffix}`,
  );
}
