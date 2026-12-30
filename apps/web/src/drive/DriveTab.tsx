import { useEffect, useMemo, useRef, useState } from "react";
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

type ViewMode = "list" | "grid";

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

function FolderIcon({ className = "h-5 w-5" }: { className?: string }) {
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 24 24"
      fill="currentColor"
      className={className}
    >
      <path d="M3.75 5.25A2.25 2.25 0 0 1 6 3h3.672a2.25 2.25 0 0 1 1.59.659l1.329 1.329a.75.75 0 0 0 .53.22H18A2.25 2.25 0 0 1 20.25 7.5v11.25A2.25 2.25 0 0 1 18 21H6a2.25 2.25 0 0 1-2.25-2.25V5.25Z" />
    </svg>
  );
}

function FileIcon({
  sourceChannel,
  className = "h-5 w-5",
}: {
  sourceChannel: DriveItem["source_channel"];
  className?: string;
}) {
  if (sourceChannel === "camera") {
    return (
      <svg
        aria-hidden="true"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.8"
        className={className}
      >
        <rect x="3" y="5" width="18" height="14" rx="2" />
        <circle cx="9" cy="10" r="1.5" />
        <path d="m21 15-4.5-4.5L9 18" />
      </svg>
    );
  }
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      className={className}
    >
      <path d="M14 2H7a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V7Z" />
      <path d="M14 2v5h5M9 13h6M9 17h4" />
    </svg>
  );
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
  const [viewMode, setViewMode] = useState<ViewMode>("list");
  const [activeFolderKey, setActiveFolderKey] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState("");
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
    setActiveFolderKey(null);
    setGroups([]);
    setError(null);
    setLoading(true);
  }

  function changeGroupBy(nextGroupBy: DriveGroupBy) {
    if (nextGroupBy === groupBy) return;
    setGroupBy(nextGroupBy);
    setActiveFolderKey(null);
    setGroups([]);
    setError(null);
    setLoading(true);
  }

  const normalizedQuery = searchQuery.trim().toLowerCase();

  const activeFolder = useMemo(
    () => groups.find((group) => group.key === activeFolderKey) ?? null,
    [groups, activeFolderKey],
  );

  const visibleFolders = useMemo(() => {
    if (!normalizedQuery) return groups;
    return groups.filter(
      (group) =>
        group.label.toLowerCase().includes(normalizedQuery) ||
        group.items.some(
          (item) =>
            item.display_filename.toLowerCase().includes(normalizedQuery) ||
            item.profile.display_name.toLowerCase().includes(normalizedQuery) ||
            (item.issuer_name?.toLowerCase().includes(normalizedQuery) ?? false),
        ),
    );
  }, [groups, normalizedQuery]);

  const visibleFiles = useMemo(() => {
    const sourceItems: DriveItem[] = activeFolder
      ? activeFolder.items
      : (() => {
          const seen = new Set<string>();
          const unique: DriveItem[] = [];
          for (const group of groups) {
            for (const item of group.items) {
              if (!seen.has(item.record_id)) {
                seen.add(item.record_id);
                unique.push(item);
              }
            }
          }
          return unique;
        })();

    if (!normalizedQuery) return sourceItems;
    return sourceItems.filter(
      (item) =>
        item.display_filename.toLowerCase().includes(normalizedQuery) ||
        item.profile.display_name.toLowerCase().includes(normalizedQuery) ||
        (item.issuer_name?.toLowerCase().includes(normalizedQuery) ?? false),
    );
  }, [activeFolder, groups, normalizedQuery]);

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
    <section aria-label="Family drive" className="flex flex-col gap-5">
      {/* Google Drive-style top toolbar: search, family filter, grouping, and view toggle */}
      <div className="panel flex flex-col gap-4">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
          <div className="field flex-1">
            <label className="field__label" htmlFor="drive-search">
              Search in Drive
            </label>
            <input
              id="drive-search"
              type="search"
              className="input"
              placeholder="Search by report name, family member, or clinic…"
              value={searchQuery}
              onChange={(event) => setSearchQuery(event.target.value)}
            />
          </div>
          <div className="field sm:w-52">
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
        </div>

        <div className="border-line flex flex-wrap items-center justify-between gap-3 border-t pt-3">
          {/* Breadcrumb navigation */}
          <nav aria-label="Drive breadcrumb" className="flex items-center gap-1.5 text-sm">
            <button
              type="button"
              className={`cursor-pointer rounded-lg px-2 py-1 font-medium transition-colors ${
                activeFolder
                  ? "text-ink-soft hover:bg-surface-sunk hover:text-ink"
                  : "text-ink font-semibold"
              }`}
              onClick={() => setActiveFolderKey(null)}
            >
              My Family Drive
            </button>
            {activeFolder ? (
              <>
                <span aria-hidden="true" className="muted">
                  /
                </span>
                <span className="text-ink px-1 font-semibold">
                  {activeFolder.label}
                </span>
              </>
            ) : null}
          </nav>

          <div className="flex flex-wrap items-center gap-2">
            <div
              className="flex items-center gap-1"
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
            <div
              className="border-line flex items-center gap-1 border-l pl-2"
              role="group"
              aria-label="Layout view"
            >
              <button
                type="button"
                className={
                  viewMode === "list" ? "button" : "button button--quiet"
                }
                aria-pressed={viewMode === "list"}
                aria-label="List view"
                onClick={() => setViewMode("list")}
              >
                List
              </button>
              <button
                type="button"
                className={
                  viewMode === "grid" ? "button" : "button button--quiet"
                }
                aria-pressed={viewMode === "grid"}
                aria-label="Grid view"
                onClick={() => setViewMode("grid")}
              >
                Grid
              </button>
            </div>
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

      {/* Folders grid (shown at root, just like Google Drive) */}
      {!loading && !error && !activeFolder && visibleFolders.length > 0 ? (
        <section aria-label="Folders" className="flex flex-col gap-3">
          <p className="muted px-1 text-xs font-semibold tracking-wider uppercase">
            Folders
          </p>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {visibleFolders.map((group) => {
              const headingId = groupHeadingId(group.key);
              return (
                <button
                  key={group.key}
                  type="button"
                  aria-labelledby={headingId}
                  className="border-line bg-surface hover:border-sage/50 hover:bg-surface-sunk/60 flex cursor-pointer items-center gap-3 rounded-2xl border px-4 py-3.5 text-left shadow-xs transition-colors"
                  onClick={() => setActiveFolderKey(group.key)}
                >
                  <span className="bg-sage-soft text-sage flex h-10 w-10 flex-none items-center justify-center rounded-xl">
                    <FolderIcon className="h-5 w-5" />
                  </span>
                  <div className="min-w-0 flex-1">
                    <h2
                      id={headingId}
                      className="truncate text-base font-semibold"
                    >
                      {group.label}
                    </h2>
                    <p className="muted text-xs">
                      {group.items.length}{" "}
                      {group.items.length === 1 ? "report" : "reports"}
                    </p>
                  </div>
                </button>
              );
            })}
          </div>
        </section>
      ) : null}

      {/* Files table (List view) or File cards (Grid view) */}
      {!loading && !error && groups.length > 0 ? (
        <section
          aria-label={activeFolder ? `${activeFolder.label} files` : "Files"}
          className="flex flex-col gap-3"
        >
          <div className="flex items-center justify-between px-1">
            <p className="muted text-xs font-semibold tracking-wider uppercase">
              {activeFolder ? `Files in ${activeFolder.label}` : "Files"}
            </p>
            <span className="muted text-xs">
              {visibleFiles.length}{" "}
              {visibleFiles.length === 1 ? "file" : "files"}
            </span>
          </div>

          {visibleFiles.length === 0 ? (
            <div className="panel">
              <p className="muted text-sm">
                No reports match “{searchQuery.trim()}”.
              </p>
            </div>
          ) : viewMode === "list" ? (
            <div className="panel overflow-x-auto p-0">
              <table className="w-full border-collapse text-left text-sm">
                <thead>
                  <tr className="border-line text-ink-soft border-b text-xs font-semibold">
                    <th scope="col" className="px-4 py-3">
                      Name
                    </th>
                    <th scope="col" className="px-4 py-3">
                      Owner
                    </th>
                    <th scope="col" className="px-4 py-3">
                      Date
                    </th>
                    <th scope="col" className="hidden px-4 py-3 sm:table-cell">
                      Source
                    </th>
                  </tr>
                </thead>
                <tbody className="divide-line divide-y">
                  {visibleFiles.map((item) => (
                    <tr
                      key={item.record_id}
                      className="hover:bg-surface-sunk/60 transition-colors"
                    >
                      <td className="px-4 py-3">
                        <button
                          type="button"
                          className="flex w-full cursor-pointer items-center gap-3 text-left"
                          onClick={() => setSelected(toFeedItem(item))}
                        >
                          <span className="text-sage flex-none">
                            <FileIcon
                              sourceChannel={item.source_channel}
                              className="h-5 w-5"
                            />
                          </span>
                          <span className="min-w-0">
                            <strong className="block font-medium [overflow-wrap:anywhere]">
                              {item.display_filename}
                            </strong>
                            {item.issuer_name ? (
                              <span className="muted block text-xs">
                                {item.issuer_name}
                              </span>
                            ) : null}
                          </span>
                        </button>
                      </td>
                      <td className="px-4 py-3 whitespace-nowrap">
                        <span className="bg-surface-sunk inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-xs font-medium">
                          {item.profile.display_name}
                        </span>
                      </td>
                      <td className="muted px-4 py-3 whitespace-nowrap text-xs">
                        {item.report_date
                          ? reportDate(item.report_date)
                          : formatReportedDate(item.completed_at)}
                      </td>
                      <td className="muted hidden px-4 py-3 whitespace-nowrap text-xs sm:table-cell">
                        {item.source_label}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
              {visibleFiles.map((item) => (
                <button
                  key={item.record_id}
                  type="button"
                  className="border-line bg-surface hover:border-sage/50 hover:bg-surface-sunk/40 flex cursor-pointer flex-col overflow-hidden rounded-2xl border text-left shadow-xs transition-colors"
                  onClick={() => setSelected(toFeedItem(item))}
                >
                  <div className="bg-surface-sunk/80 text-sage flex h-24 items-center justify-center">
                    <FileIcon
                      sourceChannel={item.source_channel}
                      className="h-10 w-10 opacity-80"
                    />
                  </div>
                  <div className="flex flex-col gap-1 p-3.5">
                    <strong className="truncate text-sm font-semibold">
                      {item.display_filename}
                    </strong>
                    <div className="muted flex items-center justify-between gap-2 text-xs">
                      <span>{item.profile.display_name}</span>
                      <span>
                        {item.report_date
                          ? reportDate(item.report_date)
                          : formatReportedDate(item.completed_at)}
                      </span>
                    </div>
                  </div>
                </button>
              ))}
            </div>
          )}
        </section>
      ) : null}
    </section>
  );
}
