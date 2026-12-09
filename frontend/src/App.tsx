/**
 * The app shell: sign-in gate, header, and the three-panel workspace.
 * Desktop shows documents | conversation | evidence side by side so every answer can
 * be checked against its sources; on small screens the panels become tabs.
 */
import { Activity, FileStack, LogOut, MessageSquare, Moon, Quote, Sun } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import type { ReactNode } from "react";

import { useDocuments } from "./api/hooks";
import { AuthScreen } from "./components/AuthScreen";
import { ChatPanel } from "./components/ChatPanel";
import { DocumentsPanel } from "./components/DocumentsPanel";
import { EvidencePanel } from "./components/EvidencePanel";
import { MetricsPage } from "./components/MetricsPage";
import { IconButton, Skeleton } from "./components/ui";
import { useTheme } from "./lib/theme";
import { useAuth } from "./state/auth";
import { useAsk } from "./state/useAsk";

type View = "workspace" | "metrics";
type Tab = "documents" | "chat" | "evidence";

export default function App() {
  const { status } = useAuth();
  if (status === "checking") {
    return (
      <div className="mx-auto max-w-md space-y-3 px-4 pt-[20vh]" aria-label="Loading">
        <Skeleton className="h-8 w-1/2" />
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-4/5" />
      </div>
    );
  }
  return status === "signed-in" ? <Shell /> : <AuthScreen />;
}

function Shell() {
  const { user } = useAuth();
  const [view, setView] = useState<View>("workspace");
  // The conversation lives here, above the views, so opening Metrics and coming back
  // does not unmount it.
  const chat = useAsk(user?.id ?? "");
  return (
    <div className="flex h-full flex-col">
      <Header view={view} onView={setView} />
      {view === "metrics" ? <MetricsPage /> : <Workspace chat={chat} />}
    </div>
  );
}

function Header({ view, onView }: { view: View; onView: (view: View) => void }) {
  const { user, signOut } = useAuth();
  const [theme, toggleTheme] = useTheme();
  const navClass = (active: boolean) =>
    `rounded-md px-2.5 py-1.5 text-sm ${active ? "bg-sunken font-medium text-ink" : "text-muted hover:text-ink"}`;

  return (
    <header className="flex items-center gap-3 border-b border-rule bg-surface px-4 py-2">
      <span className="flex items-center gap-2 font-serif text-lg font-semibold">
        <span aria-hidden className="inline-block h-4 w-6 rounded-[2px_6px_3px_5px] bg-mark-strong" />
        Source Desk
      </span>
      <nav aria-label="Main" className="ml-2 flex gap-1">
        <button
          type="button"
          className={navClass(view === "workspace")}
          aria-current={view === "workspace" ? "page" : undefined}
          onClick={() => onView("workspace")}
        >
          Workspace
        </button>
        <button
          type="button"
          className={`${navClass(view === "metrics")} inline-flex items-center gap-1.5`}
          aria-current={view === "metrics" ? "page" : undefined}
          onClick={() => onView("metrics")}
        >
          <Activity aria-hidden className="size-3.5" />
          Metrics
        </button>
      </nav>
      <div className="ml-auto flex items-center gap-1">
        <span className="mr-2 hidden max-w-48 truncate text-sm text-muted sm:inline" title={user?.email}>
          {user?.email}
        </span>
        <IconButton
          label={theme === "dark" ? "Use light theme" : "Use dark theme"}
          onClick={toggleTheme}
        >
          {theme === "dark" ? (
            <Sun aria-hidden className="size-4" />
          ) : (
            <Moon aria-hidden className="size-4" />
          )}
        </IconButton>
        <IconButton label="Sign out" onClick={signOut}>
          <LogOut aria-hidden className="size-4" />
        </IconButton>
      </div>
    </header>
  );
}

function Workspace({ chat }: { chat: ReturnType<typeof useAsk> }) {
  const documents = useDocuments();
  const { turns, ask, stop, busy } = chat;
  const [selectedTurnId, setSelectedTurnId] = useState<string | null>(null);
  const [activeChunkId, setActiveChunkId] = useState<string | null>(null);
  const [tab, setTab] = useState<Tab>("chat");

  // A new question becomes the one the evidence panel shows.
  const latestId = turns.at(-1)?.id ?? null;
  useEffect(() => {
    setSelectedTurnId(latestId);
    setActiveChunkId(null);
  }, [latestId]);

  const selectedTurn = useMemo(
    () => turns.find((t) => t.id === selectedTurnId) ?? null,
    [turns, selectedTurnId],
  );

  const onCite = (turnId: string, chunkId: string) => {
    setSelectedTurnId(turnId);
    setActiveChunkId(null);
    // Set after the panel renders the chosen turn, so the scroll finds the card.
    window.requestAnimationFrame(() => setActiveChunkId(chunkId));
    if (window.matchMedia("(max-width: 1023px)").matches) setTab("evidence");
  };

  const panel = (name: Tab) => (tab === name ? "flex" : "hidden");

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="min-h-0 flex-1 lg:grid lg:grid-cols-[18rem_minmax(0,1fr)_24rem] xl:grid-cols-[19rem_minmax(0,1fr)_27rem]">
        <aside className={`${panel("documents")} h-full min-h-0 flex-col border-r border-rule lg:flex`}>
          <DocumentsPanel />
        </aside>
        <div className={`${panel("chat")} h-full min-h-0 flex-col lg:flex`}>
          <ChatPanel
            turns={turns}
            busy={busy}
            documents={documents.data?.documents ?? []}
            documentsLoading={documents.isPending}
            selectedTurnId={selectedTurnId}
            onAsk={ask}
            onStop={stop}
            onCite={onCite}
            onSelectTurn={(id) => {
              setSelectedTurnId(id);
              setActiveChunkId(null);
              if (window.matchMedia("(max-width: 1023px)").matches) setTab("evidence");
            }}
          />
        </div>
        <aside className={`${panel("evidence")} h-full min-h-0 flex-col border-l border-rule bg-paper lg:flex`}>
          <EvidencePanel turn={selectedTurn} activeChunkId={activeChunkId} />
        </aside>
      </div>

      <nav aria-label="Panels" className="grid grid-cols-3 border-t border-rule bg-surface lg:hidden">
        <TabButton active={tab === "documents"} onClick={() => setTab("documents")} icon={<FileStack aria-hidden className="size-4" />} label="Documents" />
        <TabButton active={tab === "chat"} onClick={() => setTab("chat")} icon={<MessageSquare aria-hidden className="size-4" />} label="Ask" />
        <TabButton
          active={tab === "evidence"}
          onClick={() => setTab("evidence")}
          icon={<Quote aria-hidden className="size-4" />}
          label={selectedTurn?.chunks.length ? `Evidence (${selectedTurn.chunks.length})` : "Evidence"}
        />
      </nav>
    </div>
  );
}

function TabButton({
  active,
  onClick,
  icon,
  label,
}: {
  active: boolean;
  onClick: () => void;
  icon: ReactNode;
  label: string;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-current={active ? "page" : undefined}
      className={`flex flex-col items-center gap-0.5 py-2 text-xs ${active ? "font-medium text-accent" : "text-muted"}`}
    >
      {icon}
      {label}
    </button>
  );
}
