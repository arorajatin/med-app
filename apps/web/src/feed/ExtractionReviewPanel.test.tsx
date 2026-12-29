import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type {
  MemoryCandidate,
  MetadataCandidate,
  MetricObservation,
  SourceReference,
} from "../api/feed";
import { ExtractionReviewPanel } from "./ExtractionReviewPanel";
import { ObservationsPanel } from "./ObservationsPanel";

const META: MetadataCandidate = {
  id: "meta_1",
  record_id: "rec_1",
  attempt_id: "att_1",
  metadata_type: "record_date",
  original_value: { date: "2026-04-02" },
  submitted_value: null,
  confidence: 0.9,
  review_status: "pending",
};

const PRESCRIPTION: MemoryCandidate = {
  id: "mem_rx_1",
  record_id: "rec_1",
  attempt_id: "att_1",
  subtype: "prescription_medication",
  label: "Metformin 500 mg",
  original_value: { medication_name: "Metformin 500 mg" },
  submitted_value: null,
  exact_condition_text: null,
  confidence: 0.85,
  review_status: "pending",
  review_prompt: null,
  default_selected: true,
};

const CONDITION: MemoryCandidate = {
  id: "mem_cond_1",
  record_id: "rec_1",
  attempt_id: "att_1",
  subtype: "documented_condition_candidate",
  label: "Type 2 diabetes",
  original_value: { text: "Type 2 diabetes" },
  submitted_value: null,
  exact_condition_text: "Type 2 diabetes",
  confidence: 0.92,
  review_status: "pending",
  review_prompt: "Condition written in this document — verify before saving",
  default_selected: false,
};

const REFS: SourceReference[] = [
  {
    id: "ref_meta",
    part_id: "part_1",
    patient_evidence_id: null,
    metadata_candidate_id: "meta_1",
    metric_observation_id: null,
    memory_candidate_id: null,
    logical_page: 1,
    native_word_ids: null,
    textract_block_ids: null,
    text_span: "2026-04-02",
    bounding_polygon: [],
  },
  {
    id: "ref_cond",
    part_id: "part_1",
    patient_evidence_id: null,
    metadata_candidate_id: null,
    metric_observation_id: null,
    memory_candidate_id: "mem_cond_1",
    logical_page: 2,
    native_word_ids: null,
    textract_block_ids: null,
    text_span: "Diagnosis: Type 2 diabetes",
    bounding_polygon: [],
  },
  {
    id: "ref_obs",
    part_id: "part_1",
    patient_evidence_id: null,
    metadata_candidate_id: null,
    metric_observation_id: "obs_1",
    memory_candidate_id: null,
    logical_page: 1,
    native_word_ids: null,
    textract_block_ids: null,
    text_span: "Creatinine 1.2 mg/dL",
    bounding_polygon: [],
  },
];

const OBS: MetricObservation = {
  id: "obs_1",
  record_id: "rec_1",
  profile_id: "prof_1",
  attempt_id: "att_1",
  metric_identity: "creatinine",
  label: "Creatinine",
  original_value: { value: 1.2 },
  original_unit: "mg/dL",
  normalized_value: { value: 1.2 },
  normalized_unit: "mg/dL",
  reference_range: null,
  flag: null,
  observed_on: "2026-04-02",
  body_system: "renal",
  confidence: 0.9,
  quality_state: "unreviewed_extracted",
  corrected_value: null,
  corrected_unit: null,
  corrected_at: null,
  excluded_at: null,
  exclusion_reason: null,
  is_active: true,
};

