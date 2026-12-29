import { useState, type FormEvent } from "react";
import type {
  MemoryCandidate,
  MetadataCandidate,
  ReviewDecision,
  SourceReference,
} from "../api/feed";

const METADATA_LABELS: Record<string, string> = {
  document_type: "Document type",
  record_date: "Report date",
  issuer: "Lab or clinic",
  issuer_name: "Lab or clinic",
  display_filename: "Suggested report name",
};

const PRESCRIPTION_SUBTYPES = new Set([
  "prescription_medication",
  "prescription_instruction",
]);

const CONDITION_PROMPT =
  "Condition written in this document — verify before saving";

function metadataDisplay(candidate: MetadataCandidate): string {
  const active = candidate.submitted_value ?? candidate.original_value;
  if (candidate.metadata_type === "record_date") {
    return String(active.date ?? "");
  }
  return String(active.text ?? "");
}

function memoryDisplay(candidate: MemoryCandidate): string {
  const active = candidate.submitted_value ?? candidate.original_value;
  if (candidate.subtype === "documented_condition_candidate") {
    return String(
      active.text ?? candidate.exact_condition_text ?? candidate.label,
    );
  }
  if (candidate.subtype === "prescription_medication") {
    return String(active.medication_name ?? active.text ?? candidate.label);
  }
  if (candidate.subtype === "prescription_instruction") {
    return String(active.instructions ?? active.text ?? candidate.label);
  }
  return candidate.label;
}

function prescriptionExtras(candidate: MemoryCandidate): string | null {
  if (candidate.subtype !== "prescription_medication") return null;
  const active = candidate.submitted_value ?? candidate.original_value;
  const parts = [
    "strength",
    "dosage_form",
    "dose",
    "route",
    "frequency",
    "duration",
    "instructions",
  ]
    .map((key) => active[key])
    .filter(
      (entry): entry is string =>
        typeof entry === "string" && entry.trim().length > 0,
    );
  return parts.length ? parts.join(" · ") : null;
}

