import type { components } from "../../../../contracts/api";
import { request } from "./client";

export type TelegramLinkStatus = components["schemas"]["TelegramLinkStatusRead"];
export type TelegramLinkCode = components["schemas"]["TelegramLinkCodeRead"];
export type TelegramUnlinkResult = components["schemas"]["TelegramUnlinkRead"];

export function getTelegramStatus() {
  return request<TelegramLinkStatus>("/integrations/telegram");
}

export function createTelegramLinkCode() {
  return request<TelegramLinkCode>("/integrations/telegram/link-code", {
    method: "POST",
  });
}

export function unlinkTelegram() {
  return request<TelegramUnlinkResult>("/integrations/telegram", {
    method: "DELETE",
  });
}
