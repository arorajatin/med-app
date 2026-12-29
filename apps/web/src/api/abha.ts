import type { components } from "../../../../contracts/api";
import { request } from "./client";

export type AbhaProfileStatus = components["schemas"]["AbhaProfileStatusRead"];
export type AbhaSyncTriggerResult = components["schemas"]["AbhaSyncTriggerRead"];
export type AbhaUnlinkResult = components["schemas"]["AbhaUnlinkRead"];
export type AbhaSyncPayload = components["schemas"]["AbhaSyncRequest"];

export function getProfileAbhaStatus(profileId: string) {
  return request<AbhaProfileStatus>(`/profiles/${profileId}/abha`);
}

export function linkProfileAbha(profileId: string, abhaAddress: string) {
  return request<AbhaProfileStatus>(`/profiles/${profileId}/abha`, {
    method: "PUT",
    body: JSON.stringify({ abha_address: abhaAddress }),
  });
}

export function unlinkProfileAbha(profileId: string) {
  return request<AbhaUnlinkResult>(`/profiles/${profileId}/abha`, {
    method: "DELETE",
  });
}

export function triggerProfileAbhaSync(profileId: string, payload?: Partial<AbhaSyncPayload>) {
  return request<AbhaSyncTriggerResult>(`/profiles/${profileId}/abha/sync`, {
    method: "POST",
    body: JSON.stringify(payload ?? {}),
  });
}
