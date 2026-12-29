import type { components } from "../../../../contracts/api";
import { downloadBlob, request } from "./client";

export type DriveGroupBy = "month" | "condition";
export type DriveItem = components["schemas"]["DriveItemRead"];
export type DriveGroup = components["schemas"]["DriveGroupRead"];
export type DriveResponse = components["schemas"]["DriveRead"];
export type ReportDeleteResult = components["schemas"]["ReportDeleteRead"];

export function getDrive(
  groupBy: DriveGroupBy,
  profileId: string | null = null,
) {
  const query = new URLSearchParams({ group_by: groupBy });
  if (profileId !== null) query.set("profile_id", profileId);
  return request<DriveResponse>(`/drive?${query}`);
}

export function renameReport(ingestionId: string, displayFilename: string) {
  return request<components["schemas"]["IngestionRead"]>(
    `/ingestions/${encodeURIComponent(ingestionId)}/rename`,
    {
      method: "PATCH",
      body: { display_filename: displayFilename },
    },
  );
}

export function deleteReport(ingestionId: string) {
  return request<ReportDeleteResult>(
    `/ingestions/${encodeURIComponent(ingestionId)}`,
    { method: "DELETE" },
  );
}

export async function downloadReportPart(
  ingestionId: string,
  partId: string,
  filename: string,
) {
  const blob = await downloadBlob(
    `/ingestions/${encodeURIComponent(ingestionId)}/parts/${encodeURIComponent(partId)}/download`,
  );
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
