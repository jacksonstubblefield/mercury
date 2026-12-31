import { useEffect, useState } from "react";
import { openExternal } from "../api";
import type { AgentRun, Project, Task } from "../types";
import { AgentsTab, type FocusRequest } from "./AgentsTab";
import { BoardTab } from "./BoardTab";
import { GitHubTab } from "./GitHubTab";
import { DocLinksProvider } from "./DocModal";
import { DocsTab } from "./DocsTab";
import { TaskLinkContext } from "./Markdown";
import { MoveOutButton } from "./MoveOutButton";
import { OverviewTab } from "./OverviewTab";
import { useProjectTaskLinks } from "./ProjectTaskLinks";
import { ProjectForm } from "./ProjectForm";
import { useRuleSuggestions } from "./RuleSuggestions";
import { SourceControlTab } from "./SourceControlTab";

type TabId = "overview" | "board" | "docs" | "agents" | "scm" | "github";

const TABS: { id: TabId; label: string }[] = [
  { id: "overview", label: "Overview" },
  { id: "board", label: "Board" },
  { id: "docs", label: "Docs" },
  { id: "agents", label: "Agents" },
  { id: "scm", label: "Source Control" },
  { id: "github", label: "GitHub" },
];

/** Scratch isn't a codebase: just its sessions, board and docs, with sessions first. */
const SCRATCH_TABS: TabId[] = ["agents", "board", "docs"];
/** Nor is a personal project. */
const PERSONAL_TABS: TabId[] = ["overview", "board", "docs", "agents"];

interface Props {
  project: Project;
  onChanged: () => void;
  /** Open a session in the Agents tab, e.g. from the sidebar's Sessions list. A new nonce reopens it. */
  openSession?: FocusRequest | null;
  /** Show a doc in the Docs tab (from Settings). A new nonce shows it again. */
  openDoc?: { docId: number; nonce: number } | null;
  /** Open a session in another project (a scratch conversation that was moved while it was on screen). */
  onOpenElsewhere: (projectId: number, runId: number) => void;
  /** Open Settings' "What Mercury remembers", showing what this project's sessions get. */
  onOpenRemembered: (projectId: number) => void;
}

