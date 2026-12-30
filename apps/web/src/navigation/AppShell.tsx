import {
  useEffect,
  useRef,
  useState,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import { AccountMenu } from "../components/AccountMenu";
import { Wordmark } from "../components/BrandMark";
import { ChatTab } from "../chat/ChatTab";
import { DriveTab } from "../drive/DriveTab";
import { FeedTab } from "../feed/FeedTab";
import { HealthMapTab } from "../trends/HealthMapTab";
import { UploadTab } from "../upload/UploadTab";

const TABS = ["Feed", "Chat", "Upload", "Drive", "Health Map", "Profile"] as const;
type Tab = (typeof TABS)[number];

function tabSlug(tab: Tab): string {
  return tab.toLowerCase().replace(/\s+/g, "-");
}

/** What each area is called once you are inside it, rather than on its tab. */
const SECTIONS: Record<Tab, { title: string; lead: string }> = {
  Feed: {
    title: "Family feed",
    lead: "What has arrived recently, across everyone you look after.",
  },
  Chat: {
    title: "Ask MediTrail",
    lead: "Questions about a person’s records, answered from their own reports.",
  },
  Upload: {
    title: "Add a report",
    lead: "Keep a lab result or prescription safe the moment it reaches you.",
  },
  Drive: {
    title: "Family drive",
    lead: "Every report you have kept, filed under the person it belongs to.",
  },
  "Health Map": {
    title: "Health map",
    lead: "Explore lab trends by family member and body system, linked to every source report.",
  },
  Profile: {
    title: "Your household",
    lead: "Your own health summary and the family profiles you manage.",
  },
};

export function AppShell({
  profile,
  email,
  onSignOut,
  onUnauthenticated,
}: {
  profile: ReactNode;
  email: string | null;
  onSignOut: () => void;
  onUnauthenticated: () => void;
}) {
  const [active, setActive] = useState<Tab>("Feed");
  const [uploadedId, setUploadedId] = useState<string | null>(null);
  const tabs = useRef<(HTMLButtonElement | null)[]>([]);

  useEffect(() => {
    tabs.current[0]?.focus();
  }, []);

  function navigate(event: KeyboardEvent, index: number) {
    let next: number;
    if (event.key === "ArrowRight") next = (index + 1) % TABS.length;
    else if (event.key === "ArrowLeft")
      next = (index + TABS.length - 1) % TABS.length;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = TABS.length - 1;
    else return;
    event.preventDefault();
    const tab = TABS[next];
    if (!tab) return;
    setUploadedId(null);
    setActive(tab);
    tabs.current[next]?.focus();
  }

  function openUpload() {
    setUploadedId(null);
    setActive("Upload");
    tabs.current[2]?.focus();
  }

  function openUploadedReport(ingestionId: string) {
    setUploadedId(ingestionId);
    setActive("Feed");
    tabs.current[0]?.focus();
  }

  const section = SECTIONS[active];

  return (
    <div className="bg-canvas min-h-dvh lg:grid lg:grid-cols-[16.5rem_1fr]">
      {/*
        One navigation element for both form factors: a bottom bar within thumb
        reach on a phone, and a resting sidebar once there is room for it.
      */}
      <nav
        aria-label="Main navigation"
        className="border-line bg-surface/95 fixed inset-x-0 bottom-0 z-20 border-t px-2 pt-2 pb-[max(0.5rem,env(safe-area-inset-bottom))] backdrop-blur-md lg:sticky lg:inset-x-auto lg:top-0 lg:bottom-auto lg:flex lg:h-dvh lg:flex-col lg:border-t-0 lg:border-r lg:px-4 lg:py-7 lg:backdrop-blur-none"
      >
        <div className="hidden lg:mb-9 lg:block lg:px-2">
          <Wordmark />
        </div>
        <div
          role="tablist"
          aria-label="MediTrail"
          className="grid grid-cols-6 gap-1 lg:flex lg:flex-col lg:gap-1"
        >
          {TABS.map((tab, index) => {
            const slug = tabSlug(tab);
            return (
              <button
                key={tab}
                ref={(element) => {
                  tabs.current[index] = element;
                }}
                id={`tab-${slug}`}
                type="button"
                role="tab"
                aria-selected={active === tab}
                aria-controls={`panel-${slug}`}
                tabIndex={active === tab ? 0 : -1}
                className="text-ink-soft aria-selected:bg-sage-soft aria-selected:text-sage flex cursor-pointer flex-col items-center gap-1 rounded-2xl px-1 py-1.5 text-[0.72rem] font-medium transition-colors hover:text-ink aria-selected:font-semibold lg:flex-row lg:gap-3 lg:rounded-full lg:px-3 lg:py-2 lg:text-[0.95rem]"
                onClick={() => {
                  setUploadedId(null);
                  setActive(tab);
                }}
                onKeyDown={(event) => navigate(event, index)}
              >
                <span
                  className={`flex h-8 w-8 flex-none items-center justify-center rounded-full transition-colors ${
                    tab === "Upload"
                      ? "bg-sage text-on-sage shadow-soft"
                      : "bg-transparent"
                  }`}
                >
                  <TabIcon tab={tab} />
                </span>
                <span>{tab}</span>
              </button>
            );
          })}
        </div>
      </nav>

      <div className="flex min-h-dvh flex-col">
        <header className="border-line bg-canvas/85 sticky top-0 z-10 flex items-center justify-between gap-4 border-b px-4 py-3 backdrop-blur-md lg:px-10 lg:py-5">
          <div className="lg:hidden">
            <Wordmark size="small" />
          </div>
          <div className="hidden min-w-0 lg:block">
            <h1 className="truncate text-2xl">{section.title}</h1>
            <p className="muted truncate text-sm">{section.lead}</p>
          </div>
          <AccountMenu email={email} onSignOut={onSignOut} />
        </header>

        <main className="mx-auto w-full max-w-3xl flex-1 px-4 pt-6 pb-28 sm:px-6 lg:max-w-4xl lg:px-10 lg:pt-8 lg:pb-14">
          {TABS.map((tab) => {
            const slug = tabSlug(tab);
            return (
              <div
                key={tab}
                id={`panel-${slug}`}
                role="tabpanel"
                aria-labelledby={`tab-${slug}`}
                hidden={active !== tab}
                tabIndex={0}
              >
              {tab === "Upload" ? (
                <UploadTab
                  active={active === tab}
                  onUnauthenticated={onUnauthenticated}
                  onUploaded={openUploadedReport}
                />
              ) : tab === "Feed" ? (
                active === tab ? (
                  <FeedTab
                    key={uploadedId}
                    onOpenUpload={openUpload}
                    onUnauthenticated={onUnauthenticated}
                    uploadedId={uploadedId}
                  />
                ) : null
              ) : tab === "Drive" ? (
                active === tab ? (
                  <DriveTab
                    onOpenUpload={openUpload}
                    onUnauthenticated={onUnauthenticated}
                  />
                ) : null
              ) : tab === "Health Map" ? (
                active === tab ? (
                  <HealthMapTab
                    onOpenUpload={openUpload}
                    onUnauthenticated={onUnauthenticated}
                  />
                ) : null
              ) : tab === "Profile" ? (
                active === tab ? (
                  profile
                ) : null
              ) : tab === "Chat" ? (
                active === tab ? (
                  <ChatTab onUnauthenticated={onUnauthenticated} />
                ) : null
              ) : null}
              </div>
            );
          })}
        </main>
      </div>
    </div>
  );
}

function TabIcon({ tab }: { tab: Tab }) {
  const paths: Record<Tab, ReactNode> = {
    Feed: (
      <>
        <rect x="4" y="3" width="16" height="18" rx="2.5" />
        <path d="M8 8h8M8 12h8M8 16h5" />
      </>
    ),
    Chat: <path d="M21 11a8 8 0 0 1-8 8H7l-4 3V11a9 9 0 0 1 18 0Z" />,
    Upload: (
      <path d="M12 16V3m-5 5 5-5 5 5M4 15v5a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-5" />
    ),
    Drive: (
      <path d="M3 7V5a2 2 0 0 1 2-2h5l3 4h6a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Z" />
    ),
    "Health Map": (
      <>
        <circle cx="12" cy="12" r="2.5" />
        <circle cx="12" cy="4.5" r="1.8" />
        <circle cx="19" cy="16" r="1.8" />
        <circle cx="5" cy="16" r="1.8" />
        <path d="M12 9.5V6.3M14.2 13.3l3.3 1.8M9.8 13.3l-3.3 1.8" />
      </>
    ),
    Profile: (
      <>
        <circle cx="12" cy="7" r="4" />
        <path d="M4 21v-2a8 8 0 0 1 16 0v2" />
      </>
    ),
  };
  return (
    <svg
      className="h-[1.35rem] w-[1.35rem]"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.7"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      {paths[tab]}
    </svg>
  );
}
