import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockApi, SELF_PROFILE } from "../test/apiMock";
import { ChatTab } from "./ChatTab";

const CONVERSATION = {
  id: "conv_1",
  profile_id: SELF_PROFILE.id,
  title: "Asthma follow-up",
  status: "active",
  created_at: "2026-07-01T10:00:00Z",
  updated_at: "2026-07-01T10:05:00Z",
};

const DETAIL_WITH_CITATIONS = {
  conversation: CONVERSATION,
  profile: SELF_PROFILE,
  messages: [
    {
      id: "msg_user_1",
      conversation_id: CONVERSATION.id,
      role: "user" as const,
      content: "What does my record say about Asthma?",
      status: "completed" as const,
      provider_name: null,
      model_id: null,
      failure_code: null,
      created_at: "2026-07-01T10:01:00Z",
      personal_citations: [],
      external_citations: [],
    },
    {
      id: "msg_asst_1",
      conversation_id: CONVERSATION.id,
      role: "assistant" as const,
      content: "From reviewed records: Asthma is documented.",
      status: "completed" as const,
      provider_name: "local",
      model_id: "local-deterministic-v1",
      failure_code: null,
      created_at: "2026-07-01T10:01:05Z",
      personal_citations: [
        {
          id: "pc_1",
          memory_fact_id: "fact_1",
          source_record_id: "rec_1",
          source_reference_id: "ref_1",
          label: "Asthma — clinic-note.pdf",
          excerpt: "Diagnosis: Asthma",
          is_tombstoned: false,
          source_available: true,
        },
        {
          id: "pc_2",
          memory_fact_id: "fact_deleted",
          source_record_id: null,
          source_reference_id: null,
          label: "Source report is no longer available",
          excerpt: null,
          is_tombstoned: true,
          source_available: false,
        },
      ],
      external_citations: [
        {
          id: "ec_1",
          title: "WHO Asthma Fact Sheet",
          url: "https://www.who.int/news-room/fact-sheets/detail/asthma",
          publisher: "WHO",
          snippet: "Asthma is a chronic lung condition.",
          fetched_at: "2026-07-01T10:01:04Z",
        },
      ],
    },
  ],
};

afterEach(() => {
  vi.restoreAllMocks();
});

