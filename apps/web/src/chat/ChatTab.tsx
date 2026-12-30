import { useEffect, useRef, useState, type FormEvent } from "react";
import { ApiError } from "../api/client";
import {
  createConversation,
  getConversation,
  listConversations,
  retryChatMessage,
  sendChatMessage,
  type ChatConversation,
  type ChatMessage,
} from "../api/chat";
import { listProfiles } from "../api/profiles";
import type { ProfileRead } from "../api/types";
import { ErrorBanner } from "../components/ErrorBanner";

export function ChatTab({
  onUnauthenticated,
}: {
  onUnauthenticated: () => void;
}) {
  const [profiles, setProfiles] = useState<ProfileRead[]>([]);
  const [profilesLoading, setProfilesLoading] = useState(true);
  const [profilesError, setProfilesError] = useState<string | null>(null);
  const [selectedProfileId, setSelectedProfileId] = useState<string>("");
  const [conversations, setConversations] = useState<ChatConversation[]>([]);
  const [conversationsLoading, setConversationsLoading] = useState(false);
  const [activeConversationId, setActiveConversationId] = useState<
    string | null
  >(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [threadLoading, setThreadLoading] = useState(false);
  const [draft, setDraft] = useState("");
  const [useExternal, setUseExternal] = useState(false);
  const [creating, setCreating] = useState(false);
  const [sending, setSending] = useState(false);
  const [retryingId, setRetryingId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const listVersion = useRef(0);
  const threadVersion = useRef(0);
  const activeProfileRef = useRef("");
  const activeConversationRef = useRef<string | null>(null);
  const skipFetchConversationIdRef = useRef<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    async function loadProfiles() {
      try {
        const list = await listProfiles();
        if (!cancelled) {
          setProfiles(list);
          setProfilesError(null);
          setProfilesLoading(false);
        }
      } catch (cause) {
        if (cancelled) return;
        if (cause instanceof ApiError && cause.status === 401) {
          onUnauthenticated();
        } else {
          setProfilesError(
            cause instanceof ApiError
              ? cause.message
              : "Could not load family members.",
          );
          setProfilesLoading(false);
        }
      }
    }
    void loadProfiles();
    return () => {
      cancelled = true;
    };
  }, [onUnauthenticated]);

  useEffect(() => {
    if (!selectedProfileId) return;

    let cancelled = false;
    const version = ++listVersion.current;

    async function loadConversations() {
      try {
        const items = await listConversations(selectedProfileId);
        if (cancelled || version !== listVersion.current) return;
        setConversations(items);
        setConversationsLoading(false);
      } catch (cause) {
        if (cancelled || version !== listVersion.current) return;
        if (cause instanceof ApiError && cause.status === 401) {
          onUnauthenticated();
        } else {
          setError(
            cause instanceof ApiError
              ? cause.message
              : "Could not load conversations for this family member.",
          );
          setConversationsLoading(false);
        }
      }
    }
    void loadConversations();
    return () => {
      cancelled = true;
    };
  }, [selectedProfileId, onUnauthenticated]);

  useEffect(() => {
    if (!activeConversationId) return;
    const conversationId = activeConversationId;
    if (skipFetchConversationIdRef.current === conversationId) {
      skipFetchConversationIdRef.current = null;
      return;
    }

    let cancelled = false;
    const version = ++threadVersion.current;

    async function loadThread() {
      try {
        const detail = await getConversation(conversationId);
        if (cancelled || version !== threadVersion.current) return;
        setMessages(detail.messages);
        setThreadLoading(false);
      } catch (cause) {
        if (cancelled || version !== threadVersion.current) return;
        if (cause instanceof ApiError && cause.status === 401) {
          onUnauthenticated();
        } else {
          setError(
            cause instanceof ApiError
              ? cause.message
              : "Could not open this conversation.",
          );
          setThreadLoading(false);
        }
      }
    }
    void loadThread();
    return () => {
      cancelled = true;
    };
  }, [activeConversationId, onUnauthenticated]);

  function handleSelectProfile(nextProfileId: string) {
    activeProfileRef.current = nextProfileId;
    activeConversationRef.current = null;
    skipFetchConversationIdRef.current = null;
    threadVersion.current += 1;
    setSelectedProfileId(nextProfileId);
    setConversations([]);
    setActiveConversationId(null);
    setMessages([]);
    setDraft("");
    setCreating(false);
    setSending(false);
    setRetryingId(null);
    setError(null);
    setConversationsLoading(Boolean(nextProfileId));
    setThreadLoading(false);
  }

  function handleSelectConversation(conversationId: string) {
    if (conversationId === activeConversationId) return;
    activeConversationRef.current = conversationId;
    skipFetchConversationIdRef.current = null;
    setActiveConversationId(conversationId);
    setMessages([]);
    setDraft("");
    setSending(false);
    setRetryingId(null);
    setError(null);
    setThreadLoading(true);
  }

  const selectedProfile =
    profiles.find((p) => p.id === selectedProfileId) ?? null;

  async function handleStartConversation() {
    if (!selectedProfileId || creating) return;
    const requestProfileId = selectedProfileId;
    setCreating(true);
    setError(null);
    try {
      const created = await createConversation(requestProfileId);
      if (activeProfileRef.current !== requestProfileId) return;
      skipFetchConversationIdRef.current = created.id;
      activeConversationRef.current = created.id;
      setConversations((prev) => [created, ...prev]);
      setActiveConversationId(created.id);
      setMessages([]);
      setDraft("");
      setThreadLoading(false);
    } catch (cause) {
      if (activeProfileRef.current !== requestProfileId) return;
      if (cause instanceof ApiError && cause.status === 401) {
        onUnauthenticated();
      } else {
        setError(
          cause instanceof ApiError
            ? cause.message
            : "Could not start a new conversation.",
        );
      }
    } finally {
      if (activeProfileRef.current === requestProfileId) {
        setCreating(false);
      }
    }
  }

  async function handleSend(event: FormEvent) {
    event.preventDefault();
    const cleaned = draft.trim();
    if (!activeConversationId || !cleaned || sending) return;
    const requestProfileId = selectedProfileId;
    const requestConversationId = activeConversationId;
    setSending(true);
    setError(null);
    try {
      const result = await sendChatMessage(
        requestConversationId,
        cleaned,
        useExternal,
      );
      if (
        activeProfileRef.current !== requestProfileId ||
        activeConversationRef.current !== requestConversationId
      ) {
        return;
      }
      setDraft("");
      setMessages((prev) => [
        ...prev,
        result.user_message,
        result.assistant_message,
      ]);
      setConversations((prev) =>
        prev.map((conv) =>
          conv.id === result.conversation.id ? result.conversation : conv,
        ),
      );
    } catch (cause) {
      if (
        activeProfileRef.current !== requestProfileId ||
        activeConversationRef.current !== requestConversationId
      ) {
        return;
      }
      if (cause instanceof ApiError && cause.status === 401) {
        onUnauthenticated();
      } else {
        setError(
          cause instanceof ApiError
            ? cause.message
            : "Could not send your message.",
        );
      }
    } finally {
      if (
        activeProfileRef.current === requestProfileId &&
        activeConversationRef.current === requestConversationId
      ) {
        setSending(false);
      }
    }
  }

  async function handleRetry(messageId: string) {
    if (!activeConversationId || retryingId) return;
    const requestProfileId = selectedProfileId;
    const requestConversationId = activeConversationId;
    setRetryingId(messageId);
    setError(null);
    try {
      const updated = await retryChatMessage(
        requestConversationId,
        messageId,
        useExternal,
      );
      if (
        activeProfileRef.current !== requestProfileId ||
        activeConversationRef.current !== requestConversationId
      ) {
        return;
      }
      setMessages((prev) =>
        prev.map((msg) => (msg.id === updated.id ? updated : msg)),
      );
    } catch (cause) {
      if (
        activeProfileRef.current !== requestProfileId ||
        activeConversationRef.current !== requestConversationId
      ) {
        return;
      }
      if (cause instanceof ApiError && cause.status === 401) {
        onUnauthenticated();
      } else {
        setError(
          cause instanceof ApiError
            ? cause.message
            : "Could not retry this answer.",
        );
      }
    } finally {
      if (
        activeProfileRef.current === requestProfileId &&
        activeConversationRef.current === requestConversationId
      ) {
        setRetryingId(null);
      }
    }
  }

  return (
    <section className="flex flex-col gap-5" aria-label="Ask MediTrail">
      <div className="panel flex flex-col gap-4">
        <div className="flex flex-wrap items-end justify-between gap-4">
          <div className="field">
            <label className="field__label" htmlFor="chat-profile-select">
              Family member
            </label>
            <select
              id="chat-profile-select"
              className="input"
              value={selectedProfileId}
              disabled={profilesLoading}
              onChange={(event) => handleSelectProfile(event.target.value)}
            >
              <option value="">
                {profilesLoading
                  ? "Loading family members…"
                  : "Select a family member"}
              </option>
              {profiles.map((profile) => (
                <option key={profile.id} value={profile.id}>
                  {profile.display_name} ({profile.relationship})
                </option>
              ))}
            </select>
          </div>
          {selectedProfileId ? (
            <button
              type="button"
              className="button"
              disabled={creating}
              onClick={() => void handleStartConversation()}
            >
              {creating ? "Starting…" : "New conversation"}
            </button>
          ) : null}
        </div>
        {profilesError ? <ErrorBanner message={profilesError} /> : null}
        {error ? <ErrorBanner message={error} /> : null}
      </div>

      {!selectedProfileId ? (
        <div className="panel items-center gap-3 py-10 text-center">
          <h2 className="text-xl">Choose a family member first</h2>
          <p className="muted max-w-md text-sm">
            Each conversation stays scoped to one person’s reviewed records and
            never mixes private history across family members.
          </p>
        </div>
      ) : (
        <div className="grid gap-5 lg:grid-cols-[15rem_1fr]">
          <aside
            aria-label="Retained conversations"
            className="panel flex flex-col gap-2"
          >
            <h2 className="text-sm font-semibold">
              {selectedProfile
                ? `${selectedProfile.display_name}’s conversations`
                : "Conversations"}
            </h2>
            {conversationsLoading ? (
              <p className="muted text-sm" role="status">
                Loading conversations…
              </p>
            ) : conversations.length === 0 ? (
              <p className="muted text-sm">
                No conversations yet. Start a new conversation to ask about
                reviewed records.
              </p>
            ) : (
              <ul className="flex flex-col gap-1.5">
                {conversations.map((conv) => (
                  <li key={conv.id}>
                    <button
                      type="button"
                      className={`w-full rounded-xl px-3 py-2 text-left text-sm transition-colors ${
                        activeConversationId === conv.id
                          ? "bg-sage-soft text-sage font-semibold"
                          : "hover:bg-surface-muted text-ink"
                      }`}
                      aria-current={
                        activeConversationId === conv.id ? "true" : undefined
                      }
                      onClick={() => handleSelectConversation(conv.id)}
                    >
                      <span className="block truncate">{conv.title}</span>
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </aside>

          <div className="panel flex flex-col gap-4">
            {!activeConversationId ? (
              <div className="py-8 text-center">
                <p className="muted text-sm">
                  Select a retained conversation or start a new one for{" "}
                  {selectedProfile?.display_name ?? "this family member"}.
                </p>
              </div>
            ) : (
              <>
                <div
                  role="log"
                  aria-live="polite"
                  aria-label="Conversation messages"
                  className="flex flex-col gap-4"
                >
                  {threadLoading ? (
                    <p className="muted text-sm" role="status">
                      Loading messages…
                    </p>
                  ) : messages.length === 0 ? (
                    <p className="muted text-sm">
                      Ask a question about{" "}
                      {selectedProfile?.display_name ?? "this person"}’s
                      reviewed conditions or medications.
                    </p>
                  ) : (
                    messages.map((message) => (
                      <article
                        key={message.id}
                        className={`rounded-2xl border p-4 ${
                          message.role === "user"
                            ? "border-sage/30 bg-sage-soft/40 ml-6"
                            : "border-line bg-surface mr-6"
                        }`}
                      >
                        <div className="mb-1 text-xs font-semibold uppercase tracking-wide text-ink-soft">
                          {message.role === "user" ? "You" : "MediTrail"}
                        </div>
                        {message.status === "failed" ? (
                          <div className="flex flex-col gap-2">
                            <p className="text-sm text-ink">
                              Could not complete this answer. You can safely
                              retry.
                            </p>
                            <div>
                              <button
                                type="button"
                                className="button button--quiet"
                                disabled={retryingId === message.id}
                                onClick={() => void handleRetry(message.id)}
                              >
                                {retryingId === message.id
                                  ? "Retrying…"
                                  : "Retry"}
                              </button>
                            </div>
                          </div>
                        ) : (
                          <>
                            <p className="whitespace-pre-wrap text-sm leading-relaxed">
                              {message.content}
                            </p>
                            {(message.personal_citations ?? []).length > 0 ? (
                              <div className="border-line mt-3 border-t pt-3">
                                <h3 className="text-xs font-semibold uppercase tracking-wide text-ink-soft">
                                  From reviewed records
                                </h3>
                                <ul className="mt-1.5 flex flex-col gap-1 text-xs">
                                  {(message.personal_citations ?? []).map(
                                    (cite) => (
                                      <li
                                        key={cite.id}
                                        className="rounded-lg bg-canvas px-2.5 py-1.5"
                                      >
                                        {!cite.source_available ||
                                        cite.is_tombstoned ? (
                                          <span className="muted italic">
                                            Source report is no longer available
                                          </span>
                                        ) : (
                                          <>
                                            <span className="font-medium">
                                              {cite.label}
                                            </span>
                                            {cite.excerpt ? (
                                              <span className="muted block">
                                                “{cite.excerpt}”
                                              </span>
                                            ) : null}
                                          </>
                                        )}
                                      </li>
                                    ),
                                  )}
                                </ul>
                              </div>
                            ) : null}
                            {(message.external_citations ?? []).length > 0 ? (
                              <div className="border-line mt-3 border-t pt-3">
                                <h3 className="text-xs font-semibold uppercase tracking-wide text-ink-soft">
                                  From external medical references
                                </h3>
                                <ul className="mt-1.5 flex flex-col gap-1 text-xs">
                                  {(message.external_citations ?? []).map(
                                    (cite) => (
                                      <li
                                        key={cite.id}
                                        className="rounded-lg bg-canvas px-2.5 py-1.5"
                                      >
                                        <a
                                          href={cite.url}
                                          target="_blank"
                                          rel="noopener noreferrer"
                                          className="text-sage font-medium underline"
                                        >
                                          {cite.title}
                                        </a>
                                        {cite.publisher ? (
                                          <span className="muted">
                                            {" "}
                                            — {cite.publisher}
                                          </span>
                                        ) : null}
                                        {cite.snippet ? (
                                          <span className="muted block">
                                            {cite.snippet}
                                          </span>
                                        ) : null}
                                      </li>
                                    ),
                                  )}
                                </ul>
                              </div>
                            ) : null}
                          </>
                        )}
                      </article>
                    ))
                  )}
                </div>

                <form
                  className="border-line flex flex-col gap-3 border-t pt-4"
                  onSubmit={(event) => void handleSend(event)}
                >
                  <div className="field">
                    <label
                      className="field__label"
                      htmlFor="chat-message-input"
                    >
                      Ask a question
                    </label>
                    <textarea
                      id="chat-message-input"
                      className="input min-h-20"
                      maxLength={4000}
                      value={draft}
                      onChange={(event) => setDraft(event.target.value)}
                      placeholder={`Ask about ${selectedProfile?.display_name ?? "this family member"}’s reviewed records…`}
                      disabled={sending}
                    />
                  </div>
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <label className="flex cursor-pointer items-center gap-2 text-xs text-ink-soft">
                      <input
                        type="checkbox"
                        checked={useExternal}
                        onChange={(event) =>
                          setUseExternal(event.target.checked)
                        }
                      />
                      Include external medical references
                    </label>
                    <button
                      type="submit"
                      className="button"
                      disabled={sending || !draft.trim()}
                    >
                      {sending ? "Sending…" : "Send"}
                    </button>
                  </div>
                </form>
              </>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