export function ExtractionReviewPanel({
  metadataCandidates,
  memoryCandidates,
  sourceReferences,
  saving,
  onSubmitDecisions,
}: {
  metadataCandidates: MetadataCandidate[];
  memoryCandidates: MemoryCandidate[];
  sourceReferences: SourceReference[];
  saving: boolean;
  onSubmitDecisions: (
    decisions: ReviewDecision[],
    message: string,
  ) => Promise<boolean>;
}) {
  const [editingMetaId, setEditingMetaId] = useState<string | null>(null);
  const [metaDraft, setMetaDraft] = useState("");
  const [editingMemId, setEditingMemId] = useState<string | null>(null);
  const [memDraft, setMemDraft] = useState("");
  const [prescriptionChecked, setPrescriptionChecked] = useState<
    Record<string, boolean>
  >({});

  const prescriptionCandidates = memoryCandidates.filter((item) =>
    PRESCRIPTION_SUBTYPES.has(item.subtype),
  );
  const conditionCandidates = memoryCandidates.filter(
    (item) => item.subtype === "documented_condition_candidate",
  );
  const pendingPrescriptions = prescriptionCandidates.filter(
    (item) => item.review_status === "pending",
  );

  if (!metadataCandidates.length && !prescriptionCandidates.length && !conditionCandidates.length) {
    return null;
  }

  function isChecked(candidate: MemoryCandidate) {
    if (candidate.id in prescriptionChecked) {
      return prescriptionChecked[candidate.id];
    }
    return candidate.default_selected;
  }

  async function submitMetadataEdit(
    event: FormEvent,
    candidate: MetadataCandidate,
  ) {
    event.preventDefault();
    const trimmed = metaDraft.trim();
    if (!trimmed) return;
    const value =
      candidate.metadata_type === "record_date"
        ? { date: trimmed }
        : { text: trimmed };
    const saved = await onSubmitDecisions(
      [
        {
          candidate_type: "metadata",
          candidate_id: candidate.id,
          action: "edit",
          value,
        },
      ],
      "Report details updated.",
    );
    if (saved) setEditingMetaId(null);
  }

  async function submitMemoryEdit(
    event: FormEvent,
    candidate: MemoryCandidate,
  ) {
    event.preventDefault();
    const trimmed = memDraft.trim();
    if (!trimmed) return;
    const base = candidate.submitted_value ?? candidate.original_value;
    const value =
      candidate.subtype === "prescription_medication"
        ? { ...base, medication_name: trimmed }
        : candidate.subtype === "prescription_instruction"
          ? { ...base, instructions: trimmed }
          : { text: trimmed };
    const saved = await onSubmitDecisions(
      [
        {
          candidate_type: "memory",
          candidate_id: candidate.id,
          action: "edit",
          value,
        },
      ],
      "Review decision saved.",
    );
    if (saved) setEditingMemId(null);
  }

  async function submitPendingPrescriptions() {
    const decisions: ReviewDecision[] = pendingPrescriptions.map((item) => ({
      candidate_type: "memory",
      candidate_id: item.id,
      action: isChecked(item) ? "confirm" : "ignore",
    }));
    if (!decisions.length) return;
    await onSubmitDecisions(decisions, "Prescription review submitted.");
  }

  return (
    <div className="border-line flex flex-col gap-5 border-t pt-5">
      {metadataCandidates.length ? (
        <section aria-labelledby="metadata-review-heading">
          <h3 id="metadata-review-heading" className="text-lg">
            Report details to review
          </h3>
          <p className="muted mt-1 text-sm">
            Confirm, edit, or ignore extracted report details before they are
            used for dates or labels.
          </p>
          <ul className="mt-3 flex flex-col gap-3">
            {metadataCandidates.map((candidate) => {
              const refs = sourceReferences.filter(
                (ref) => ref.metadata_candidate_id === candidate.id,
              );
              const label =
                METADATA_LABELS[candidate.metadata_type] ??
                candidate.metadata_type;
              const current = metadataDisplay(candidate);
              const isEditing = editingMetaId === candidate.id;
              return (
                <li
                  key={candidate.id}
                  className="bg-surface-sunk flex flex-col gap-2 rounded-xl p-3 text-sm"
                >
                  <div className="flex flex-wrap items-baseline justify-between gap-2">
                    <div>
                      <strong>{label}:</strong> {current}
                    </div>
                    <span className="muted capitalize">
                      {candidate.review_status}
                    </span>
                  </div>
                  {refs.map((ref) => (
                    <blockquote
                      key={ref.id}
                      className="muted [overflow-wrap:anywhere]"
                    >
                      Page {ref.logical_page}: “{ref.text_span}”
                    </blockquote>
                  ))}
                  {isEditing ? (
                    <form
                      className="flex flex-wrap items-center gap-2 pt-1"
                      onSubmit={(event) =>
                        void submitMetadataEdit(event, candidate)
                      }
                    >
                      <label
                        className="sr-only"
                        htmlFor={`meta-edit-${candidate.id}`}
                      >
                        Edit {label}
                      </label>
                      <input
                        id={`meta-edit-${candidate.id}`}
                        className="input max-w-xs"
                        type={
                          candidate.metadata_type === "record_date"
                            ? "date"
                            : "text"
                        }
                        value={metaDraft}
                        disabled={saving}
                        required
                        onChange={(event) => setMetaDraft(event.target.value)}
                      />
                      <button
                        className="button"
                        type="submit"
                        disabled={saving}
                      >
                        Save
                      </button>
                      <button
                        className="button button--quiet"
                        type="button"
                        disabled={saving}
                        onClick={() => setEditingMetaId(null)}
                      >
                        Cancel
                      </button>
                    </form>
                  ) : (
                    <div className="flex flex-wrap gap-2 pt-1">
                      <button
                        className="button button--quiet"
                        type="button"
                        aria-label={`Confirm ${label}`}
                        disabled={saving}
                        onClick={() =>
                          void onSubmitDecisions(
                            [
                              {
                                candidate_type: "metadata",
                                candidate_id: candidate.id,
                                action: "confirm",
                              },
                            ],
                            `${label} confirmed.`,
                          )
                        }
                      >
                        Confirm
                      </button>
                      <button
                        className="button button--quiet"
                        type="button"
                        aria-label={`Edit ${label}`}
                        disabled={saving}
                        onClick={() => {
                          setEditingMetaId(candidate.id);
                          setMetaDraft(current);
                        }}
                      >
                        Edit
                      </button>
                      <button
                        className="button button--quiet"
                        type="button"
                        aria-label={`Ignore ${label}`}
                        disabled={saving}
                        onClick={() =>
                          void onSubmitDecisions(
                            [
                              {
                                candidate_type: "metadata",
                                candidate_id: candidate.id,
                                action: "ignore",
                              },
                            ],
                            `${label} ignored.`,
                          )
                        }
                      >
                        Ignore
                      </button>
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        </section>
      ) : null}

      {prescriptionCandidates.length ? (
        <section aria-labelledby="prescription-review-heading">
          <h3 id="prescription-review-heading" className="text-lg">
            Prescription items for medical memory
          </h3>
          <p className="muted mt-1 text-sm">
            Selected items are saved to trusted medical memory only after you
            submit your review.
          </p>
          <div className="mt-3 flex flex-col gap-3">
            <ul className="flex flex-col gap-3">
              {prescriptionCandidates.map((candidate) => {
                const refs = sourceReferences.filter(
                  (ref) => ref.memory_candidate_id === candidate.id,
                );
                const current = memoryDisplay(candidate);
                const extras = prescriptionExtras(candidate);
                const isPending = candidate.review_status === "pending";
                const isEditing = editingMemId === candidate.id;
                return (
                  <li
                    key={candidate.id}
                    className="bg-surface-sunk flex flex-col gap-2 rounded-xl p-3 text-sm"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      {isPending ? (
                        <label className="flex items-center gap-2 font-medium">
                          <input
                            type="checkbox"
                            checked={isChecked(candidate)}
                            disabled={saving}
                            onChange={(event) =>
                              setPrescriptionChecked((prev) => ({
                                ...prev,
                                [candidate.id]: event.target.checked,
                              }))
                            }
                          />
                          <span>{current}</span>
                        </label>
                      ) : (
                        <strong>{current}</strong>
                      )}
                      <span className="muted capitalize">
                        {candidate.review_status}
                      </span>
                    </div>
                    {extras ? <p className="muted">{extras}</p> : null}
                    {refs.map((ref) => (
                      <blockquote
                        key={ref.id}
                        className="muted [overflow-wrap:anywhere]"
                      >
                        Page {ref.logical_page}: “{ref.text_span}”
                      </blockquote>
                    ))}
                    {isEditing ? (
                      <form
                        className="flex flex-wrap items-center gap-2 pt-1"
                        onSubmit={(event) =>
                          void submitMemoryEdit(event, candidate)
                        }
                      >
                        <label
                          className="sr-only"
                          htmlFor={`mem-edit-${candidate.id}`}
                        >
                          Edit {candidate.label}
                        </label>
                        <input
                          id={`mem-edit-${candidate.id}`}
                          className="input max-w-xs"
                          type="text"
                          value={memDraft}
                          disabled={saving}
                          required
                          onChange={(event) => setMemDraft(event.target.value)}
                        />
                        <button
                          className="button"
                          type="submit"
                          disabled={saving || !memDraft.trim()}
                        >
                          Save edit
                        </button>
                        <button
                          className="button button--quiet"
                          type="button"
                          disabled={saving}
                          onClick={() => setEditingMemId(null)}
                        >
                          Cancel
                        </button>
                      </form>
                    ) : (
                      <div className="flex flex-wrap gap-2 pt-1">
                        <button
                          className="button button--quiet"
                          type="button"
                          aria-label={`Edit ${current}`}
                          disabled={saving}
                          onClick={() => {
                            setEditingMemId(candidate.id);
                            setMemDraft(current);
                          }}
                        >
                          Edit
                        </button>
                        {!isPending ? (
                          <button
                            className="button button--quiet"
                            type="button"
                            aria-label={`${
                              candidate.review_status === "ignored"
                                ? "Confirm"
                                : "Ignore"
                            } ${current}`}
                            disabled={saving}
                            onClick={() =>
                              void onSubmitDecisions(
                                [
                                  {
                                    candidate_type: "memory",
                                    candidate_id: candidate.id,
                                    action:
                                      candidate.review_status === "ignored"
                                        ? "confirm"
                                        : "ignore",
                                  },
                                ],
                                "Prescription review updated.",
                              )
                            }
                          >
                            {candidate.review_status === "ignored"
                              ? "Confirm"
                              : "Ignore"}
                          </button>
                        ) : null}
                      </div>
                    )}
                  </li>
                );
              })}
            </ul>
            {pendingPrescriptions.length ? (
              <button
                className="button self-start"
                type="button"
                disabled={saving}
                onClick={() => void submitPendingPrescriptions()}
              >
                {saving ? "Saving review…" : "Submit prescription review"}
              </button>
            ) : null}
          </div>
        </section>
      ) : null}

      {conditionCandidates.length ? (
        <section aria-labelledby="condition-review-heading">
          <h3 id="condition-review-heading" className="text-lg">
            Conditions written in this document
          </h3>
          <ul className="mt-3 flex flex-col gap-3">
            {conditionCandidates.map((candidate) => {
              const refs = sourceReferences.filter(
                (ref) => ref.memory_candidate_id === candidate.id,
              );
              const current = memoryDisplay(candidate);
              const isEditing = editingMemId === candidate.id;
              return (
                <li
                  key={candidate.id}
                  className="bg-surface-sunk flex flex-col gap-2 rounded-xl p-3 text-sm"
                >
                  <p className="font-medium">
                    {candidate.review_prompt ?? CONDITION_PROMPT}
                  </p>
                  <div className="flex flex-wrap items-baseline justify-between gap-2">
                    <div>
                      <strong>{current}</strong>
                      {candidate.exact_condition_text &&
                      candidate.exact_condition_text !== current ? (
                        <span className="muted ml-2">
                          (Document text: {candidate.exact_condition_text})
                        </span>
                      ) : null}
                    </div>
                    <span className="muted capitalize">
                      {candidate.review_status}
                    </span>
                  </div>
                  {refs.map((ref) => (
                    <blockquote
                      key={ref.id}
                      className="muted [overflow-wrap:anywhere]"
                    >
                      Page {ref.logical_page}: “{ref.text_span}”
                    </blockquote>
                  ))}
                  {isEditing ? (
                    <form
                      className="flex flex-wrap items-center gap-2 pt-1"
                      onSubmit={(event) =>
                        void submitMemoryEdit(event, candidate)
                      }
                    >
                      <label
                        className="sr-only"
                        htmlFor={`cond-edit-${candidate.id}`}
                      >
                        Edit condition {current}
                      </label>
                      <input
                        id={`cond-edit-${candidate.id}`}
                        className="input max-w-xs"
                        type="text"
                        value={memDraft}
                        disabled={saving}
                        required
                        onChange={(event) => setMemDraft(event.target.value)}
                      />
                      <button
                        className="button"
                        type="submit"
                        disabled={saving}
                      >
                        Save
                      </button>
                      <button
                        className="button button--quiet"
                        type="button"
                        disabled={saving}
                        onClick={() => setEditingMemId(null)}
                      >
                        Cancel
                      </button>
                    </form>
                  ) : (
                    <div className="flex flex-wrap gap-2 pt-1">
                      <button
                        className="button button--quiet"
                        type="button"
                        aria-label={`Confirm condition ${current}`}
                        disabled={saving}
                        onClick={() =>
                          void onSubmitDecisions(
                            [
                              {
                                candidate_type: "memory",
                                candidate_id: candidate.id,
                                action: "confirm",
                              },
                            ],
                            "Condition confirmed and saved to medical memory.",
                          )
                        }
                      >
                        Confirm
                      </button>
                      <button
                        className="button button--quiet"
                        type="button"
                        aria-label={`Edit condition ${current}`}
                        disabled={saving}
                        onClick={() => {
                          setEditingMemId(candidate.id);
                          setMemDraft(current);
                        }}
                      >
                        Edit
                      </button>
                      <button
                        className="button button--quiet"
                        type="button"
                        aria-label={`Ignore condition ${current}`}
                        disabled={saving}
                        onClick={() =>
                          void onSubmitDecisions(
                            [
                              {
                                candidate_type: "memory",
                                candidate_id: candidate.id,
                                action: "ignore",
                              },
                            ],
                            "Condition ignored.",
                          )
                        }
                      >
                        Ignore
                      </button>
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        </section>
      ) : null}
    </div>
  );
}