describe("ChatTab", () => {
  it("requires explicit profile selection before showing conversations", async () => {
    mockApi({
      "GET /profiles": [SELF_PROFILE],
    });

    render(<ChatTab onUnauthenticated={vi.fn()} />);

    expect(
      await screen.findByText("Choose a family member first"),
    ).toBeInTheDocument();
    const select = screen.getByLabelText("Family member") as HTMLSelectElement;
    expect(select.value).toBe("");
  });

  it("opens retained history with separated personal, tombstoned, and external citations", async () => {
    mockApi({
      "GET /profiles": [SELF_PROFILE],
      [`GET /profiles/${SELF_PROFILE.id}/conversations`]: [CONVERSATION],
      [`GET /conversations/${CONVERSATION.id}`]: DETAIL_WITH_CITATIONS,
    });

    render(<ChatTab onUnauthenticated={vi.fn()} />);

    await waitFor(() =>
      expect(
        screen.getByRole("option", { name: /Asha/i }),
      ).toBeInTheDocument(),
    );
    await userEvent.selectOptions(
      screen.getByLabelText("Family member"),
      SELF_PROFILE.id,
    );

    const convButton = await screen.findByRole("button", {
      name: "Asthma follow-up",
    });
    await userEvent.click(convButton);

    expect(
      await screen.findByText("From reviewed records"),
    ).toBeInTheDocument();
    expect(screen.getByText("Asthma — clinic-note.pdf")).toBeInTheDocument();
    expect(
      screen.getByText("Source report is no longer available"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("From external medical references"),
    ).toBeInTheDocument();
    const link = screen.getByRole("link", { name: "WHO Asthma Fact Sheet" });
    expect(link).toHaveAttribute(
      "href",
      "https://www.who.int/news-room/fact-sheets/detail/asthma",
    );
  });

  it("starts a new conversation, shows failed assistant state, and retries safely", async () => {
    const newConv = {
      ...CONVERSATION,
      id: "conv_new",
      title: "New conversation",
    };
    const failedAssistant = {
      id: "msg_fail_1",
      conversation_id: newConv.id,
      role: "assistant" as const,
      content: "",
      status: "failed" as const,
      provider_name: "local",
      model_id: "local-deterministic-v1",
      failure_code: "generation_failed",
      created_at: "2026-07-01T11:00:05Z",
      personal_citations: [],
      external_citations: [],
    };
    const recoveredAssistant = {
      ...failedAssistant,
      content: "Recovered grounded answer.",
      status: "completed" as const,
      failure_code: null,
    };

    mockApi({
      "GET /profiles": [SELF_PROFILE],
      [`GET /profiles/${SELF_PROFILE.id}/conversations`]: [],
      [`POST /profiles/${SELF_PROFILE.id}/conversations`]: newConv,
      [`GET /conversations/${newConv.id}`]: {
        conversation: newConv,
        profile: SELF_PROFILE,
        messages: [],
      },
      [`POST /conversations/${newConv.id}/messages`]: {
        conversation: { ...newConv, title: "Any medications?" },
        user_message: {
          id: "msg_u_1",
          conversation_id: newConv.id,
          role: "user",
          content: "Any medications?",
          status: "completed",
          provider_name: null,
          model_id: null,
          failure_code: null,
          created_at: "2026-07-01T11:00:00Z",
          personal_citations: [],
          external_citations: [],
        },
        assistant_message: failedAssistant,
      },
      [`POST /conversations/${newConv.id}/messages/${failedAssistant.id}/retry`]:
        recoveredAssistant,
    });

    render(<ChatTab onUnauthenticated={vi.fn()} />);

    await waitFor(() =>
      expect(
        screen.getByRole("option", { name: /Asha/i }),
      ).toBeInTheDocument(),
    );
    await userEvent.selectOptions(
      screen.getByLabelText("Family member"),
      SELF_PROFILE.id,
    );

    await userEvent.click(
      await screen.findByRole("button", { name: "New conversation" }),
    );
    const input = await screen.findByLabelText("Ask a question");
    await userEvent.type(input, "Any medications?");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));

    expect(
      await screen.findByText(/Could not complete this answer/i),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));

    expect(
      await screen.findByText("Recovered grounded answer."),
    ).toBeInTheDocument();
  });

  it("clears draft and ignores stale in-flight send responses after switching profiles", async () => {
    const OTHER_PROFILE = {
      ...SELF_PROFILE,
      id: "profile_2",
      display_name: "Ravi",
      relationship: "spouse",
    };
    const ashaConv = { ...CONVERSATION, id: "conv_asha", title: "Asha chat" };
    const raviConv = {
      ...CONVERSATION,
      id: "conv_ravi",
      profile_id: OTHER_PROFILE.id,
      title: "Ravi chat",
    };

    let resolveSend!: (value: unknown) => void;
    const pendingSend = new Promise((resolve) => {
      resolveSend = resolve;
    });

    mockApi({
      "GET /profiles": [SELF_PROFILE, OTHER_PROFILE],
      [`GET /profiles/${SELF_PROFILE.id}/conversations`]: [ashaConv],
      [`GET /conversations/${ashaConv.id}`]: {
        conversation: ashaConv,
        profile: SELF_PROFILE,
        messages: [],
      },
      [`POST /conversations/${ashaConv.id}/messages`]: () => pendingSend,
      [`GET /profiles/${OTHER_PROFILE.id}/conversations`]: [raviConv],
      [`GET /conversations/${raviConv.id}`]: {
        conversation: raviConv,
        profile: OTHER_PROFILE,
        messages: [],
      },
    });

    render(<ChatTab onUnauthenticated={vi.fn()} />);

    await waitFor(() =>
      expect(
        screen.getByRole("option", { name: /Asha/i }),
      ).toBeInTheDocument(),
    );
    await userEvent.selectOptions(
      screen.getByLabelText("Family member"),
      SELF_PROFILE.id,
    );
    await userEvent.click(
      await screen.findByRole("button", { name: "Asha chat" }),
    );
    const input = await screen.findByLabelText("Ask a question");
    await userEvent.type(input, "Asha private question");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));

    // Switch to Ravi while Asha's send is still in flight
    await userEvent.selectOptions(
      screen.getByLabelText("Family member"),
      OTHER_PROFILE.id,
    );
    await userEvent.click(
      await screen.findByRole("button", { name: "Ravi chat" }),
    );
    const raviInput = (await screen.findByLabelText(
      "Ask a question",
    )) as HTMLTextAreaElement;
    expect(raviInput.value).toBe("");

    // Resolve Asha's stale response -> must not leak into Ravi's thread
    resolveSend({
      conversation: ashaConv,
      user_message: {
        id: "msg_asha_u",
        conversation_id: ashaConv.id,
        role: "user",
        content: "Asha private question",
        status: "completed",
        provider_name: null,
        model_id: null,
        failure_code: null,
        created_at: "2026-07-01T12:00:00Z",
        personal_citations: [],
        external_citations: [],
      },
      assistant_message: {
        id: "msg_asha_a",
        conversation_id: ashaConv.id,
        role: "assistant",
        content: "Asha secret clinical reply",
        status: "completed",
        provider_name: "local",
        model_id: "local-deterministic-v1",
        failure_code: null,
        created_at: "2026-07-01T12:00:01Z",
        personal_citations: [],
        external_citations: [],
      },
    });

    await waitFor(() =>
      expect(
        screen.queryByText("Asha secret clinical reply"),
      ).not.toBeInTheDocument(),
    );
  });
});
