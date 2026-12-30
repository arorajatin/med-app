import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SignInScreen } from "./SignInScreen";
import { ChatTab } from "./chat/ChatTab";
import { DriveTab } from "./drive/DriveTab";
import { FamilySpace } from "./family/FamilySpace";
import { ExtractionReviewPanel } from "./feed/ExtractionReviewPanel";
import { FeedTab } from "./feed/FeedTab";
import { ObservationsPanel } from "./feed/ObservationsPanel";
import { ReportDetail } from "./feed/ReportDetail";
import { AppShell } from "./navigation/AppShell";
import { OnboardingWizard } from "./onboarding/OnboardingWizard";
import { mockApi, onboardingState } from "./test/apiMock";
import { UploadTab } from "./upload/UploadTab";
import type { FeedItem } from "./api/feed";

vi.mock("./auth/session", () => ({
  currentAccessToken: async () => "test-token",
  signInWithGoogle: vi.fn().mockResolvedValue(undefined),
}));

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

const PROFILE = {
  id: "prof_1",
  display_name: "Asha Rao",
  relationship: "self",
  sex: "female",
  created_at: "2026-09-01T10:00:00Z",
  updated_at: "2026-09-01T10:00:00Z",
};

const FEED_ITEM: FeedItem = {
  id: "ing_1",
  record_id: "rec_1",
  profile: PROFILE,
  display_filename: "Asha Lab.pdf",
  source_channel: "direct_file",
  source_label: "File upload",
  completed_at: "2026-09-01T10:00:00Z",
  report_date: "2026-09-01",
  assignment_state: "resolved",
  extraction_state: "ready",
  review_state: "pending",
  metadata_review_pending: true,
  attention_required: true,
};

function assertAllControlsLabelled(container: HTMLElement) {
  const controls = container.querySelectorAll<
    HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement
  >("input:not([type='hidden']), select, textarea");
  for (const control of controls) {
    const id = control.getAttribute("id");
    const hasForLabel = id
      ? container.querySelector(`label[for="${CSS.escape(id)}"]`) !== null
      : false;
    const hasWrappingLabel = control.closest("label") !== null;
    const hasAriaLabel = Boolean(
      control.getAttribute("aria-label") ||
        control.getAttribute("aria-labelledby"),
    );
    expect(
      hasForLabel || hasWrappingLabel || hasAriaLabel,
      `Form control <${control.tagName.toLowerCase()} id="${id ?? ""}"> is missing an accessible label`,
    ).toBe(true);
  }
}

