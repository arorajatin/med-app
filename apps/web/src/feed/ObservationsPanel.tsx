import { useState, type FormEvent } from "react";
import type {
  MetricObservation,
  ObservationUpdate,
  SourceReference,
} from "../api/feed";

function formatValue(value: Record<string, unknown> | null | undefined) {
  if (!value) return "";
  return Object.values(value)
    .filter((entry) => typeof entry === "string" || typeof entry === "number")
    .join(" · ");
}

function qualityLabel(state: string) {
  if (state === "user_corrected") return "Corrected";
  if (state === "excluded") return "Excluded";
  return "Unreviewed";
}

export function ObservationsPanel({
  observations,
  sourceReferences,
  saving,
  onUpdateObservation,
}: {
  observations: MetricObservation[];
  sourceReferences: SourceReference[];
  saving: boolean;
  onUpdateObservation: (
    observationId: string,
    payload: ObservationUpdate,
    message: string,
  ) => Promise<boolean>;
}) {
  const [editingId, setEditingId] = useState<string | null>(null);
  const [valueDraft, setValueDraft] = useState("");
  const [unitDraft, setUnitDraft] = useState("");

  if (!observations.length) return null;

  async function submitCorrection(
    event: FormEvent,
    observation: MetricObservation,
  ) {
    event.preventDefault();
    const trimmed = valueDraft.trim();
    if (!trimmed) return;
    const numeric = Number(trimmed);
    const parsedValue = Number.isFinite(numeric)
      ? { value: numeric }
      : { value: trimmed };
    const saved = await onUpdateObservation(
      observation.id,
      {
        action: "correct",
        value: parsedValue,
        unit: unitDraft.trim() || null,
      },
      `${observation.label} measurement corrected.`,
    );
    if (saved) setEditingId(null);
  }

  return (
    <section
      className="border-line border-t pt-5"
      aria-labelledby="observations-heading"
    >
      <h3 id="observations-heading" className="text-lg">
        Extracted measurements
      </h3>
      <p className="muted mt-1 text-sm">
        Unreviewed values from this report. These are not trusted medical
        memory.
      </p>
      <ul className="mt-3 flex flex-col gap-3">
        {observations.map((observation) => {
          const activeVal = formatValue(
            observation.corrected_value ?? observation.original_value,
          );
          const activeUnit =
            observation.corrected_unit ?? observation.original_unit ?? "";
          const originalVal = formatValue(observation.original_value);
          const refRange = formatValue(observation.reference_range);
          const isEditing = editingId === observation.id;
          const refs = sourceReferences.filter(
            (source) => source.metric_observation_id === observation.id,
          );
          return (
            <li
              key={observation.id}
              className="bg-surface-sunk flex flex-col gap-2 rounded-xl p-3 text-sm"
            >
              <div className="flex flex-wrap items-baseline justify-between gap-2">
                <div>
                  <strong>{observation.label}:</strong> {activeVal}{" "}
                  {activeUnit}
                  {observation.flag ? (
                    <span className="muted ml-2">({observation.flag})</span>
                  ) : null}
                  {observation.corrected_value ? (
                    <span className="muted ml-2">
                      (Extracted: {originalVal}{" "}
                      {observation.original_unit ?? ""})
                    </span>
                  ) : null}
                </div>
                <span className="muted">
                  {qualityLabel(observation.quality_state)}
                </span>
              </div>
              {refRange || observation.observed_on ? (
                <p className="muted text-xs">
                  {refRange ? `Reference: ${refRange}` : ""}
                  {refRange && observation.observed_on ? " · " : ""}
                  {observation.observed_on
                    ? `Observed: ${observation.observed_on}`
                    : ""}
                </p>
              ) : null}
              {observation.exclusion_reason ? (
                <p className="muted text-xs">
                  Exclusion note: {observation.exclusion_reason}
                </p>
              ) : null}
              {refs.map((source) => (
                <blockquote
                  key={source.id}
                  className="muted [overflow-wrap:anywhere]"
                >
                  Page {source.logical_page}: “{source.text_span}”
                </blockquote>
              ))}
              {isEditing ? (
                <form
                  className="flex flex-wrap items-center gap-2 pt-1"
                  onSubmit={(event) => void submitCorrection(event, observation)}
                >
                  <label
                    className="sr-only"
                    htmlFor={`obs-val-${observation.id}`}
                  >
                    Corrected value for {observation.label}
                  </label>
                  <input
                    id={`obs-val-${observation.id}`}
                    className="input w-32"
                    type="text"
                    value={valueDraft}
                    disabled={saving}
                    required
                    onChange={(event) => setValueDraft(event.target.value)}
                  />
                  <label
                    className="sr-only"
                    htmlFor={`obs-unit-${observation.id}`}
                  >
                    Unit for {observation.label}
                  </label>
                  <input
                    id={`obs-unit-${observation.id}`}
                    className="input w-28"
                    type="text"
                    placeholder="Unit"
                    value={unitDraft}
                    disabled={saving}
                    onChange={(event) => setUnitDraft(event.target.value)}
                  />
                  <button className="button" type="submit" disabled={saving}>
                    Save
                  </button>
                  <button
                    className="button button--quiet"
                    type="button"
                    disabled={saving}
                    onClick={() => setEditingId(null)}
                  >
                    Cancel
                  </button>
                </form>
              ) : (
                <div className="flex flex-wrap gap-2 pt-1">
                  <button
                    className="button button--quiet"
                    type="button"
                    aria-label={`Correct ${observation.label}`}
                    disabled={saving}
                    onClick={() => {
                      setEditingId(observation.id);
                      setValueDraft(activeVal);
                      setUnitDraft(activeUnit);
                    }}
                  >
                    Correct
                  </button>
                  {observation.quality_state !== "excluded" ? (
                    <button
                      className="button button--quiet"
                      type="button"
                      aria-label={`Exclude ${observation.label}`}
                      disabled={saving}
                      onClick={() =>
                        void onUpdateObservation(
                          observation.id,
                          { action: "exclude" },
                          `${observation.label} measurement excluded.`,
                        )
                      }
                    >
                      Exclude
                    </button>
                  ) : null}
                </div>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}
