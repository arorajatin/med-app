import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockApi, SELF_PROFILE } from "../test/apiMock";
import { DriveTab } from "./DriveTab";

const FATHER = {
  ...SELF_PROFILE,
  id: "father_1",
  display_name: "Ravi",
  relationship: "father",
};

const DRIVE_MONTH = {
  group_by: "month" as const,
  profile_id: null,
  groups: [
    {
      key: "2026-04",
      label: "April 2026",
      items: [
        {
          ingestion_id: "ing_1",
          record_id: "rec_1",
          profile: SELF_PROFILE,
          display_filename: "April CBC.pdf",
          source_channel: "direct_file",
          source_label: "File upload",
          completed_at: "2026-04-02T10:00:00Z",
          report_date: "2026-04-02",
          record_type: "lab_report",
          issuer_name: "City Diagnostics",
        },
      ],
    },
  ],
};

const DRIVE_CONDITION = {
  group_by: "condition" as const,
  profile_id: null,
  groups: [
    {
      key: "condition:diabetes",
      label: "Diabetes",
      items: DRIVE_MONTH.groups[0]!.items,
    },
  ],
};

const DRIVE_FATHER_CONDITION = {
  group_by: "condition" as const,
  profile_id: FATHER.id,
  groups: [],
};

afterEach(() => {
  vi.restoreAllMocks();
});

describe("DriveTab", () => {
  it("defaults to All Family by month and preserves grouping when switching family member", async () => {
    mockApi({
      "GET /profiles": [SELF_PROFILE, FATHER],
      "GET /drive?group_by=month": DRIVE_MONTH,
      "GET /drive?group_by=condition": DRIVE_CONDITION,
      [`GET /drive?group_by=condition&profile_id=${FATHER.id}`]:
        DRIVE_FATHER_CONDITION,
    });

    render(<DriveTab onOpenUpload={vi.fn()} onUnauthenticated={vi.fn()} />);

    expect(await screen.findByText("April 2026")).toBeInTheDocument();
    expect(screen.getByText("April CBC.pdf")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "By condition" }));
    expect(await screen.findByText("Diabetes")).toBeInTheDocument();

    await userEvent.selectOptions(
      screen.getByLabelText("Family view"),
      FATHER.id,
    );
    await waitFor(() =>
      expect(
        screen.getByText(/No assigned reports in this view yet/),
      ).toBeInTheDocument(),
    );
  });

  it("supports Google Drive folder drill-down, breadcrumb back, grid/list toggle, and search", async () => {
    mockApi({
      "GET /profiles": [SELF_PROFILE, FATHER],
      "GET /drive?group_by=month": DRIVE_MONTH,
    });

    render(<DriveTab onOpenUpload={vi.fn()} onUnauthenticated={vi.fn()} />);

    // Click into the April 2026 folder tile
    await userEvent.click(
      await screen.findByRole("button", { name: "April 2026" }),
    );
    expect(screen.getByText("Files in April 2026")).toBeInTheDocument();

    // Switch to Grid view and back to List view
    await userEvent.click(screen.getByRole("button", { name: "Grid view" }));
    expect(screen.getByRole("button", { name: "Grid view" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByText("April CBC.pdf")).toBeInTheDocument();

    // Filter with search box
    await userEvent.type(screen.getByLabelText("Search in Drive"), "nonexistent");
    expect(screen.getByText(/No reports match/)).toBeInTheDocument();

    // Click breadcrumb root to return to Folders
    await userEvent.clear(screen.getByLabelText("Search in Drive"));
    await userEvent.click(
      screen.getByRole("button", { name: "My Family Drive" }),
    );
    expect(screen.getByText("Folders")).toBeInTheDocument();
  });

  it("opens a report from Drive, renames it, and deletes it after confirmation", async () => {
    const extractionPayload = {
      ingestion: {
        id: "ing_1",
        provisional_profile_id: SELF_PROFILE.id,
        resolved_profile_id: SELF_PROFILE.id,
        source_channel: "direct_file",
        user_context: null,
        display_filename: "April CBC.pdf",
        upload_state: "complete",
        assignment_state: "resolved",
        extraction_state: "ready",
        review_state: "reviewed",
        completed_at: "2026-04-02T10:00:00Z",
        resolved_at: "2026-04-02T10:01:00Z",
        created_at: "2026-04-02T10:00:00Z",
        updated_at: "2026-04-02T10:01:00Z",
      },
      parts: [
        {
          id: "part_1",
          ingestion_id: "ing_1",
          ordinal: 0,
          original_filename: "cbc.pdf",
          detected_mime_type: "application/pdf",
          size_bytes: 1200,
          received_at: "2026-04-02T10:00:00Z",
        },
      ],
      record: {
        id: "rec_1",
        profile_id: SELF_PROFILE.id,
        ingestion_id: "ing_1",
        display_filename: "April CBC.pdf",
        record_type: "lab_report",
        record_date: "2026-04-02",
        issuer_name: "City Diagnostics",
        created_at: "2026-04-02T10:01:00Z",
        updated_at: "2026-04-02T10:01:00Z",
      },
      jobs: [],
      attempts: [],
      patient_evidence: [],
      metadata_candidates: [],
      observations: [],
      memory_candidates: [],
      source_references: [],
      assignment_history: [],
    };
    let deleted = false;
    mockApi({
      "GET /profiles": [SELF_PROFILE],
      "GET /drive?group_by=month": () => ({
        body: deleted
          ? { group_by: "month", profile_id: null, groups: [] }
          : DRIVE_MONTH,
      }),
      "GET /ingestions/ing_1/extraction": extractionPayload,
      "PATCH /ingestions/ing_1/rename": {
        ...extractionPayload.ingestion,
        display_filename: "Renamed CBC",
      },
      "DELETE /ingestions/ing_1": () => {
        deleted = true;
        return {
          body: {
            ingestion_id: "ing_1",
            tombstoned_at: "2026-04-03T00:00:00Z",
            purged_objects: 1,
          },
        };
      },
    });

    render(<DriveTab onOpenUpload={vi.fn()} onUnauthenticated={vi.fn()} />);
    await userEvent.click(await screen.findByText("April CBC.pdf"));

    await userEvent.click(
      await screen.findByRole("button", { name: "Rename" }),
    );
    const input = screen.getByLabelText("New report name");
    await userEvent.clear(input);
    await userEvent.type(input, "Renamed CBC");
    await userEvent.click(screen.getByRole("button", { name: "Save name" }));
    expect(await screen.findByText("Report renamed.")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Delete" }));
    await userEvent.click(
      screen.getByRole("button", { name: "Confirm delete" }),
    );
    expect(
      await screen.findByText(/No assigned reports in this view yet/),
    ).toBeInTheDocument();
  });
});
