import { useCallback, useEffect, useState } from "react";
import { api } from "./api";
import { usePolling, useLoader } from "./hooks";
import type { FocusRequest } from "./components/AgentsTab";
import { ProjectForm } from "./components/ProjectForm";
import { ProjectView } from "./components/ProjectView";
import { AppearancePage } from "./components/AppearancePage";
import { SettingsPage } from "./components/SettingsPage";
import { Sidebar, type Page } from "./components/Sidebar";
import { UsageGauge } from "./components/UsageGauge";
import { UsagePage } from "./components/UsagePage";
import { FocusModeProvider, useFocusModeState } from "./focusMode";
import { useAgentNotifications } from "./notifications";
import { useClaudeUsage } from "./usage";

const LAST_PROJECT_KEY = "mercury.lastProject";

export default function App() {
  const projects = useLoader(() => api.projects(), []);
  const [selectedId, setSelectedId] = useState<number | null>(() => {
    const saved = localStorage.getItem(LAST_PROJECT_KEY);
    return saved ? Number(saved) : null;
  });
  const [creating, setCreating] = useState(false);
  // An app page (Usage, Appearance, Settings) shown instead of the selected project.
  const [page, setPage] = useState<Page | null>(null);
  // A doc to show in its project's Docs tab (a doc pop-up's "Open in Docs" in Settings).
  const [openDoc, setOpenDoc] = useState<{ projectId: number; docId: number; nonce: number } | null>(null);
  // Settings opened from a project to "What Mercury remembers", filtered to that project.
  const [rememberedFocus, setRememberedFocus] = useState<{ projectId: number | null; nonce: number } | null>(null);

  // Keep run badges in the sidebar fresh.
  const reloadProjects = projects.reload;
  usePolling(reloadProjects, 5000);

  // Sessions across all projects that are running, need an answer, or finished unseen (sidebar).
  const attention = useLoader(() => api.attention(), []);
  const reloadAttention = attention.reload;
  usePolling(reloadAttention, 3000);
  useAgentNotifications(attention.data, projects.data);
  // The conversations the user had last, so they can get back to one after looking around (sidebar Recent).
  const recent = useLoader(() => api.recentSessions(), []);
  const reloadRecent = recent.reload;
  usePolling(reloadRecent, 5000);
  const usage = useClaudeUsage();
  const focusMode = useFocusModeState();

  // A session to open in its project's Agents tab (from the sidebar or a notification).
  const [openSession, setOpenSession] = useState<(FocusRequest & { projectId: number }) | null>(null);
  const openRun = useCallback((projectId: number, runId: number) => {
    setPage(null);
    setSelectedId(projectId);
    setOpenSession({ projectId, runId, nonce: Date.now(), scroll: "open" });
    setOpenDoc(null);
  }, []);

  useEffect(() => window.mercury?.onOpenRun?.(({ projectId, runId }) => openRun(projectId, runId)), [openRun]);

  useEffect(() => {
    const list = projects.data;
    if (!list) return;
    // With nothing chosen, open the user's first project; Scratch only when they pick it (else the welcome page).
    if (selectedId === null || !list.some((p) => p.id === selectedId)) setSelectedId(list.find((p) => !p.scratch)?.id ?? null);
  }, [projects.data, selectedId]);

  useEffect(() => {
    if (selectedId !== null) localStorage.setItem(LAST_PROJECT_KEY, String(selectedId));
  }, [selectedId]);

  const selected = projects.data?.find((p) => p.id === selectedId) ?? null;
  const scratch = projects.data?.find((p) => p.scratch);
  const onChanged = useCallback(() => {
    void reloadProjects();
    void reloadAttention();
    void reloadRecent();
  }, [reloadProjects, reloadAttention, reloadRecent]);

  return (
    <FocusModeProvider value={focusMode.value}>
    <div className={`app ${focusMode.active ? "focus-mode" : ""}`}>
      <Sidebar
        projects={projects.data ?? []}
        selectedId={selectedId}
        onSelect={(id) => {
          setSelectedId(id);
          setPage(null);
          setOpenSession(null);
          setOpenDoc(null);
        }}
        onNew={() => setCreating(true)}
        onReorder={(ids) => {
          const list = projects.data ?? [];
          const byId = new Map(list.map((p) => [p.id, p]));
          // Optimistic, then the server's list (which also covers anything not in ids).
          projects.setData([...ids.map((id) => byId.get(id)!).filter(Boolean), ...list.filter((p) => !ids.includes(p.id))]);
          api.reorderProjects(ids).then(projects.setData, () => void reloadProjects());
        }}
        page={page}
        onOpenPage={(p) => {
          setPage(p);
          setRememberedFocus(null);
        }}
        sessions={attention.data ?? []}
        recent={recent.data ?? []}
        onOpenSession={(s) => openRun(s.project_id, s.run_id)}
      />
      <main className="main">
        <UsageGauge usage={usage} onOpen={() => setPage("usage")} />
        {projects.error && !projects.data && (
          <div className="banner">Can't reach the Mercury backend: {projects.error}</div>
        )}
        {page === "usage" ? (
          <UsagePage usage={usage} />
        ) : page === "appearance" ? (
          <AppearancePage />
        ) : page === "settings" ? (
          <SettingsPage
            onOpenRun={openRun}
            rememberedFocus={rememberedFocus}
            onOpenDoc={(projectId, docId) => {
              setPage(null);
              setSelectedId(projectId);
              setOpenSession(null);
              setOpenDoc({ projectId, docId, nonce: Date.now() });
            }}
          />
        ) : selected ? (
          <ProjectView
            key={selected.id}
            project={selected}
            onChanged={onChanged}
            onOpenElsewhere={openRun}
            onOpenRemembered={(projectId) => {
              setRememberedFocus({ projectId, nonce: Date.now() });
              setPage("settings");
            }}
            openSession={openSession?.projectId === selected.id ? openSession : null}
            openDoc={openDoc?.projectId === selected.id ? openDoc : null}
          />
        ) : (
          projects.data && (
            <div className="empty">
              <h2>Welcome to Mercury</h2>
              <p>Track projects, plan tasks, keep notes, and hand work to Claude coding agents.</p>
              <button className="btn primary" onClick={() => setCreating(true)}>
                Create your first project
              </button>
              {scratch && (
                <p>
                  <button className="link-btn" onClick={() => setSelectedId(scratch.id)}>
                    Or start a session in Scratch, without a project
                  </button>
                </p>
              )}
            </div>
          )
        )}
      </main>
      {creating && (
        <ProjectForm
          onClose={() => setCreating(false)}
          onSaved={(p) => {
            setCreating(false);
            setPage(null);
            void projects.reload().then(() => setSelectedId(p.id));
          }}
        />
      )}
    </div>
    </FocusModeProvider>
  );
}
