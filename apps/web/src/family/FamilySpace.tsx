import { useEffect, useState } from "react";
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

const LOAD_FAILED = "Could not load your family profiles.";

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
          <p className="muted">Loading your family profiles…</p>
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