export function ProjectView({ project, onChanged, openSession, openDoc, onOpenElsewhere, onOpenRemembered }: Props) {
  const personal = project.kind === "personal";
  const only = project.scratch ? SCRATCH_TABS : personal ? PERSONAL_TABS : null;
  const tabs = only ? only.map((id) => TABS.find((t) => t.id === id)!) : TABS;
  const [tab, setTab] = useState<TabId>(openDoc ? "docs" : openSession || project.scratch ? "agents" : "overview");
  const [editing, setEditing] = useState(false);
  // A task handed to the Agents tab's New session form from the board ("Set up run…").
  const [agentTask, setAgentTask] = useState<Task | null>(null);
  const [focus, setFocus] = useState<FocusRequest | null>(openSession ?? null);
  // A doc to show in the Docs tab, from a doc pop-up's "Open in Docs".
  const [docFocus, setDocFocus] = useState<number | null>(openDoc?.docId ?? null);

  useEffect(() => {
    if (!openDoc) return;
    setDocFocus(openDoc.docId);
    setTab("docs");
  }, [openDoc]);

  useEffect(() => {
    if (!openSession) return;
    setFocus(openSession);
    setTab("agents");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openSession?.nonce]);

  function runAgentOn(task: Task) {
    setAgentTask(task);
    setTab("agents");
  }

  /** "run" goes to that message; "open" opens its session where the session_open_scroll setting says. */
  function openRun(runId: number, scroll: FocusRequest["scroll"] = "run") {
    setFocus({ runId, nonce: Date.now(), scroll });
    setTab("agents");
  }

  /** Open a session that may be another project's (a rule's or suggestion's source). */
  function openAnyRun(projectId: number, runId: number) {
    if (projectId === project.id) openRun(runId, "open");
    else onOpenElsewhere(projectId, runId);
  }

  // Things Mercury noticed that the user hasn't answered yet: counted on the Overview tab, where the card is (MER-73).
  const suggestions = useRuleSuggestions(project.id);

  /** A conversation about moving work out of Scratch just started. */
  function openStarted(run: AgentRun) {
    onChanged();
    openRun(run.id, "open");
  }

  // Task refs (MER-12) that no tab links itself, like those in docs, open the task in a pop-up (MER-39).
  const taskPopup = useProjectTaskLinks(project, {
    onRunAgent: runAgentOn,
    onRunStarted: openStarted,
    onMoveStarted: openStarted,
    onOpenRun: (id) => {
      onChanged();
      openRun(id, "open");
    },
  });

  return (
    <>
      <header className="project-header">
        <h1>
          <span className="dot" style={{ background: project.color, width: 12, height: 12 }} />
          {project.name}
          <button className="btn ghost small" onClick={() => setEditing(true)} title="Project settings">
            ⚙ Settings
          </button>
          {project.scratch && <MoveOutButton project={project} label="Move work to a project" ghost onStarted={openStarted} />}
        </h1>
        <div className="meta">
          {project.scratch && <span>Sessions that don't belong to a project</span>}
          {personal && <span>Personal project</span>}
          {!personal && (project.repo_path ? <code>{project.repo_path}</code> : <span className="faint">No local repo set</span>)}
          {!project.scratch && !personal && project.github_repo && (
            <a href="#" onClick={(e) => (e.preventDefault(), openExternal(`https://github.com/${project.github_repo}`))}>
              github.com/{project.github_repo}
            </a>
          )}
          {!project.scratch && <span>Status: {project.status}</span>}
        </div>
        <nav className="tabs">
          {tabs.map((t) => (
            <button key={t.id} className={`tab ${tab === t.id ? "active" : ""}`} onClick={() => setTab(t.id)}>
              {t.label}
              {t.id === "agents" && project.active_runs > 0 && <span className="badge live" style={{ marginLeft: 6 }}>{project.active_runs}</span>}
              {t.id === "overview" && (suggestions.data?.length ?? 0) > 0 && (
                <span className="badge live" style={{ marginLeft: 6 }} title="Things Mercury noticed, waiting for your yes or no">
                  {suggestions.data!.length}
                </span>
              )}
            </button>
          ))}
        </nav>
      </header>

      {/* Doc refs (MER-D3) anywhere in the project open the doc in a pop-up; task refs too, where no tab links them. */}
      <TaskLinkContext.Provider value={taskPopup.links}>
      <DocLinksProvider
        project={project}
        onOpenInDocs={(id) => {
          setDocFocus(id);
          setTab("docs");
        }}
      >
      <section className="content">
        {tab === "overview" && (
          <OverviewTab
            project={project}
            onOpenRun={(id) => openRun(id, "open")}
            onOpenSourceControl={() => setTab("scm")}
            onOpenAnyRun={openAnyRun}
            onSuggestionAnswered={suggestions.reload}
            onOpenRemembered={() => onOpenRemembered(project.id)}
          />
        )}
        {tab === "board" && <BoardTab project={project} onRunAgent={runAgentOn} onOpenRun={openRun} onMoveStarted={openStarted} onChanged={onChanged} />}
        {tab === "docs" && (
          <DocsTab
            project={project}
            onOpenRun={openRun}
            onMoveStarted={openStarted}
            focusDoc={docFocus}
            onConsumeFocusDoc={() => setDocFocus(null)}
          />
        )}
        {tab === "agents" && (
          <AgentsTab
            project={project}
            initialTask={agentTask}
            onConsumeInitialTask={() => setAgentTask(null)}
            focus={focus}
            onRunAgent={runAgentOn}
            onOpenRun={(id) => openRun(id, "open")}
            onMoved={(run) => onOpenElsewhere(run.project_id, run.id)}
            onChanged={onChanged}
          />
        )}
        {tab === "scm" && <SourceControlTab project={project} onOpenRun={(id) => openRun(id, "open")} />}
        {tab === "github" && <GitHubTab project={project} onChanged={onChanged} onOpenSettings={() => setEditing(true)} onOpenSourceControl={() => setTab("scm")} />}
      </section>
      {taskPopup.modal}
      </DocLinksProvider>
      </TaskLinkContext.Provider>

      {editing && (
        <ProjectForm
          project={project}
          onClose={() => setEditing(false)}
          onSaved={() => {
            setEditing(false);
            onChanged();
          }}
          onDeleted={() => {
            setEditing(false);
            onChanged();
          }}
        />
      )}
    </>
  );
}
