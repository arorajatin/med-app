import { useEffect, useRef, useState, type FormEvent } from "react";
import { ApiError } from "../api/client";
import {
  deleteReport,
  downloadReportPart,
  renameReport,
} from "../api/drive";
import {
  assignReport,
  getReport,
  retryReport,
  submitRecordReview,
  updateObservation,
  type FeedItem,
  type ObservationUpdate,
  type ReportExtraction,
  type ReviewDecision,
} from "../api/feed";
import { listProfiles } from "../api/profiles";
import type { ProfileRead } from "../api/types";
import { ErrorBanner } from "../components/ErrorBanner";
import { formatReportedDate } from "../format";
import { ExtractionReviewPanel } from "./ExtractionReviewPanel";
import { ObservationsPanel } from "./ObservationsPanel";
import { assignedTo, reportDate, ReportState } from "./ReportState";

export function ReportDetail({
  item,
  backLabel = "← Back to Feed",
  onBack,
  onUnauthenticated,
}: {
  item: FeedItem;
  backLabel?: string;
  onBack: () => void;
  onUnauthenticated: () => void;
}) {
  const [data, setData] = useState<ReportExtraction | null>(null);
  const [profiles, setProfiles] = useState<ProfileRead[]>([]);
  const [profileId, setProfileId] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);
  const [renaming, setRenaming] = useState(false);
  const [renameDraft, setRenameDraft] = useState("");
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const heading = useRef<HTMLHeadingElement>(null);
  const renameInputRef = useRef<HTMLInputElement>(null);
  const deleteCancelRef = useRef<HTMLButtonElement>(null);
  const mounted = useRef(false);
  const mutation = useRef(false);
  const version = useRef(0);

  useEffect(() => {
    mounted.current = true;
    heading.current?.focus();
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    if (renaming) renameInputRef.current?.focus();
  }, [renaming]);

  useEffect(() => {
    if (confirmingDelete) deleteCancelRef.current?.focus();
  }, [confirmingDelete]);

  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      const requestedVersion = version.current;
      try {
        const [report, family] = await Promise.all([
          getReport(item.id),
          listProfiles(),
        ]);
        if (
          cancelled ||
          mutation.current ||
          requestedVersion !== version.current
        )
          return;
        setData(report);
        setProfiles(family);
        setError(null);
      } catch (cause) {
        if (
          cancelled ||
          mutation.current ||
          requestedVersion !== version.current
        )
          return;
        if (cause instanceof ApiError && cause.status === 401)
          onUnauthenticated();
        else {
          if (cause instanceof ApiError && cause.status === 404) setData(null);
          setError(
            cause instanceof ApiError
              ? cause.message
              : "Could not load this report.",
          );
        }
      } finally {
        if (!cancelled)
          timer = setTimeout(() => {
            if (!document.hidden) void load();
          }, 5000);
      }
    }
    const refreshVisible = () => {
      if (!document.hidden) {
        clearTimeout(timer);
        setRevision((value) => value + 1);
      }
    };
    void load();
    document.addEventListener("visibilitychange", refreshVisible);
    return () => {
      cancelled = true;
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", refreshVisible);
    };
  }, [item.id, revision, onUnauthenticated]);

  async function assign(event: FormEvent) {
    event.preventDefault();
    if (!profileId) return;
    await save(
      () => assignReport(item.id, profileId),
      "Family member assigned.",
    );
  }

  async function save(
    update: () => Promise<unknown>,
    message: string,
    options?: { focusHeading?: boolean },
  ): Promise<boolean> {
    if (mutation.current) return false;
    mutation.current = true;
    version.current += 1;
    setSaving(true);
    setActionError(null);
    setNotice(null);
    try {
      await update();
      if (!mounted.current) return false;
      const report = await getReport(item.id);
      if (!mounted.current) return false;
      setData(report);
      setNotice(message);
      if (options?.focusHeading !== false) heading.current?.focus();
      return true;
    } catch (cause) {
      if (!mounted.current) return false;
      if (cause instanceof ApiError && cause.status === 401)
        onUnauthenticated();
      else
        setActionError(
          cause instanceof ApiError
            ? cause.message
            : "Could not update this report. Try again.",
        );
      return false;
    } finally {
      version.current += 1;
      mutation.current = false;
      if (mounted.current) setSaving(false);
    }
  }

  async function handleRename(event: FormEvent) {
    event.preventDefault();
    const trimmed = renameDraft.trim();
    if (!trimmed) {
      setActionError("Enter a report name before saving.");
      return;
    }
    const ok = await save(
      () => renameReport(item.id, trimmed),
      "Report renamed.",
      { focusHeading: true },
    );
    if (ok) setRenaming(false);
  }

  async function handleDownload(partId: string, filename: string) {
    setActionError(null);
    try {
      await downloadReportPart(item.id, partId, filename);
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 401)
        onUnauthenticated();
      else
        setActionError(
          cause instanceof ApiError
            ? cause.message
            : "Could not download this report.",
        );
    }
  }

  async function handleDelete() {
    if (mutation.current) return;
    mutation.current = true;
    version.current += 1;
    setSaving(true);
    setActionError(null);
    try {
      await deleteReport(item.id);
      if (mounted.current) onBack();
    } catch (cause) {
      if (!mounted.current) return;
      if (cause instanceof ApiError && cause.status === 401)
        onUnauthenticated();
      else
        setActionError(
          cause instanceof ApiError
            ? cause.message
            : "Could not delete this report. Try again.",
        );
    } finally {
      version.current += 1;
      mutation.current = false;
      if (mounted.current) setSaving(false);
    }
  }

  const ingestion = data?.ingestion;
  const assigned = profiles.find(
    (profile) => profile.id === ingestion?.resolved_profile_id,
  );
  const provisional = profiles.find(
    (profile) => profile.id === ingestion?.provisional_profile_id,
  );
  const metadataPending =
    data?.metadata_candidates.some(
      (candidate) => candidate.review_status === "pending",
    ) ?? false;
  const failedJob = data?.jobs.find((job) => job.status === "failed");

  return (
    <section className="flex flex-col gap-5">
      <button
        className="button button--quiet self-start"
        type="button"
        onClick={onBack}
      >
        {backLabel}
      </button>
      <div className="panel">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <h2
            ref={heading}
            tabIndex={-1}
            className="text-2xl [overflow-wrap:anywhere]"
          >
            {data?.record?.display_filename ??
              ingestion?.display_filename ??
              item.display_filename}
          </h2>
          {data && ingestion ? (
            <div className="flex flex-wrap gap-2">
              {!renaming ? (
                <button
                  className="button button--quiet"
                  type="button"
                  disabled={saving}
                  onClick={() => {
                    setConfirmingDelete(false);
                    setRenameDraft(
                      data.record?.display_filename ??
                        ingestion.display_filename ??
                        item.display_filename,
                    );
                    setRenaming(true);
                  }}
                >
                  Rename
                </button>
              ) : null}
              {data.parts && data.parts.length === 1 && data.parts[0] ? (
                <button
                  className="button button--quiet"
                  type="button"
                  disabled={saving}
                  onClick={() => {
                    const part = data.parts?.[0];
                    if (part) void handleDownload(part.id, part.original_filename);
                  }}
                >
                  Download
                </button>
              ) : null}
              {!confirmingDelete ? (
                <button
                  className="button button--quiet"
                  type="button"
                  disabled={saving}
                  onClick={() => {
                    setRenaming(false);
                    setConfirmingDelete(true);
                  }}
                >
                  Delete
                </button>
              ) : null}
            </div>
          ) : null}
        </div>
        {renaming ? (
          <form
            className="flex flex-wrap items-center gap-2"
            onSubmit={(event) => void handleRename(event)}
            onKeyDown={(event) => {
              if (event.key === "Escape") {
                setRenaming(false);
                heading.current?.focus();
              }
            }}
          >
            <label className="sr-only" htmlFor="report-rename-input">
              New report name
            </label>
            <input
              ref={renameInputRef}
              id="report-rename-input"
              className="input max-w-sm"
              type="text"
              value={renameDraft}
              disabled={saving}
              required
              maxLength={260}
              onChange={(event) => setRenameDraft(event.target.value)}
            />
            <button className="button" type="submit" disabled={saving}>
              Save name
            </button>
            <button
              className="button button--quiet"
              type="button"
              disabled={saving}
              onClick={() => {
                setRenaming(false);
                heading.current?.focus();
              }}
            >
              Cancel
            </button>
          </form>
        ) : null}
        {confirmingDelete ? (
          <div
            role="alertdialog"
            aria-label="Confirm report deletion"
            aria-describedby="delete-report-confirm-desc"
            className="bg-surface-sunk flex flex-col gap-3 rounded-xl p-4 text-sm"
            onKeyDown={(event) => {
              if (event.key === "Escape") {
                setConfirmingDelete(false);
                heading.current?.focus();
              }
            }}
          >
            <p id="delete-report-confirm-desc" className="font-medium">
              Delete this report permanently? Its private files, measurements,
              and report-derived memory facts will be removed immediately.
            </p>
            <div className="flex flex-wrap gap-2">
              <button
                className="button"
                type="button"
                disabled={saving}
                onClick={() => void handleDelete()}
              >
                {saving ? "Deleting…" : "Confirm delete"}
              </button>
              <button
                ref={deleteCancelRef}
                className="button button--quiet"
                type="button"
                disabled={saving}
                onClick={() => {
                  setConfirmingDelete(false);
                  heading.current?.focus();
                }}
              >
                Cancel
              </button>
            </div>
          </div>
        ) : null}
        {data?.parts && data.parts.length > 1 ? (
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <span className="muted">Download pages:</span>
            {data.parts.map((part, index) => (
              <button
                key={part.id}
                className="button button--quiet"
                type="button"
                disabled={saving}
                onClick={() =>
                  void handleDownload(part.id, part.original_filename)
                }
              >
                Page {index + 1}
              </button>
            ))}
          </div>
        ) : null}
        <ErrorBanner message={error} />
        <ErrorBanner message={actionError} />
        {error ? (
          <button
            className="button button--quiet self-start"
            type="button"
            onClick={() => setRevision((value) => value + 1)}
          >
            Reload report
          </button>
        ) : null}
        {notice ? (
          <p role="status" className="text-sage">
            {notice}
          </p>
        ) : null}
        {!data && !error ? (
          <p role="status" className="muted">
            Loading report…
          </p>
        ) : null}
        {data && ingestion ? (
          <>
            <dl className="grid gap-4 text-sm sm:grid-cols-2">
              <div>
                <dt className="muted">Family member</dt>
                <dd className="m-0 font-medium">
                  {assignedTo(assigned?.display_name, ingestion.assignment_state)}
                </dd>
              </div>
              <div>
                <dt className="muted">Source</dt>
                <dd className="m-0">
                  {ingestion.source_channel === "camera"
                    ? "Camera capture"
                    : ingestion.source_channel === "telegram"
                      ? "Telegram"
                      : ingestion.source_channel === "abha"
                        ? "ABHA"
                        : "File upload"}
                </dd>
              </div>
              <div>
                <dt className="muted">Uploaded</dt>
                <dd className="m-0">
                  {formatReportedDate(ingestion.completed_at)}
                </dd>
              </div>
              <div>
                <dt className="muted">Report date</dt>
                <dd className="m-0">
                  {reportDate(data.record?.record_date ?? null)}
                </dd>
              </div>
            </dl>
            <ReportState
              assignment={ingestion.assignment_state}
              extraction={ingestion.extraction_state}
              review={ingestion.review_state}
              metadataPending={metadataPending}
            />
            {assigned && provisional && assigned.id !== provisional.id ? (
              <p className="muted text-sm">
                Selected for {provisional.display_name} at upload; assigned to{" "}
                {assigned.display_name} after patient matching or your
                assignment decision.
              </p>
            ) : null}
            {["queued", "extracting", "retrying"].includes(
              ingestion.extraction_state,
            ) ? (
              <p role="status" className="muted">
                Your upload is saved. Processing continues here, and this status
                updates automatically.
              </p>
            ) : null}
            {ingestion.extraction_state === "failed" ? (
              <p className="muted">
                Your upload is saved, but its information could not be
                extracted. No new medical information was published from the
                failed attempt.
              </p>
            ) : null}
            {ingestion.extraction_state === "failed" &&
            failedJob?.failure_code === "extraction_failed" ? (
              <button
                className="button self-start"
                type="button"
                disabled={saving}
                onClick={() =>
                  void save(
                    () => retryReport(failedJob.id),
                    "Extraction retry requested. Check the updated status.",
                  )
                }
              >
                {saving ? "Retrying extraction…" : "Retry extraction"}
              </button>
            ) : null}
            {ingestion.assignment_state === "needs_assignment" &&
            ingestion.extraction_state === "ready" ? (
              <form
                className="border-line flex flex-col gap-4 border-t pt-5"
                onSubmit={(event) => void assign(event)}
              >
                <h3 className="text-lg">Choose who this report belongs to</h3>
                <p className="muted text-sm">
                  We could not match the patient to one family member. Check the
                  patient details before assigning the report.
                </p>
                {data.patient_evidence.length ? (
                  <ul className="flex flex-col gap-2">
                    {data.patient_evidence.map((evidence) => (
                      <li
                        key={evidence.id}
                        className="bg-surface-sunk rounded-xl p-3 text-sm"
                      >
                        <p>
                          Patient name in document:{" "}
                          <strong>{evidence.extracted_name}</strong>
                        </p>
                        {data.source_references
                          .filter(
                            (source) =>
                              source.patient_evidence_id === evidence.id,
                          )
                          .map((source) => (
                            <blockquote
                              key={source.id}
                              className="muted mt-2 [overflow-wrap:anywhere]"
                            >
                              Page {source.logical_page}: “{source.text_span}”
                            </blockquote>
                          ))}
                      </li>
                    ))}
                  </ul>
                ) : (
                  <p className="muted text-sm">
                    No patient name was extracted from this report.
                  </p>
                )}
                <div className="field">
                  <label className="field__label" htmlFor="assignment-profile">
                    Family member
                  </label>
                  <select
                    id="assignment-profile"
                    className="input"
                    value={profileId}
                    disabled={saving}
                    required
                    onChange={(event) => setProfileId(event.target.value)}
                  >
                    <option value="">Select a family member</option>
                    {profiles.map((profile) => (
                      <option key={profile.id} value={profile.id}>
                        {profile.display_name} ({profile.relationship})
                      </option>
                    ))}
                  </select>
                </div>
                {!profiles.length ? (
                  <p className="muted text-sm">
                    Add a family member in Profile, then return here.
                  </p>
                ) : null}
                <button
                  className="button self-start"
                  type="submit"
                  disabled={!profileId || saving}
                >
                  {saving ? "Assigning…" : "Assign report"}
                </button>
              </form>
            ) : null}
            {ingestion.assignment_state === "resolved" && data.record ? (
              <ExtractionReviewPanel
                metadataCandidates={data.metadata_candidates}
                memoryCandidates={data.memory_candidates}
                sourceReferences={data.source_references}
                saving={saving}
                onSubmitDecisions={(
                  decisions: ReviewDecision[],
                  message: string,
                ) =>
                  save(
                    () => submitRecordReview(data.record!.id, decisions),
                    message,
                    { focusHeading: false },
                  )
                }
              />
            ) : metadataPending || ingestion.review_state === "pending" ? (
              <p className="muted text-sm">
                Assign this report to a family member before reviewing extracted
                information.
              </p>
            ) : null}
            {ingestion.assignment_state === "resolved" &&
            data.observations.length ? (
              <ObservationsPanel
                observations={data.observations}
                sourceReferences={data.source_references}
                saving={saving}
                onUpdateObservation={(
                  observationId: string,
                  payload: ObservationUpdate,
                  message: string,
                ) =>
                  save(() => updateObservation(observationId, payload), message, {
                    focusHeading: false,
                  })
                }
              />
            ) : null}
            {ingestion.user_context ? (
              <div className="border-line border-t pt-4">
                <h3 className="text-base">Your upload note</h3>
                <p className="muted mt-1 whitespace-pre-wrap [overflow-wrap:anywhere]">
                  {ingestion.user_context}
                </p>
              </div>
            ) : null}
          </>
        ) : null}
      </div>
    </section>
  );
}
