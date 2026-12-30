import { useEffect, useState, type FormEvent } from "react";
import {
  getProfileAbhaStatus,
  linkProfileAbha,
  triggerProfileAbhaSync,
  unlinkProfileAbha,
  type AbhaProfileStatus,
} from "../api/abha";
import { ApiError } from "../api/client";
import { listProfiles } from "../api/profiles";
import {
  createTelegramLinkCode,
  getTelegramStatus,
  unlinkTelegram,
  type TelegramLinkCode,
  type TelegramLinkStatus,
} from "../api/telegram";
import type { ProfileRead } from "../api/types";
import { Avatar } from "../components/Avatar";
import { ErrorBanner } from "../components/ErrorBanner";
import { formatClockTime, formatReportedDate } from "../format";
import { AddFamilyMemberForm } from "./AddFamilyMemberForm";

interface FamilySpaceProps {
  onUnauthenticated: () => void;
}

interface ProfileAbhaPanelProps {
  profile: ProfileRead;
  onUnauthenticated: () => void;
}

const LOAD_FAILED = "Could not load your family profiles.";

function formatAbhaStatusLabel(status: string): string {
  switch (status) {
    case "requested":
      return "Consent requested";
    case "acknowledged":
      return "Awaiting approval";
    case "granted":
      return "Consent granted";
    case "denied":
      return "Consent denied";
    case "expired":
      return "Consent expired";
    case "revoked":
      return "Consent revoked";
    case "pending_consent":
      return "Waiting for consent";
    case "fetching":
      return "Fetching records";
    case "completed":
      return "Sync completed";
    case "partial":
      return "Sync completed with warnings";
    case "failed":
      return "Sync failed";
    default:
      return status;
  }
}