describe("Accessibility pass across all V1 screens", () => {
  it("SignInScreen announces redirect errors with role=alert and has an accessible action", () => {
    render(<SignInScreen redirectError="Sign-in was cancelled." />);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Sign-in was cancelled.",
    );
    expect(
      screen.getByRole("button", { name: /Continue with Google/i }),
    ).toBeEnabled();
  });

  it("OnboardingWizard announces loading via role=status and labels self-profile inputs", async () => {
    mockApi({
      "GET /account/onboarding": onboardingState({
        status: "not_started",
        next_step: "self_profile",
        self_profile: null,
        completed_steps: [],
      }),
    });
    const { container } = render(
      <OnboardingWizard
        email="asha@example.com"
        onSignOut={() => {}}
        onUnauthenticated={() => {}}
      />,
    );
    expect(screen.getByRole("status")).toHaveTextContent(/Loading/i);
    expect(await screen.findByRole("heading", { name: /Let’s set up your home/i })).toBeInTheDocument();
    expect(screen.getByRole("main")).toBeInTheDocument();
    assertAllControlsLabelled(container);
  });

  it("AppShell supports ArrowRight, ArrowLeft, Home, and End keyboard tab navigation", async () => {
    mockApi({
      "GET /profiles": [PROFILE],
      "GET /feed?order=upload_date&limit=20": { items: [], next_cursor: null },
      "GET /drive?group_by=month": { groups: [] },
    });
    const user = userEvent.setup();
    render(
      <AppShell
        profile={<div>Profile panel</div>}
        email="asha@example.com"
        onSignOut={() => {}}
        onUnauthenticated={() => {}}
      />,
    );

    const nav = screen.getByRole("navigation", { name: "Main navigation" });
    expect(nav).toBeInTheDocument();
    expect(screen.getByRole("tablist", { name: "MediTrail" })).toBeInTheDocument();

    const feedTab = screen.getByRole("tab", { name: "Feed" });
    const chatTab = screen.getByRole("tab", { name: "Chat" });
    const profileTab = screen.getByRole("tab", { name: "Profile" });

    expect(feedTab).toHaveAttribute("aria-selected", "true");
    feedTab.focus();

    await user.keyboard("{ArrowRight}");
    expect(chatTab).toHaveAttribute("aria-selected", "true");
    expect(chatTab).toHaveFocus();

    await user.keyboard("{End}");
    expect(profileTab).toHaveAttribute("aria-selected", "true");
    expect(profileTab).toHaveFocus();

    await user.keyboard("{Home}");
    expect(feedTab).toHaveAttribute("aria-selected", "true");
    expect(feedTab).toHaveFocus();

    await user.keyboard("{ArrowLeft}");
    expect(profileTab).toHaveAttribute("aria-selected", "true");
    expect(profileTab).toHaveFocus();
  });

  it("FeedTab labels filter controls and announces status", async () => {
    mockApi({
      "GET /profiles": [PROFILE],
      "GET /feed?order=upload_date&limit=20": {
        items: [FEED_ITEM],
        next_cursor: null,
      },
    });
    const { container } = render(
      <FeedTab
        onOpenUpload={() => {}}
        onUnauthenticated={() => {}}
        uploadedId={null}
      />,
    );
    expect(await screen.findByText("Asha Lab.pdf")).toBeInTheDocument();
    expect(screen.getByLabelText("Family view")).toBeInTheDocument();
    expect(screen.getByLabelText("Order by")).toBeInTheDocument();
    expect(screen.getByRole("status")).toBeInTheDocument();
    assertAllControlsLabelled(container);
  });

  it("ReportDetail supports Escape to close rename and delete alertdialog", async () => {
    mockApi({
      "GET /profiles": [PROFILE],
      "GET /ingestions/ing_1/extraction": {
        ingestion: {
          id: "ing_1",
          display_filename: "Asha Lab.pdf",
          source_channel: "direct_file",
          completed_at: "2026-09-01T10:00:00Z",
          assignment_state: "resolved",
          extraction_state: "ready",
          review_state: "reviewed",
          resolved_profile_id: "prof_1",
          provisional_profile_id: "prof_1",
          user_context: null,
        },
        record: {
          id: "rec_1",
          display_filename: "Asha Lab.pdf",
          record_date: "2026-09-01",
        },
        parts: [{ id: "part_1", original_filename: "Asha Lab.pdf" }],
        jobs: [],
        attempts: [],
        patient_evidence: [],
        metadata_candidates: [],
        memory_candidates: [],
        observations: [],
        source_references: [],
      },
    });
    const user = userEvent.setup();
    const { container } = render(
      <ReportDetail
        item={FEED_ITEM}
        onBack={() => {}}
        onUnauthenticated={() => {}}
      />,
    );

    const renameBtn = await screen.findByRole("button", { name: "Rename" });
    await user.click(renameBtn);
    const renameInput = screen.getByLabelText("New report name");
    expect(renameInput).toBeInTheDocument();
    expect(renameInput).toHaveFocus();
    assertAllControlsLabelled(container);
    await user.keyboard("{Escape}");
    expect(screen.queryByLabelText("New report name")).not.toBeInTheDocument();

    const deleteBtn = screen.getByRole("button", { name: "Delete" });
    await user.click(deleteBtn);
    const dialog = screen.getByRole("alertdialog", {
      name: "Confirm report deletion",
    });
    expect(dialog).toBeInTheDocument();
    expect(dialog).toHaveAttribute(
      "aria-describedby",
      "delete-report-confirm-desc",
    );
    expect(screen.getByRole("button", { name: "Cancel" })).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(
      screen.queryByRole("alertdialog", { name: "Confirm report deletion" }),
    ).not.toBeInTheDocument();
  });

  it("ExtractionReviewPanel and ObservationsPanel label every control and edit input", async () => {
    const user = userEvent.setup();
    const { container } = render(
      <>
        <ExtractionReviewPanel
          metadataCandidates={[
            {
              id: "meta_1",
              metadata_type: "record_date",
              original_value: { date: "2026-09-01" },
              submitted_value: null,
              review_status: "pending",
              confidence: 0.95,
            } as never,
          ]}
          memoryCandidates={[
            {
              id: "mem_1",
              subtype: "prescription_medication",
              label: "Metformin",
              original_value: { medication_name: "Metformin", strength: "500 mg" },
              submitted_value: null,
              review_status: "pending",
              default_selected: true,
              exact_condition_text: null,
              review_prompt: null,
            } as never,
            {
              id: "mem_2",
              subtype: "documented_condition_candidate",
              label: "Asthma",
              original_value: { text: "Asthma" },
              submitted_value: null,
              review_status: "pending",
              default_selected: false,
              exact_condition_text: "Asthma",
              review_prompt:
                "Condition written in this document — verify before saving",
            } as never,
          ]}
          sourceReferences={[]}
          saving={false}
          onSubmitDecisions={vi.fn().mockResolvedValue(true)}
        />
        <ObservationsPanel
          observations={[
            {
              id: "obs_1",
              label: "Hemoglobin",
              original_value: { value: 13.2 },
              original_unit: "g/dL",
              corrected_value: null,
              corrected_unit: null,
              reference_range: null,
              flag: null,
              observed_on: "2026-09-01",
              quality_state: "unreviewed",
              exclusion_reason: null,
            } as never,
          ]}
          sourceReferences={[]}
          saving={false}
          onUpdateObservation={vi.fn().mockResolvedValue(true)}
        />
      </>,
    );

    assertAllControlsLabelled(container);
    await user.click(screen.getByRole("button", { name: "Edit Report date" }));
    await user.click(screen.getByRole("button", { name: "Correct Hemoglobin" }));
    assertAllControlsLabelled(container);
  });

  it("UploadTab labels all fields and preserves accessible form structure", async () => {
    mockApi({
      "GET /profiles": [PROFILE],
    });
    const { container } = render(
      <UploadTab active={true} onUnauthenticated={() => {}} />,
    );
    await waitFor(() =>
      expect(screen.getByLabelText("Who is this report for?")).toBeEnabled(),
    );
    expect(screen.getByLabelText(/Report name/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/Anything to add/i)).toBeInTheDocument();
    assertAllControlsLabelled(container);
  });

  it("DriveTab labels family filter, group toggle buttons, and status", async () => {
    mockApi({
      "GET /profiles": [PROFILE],
      "GET /drive?group_by=month": { groups: [] },
    });
    const { container } = render(
      <DriveTab onOpenUpload={() => {}} onUnauthenticated={() => {}} />,
    );
    expect(screen.getByRole("status")).toHaveTextContent(/Loading Drive/i);
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "By month" }),
      ).toHaveAttribute("aria-pressed", "true"),
    );
    expect(screen.getByLabelText("Family view")).toBeInTheDocument();
    assertAllControlsLabelled(container);
  });

  it("ChatTab labels profile select, conversation log, and message composer", async () => {
    mockApi({
      "GET /profiles": [PROFILE],
      "GET /profiles/prof_1/conversations": [
        {
          id: "conv_1",
          profile_id: "prof_1",
          title: "Lab follow-up",
          created_at: "2026-09-01T10:00:00Z",
          updated_at: "2026-09-01T10:00:00Z",
        },
      ],
      "GET /conversations/conv_1": {
        conversation: {
          id: "conv_1",
          profile_id: "prof_1",
          title: "Lab follow-up",
          created_at: "2026-09-01T10:00:00Z",
          updated_at: "2026-09-01T10:00:00Z",
        },
        messages: [],
      },
    });
    const user = userEvent.setup();
    const { container } = render(<ChatTab onUnauthenticated={() => {}} />);

    const select = screen.getByLabelText("Family member");
    await waitFor(() => expect(select).toBeEnabled());
    await user.selectOptions(select, "prof_1");

    const convBtn = await screen.findByRole("button", {
      name: "Lab follow-up",
    });
    await user.click(convBtn);

    expect(
      await screen.findByRole("log", { name: "Conversation messages" }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Ask a question")).toBeInTheDocument();
    assertAllControlsLabelled(container);
  });

  it("FamilySpace announces loading and labels family member and ABHA forms", async () => {
    mockApi({
      "GET /profiles": [PROFILE],
      "GET /integrations/telegram": { linked: false, linked_at: null },
      "GET /profiles/prof_1/abha": {
        linked: false,
        abha_address: null,
        linked_at: null,
        environment: "sandbox",
        latest_consent: null,
        latest_sync: null,
      },
    });
    const user = userEvent.setup();
    const { container } = render(<FamilySpace onUnauthenticated={() => {}} />);

    expect((await screen.findAllByText("Asha Rao")).length).toBeGreaterThan(0);
    await user.click(
      screen.getByRole("button", { name: /Add a family member/i }),
    );
    expect(
      screen.getByRole("form", { name: "Add a family member" }),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(
        screen.getByLabelText("ABHA address for Asha Rao"),
      ).toBeInTheDocument(),
    );
    assertAllControlsLabelled(container);
  });
});
