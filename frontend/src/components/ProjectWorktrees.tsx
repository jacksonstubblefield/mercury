import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import { timeAgo, useLoader } from "../hooks";
import type { Project, ProjectWorktrees, WorktreeEntry } from "../types";

const errText = (e: unknown) => (e instanceof Error ? e.message : String(e));
const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;
const folderName = (p: string | null) => (p ? p.split(/[\\/]/).filter(Boolean).pop() ?? p : "");

/** What removing an entry loses, for its confirm box. */
function confirmText(e: WorktreeEntry): string {
  const lost: string[] = [];
  if (e.uncommitted) lost.push(plural(e.uncommitted, "uncommitted file"));
  if (e.ahead) lost.push(`${plural(e.ahead, "commit")} ${e.base ?? "its base branch"} doesn't have`);
  const loses = lost.length ? `\n\nThis loses ${lost.join(" and ")}.` : "";
  if (e.kind === "folder") return `Delete ${e.path}?\n\nGit doesn't know about this folder, so nothing in it can be recovered.`;
  if (e.kind === "branch") return `Delete the branch ${e.branch}? Its worktree is already gone.${loses}\n\nA pushed branch stays on the remote.`;
  const what = e.missing ? `Forget the worktree for ${e.branch ?? folderName(e.path)} (its folder is already gone)` : `Remove the worktree ${e.path}`;
  const branch = e.branch ? ` and delete the branch ${e.branch}` : "";
  return `${what}${branch}?${loses}${e.branch ? "\n\nA pushed branch stays on the remote." : ""}`;
}

/**
 * A project's worktrees and the sessions in them, at the bottom of the Source Control tab (MER-87).
 * Hidden when there are none. Remove deletes a Mercury worktree's folder and local branch; Prune forgets
 * worktrees whose folders were deleted by hand.
 */
export function WorktreesGroup({ project, onOpenRun }: { project: Project; onOpenRun?: (runId: number) => void }) {
  const list = useLoader<ProjectWorktrees | null>(() => api.projectWorktrees(project.id), [project.id, project.repo_path]);
  const [open, setOpen] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Sessions start and finish while the tab is open; the list runs git per worktree, so refresh on focus only.
  const refresh = useCallback(() => {
    if (document.visibilityState === "visible") void list.reload();
  }, [list.reload]);
  useEffect(() => {
    window.addEventListener("focus", refresh);
    return () => window.removeEventListener("focus", refresh);
  }, [refresh]);

  async function act(key: string, fn: () => Promise<ProjectWorktrees>) {
    setBusy(key);
    setError(null);
    try {
      list.setData(await fn());
    } catch (e) {
      setError(errText(e));
      void list.reload();
    } finally {
      setBusy(null);
    }
  }

  const data = list.data;
  if (!data || !data.is_repo || (data.entries.length === 0 && !error)) return null;

  function remove(e: WorktreeEntry) {
    if (!window.confirm(confirmText(e))) return;
    void act(e.path ?? e.branch ?? "", () => api.removeWorktree(project.id, { path: e.path, branch: e.path ? null : e.branch }));
  }

  return (
    <div className="scm-group wt-group">
      <div className="scm-group-head" onClick={() => setOpen(!open)}>
        <span className="scm-chevron">{open ? "▾" : "▸"}</span>
        <span className="scm-group-title">Worktrees</span>
        {data.missing > 0 && (
          <button
            className="btn small ghost wt-prune"
            disabled={busy !== null}
            title="git worktree prune: forget worktrees whose folders were deleted"
            onClick={(ev) => (ev.stopPropagation(), void act("prune", () => api.pruneWorktrees(project.id)))}
          >
            {busy === "prune" ? "Pruning…" : `Prune ${data.missing} missing`}
          </button>
        )}
        <span className="badge">{data.entries.length}</span>
      </div>
      {open && (
        <ul className="scm-files">
          {error && <li className="error-text scm-hint">{error}</li>}
          {data.entries.map((e) => (
            <WorktreeRow
              key={`${e.kind}:${e.path ?? e.branch}`}
              entry={e}
              removing={busy === (e.path ?? e.branch)}
              disabled={busy !== null}
              mainBranch={data.main_branch}
              onRemove={() => remove(e)}
              onOpenRun={onOpenRun}
            />
          ))}
        </ul>
      )}
    </div>
  );
}

