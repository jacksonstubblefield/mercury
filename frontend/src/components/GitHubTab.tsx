import { useEffect, useState } from "react";
import { api, openExternal } from "../api";
import { timeAgo, useLoader } from "../hooks";
import type { Project } from "../types";

interface Props {
  project: Project;
  onChanged: () => void;
  onOpenSettings: () => void;
  onOpenSourceControl: () => void;
}

export function GitHubTab({ project, onChanged, onOpenSettings, onOpenSourceControl }: Props) {
  const repo = project.github_repo;
  const issues = useLoader(() => (repo ? api.issues(project.id) : Promise.resolve([])), [project.id, repo]);
  const pulls = useLoader(() => (repo ? api.pulls(project.id) : Promise.resolve([])), [project.id, repo]);
  const [syncMsg, setSyncMsg] = useState<string | null>(null);
  const [syncing, setSyncing] = useState(false);

  if (!repo) {
    return <NotLinked project={project} onChanged={onChanged} onOpenSettings={onOpenSettings} onOpenSourceControl={onOpenSourceControl} />;
  }

  async function sync() {
    setSyncing(true);
    setSyncMsg(null);
    try {
      const r = await api.syncIssues(project.id);
      setSyncMsg(`${r.created} new task(s), ${r.updated} renamed, ${r.closed} closed.`);
      onChanged();
    } catch (e) {
      setSyncMsg(e instanceof Error ? e.message : String(e));
    } finally {
      setSyncing(false);
    }
  }

  const refresh = () => (void issues.reload(), void pulls.reload());

  // Both lists failing means GitHub itself is unreachable for this repo (gh missing or signed out,
  // wrong name, offline): say so once, with a way to fix it, instead of two red errors.
  if (issues.error && pulls.error) {
    return (
      <div className="empty">
        <p>Couldn't load {repo} from GitHub.</p>
        <p className="muted">{issues.error}</p>
        <div className="row" style={{ justifyContent: "center" }}>
          <button className="btn" onClick={refresh}>
            Try again
          </button>
          <button className="btn ghost" onClick={onOpenSettings}>
            Project settings
          </button>
        </div>
      </div>
    );
  }

  const link = (url: string) => (e: React.MouseEvent) => (e.preventDefault(), openExternal(url));

  return (
    <>
      <div className="row" style={{ marginBottom: 16 }}>
        <button className="btn primary" disabled={syncing} onClick={sync}>
          {syncing ? "Syncing…" : "Sync issues → board"}
        </button>
        <span className="muted">{syncMsg ?? "Open issues become Backlog tasks; closed issues mark their tasks Done."}</span>
        <span className="spacer" />
        <button className="btn" onClick={refresh}>
          Refresh
        </button>
      </div>
      <div className="grid-2">
        <div className="card">
          <h3>Pull requests ({pulls.data?.length ?? "…"})</h3>
          {pulls.error && <p className="error-text">{pulls.error}</p>}
          <ul className="list">
            {pulls.data?.map((pr) => (
              <li key={pr.number}>
                <span className="faint">#{pr.number}</span>
                <a href={pr.url} onClick={link(pr.url)} style={{ flex: 1 }}>
                  {pr.isDraft && "[draft] "}
                  {pr.title}
                </a>
                <span className="faint" style={{ fontSize: 12 }}>
                  {pr.headRefName} · {pr.author?.login} · {timeAgo(pr.updatedAt)}
                </span>
              </li>
            ))}
            {pulls.data?.length === 0 && <li className="faint">No open pull requests.</li>}
          </ul>
        </div>
        <div className="card">
          <h3>Issues ({issues.data?.length ?? "…"})</h3>
          {issues.error && <p className="error-text">{issues.error}</p>}
          <ul className="list">
            {issues.data?.map((i) => (
              <li key={i.number}>
                <span className="faint">#{i.number}</span>
                <a href={i.url} onClick={link(i.url)} style={{ flex: 1 }}>
                  {i.title}
                </a>
                {i.labels.map((l) => (
                  <span key={l.name} className="badge" style={{ background: `#${l.color}33`, color: `#${l.color}` }}>
                    {l.name}
                  </span>
                ))}
              </li>
            ))}
            {issues.data?.length === 0 && <li className="faint">No open issues.</li>}
          </ul>
        </div>
      </div>
    </>
  );
}

/** No GitHub repo on the project: explain why from the folder's git state, and link it if a GitHub remote has appeared. */
function NotLinked({ project, onChanged, onOpenSettings, onOpenSourceControl }: Props) {
  const git = useLoader(() => (project.repo_path ? api.git(project.id) : Promise.resolve(null)), [project.id, project.repo_path]);
  const detected = git.data?.is_repo ? git.data.github_repo : null;
  const [linkError, setLinkError] = useState<string | null>(null);

  // A GitHub remote added after the project was set up: link it, as creating the project would have.
  useEffect(() => {
    if (!detected) return;
    api.updateProject(project.id, { github_repo: detected }).then(onChanged, (e) => setLinkError(e instanceof Error ? e.message : String(e)));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [detected, project.id]);

  let why: React.ReactNode;
  let action: React.ReactNode = null;
  if (!project.repo_path) {
    why = "It has no local folder, so there's no git remote to find it from.";
  } else if (git.data === undefined && !git.error) {
    return <div className="empty">Loading…</div>;
  } else if (detected) {
    return <div className="empty">{linkError ? <p className="error-text">{linkError}</p> : `Linking ${detected}…`}</div>;
  } else if (git.error) {
    why = git.error;
  } else if (git.data && !git.data.is_repo) {
    why = "Its folder isn't a git repository yet. Set one up, push it to GitHub, and it'll show up here.";
    action = (
      <button className="btn" onClick={onOpenSourceControl}>
        Open Source Control
      </button>
    );
  } else if (git.data?.is_repo && git.data.remote) {
    why = (
      <>
        Its remote <code>{git.data.remote}</code> isn't on GitHub.
      </>
    );
  } else {
    why = "Its repository has no remote yet. Once you push it to GitHub, it'll show up here.";
  }

  return (
    <div className="empty">
      <p>This project isn't linked to GitHub.</p>
      <p className="muted">{why}</p>
      <p className="faint">You can also type the repository (owner/name) in project Settings. Everything else in Mercury works without GitHub.</p>
      <div className="row" style={{ justifyContent: "center" }}>
        {action}
        <button className="btn ghost" onClick={onOpenSettings}>
          Project settings
        </button>
      </div>
    </div>
  );
}
