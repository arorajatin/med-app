import { useEffect, useRef, useState } from "react";
import { ApiError } from "../api/client";
import {
  getDrive,
  type DriveGroup,
  type DriveGroupBy,
  type DriveItem,
} from "../api/drive";
import type { FeedItem } from "../api/feed";
import { listProfiles } from "../api/profiles";
import type { ProfileRead } from "../api/types";
import { ErrorBanner } from "../components/ErrorBanner";
import { ReportDetail } from "../feed/ReportDetail";
import { reportDate } from "../feed/ReportState";
import { formatReportedDate } from "../format";

function groupHeadingId(key: string): string {
  return `drive-group-${key.replace(/[^a-zA-Z0-9_-]+/g, "-")}`;
}

function toFeedItem(item: DriveItem): FeedItem {
  return {
    id: item.ingestion_id,
    record_id: item.record_id,
    profile: item.profile,
    display_filename: item.display_filename,
    source_channel: item.source_channel,
    source_label: item.source_label,
    completed_at: item.completed_at,
    report_date: item.report_date,
    assignment_state: "resolved",
    extraction_state: "ready",
    review_state: "reviewed",
    metadata_review_pending: false,
    attention_required: false,
  };
}

export function DriveTab({
  onOpenUpload,
  onUnauthenticated,
}: {
  onOpenUpload: () => void;
  onUnauthenticated: () => void;
}) {
  const [groupBy, setGroupBy] = useState<DriveGroupBy>("month");
  const [profileId, setProfileId] = useState<string | null>(null);
  const [profiles, setProfiles] = useState<ProfileRead[]>([]);
  const [profilesError, setProfilesError] = useState<string | null>(null);
  const [profilesRevision, setProfilesRevision] = useState(0);
  const [groups, setGroups] = useState<DriveGroup[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<FeedItem | null>(null);
  const [revision, setRevision] = useState(0);
  const requestVersion = useRef(0);

  useEffect(() => {
    let cancelled = false;
    async function loadProfiles() {
      try {
        const list = await listProfiles();
        if (!cancelled) {
          setProfiles(list);
          setProfilesError(null);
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
        }
      }
    }
    void loadProfiles();
    return () => {
      cancelled = true;
    };
  }, [profilesRevision, onUnauthenticated]);

  useEffect(() => {
    let cancelled = false;
    const version = ++requestVersion.current;

    async function load() {
      try {
        const response = await getDrive(groupBy, profileId);
        if (cancelled || version !== requestVersion.current) return;
        setGroups(response.groups);
        setError(null);
        setLoading(false);
      } catch (cause) {
        if (cancelled || version !== requestVersion.current) return;
        if (cause instanceof ApiError && cause.status === 401) {
          onUnauthenticated();
        } else {
          setError(
            cause instanceof ApiError
              ? cause.message
              : "Could not load Drive right now.",
          );
          setLoading(false);
        }
      }
    }
    void load();
    return () => {
      cancelled = true;
    };
  }, [groupBy, profileId, revision, onUnauthenticated]);

  function changeProfile(nextProfileId: string | null) {
    if (nextProfileId === profileId) return;
    setProfileId(nextProfileId);
    setGroups([]);
    setError(null);
    setLoading(true);
  }

  function changeGroupBy(nextGroupBy: DriveGroupBy) {
    if (nextGroupBy === groupBy) return;
    setGroupBy(nextGroupBy);
    setGroups([]);
    setError(null);
    setLoading(true);
  }

  if (selected) {
    return (
      <ReportDetail
        item={selected}
        backLabel="← Back to Drive"
        onBack={() => {
          setSelected(null);
          setGroups([]);
          setError(null);
          setLoading(true);
          setRevision((value) => value + 1);
        }}
        onUnauthenticated={onUnauthenticated}
      />
    );
  }

  return (
    <section className="flex flex-col gap-5" aria-label="Family drive">
      <div className="panel flex flex-col gap-4">
        <div className="flex flex-wrap items-end justify-between gap-4">
          <div className="field">
            <label className="field__label" htmlFor="drive-family-view">
              Family view
            </label>
            <select
              id="drive-family-view"
              className="input"
              value={profileId ?? ""}
              onChange={(event) => changeProfile(event.target.value || null)}
            >
              <option value="">All Family</option>
              {profiles.map((profile) => (
                <option key={profile.id} value={profile.id}>
                  {profile.display_name} ({profile.relationship})
                </option>
              ))}
            </select>
          </div>
          <div
            className="flex flex-wrap gap-2"
            role="group"
            aria-label="Organize reports by"
          >
            <button
              type="button"
              className={
                groupBy === "month" ? "button" : "button button--quiet"
              }
              aria-pressed={groupBy === "month"}
              onClick={() => changeGroupBy("month")}
            >
              By month
            </button>
            <button
              type="button"
              className={
                groupBy === "condition" ? "button" : "button button--quiet"
              }
              aria-pressed={groupBy === "condition"}
              onClick={() => changeGroupBy("condition")}
            >
              By condition
            </button>
          </div>
        </div>
        {profilesError ? (
          <div className="flex flex-wrap items-center gap-3 text-sm">
            <ErrorBanner message={profilesError} />
            <button
              className="button button--quiet"
              type="button"
              onClick={() => setProfilesRevision((value) => value + 1)}
            >
              Retry family list
            </button>
          </div>
        ) : null}
        <ErrorBanner message={error} />
        {loading ? (
          <p role="status" className="muted">
            Loading Drive…
          </p>
        ) : null}
        {!loading && !error && !groups.length ? (
          <div className="flex flex-col items-start gap-3 py-4">
            <p className="muted">
              No assigned reports in this view yet. Reports awaiting assignment
              stay in Feed until you assign them.
            </p>
            <button className="button" type="button" onClick={onOpenUpload}>
              Add a report
            </button>
          </div>
        ) : null}
      </div>

      {groups.map((group) => {
        const headingId = groupHeadingId(group.key);
        return (
          <section
            key={group.key}
            className="panel flex flex-col gap-3"
            aria-labelledby={headingId}
          >
            <div className="flex items-baseline justify-between gap-2">
              <h2 id={headingId} className="text-lg">
                {group.label}
              </h2>
              <span className="muted text-sm">
                {group.items.length}{" "}
                {group.items.length === 1 ? "report" : "reports"}
              </span>
            </div>
            <ul className="flex flex-col gap-2">
              {group.items.map((item) => (
                <li key={`${group.key}-${item.record_id}`}>
                  <button
                    type="button"
                    className="bg-surface-sunk hover:border-sage/40 flex w-full cursor-pointer flex-col gap-1 rounded-xl border border-transparent p-3 text-left transition-colors"
                    onClick={() => setSelected(toFeedItem(item))}
                  >
                    <div className="flex flex-wrap items-baseline justify-between gap-2">
                      <strong className="[overflow-wrap:anywhere]">
                        {item.display_filename}
                      </strong>
                      <span className="muted text-xs">
                        {item.profile.display_name}
                      </span>
                    </div>
                    <p className="muted text-xs">
                      {item.report_date
                        ? `Report date: ${reportDate(item.report_date)}`
                        : `Uploaded: ${formatReportedDate(item.completed_at)}`}
                      {item.issuer_name ? ` · ${item.issuer_name}` : ""}
                    </p>
                  </button>
                </li>
              ))}
            </ul>
          </section>
        );
      })}
    </section>
  );
}