function WorktreeRow({
  entry: e,
  removing,
  disabled,
  mainBranch,
  onRemove,
  onOpenRun,
}: {
  entry: WorktreeEntry;
  removing: boolean;
  disabled: boolean;
  mainBranch: string | null;
  onRemove: () => void;
  onOpenRun?: (runId: number) => void;
}) {
  const name = e.kind === "folder" ? folderName(e.path) : e.branch ?? `detached at ${folderName(e.path)}`;
  const tags: { text: string; cls?: string; title?: string }[] = [];
  if (e.busy) tags.push({ text: "working", cls: "live" });
  if (e.missing) tags.push({ text: "folder gone", cls: "warn", title: "Its folder was deleted. Prune forgets it." });
  if (e.kind === "branch") tags.push({ text: "branch only", title: "The session's branch is still there, but its worktree isn't." });
  if (e.kind === "folder") tags.push({ text: "unknown to git", cls: "warn", title: "A folder in Mercury's worktrees folder that git has no worktree for." });
  if (e.uncommitted) tags.push({ text: `${e.uncommitted} uncommitted`, cls: "warn" });
  if (e.ahead) tags.push({ text: `↑${e.ahead} unmerged`, title: `${plural(e.ahead, "commit")} ${e.base ?? "its base"} doesn't have` });
  if (e.kind === "worktree" && !e.busy && !e.missing && e.uncommitted === 0 && e.ahead === 0) tags.push({ text: "nothing to lose", cls: "ok" });
  if (!e.mercury) tags.push({ text: "not Mercury's", title: "Mercury didn't make this worktree, so it won't remove it." });
  if (e.locked) tags.push({ text: "locked" });

  const checkedOut = !!e.branch && e.branch === mainBranch;
  const canRemove = e.mercury && !e.busy && !e.locked && !checkedOut && !disabled;
  const removeTitle = !e.mercury
    ? "Mercury didn't make this worktree"
    : e.busy
      ? "Claude is still working in it"
      : e.locked
        ? "It's locked (git worktree unlock)"
        : checkedOut
          ? `The main folder has ${e.branch} checked out`
          : e.kind === "folder"
            ? "Delete this folder"
            : e.kind === "branch"
              ? "Delete this branch"
              : "Remove this worktree and its branch";
  const when = e.sessions[0]?.last_active_at ?? e.last_commit_at;

  return (
    <li className="wt-row" title={e.path ?? e.branch ?? ""}>
      <div className="wt-line">
        <span className="scm-name">{e.kind === "folder" ? "" : "⎇ "}{name}</span>
        <span className="wt-tags">
          {tags.map((t) => (
            <span key={t.text} className={`wt-tag ${t.cls ?? ""}`} title={t.title}>
              {t.text}
            </span>
          ))}
        </span>
        <span className="spacer" />
        <button className="scm-icon wt-remove" title={removeTitle} disabled={!canRemove} onClick={onRemove}>
          {removing ? "…" : "✕"}
        </button>
      </div>
      <div className="wt-sessions">
        {e.sessions.length === 0 && <span className="faint">No session</span>}
        {e.sessions.map((s) => (
          <button
            key={s.root_run_id}
            className="link-btn wt-session"
            disabled={!onOpenRun}
            onClick={() => onOpenRun?.(s.run_id)}
            title="Open this session"
          >
            {s.task_ref ? `${s.task_ref} · ` : ""}
            {s.title || "Untitled session"}
          </button>
        ))}
        {when && <span className="faint wt-when">{timeAgo(when)}</span>}
      </div>
    </li>
  );
}
