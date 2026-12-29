import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FamilySpace } from "./FamilySpace";
import { SELF_PROFILE, mockApi } from "../test/apiMock";

afterEach(() => {
  vi.unstubAllGlobals();
});

const RAVI = {
  id: "profile_2",
  display_name: "Ravi",
  relationship: "father",
  sex: "male",
  created_at: "2026-07-02T00:00:00Z",
  updated_at: "2026-07-02T00:00:00Z",
};

const TELEGRAM_DISABLED = () => ({
  status: 503,
  body: { detail: "Telegram ingestion is not enabled." },
});

const ABHA_DISABLED = () => ({
  status: 503,
  body: { detail: "ABHA integration is not enabled." },
});

function renderFamilySpace(onUnauthenticated = vi.fn()) {
  render(<FamilySpace onUnauthenticated={onUnauthenticated} />);
  return onUnauthenticated;
}

describe("FamilySpace", () => {
  it("lists every profile the account manages and marks your own", async () => {
    mockApi({
      "GET /profiles": [SELF_PROFILE, RAVI],
      "GET /integrations/telegram": TELEGRAM_DISABLED,
      [`GET /profiles/${SELF_PROFILE.id}/abha`]: ABHA_DISABLED,
      [`GET /profiles/${RAVI.id}/abha`]: ABHA_DISABLED,
    });

    renderFamilySpace();

    const entries = await screen.findAllByRole("listitem");
    expect(within(entries[0]!).getByText("Asha")).toBeInTheDocument();
    expect(within(entries[0]!).getByText("You")).toBeInTheDocument();
    expect(within(entries[1]!).getByText("Ravi")).toBeInTheDocument();
    expect(within(entries[1]!).getByText(/father/)).toBeInTheDocument();
  });

  it("adds a family member and re-reads the list from the service", async () => {
    let created = false;
    const { calls } = mockApi({
      "GET /profiles": () => ({ body: created ? [SELF_PROFILE, RAVI] : [SELF_PROFILE] }),
      "GET /integrations/telegram": TELEGRAM_DISABLED,
      [`GET /profiles/${SELF_PROFILE.id}/abha`]: ABHA_DISABLED,
      [`GET /profiles/${RAVI.id}/abha`]: ABHA_DISABLED,
      "POST /profiles": () => {
        created = true;
        return { status: 201, body: RAVI };
      },
    });

    renderFamilySpace();

    await screen.findByRole("list", { name: "Family profiles" });
    await userEvent.click(screen.getByRole("button", { name: "Add a family member" }));
    await userEvent.type(screen.getByLabelText("Name"), "Ravi");
    await userEvent.type(screen.getByLabelText("Relationship to you"), "father");
    await userEvent.selectOptions(screen.getByLabelText("Sex (optional)"), "male");
    await userEvent.click(screen.getByRole("button", { name: "Add family member" }));

    const list = await screen.findByRole("list", { name: "Family profiles" });
    expect(await within(list).findByText("Ravi")).toBeInTheDocument();
    const call = calls.find((entry) => entry.method === "POST");
    expect(call?.body).toEqual({ display_name: "Ravi", relationship: "father", sex: "male" });
  });

  it("keeps an incomplete family member on the form and sends nothing", async () => {
    const { calls } = mockApi({
      "GET /profiles": [SELF_PROFILE],
      "GET /integrations/telegram": TELEGRAM_DISABLED,
      [`GET /profiles/${SELF_PROFILE.id}/abha`]: ABHA_DISABLED,
    });

    renderFamilySpace();

    await screen.findByRole("list", { name: "Family profiles" });
    await userEvent.click(screen.getByRole("button", { name: "Add a family member" }));
    await userEvent.type(screen.getByLabelText("Name"), "Ravi");
    await userEvent.click(screen.getByRole("button", { name: "Add family member" }));

    expect(
      await screen.findByText("Say how this person relates to you, for example mother."),
    ).toBeInTheDocument();
    expect(calls.some((entry) => entry.method === "POST")).toBe(false);
  });

  it("shows the service's own refusal, such as a second self profile", async () => {
    mockApi({
      "GET /profiles": [SELF_PROFILE],
      "GET /integrations/telegram": TELEGRAM_DISABLED,
      [`GET /profiles/${SELF_PROFILE.id}/abha`]: ABHA_DISABLED,
      "POST /profiles": () => ({
        status: 409,
        body: { detail: "This account already has a self profile." },
      }),
    });

    renderFamilySpace();

    await screen.findByRole("list", { name: "Family profiles" });
    await userEvent.click(screen.getByRole("button", { name: "Add a family member" }));
    await userEvent.type(screen.getByLabelText("Name"), "Someone");
    await userEvent.type(screen.getByLabelText("Relationship to you"), "self");
    await userEvent.click(screen.getByRole("button", { name: "Add family member" }));

    expect(
      await screen.findByText("This account already has a self profile."),
    ).toBeInTheDocument();
  });

  it("signs out when the session is no longer valid", async () => {
    mockApi({
      "GET /profiles": () => ({ status: 401, body: { detail: "Your session has ended." } }),
      "GET /integrations/telegram": () => ({
        status: 401,
        body: { detail: "Your session has ended." },
      }),
    });

    const onUnauthenticated = renderFamilySpace();

    await waitFor(() => expect(onUnauthenticated).toHaveBeenCalled());
  });

  it("handles disabled Telegram integration cleanly", async () => {
    mockApi({
      "GET /profiles": [SELF_PROFILE],
      "GET /integrations/telegram": TELEGRAM_DISABLED,
      [`GET /profiles/${SELF_PROFILE.id}/abha`]: ABHA_DISABLED,
    });

    renderFamilySpace();

    expect(
      await screen.findByText("Telegram forwarding is not enabled for this deployment."),
    ).toBeInTheDocument();
  });

  it("generates a Telegram link code and shows the /start instruction", async () => {
    mockApi({
      "GET /profiles": [SELF_PROFILE],
      [`GET /profiles/${SELF_PROFILE.id}/abha`]: ABHA_DISABLED,
      "GET /integrations/telegram": {
        enabled: true,
        linked: false,
        linked_at: null,
        bot_username: "medvault_bot",
      },
      "POST /integrations/telegram/link-code": () => ({
        status: 201,
        body: {
          code: "abc123def456",
          expires_at: "2026-07-02T00:10:00Z",
          bot_username: "medvault_bot",
          command: "/start abc123def456",
        },
      }),
    });

    renderFamilySpace();

    await userEvent.click(await screen.findByRole("button", { name: "Generate link code" }));

    expect(await screen.findByText("/start abc123def456")).toBeInTheDocument();
    expect(screen.getByText(/@medvault_bot/)).toBeInTheDocument();
  });

  it("shows linked Telegram status and unlinks on request", async () => {
    let linked = true;
    const { calls } = mockApi({
      "GET /profiles": [SELF_PROFILE],
      [`GET /profiles/${SELF_PROFILE.id}/abha`]: ABHA_DISABLED,
      "GET /integrations/telegram": () => ({
        body: {
          enabled: true,
          linked,
          linked_at: linked ? "2026-07-02T00:00:00Z" : null,
          bot_username: "medvault_bot",
        },
      }),
      "DELETE /integrations/telegram": () => {
        linked = false;
        return {
          body: {
            unlinked: true,
            revoked_at: "2026-07-02T01:00:00Z",
          },
        };
      },
    });

    renderFamilySpace();

    expect(await screen.findByText(/Telegram is linked/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Unlink Telegram" }));

    expect(await screen.findByRole("button", { name: "Generate link code" })).toBeInTheDocument();
    expect(
      calls.some((entry) => entry.method === "DELETE" && entry.path === "/integrations/telegram"),
    ).toBe(true);
  });

  it("offers retry when loading Telegram status fails transiently", async () => {
    let attempts = 0;
    mockApi({
      "GET /profiles": [SELF_PROFILE],
      [`GET /profiles/${SELF_PROFILE.id}/abha`]: ABHA_DISABLED,
      "GET /integrations/telegram": () => {
        attempts += 1;
        if (attempts === 1) {
          return { status: 500, body: { detail: "Temporary error." } };
        }
        return {
          body: {
            enabled: true,
            linked: false,
            linked_at: null,
            bot_username: "@medvault_bot",
          },
        };
      },
    });

    renderFamilySpace();

    expect(await screen.findByText("Temporary error.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("button", { name: "Generate link code" })).toBeInTheDocument();
  });

  it("handles disabled ABHA integration cleanly", async () => {
    mockApi({
      "GET /profiles": [SELF_PROFILE],
      "GET /integrations/telegram": TELEGRAM_DISABLED,
      [`GET /profiles/${SELF_PROFILE.id}/abha`]: ABHA_DISABLED,
    });

    renderFamilySpace();

    expect(
      await screen.findByText("ABHA sync is not enabled for this deployment."),
    ).toBeInTheDocument();
  });

  it("links ABHA, triggers consent sync, displays status, and unlinks cleanly", async () => {
    let linked = false;
    let synced = false;
    const { calls } = mockApi({
      "GET /profiles": [SELF_PROFILE],
      "GET /integrations/telegram": TELEGRAM_DISABLED,
      [`GET /profiles/${SELF_PROFILE.id}/abha`]: () => ({
        body: {
          enabled: true,
          environment: "sandbox",
          linked,
          abha_address: linked ? "asha@abdm" : null,
          abha_number_last4: linked ? "4321" : null,
          linked_at: linked ? "2026-07-02T00:00:00Z" : null,
          latest_consent: synced
            ? {
                id: "consent_1",
                abdm_request_id: "req_1",
                consent_request_id: "cr_1",
                consent_artefact_id: null,
                status: "requested",
                hi_types: ["DiagnosticReport"],
                date_from: "2021-07-02T00:00:00Z",
                date_to: "2026-07-02T00:00:00Z",
                expires_at: "2026-07-03T00:00:00Z",
                granted_at: null,
                revoked_at: null,
                created_at: "2026-07-02T00:00:00Z",
              }
            : null,
          latest_sync: synced
            ? {
                id: "sync_1",
                consent_request_id: "consent_1",
                transaction_id: null,
                status: "pending_consent",
                imported_count: 0,
                deduplicated_count: 0,
                failed_count: 0,
                failure_code: null,
                started_at: "2026-07-02T00:00:00Z",
                finished_at: null,
              }
            : null,
        },
      }),
      [`PUT /profiles/${SELF_PROFILE.id}/abha`]: () => {
        linked = true;
        return {
          body: {
            enabled: true,
            environment: "sandbox",
            linked: true,
            abha_address: "asha@abdm",
            abha_number_last4: "4321",
            linked_at: "2026-07-02T00:00:00Z",
            latest_consent: null,
            latest_sync: null,
          },
        };
      },
      [`POST /profiles/${SELF_PROFILE.id}/abha/sync`]: () => {
        synced = true;
        return {
          status: 201,
          body: {
            consent: {
              id: "consent_1",
              abdm_request_id: "req_1",
              consent_request_id: "cr_1",
              consent_artefact_id: null,
              status: "requested",
              hi_types: ["DiagnosticReport"],
              date_from: "2021-07-02T00:00:00Z",
              date_to: "2026-07-02T00:00:00Z",
              expires_at: "2026-07-03T00:00:00Z",
              granted_at: null,
              revoked_at: null,
              created_at: "2026-07-02T00:00:00Z",
            },
            sync_run: {
              id: "sync_1",
              consent_request_id: "consent_1",
              transaction_id: null,
              status: "pending_consent",
              imported_count: 0,
              deduplicated_count: 0,
              failed_count: 0,
              failure_code: null,
              started_at: "2026-07-02T00:00:00Z",
              finished_at: null,
            },
          },
        };
      },
      [`DELETE /profiles/${SELF_PROFILE.id}/abha`]: () => {
        linked = false;
        return {
          body: {
            unlinked: true,
            revoked_at: "2026-07-02T02:00:00Z",
          },
        };
      },
    });

    renderFamilySpace();

    await userEvent.type(await screen.findByLabelText("ABHA address for Asha"), "asha@abdm");
    await userEvent.click(screen.getByRole("button", { name: "Link ABHA for Asha" }));

    expect(await screen.findByText("asha@abdm")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Sync ABHA records for Asha" }));
    expect(await screen.findByText(/Consent: Consent requested/)).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Unlink ABHA for Asha" }));
    expect(await screen.findByLabelText("ABHA address for Asha")).toBeInTheDocument();
    expect(
      calls.some(
        (entry) => entry.method === "DELETE" && entry.path === `/profiles/${SELF_PROFILE.id}/abha`,
      ),
    ).toBe(true);
  });

  it("offers retry when loading ABHA status fails transiently", async () => {
    let attempts = 0;
    mockApi({
      "GET /profiles": [SELF_PROFILE],
      "GET /integrations/telegram": TELEGRAM_DISABLED,
      [`GET /profiles/${SELF_PROFILE.id}/abha`]: () => {
        attempts += 1;
        if (attempts === 1) {
          return { status: 500, body: { detail: "ABHA gateway timeout." } };
        }
        return {
          body: {
            enabled: true,
            environment: "sandbox",
            linked: false,
            abha_address: null,
            abha_number_last4: null,
            linked_at: null,
            latest_consent: null,
            latest_sync: null,
          },
        };
      },
    });

    renderFamilySpace();

    expect(await screen.findByText("ABHA gateway timeout.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry ABHA status for Asha" }));
    expect(await screen.findByLabelText("ABHA address for Asha")).toBeInTheDocument();
  });
});
