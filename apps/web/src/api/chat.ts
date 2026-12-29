import type { components } from "../../../../contracts/api";
import { request } from "./client";

export type ChatConversation = components["schemas"]["ChatConversationRead"];
export type ChatConversationDetail =
  components["schemas"]["ChatConversationDetailRead"];
export type ChatMessage = components["schemas"]["ChatMessageRead"];
export type ChatPersonalCitation =
  components["schemas"]["ChatPersonalCitationRead"];
export type ChatExternalCitation =
  components["schemas"]["ChatExternalCitationRead"];
export type ChatSendMessageResult =
  components["schemas"]["ChatSendMessageResult"];

export function listConversations(profileId: string) {
  return request<ChatConversation[]>(
    `/profiles/${encodeURIComponent(profileId)}/conversations`,
  );
}

export function createConversation(profileId: string, title?: string) {
  return request<ChatConversation>(
    `/profiles/${encodeURIComponent(profileId)}/conversations`,
    {
      method: "POST",
      body: title ? { title } : {},
    },
  );
}

export function getConversation(conversationId: string) {
  return request<ChatConversationDetail>(
    `/conversations/${encodeURIComponent(conversationId)}`,
  );
}

export function sendChatMessage(
  conversationId: string,
  content: string,
  useExternalRetrieval = false,
) {
  return request<ChatSendMessageResult>(
    `/conversations/${encodeURIComponent(conversationId)}/messages`,
    {
      method: "POST",
      body: {
        content,
        use_external_retrieval: useExternalRetrieval,
      },
    },
  );
}

export function retryChatMessage(
  conversationId: string,
  messageId: string,
  useExternalRetrieval = false,
) {
  return request<ChatMessage>(
    `/conversations/${encodeURIComponent(conversationId)}/messages/${encodeURIComponent(messageId)}/retry`,
    {
      method: "POST",
      body: {
        use_external_retrieval: useExternalRetrieval,
      },
    },
  );
}
