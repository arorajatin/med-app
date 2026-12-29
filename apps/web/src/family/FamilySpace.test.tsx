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

function renderFamilySpace(onUnauthenticated = vi.fn()) {
  render(<FamilySpace onUnauthenticated={onUnauthenticated} />);
  return onUnauthenticated;
}

describe("FamilySpace", () => {
  it("lists every profile the account manages and marks your own", async () => {
    mockApi({
      "GET /profiles": [SELF_PROFILE, RAVI],
      "GET /integrations/telegram": TELEGRAM_DISABLED,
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
      "POST /profiles": () => {
        created = true;
        return { status: 201, body: RAVI };
      },
    });

    renderFamilySpace();

    await screen.findByText("Asha");
    await userEvent.click(screen.getByRole("button", { name: "Add a family member" }));
    await userEvent.type(screen.getByLabelText("Name"), "Ravi");
    await userEvent.type(screen.getByLabelText("Relationship to you"), "father");
    await userEvent.selectOptions(screen.getByLabelText("Sex (optional)"), "male");
    await userEvent.click(screen.getByRole("button", { name: "Add family member" }));

    expect(await screen.findByText("Ravi")).toBeInTheDocument();
    const call = calls.find((entry) => entry.method === "POST");
    expect(call?.body).toEqual({ display_name: "Ravi", relationship: "father", sex: "male" });
  });

  it("keeps an incomplete family member on the form and sends nothing", async () => {
    const { calls } = mockApi({
      "GET /profiles": [SELF_PROFILE],
      "GET /integrations/telegram": TELEGRAM_DISABLED,
    });

    renderFamilySpace();

    await screen.findByText("Asha");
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
      "POST /profiles": () => ({
        status: 409,
        body: { detail: "This account already has a self profile." },
      }),
    });

    renderFamilySpace();

    await screen.findByText("Asha");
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
    });

    renderFamilySpace();

    expect(
      await screen.findByText("Telegram forwarding is not enabled for this deployment."),
    ).toBeInTheDocument();
  });

  it("generates a Telegram link code and shows the /start instruction", async () => {
    mockApi({
      "GET /profiles": [SELF_PROFILE],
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
    expect(calls.some((entry) => entry.method === "DELETE" && entry.path === "/integrations/telegram")).toBe(true);
  });

  it("offers retry when loading Telegram status fails transiently", async () => {
    let attempts = 0;
    mockApi({
      "GET /profiles": [SELF_PROFILE],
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
});