function ProfileAbhaCard({ profile, onUnauthenticated }: ProfileAbhaPanelProps) {
  const [status, setStatus] = useState<AbhaProfileStatus | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [pendingAction, setPendingAction] = useState<"link" | "sync" | "unlink" | "refresh" | null>(
    null,
  );
  const [addressDraft, setAddressDraft] = useState("");
  const [reloadCount, setReloadCount] = useState(0);

  useEffect(() => {
    let cancelled = false;
    getProfileAbhaStatus(profile.id)
      .then((loaded) => {
        if (cancelled) {
          return;
        }
        setStatus(loaded);
        setUnavailable(false);
        setError(null);
        setPendingAction((current) => (current === "refresh" ? null : current));
      })
      .catch((cause: unknown) => {
        if (cancelled) {
          return;
        }
        setPendingAction((current) => (current === "refresh" ? null : current));
        if (cause instanceof ApiError && cause.status === 401) {
          onUnauthenticated();
          return;
        }
        if (cause instanceof ApiError && cause.status === 503) {
          setUnavailable(true);
          setStatus(null);
          setError(null);
          return;
        }
        setUnavailable(false);
        setError(cause instanceof ApiError ? cause.message : "Could not load ABHA status.");
      });
    return () => {
      cancelled = true;
    };
  }, [profile.id, onUnauthenticated, reloadCount]);

  async function handleLink(event: FormEvent) {
    event.preventDefault();
    const cleaned = addressDraft.trim();
    if (!cleaned) {
      setError("Enter an ABHA address such as name@abdm.");
      return;
    }
    setPendingAction("link");
    setError(null);
    setNotice(null);
    try {
      const updated = await linkProfileAbha(profile.id, cleaned);
      setStatus(updated);
      setAddressDraft("");
      setNotice("ABHA address verified and linked.");
    } catch (cause: unknown) {
      if (cause instanceof ApiError && cause.status === 401) {
        onUnauthenticated();
        return;
      }
      if (cause instanceof ApiError && cause.status === 503) {
        setUnavailable(true);
        setStatus(null);
        return;
      }
      setError(cause instanceof ApiError ? cause.message : "Could not link ABHA address.");
    } finally {
      setPendingAction(null);
    }
  }

  async function handleUnlink() {
    setPendingAction("unlink");
    setError(null);
    setNotice(null);
    try {
      await unlinkProfileAbha(profile.id);
      setNotice("ABHA address unlinked. Existing local reports stay in your vault.");
      setReloadCount((count) => count + 1);
    } catch (cause: unknown) {
      if (cause instanceof ApiError && cause.status === 401) {
        onUnauthenticated();
        return;
      }
      if (cause instanceof ApiError && cause.status === 503) {
        setUnavailable(true);
        setStatus(null);
        return;
      }
      setError(cause instanceof ApiError ? cause.message : "Could not unlink ABHA address.");
    } finally {
      setPendingAction(null);
    }
  }

  async function handleSync() {
    setPendingAction("sync");
    setError(null);
    setNotice(null);
    try {
      await triggerProfileAbhaSync(profile.id);
      setNotice("ABHA consent request sent. Approve it in your ABHA app to pull records.");
      setReloadCount((count) => count + 1);
    } catch (cause: unknown) {
      if (cause instanceof ApiError && cause.status === 401) {
        onUnauthenticated();
        return;
      }
      if (cause instanceof ApiError && cause.status === 503) {
        setUnavailable(true);
        setStatus(null);
        return;
      }
      setError(cause instanceof ApiError ? cause.message : "Could not start ABHA sync.");
    } finally {
      setPendingAction(null);
    }
  }

  const inputId = `abha-address-${profile.id}`;
  const isBusy = pendingAction !== null;
  const syncSummaryParts: string[] = [];
  if (status?.latest_sync) {
    if (status.latest_sync.imported_count > 0) {
      syncSummaryParts.push(`${status.latest_sync.imported_count} imported`);
    }
    if (status.latest_sync.deduplicated_count > 0) {
      syncSummaryParts.push(`${status.latest_sync.deduplicated_count} skipped`);
    }
    if (status.latest_sync.failed_count > 0) {
      syncSummaryParts.push(`${status.latest_sync.failed_count} failed`);
    }
  }

  return (
    <article
      className="border-line bg-surface-sunk/60 flex flex-col gap-3 rounded-2xl border p-3.5"
      aria-label={`ABHA settings for ${profile.display_name}`}
    >
      <div className="flex items-center justify-between gap-2">
        <span className="font-semibold">{profile.display_name}</span>
        {status?.linked ? (
          <span className="muted text-xs">
            {status.environment === "sandbox" ? "ABDM Sandbox" : "ABDM"}
          </span>
        ) : null}
      </div>

      <ErrorBanner message={error} />
      {error && !status ? (
        <div>
          <button
            className="button button--quiet"
            type="button"
            onClick={() => {
              setError(null);
              setReloadCount((count) => count + 1);
            }}
          >
            Retry ABHA status for {profile.display_name}
          </button>
        </div>
      ) : null}

      {notice ? (
        <p role="status" className="text-sage text-sm">
          {notice}
        </p>
      ) : null}

      {unavailable ? (
        <p className="muted text-sm">ABHA sync is not enabled for this deployment.</p>
      ) : status === null && !error ? (
        <p role="status" className="muted text-sm">
          Checking ABHA link status…
        </p>
      ) : status?.linked ? (
        <div className="flex flex-col gap-2.5 text-sm">
          <p className="font-medium">
            Linked: <code className="font-mono">{status.abha_address}</code>
            {status.linked_at ? ` · Connected ${formatReportedDate(status.linked_at)}` : ""}
          </p>
          {status.latest_consent ? (
            <p role="status" className="muted text-xs">
              Consent: {formatAbhaStatusLabel(status.latest_consent.status)}
              {status.latest_sync
                ? ` · Sync: ${formatAbhaStatusLabel(status.latest_sync.status)}`
                : ""}
              {syncSummaryParts.length > 0 ? ` (${syncSummaryParts.join(", ")})` : ""}
              {status.latest_sync &&
              (status.latest_sync.status === "failed" || status.latest_sync.status === "partial") &&
              status.latest_sync.failure_code
                ? ` · Code: ${status.latest_sync.failure_code}`
                : ""}
            </p>
          ) : null}
          <div className="flex flex-wrap gap-2">
            <button
              className="button"
              type="button"
              disabled={isBusy}
              onClick={() => void handleSync()}
            >
              {pendingAction === "sync"
                ? "Requesting…"
                : `Sync ABHA records for ${profile.display_name}`}
            </button>
            <button
              className="button button--quiet"
              type="button"
              disabled={isBusy}
              aria-label={`Refresh ABHA status for ${profile.display_name}`}
              onClick={() => {
                setPendingAction("refresh");
                setReloadCount((count) => count + 1);
              }}
            >
              {pendingAction === "refresh" ? "Refreshing…" : "Refresh ABHA status"}
            </button>
            <button
              className="button button--quiet"
              type="button"
              disabled={isBusy}
              onClick={() => void handleUnlink()}
            >
              {pendingAction === "unlink"
                ? "Unlinking…"
                : `Unlink ABHA for ${profile.display_name}`}
            </button>
          </div>
        </div>
      ) : status ? (
        <form className="flex flex-wrap items-end gap-2" onSubmit={(event) => void handleLink(event)}>
          <div className="field min-w-48 flex-1">
            <label className="field__label" htmlFor={inputId}>
              ABHA address for {profile.display_name}
            </label>
            <input
              id={inputId}
              className="input"
              type="text"
              placeholder="name@abdm"
              autoComplete="off"
              autoCapitalize="none"
              spellCheck={false}
              value={addressDraft}
              disabled={isBusy}
              onChange={(event) => setAddressDraft(event.target.value)}
            />
          </div>
          <button className="button" type="submit" disabled={isBusy}>
            {pendingAction === "link"
              ? "Verifying…"
              : `Link ABHA for ${profile.display_name}`}
          </button>
        </form>
      ) : null}
    </article>
  );
}