describe("ExtractionReviewPanel", () => {
  it("submits default-checked prescription review and unchecking marks ignore", async () => {
    const onSubmit = vi.fn().mockResolvedValue(true);
    render(
      <ExtractionReviewPanel
        metadataCandidates={[META]}
        memoryCandidates={[PRESCRIPTION]}
        sourceReferences={REFS}
        saving={false}
        onSubmitDecisions={onSubmit}
      />,
    );

    const checkbox = screen.getByRole("checkbox", {
      name: "Metformin 500 mg",
    });
    expect(checkbox).toBeChecked();
    await userEvent.click(checkbox);
    expect(checkbox).not.toBeChecked();

    await userEvent.click(
      screen.getByRole("button", { name: "Submit prescription review" }),
    );
    expect(onSubmit).toHaveBeenCalledWith(
      [
        {
          candidate_type: "memory",
          candidate_id: "mem_rx_1",
          action: "ignore",
        },
      ],
      "Prescription review submitted.",
    );
  });

  it("saves inline prescription edit on Enter without batch-submitting and keeps draft on failure", async () => {
    const onSubmit = vi.fn().mockResolvedValueOnce(false).mockResolvedValueOnce(true);
    render(
      <ExtractionReviewPanel
        metadataCandidates={[]}
        memoryCandidates={[PRESCRIPTION]}
        sourceReferences={REFS}
        saving={false}
        onSubmitDecisions={onSubmit}
      />,
    );

    await userEvent.click(
      screen.getByRole("button", { name: "Edit Metformin 500 mg" }),
    );
    const input = screen.getByLabelText("Edit Metformin 500 mg");
    await userEvent.clear(input);
    await userEvent.type(input, "Metformin 500 mg XR{Enter}");

    expect(onSubmit).toHaveBeenCalledWith(
      [
        {
          candidate_type: "memory",
          candidate_id: "mem_rx_1",
          action: "edit",
          value: { medication_name: "Metformin 500 mg XR" },
        },
      ],
      "Review decision saved.",
    );
    // First save returned false so the edit input stays open with the user's draft.
    expect(screen.getByLabelText("Edit Metformin 500 mg")).toHaveValue(
      "Metformin 500 mg XR",
    );

    await userEvent.click(screen.getByRole("button", { name: "Save edit" }));
    expect(
      screen.queryByRole("textbox", { name: "Edit Metformin 500 mg" }),
    ).not.toBeInTheDocument();
  });

  it("shows documented-condition prompt, source span, and requires explicit confirm/edit/ignore", async () => {
    const onSubmit = vi.fn().mockResolvedValue(true);
    render(
      <ExtractionReviewPanel
        metadataCandidates={[]}
        memoryCandidates={[CONDITION]}
        sourceReferences={REFS}
        saving={false}
        onSubmitDecisions={onSubmit}
      />,
    );

    expect(
      screen.getByText(
        "Condition written in this document — verify before saving",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Page 2: “Diagnosis: Type 2 diabetes”/),
    ).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();

    await userEvent.click(
      screen.getByRole("button", { name: "Confirm condition Type 2 diabetes" }),
    );
    expect(onSubmit).toHaveBeenCalledWith(
      [
        {
          candidate_type: "memory",
          candidate_id: "mem_cond_1",
          action: "confirm",
        },
      ],
      "Condition confirmed and saved to medical memory.",
    );
  });
});

describe("ObservationsPanel", () => {
  it("allows correcting and excluding an extracted observation", async () => {
    const onUpdate = vi.fn().mockResolvedValue(true);
    render(
      <ObservationsPanel
        observations={[OBS]}
        sourceReferences={REFS}
        saving={false}
        onUpdateObservation={onUpdate}
      />,
    );

    await userEvent.click(
      screen.getByRole("button", { name: "Correct Creatinine" }),
    );
    const valueInput = screen.getByLabelText("Corrected value for Creatinine");
    await userEvent.clear(valueInput);
    await userEvent.type(valueInput, "1.15");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onUpdate).toHaveBeenCalledWith(
      "obs_1",
      { action: "correct", value: { value: 1.15 }, unit: "mg/dL" },
      "Creatinine measurement corrected.",
    );

    await userEvent.click(
      screen.getByRole("button", { name: "Exclude Creatinine" }),
    );
    expect(onUpdate).toHaveBeenCalledWith(
      "obs_1",
      { action: "exclude" },
      "Creatinine measurement excluded.",
    );
  });
});
