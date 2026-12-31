import { useEffect, useState } from "react";
import { api } from "../api";
import { MODES, modeInfo } from "../permissions";
import { AGENT_MODELS, modelInfo } from "../agentModels";
import { PROJECT_KEY_RE } from "../refs";
import { WORKSPACES, useWorktreeSupport, workspaceInfo } from "../workspaces";
import { SetupQuestions } from "./SetupQuestions";
import { SummaryBackfillSection } from "./SummaryBackfillSection";
import type { AgentModel, PermissionMode, Preferences, Project, ProjectKind, ProjectStatus, RunWorkspace, SetupQuestion } from "../types";

const COLORS = ["#7c8cff", "#4fd18b", "#f0b44c", "#ff6b6b", "#4cc9f0", "#c77dff", "#ff9f68", "#9aa1b2"];

interface Props {
  project?: Project;
  onClose: () => void;
  onSaved: (p: Project) => void;
  onDeleted?: () => void;
}

export function ProjectForm({ project, onClose, onSaved, onDeleted }: Props) {
  // The built-in Scratch project has no name, status or GitHub repo to edit, and can't be deleted.
  const scratch = !!project?.scratch;
  const [name, setName] = useState(project?.name ?? "");
  const [key, setKey] = useState(project?.key ?? "");
  const [suggestedKey, setSuggestedKey] = useState("");
  const keyValid = key === "" ? !project : PROJECT_KEY_RE.test(key);
  const [description, setDescription] = useState(project?.description ?? "");
  const [kind, setKind] = useState<ProjectKind>(project?.kind ?? "code");
  const personal = kind === "personal";
  const [repoPath, setRepoPath] = useState(project?.repo_path ?? "");
  const [githubRepo, setGithubRepo] = useState(project?.github_repo ?? "");
  const [status, setStatus] = useState<ProjectStatus>(project?.status ?? "active");
  const [color, setColor] = useState(project?.color ?? COLORS[0]);
  const [mode, setMode] = useState<PermissionMode | null>(project?.default_permission_mode ?? null);
  const [model, setModel] = useState<AgentModel | null>(project?.default_model ?? null);
  const [workspace, setWorkspace] = useState<RunWorkspace>(project?.default_workspace ?? "shared");
  const [worktreeSetup, setWorktreeSetup] = useState(project?.worktree_setup ?? "");
  // Checked against the saved project, so the choice shows for a coding project whose saved folder is a git repo.
  const worktreeOk = !!useWorktreeSupport(project)?.available && !personal && repoPath.trim() === (project?.repo_path ?? "");
  const [appPrefs, setAppPrefs] = useState<Preferences | null>(null);
  const appMode = appPrefs?.default_permission_mode;
  const appModel = appPrefs?.default_model;
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  // A new project, once created: a few optional questions before the modal closes (MER-74).
  const [setup, setSetup] = useState<{ project: Project; questions: SetupQuestion[] } | null>(null);

  useEffect(() => {
    let live = true;
    api
      .preferences()
      .then((p) => live && setAppPrefs(p))
      .catch(() => {});
    return () => {
      live = false;
    };
  }, []);

  // A new project left without a key gets one from its name: show which.
  useEffect(() => {
    if (project) return;
    if (!name.trim()) return setSuggestedKey("");
    let live = true;
    const id = window.setTimeout(() => {
      api
        .suggestProjectKey(name)
        .then((r) => live && setSuggestedKey(r.key))
        .catch(() => {});
    }, 250);
    return () => {
      live = false;
      window.clearTimeout(id);
    };
  }, [name, project]);

  async function pickFolder() {
    const folder = await window.mercury?.pickFolder();
    if (folder) {
      setRepoPath(folder);
      if (!name) setName(folder.split(/[\\/]/).filter(Boolean).pop() ?? "");
    }
  }

  async function save() {
    setSaving(true);
    setError(null);
    const body = {
      name: name.trim(),
      description,
      kind,
      repo_path: repoPath.trim() || null,
      github_repo: personal ? (project?.github_repo ?? null) : githubRepo.trim() || null,
      status,
      color,
      default_permission_mode: mode,
      default_model: model,
      default_workspace: workspace,
      worktree_setup: worktreeSetup.trim() || null,
      ...(key && key !== project?.key ? { key } : {}),
    };
    try {
      const saved = project ? await api.updateProject(project.id, body) : await api.createProject(body);
      if (!project) {
        const questions = await api.setupQuestions(saved.id).catch(() => []);
        if (questions.length) {
          setSaving(false);
          return setSetup({ project: saved, questions });
        }
      }
      onSaved(saved);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setSaving(false);
    }
  }

  async function remove() {
    if (!project) return;
    // Its worktree folders go with it (MER-87); their branches stay in the repo.
    let worktrees = "";
    if (project.kind === "code" && project.repo_path) {
      const found = await api.projectWorktrees(project.id).catch(() => null);
      const mine = (found?.entries ?? []).filter((e) => e.mercury && e.kind !== "branch" && !e.missing);
      if (mine.length) {
        const dirty = mine.filter((e) => e.uncommitted).length;
        worktrees =
          `\n\nIts ${mine.length === 1 ? "worktree folder is" : `${mine.length} worktree folders are`} deleted too` +
          (dirty ? `, with the uncommitted changes in ${dirty === 1 ? "one of them" : `${dirty} of them`}` : "") +
          ". Their branches stay in the repo.";
      }
    }
    if (!confirm(`Delete "${project.name}" and all its tasks, docs and agent runs? Files in the project's folder are not touched.${worktrees}`)) return;
    try {
      await api.deleteProject(project.id);
      onDeleted?.();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  if (setup) {
    // The project exists now: every way out of here (Skip, Save) opens it. A stray click outside doesn't close it.
    return (
      <div className="modal-backdrop">
        <div className="modal">
          <SetupQuestions project={setup.project} questions={setup.questions} onDone={() => onSaved(setup.project)} />
        </div>
      </div>
    );
  }

  return (
    <div className="modal-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="modal">
        <h2>{scratch ? "Scratch settings" : project ? "Project settings" : "New project"}</h2>

        {!scratch && (
          <div className="seg" style={{ padding: "0 0 4px" }}>
            {(["code", "personal"] as const).map((k) => (
              <button
                key={k}
                className={kind === k ? "active" : ""}
                onClick={() => setKind(k)}
                title={k === "code" ? "A codebase: git, Source Control and GitHub" : "Something in your life: just a board, docs and agents"}
              >
                {k === "code" ? "Coding" : "Personal"}
              </button>
            ))}
          </div>
        )}

        <div className="row" style={{ alignItems: "flex-start" }}>
          <div style={{ flex: 1 }}>
            <label>Name</label>
            <input
              autoFocus={!scratch}
              disabled={scratch}
              title={scratch ? "Scratch is built in, so its name is fixed." : undefined}
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder={personal ? "Kitchen remodel" : "Mercury"}
            />
          </div>
          <div style={{ width: 110 }}>
            <label title="2-4 letters or digits, starting with a letter. Task and doc ids start with it: MER-12, MER-D3.">
              Key
            </label>
            <input
              value={key}
              maxLength={4}
              onChange={(e) => setKey(e.target.value.toUpperCase().replace(/[^A-Z0-9]/g, ""))}
              placeholder={suggestedKey || "MER"}
              style={{ fontFamily: "var(--mono, monospace)" }}
            />
          </div>
        </div>
        {!keyValid && key !== "" && (
          <p className="error-text" style={{ margin: "4px 0 0" }}>
            The key is 2-4 letters or digits, starting with a letter.
          </p>
        )}
        {project && key !== project.key && keyValid && (
          <p className="faint" style={{ fontSize: 12, margin: "4px 0 0" }}>
            Tasks and docs will show as {key}-12 and {key}-D3. Ids already written down (in docs, commits or
            messages) as {project.key}-… won't change.
          </p>
        )}

        <label>Description</label>
        <textarea value={description} onChange={(e) => setDescription(e.target.value)} placeholder="What is this project? (Markdown)" />

        <label>
          {scratch ? "Scratch folder" : personal ? "Folder (optional)" : "Local repository folder"} — where agents do their work
        </label>
        <div className="row">
          <input
            value={repoPath}
            onChange={(e) => setRepoPath(e.target.value)}
            placeholder={
              scratch
                ? "Leave blank for Mercury's own scratch folder"
                : personal
                  ? "Leave blank for a folder Mercury keeps for this project"
                  : "C:\\src\\my-project"
            }
          />
          {window.mercury && (
            <button className="btn" onClick={pickFolder}>
              Browse…
            </button>
          )}
        </div>
        {scratch && repoPath.trim() !== (project?.repo_path ?? "") && (
          <p className="faint" style={{ fontSize: 12, margin: "4px 0 0" }}>
            Earlier scratch sessions ran in the old folder, so follow-ups to them may not be able to continue.
          </p>
        )}

        {!scratch && !personal && (
          <>
            <label>GitHub repository (owner/name) — detected from the git remote if left blank</label>
            <input value={githubRepo} onChange={(e) => setGithubRepo(e.target.value)} placeholder="octocat/hello-world" />
          </>
        )}

        <label>Default model for new agent sessions</label>
        <select value={model ?? ""} onChange={(e) => setModel((e.target.value || null) as AgentModel | null)}>
          <option value="">App default{appModel ? ` (${modelInfo(appModel)?.label ?? appModel})` : ""}</option>
          {AGENT_MODELS.map((m) => (
            <option key={m.value} value={m.value}>
              {m.label}
            </option>
          ))}
        </select>
        {model && (
          <p className="faint" style={{ fontSize: 12, margin: "4px 0 0" }}>
            {modelInfo(model)?.hint}
          </p>
        )}

        <label>Default permissions for new agent sessions</label>
        <select value={mode ?? ""} onChange={(e) => setMode((e.target.value || null) as PermissionMode | null)}>
          <option value="">App default{appMode ? ` (${modeInfo(appMode)?.label})` : ""}</option>
          {MODES.map((m) => (
            <option key={m.value} value={m.value}>
              {m.label}
            </option>
          ))}
        </select>
        {mode && (
          <p className="faint" style={{ fontSize: 12, margin: "4px 0 0" }}>
            {modeInfo(mode)?.hint}
          </p>
        )}

        {worktreeOk && (
          <>
            <label>Where new agent sessions run</label>
            <select value={workspace} onChange={(e) => setWorkspace(e.target.value as RunWorkspace)}>
              {WORKSPACES.map((w) => (
                <option key={w.value} value={w.value}>
                  {w.label}
                </option>
              ))}
            </select>
            <p className="faint" style={{ fontSize: 12, margin: "4px 0 0" }}>
              {workspaceInfo(workspace)?.hint} You can pick for each session in Set up run.
            </p>

            <label>Set up new worktrees with (optional)</label>
            <input
              value={worktreeSetup}
              onChange={(e) => setWorktreeSetup(e.target.value)}
              placeholder="npm install"
              style={{ fontFamily: "var(--mono, monospace)" }}
            />
            <p className="faint" style={{ fontSize: 12, margin: "4px 0 0" }}>
              A new worktree only has what's committed, so no node_modules or .venv. This command runs in it before
              the agent starts (in cmd on Windows). Leave it blank and the agent installs things only if it needs to.
            </p>
          </>
        )}

        {project && <SummaryBackfillSection projectId={project.id} />}

        <div className="row" style={{ alignItems: "flex-start", gap: 24 }}>
          {!scratch && (
            <div>
              <label>Status</label>
              <select value={status} onChange={(e) => setStatus(e.target.value as ProjectStatus)} style={{ width: 140 }}>
                <option value="active">Active</option>
                <option value="paused">Paused</option>
                <option value="archived">Archived</option>
              </select>
            </div>
          )}
          <div>
            <label>Color</label>
            <div className="row" style={{ height: 36 }}>
              {COLORS.map((c) => (
                <span
                  key={c}
                  onClick={() => setColor(c)}
                  className="dot"
                  style={{ background: c, width: 18, height: 18, cursor: "pointer", outline: c === color ? "2px solid var(--text)" : "none", outlineOffset: 2 }}
                />
              ))}
            </div>
          </div>
        </div>

        {error && <p className="error-text">{error}</p>}

        <div className="modal-actions">
          {project && !scratch && (
            <button className="btn danger" onClick={remove}>
              Delete project
            </button>
          )}
          <span className="spacer" />
          <button className="btn" onClick={onClose}>
            Cancel
          </button>
          <button className="btn primary" disabled={!name.trim() || !keyValid || saving} onClick={save}>
            {project ? "Save" : "Create"}
          </button>
        </div>
      </div>
    </div>
  );
}