/**
 * The account's family space. One authenticated person manages every profile in
 * the first release, so a profile here is a medical context, not a login.
 */
export function FamilySpace({ onUnauthenticated }: FamilySpaceProps) {
  const [profiles, setProfiles] = useState<ProfileRead[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  // Bumped after a profile is added, so the list is re-read from the service
  // rather than guessed at from the response.
  const [reloadCount, setReloadCount] = useState(0);

  const [telegramStatus, setTelegramStatus] = useState<TelegramLinkStatus | null>(null);
  const [telegramUnavailable, setTelegramUnavailable] = useState(false);
  const [telegramError, setTelegramError] = useState<string | null>(null);
  const [telegramBusy, setTelegramBusy] = useState(false);
  const [linkCode, setLinkCode] = useState<TelegramLinkCode | null>(null);
  const [telegramReloadCount, setTelegramReloadCount] = useState(0);

  useEffect(() => {
    let cancelled = false;
    listProfiles()
      .then((loaded) => {
        if (cancelled) {
          return;
        }
        setProfiles(loaded);
        setError(null);
      })
      .catch((cause: unknown) => {
        if (cancelled) {
          return;
        }
        if (cause instanceof ApiError && cause.status === 401) {
          onUnauthenticated();
          return;
        }
        setError(cause instanceof ApiError ? cause.message : LOAD_FAILED);
      });
    return () => {
      cancelled = true;
    };
  }, [onUnauthenticated, reloadCount]);

  useEffect(() => {
    let cancelled = false;
    getTelegramStatus()
      .then((loaded) => {
        if (cancelled) {
          return;
        }
        setTelegramStatus(loaded);
        setTelegramUnavailable(false);
        setTelegramError(null);
        if (loaded.linked) {
          setLinkCode(null);
        }
      })
      .catch((cause: unknown) => {
        if (cancelled) {
          return;
        }
        if (cause instanceof ApiError && cause.status === 401) {
          onUnauthenticated();
          return;
        }
        if (cause instanceof ApiError && cause.status === 503) {
          setTelegramUnavailable(true);
          setTelegramStatus(null);
          setTelegramError(null);
          return;
        }
        setTelegramUnavailable(false);
        setTelegramError(
          cause instanceof ApiError ? cause.message : "Could not load Telegram settings.",
        );
      });
    return () => {
      cancelled = true;
    };
  }, [onUnauthenticated, telegramReloadCount]);

  function handleAdded() {
    setAdding(false);
    setReloadCount((count) => count + 1);
  }

  async function handleGenerateLinkCode() {
    setTelegramBusy(true);
    setTelegramError(null);
    try {
      const generated = await createTelegramLinkCode();
      setLinkCode(generated);
    } catch (cause: unknown) {
      if (cause instanceof ApiError && cause.status === 401) {
        onUnauthenticated();
        return;
      }
      if (cause instanceof ApiError && cause.status === 503) {
        setTelegramUnavailable(true);
        setTelegramStatus(null);
        return;
      }
      setTelegramError(
        cause instanceof ApiError ? cause.message : "Could not generate a Telegram link code.",
      );
    } finally {
      setTelegramBusy(false);
    }
  }

  async function handleUnlinkTelegram() {
    setTelegramBusy(true);
    setTelegramError(null);
    try {
      await unlinkTelegram();
      setLinkCode(null);
      setTelegramReloadCount((count) => count + 1);
    } catch (cause: unknown) {
      if (cause instanceof ApiError && cause.status === 401) {
        onUnauthenticated();
        return;
      }
      if (cause instanceof ApiError && cause.status === 503) {
        setTelegramUnavailable(true);
        setTelegramStatus(null);
        setLinkCode(null);
        setTelegramError(null);
        return;
      }
      setTelegramError(
        cause instanceof ApiError ? cause.message : "Could not unlink Telegram right now.",
      );
    } finally {
      setTelegramBusy(false);
    }
  }

  return (
    <div className="flex flex-col gap-5">
      <section className="panel">
        <div>
          <h2>Your family</h2>
          <p className="muted mt-1.5">
            Everyone here is managed from your account. Family members do not sign in themselves in
            this release.
          </p>
        </div>
        <ErrorBanner message={error} />
        {profiles === null ? (
          <p role="status" className="muted">Loading your family profiles…</p>
        ) : (
          <ul className="grid gap-2 sm:grid-cols-2" aria-label="Family profiles">
            {profiles.map((profile) => (
              <li
                className="border-line bg-surface-sunk/60 flex items-center gap-3 rounded-2xl border p-3"
                key={profile.id}
              >
                <Avatar name={profile.display_name} />
                <span className="flex min-w-0 flex-col">
                  <span className="truncate font-semibold">{profile.display_name}</span>
                  <span className="muted truncate text-sm capitalize">
                    {profile.relationship === "self" ? "You" : profile.relationship}
                    {profile.sex ? ` · ${profile.sex}` : ""}
                  </span>
                </span>
              </li>
            ))}
          </ul>
        )}
        {adding ? (
          <AddFamilyMemberForm onAdded={handleAdded} onCancel={() => setAdding(false)} />
        ) : (
          <button className="button" type="button" onClick={() => setAdding(true)}>
            <span aria-hidden="true" className="text-lg leading-none">
              +
            </span>
            Add a family member
          </button>
        )}
      </section>

      {profiles && profiles.length > 0 ? (
        <section className="panel" aria-label="ABHA health records sync">
          <div>
            <h2>Sync records via ABHA</h2>
            <p className="muted mt-1.5">
              Link a verified ABHA address to each family member to pull lab reports and
              prescriptions with explicit consent. Pulled records still require your review before
              updating trusted medical memory.
            </p>
          </div>
          <div className="flex flex-col gap-3">
            {profiles.map((profile) => (
              <ProfileAbhaCard
                key={profile.id}
                profile={profile}
                onUnauthenticated={onUnauthenticated}
              />
            ))}
          </div>
        </section>
      ) : null}

      <section className="panel" aria-label="Telegram forwarding">
        <div>
          <h2>Forward reports via Telegram</h2>
          <p className="muted mt-1.5">
            Link one private Telegram chat to forward PDFs and report photos directly into your
            Feed. Replies never include medical details.
          </p>
        </div>
        <ErrorBanner message={telegramError} />
        {telegramError && !telegramStatus ? (
          <div>
            <button
              className="button button--quiet"
              type="button"
              onClick={() => {
                setTelegramError(null);
                setTelegramReloadCount((count) => count + 1);
              }}
            >
              Retry
            </button>
          </div>
        ) : null}
        {telegramUnavailable ? (
          <p className="muted text-sm">
            Telegram forwarding is not enabled for this deployment.
          </p>
        ) : telegramStatus === null && !telegramError ? (
          <p role="status" className="muted text-sm">
            Checking Telegram link status…
          </p>
        ) : telegramStatus?.linked ? (
          <div className="flex flex-col gap-3">
            <p className="text-sm font-medium">
              Telegram is linked
              {telegramStatus.linked_at
                ? ` · Connected ${formatReportedDate(telegramStatus.linked_at)}`
                : ""}
            </p>
            <div>
              <button
                className="button button--quiet"
                type="button"
                disabled={telegramBusy}
                onClick={() => void handleUnlinkTelegram()}
              >
                {telegramBusy ? "Unlinking…" : "Unlink Telegram"}
              </button>
            </div>
          </div>
        ) : telegramStatus ? (
          <div className="flex flex-col gap-3">
            <div className="flex flex-wrap gap-2">
              <button
                className="button"
                type="button"
                disabled={telegramBusy}
                onClick={() => void handleGenerateLinkCode()}
              >
                {telegramBusy ? "Generating…" : "Generate link code"}
              </button>
              {linkCode ? (
                <button
                  className="button button--quiet"
                  type="button"
                  disabled={telegramBusy}
                  onClick={() => setTelegramReloadCount((count) => count + 1)}
                >
                  Refresh status
                </button>
              ) : null}
            </div>
            {linkCode ? (
              <div
                role="status"
                className="border-line bg-surface-sunk/60 flex flex-col gap-1.5 rounded-2xl border p-3 text-sm"
              >
                <p className="font-medium">
                  Send this message in a private chat
                  {linkCode.bot_username && linkCode.bot_username.replace(/^@+/, "")
                    ? ` to @${linkCode.bot_username.replace(/^@+/, "")}`
                    : " to the bot"}
                  :
                </p>
                <code className="font-mono text-sm font-semibold">{linkCode.command}</code>
                <p className="muted text-xs">
                  Single-use code expires at {formatClockTime(linkCode.expires_at)}.
                </p>
              </div>
            ) : null}
          </div>
        ) : null}
      </section>
    </div>
  );
}
