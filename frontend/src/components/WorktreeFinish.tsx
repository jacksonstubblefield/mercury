import { useEffect, useState } from "react";
import { api, openExternal } from "../api";
import type { WorktreePullRequest, WorktreeStatus } from "../types";

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

type Busy = "commit" | "generate" | "merge" | "pr" | "discard" | null;
type Notice = { kind: "info" | "error"; text: string; url?: string };

/**
 * The top of a worktree session's changes panel (MER-85, MER-D41): where its branch stands against the
 * branch it started from, and what to do with it: commit, merge into the base, push + open a PR, or discard.
 * A merge that would conflict stops before touching anything and lists the files, with a button that asks
 * Claude to resolve them on the branch. Mercury never picks a side itself.
 */
export function WorktreeFinish({
  runId,
  status: st,
  onStatus,
  onRefresh,
  active,
  prTitle,
  onAskClaude,
}: {
  runId: number;
  status: WorktreeStatus;
  onStatus: (s: WorktreeStatus) => void;
  onRefresh: () => void;
  /** The session is running (the status's `busy` can lag behind). */
  active: boolean;
  /** What a new PR is called unless the user changes it, e.g. the task's ref and title. */
  prTitle: string;
  /** Put a message in the session's composer for the user to send. */
  onAskClaude: (prompt: string) => void;
}) {
  const [busy, setBusy] = useState<Busy>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [conflicts, setConflicts] = useState<string[] | null>(null);
  const [message, setMessage] = useState("");
  const [prForm, setPrForm] = useState<{ title: string; body: string } | null>(null);
  const [pr, setPr] = useState<WorktreePullRequest | null>(null);

  // A pushed branch may already have a PR. gh is slow and may not be set up, so this is quiet and best-effort.
  const pushed = !!st.upstream;
  useEffect(() => {
    if (!pushed) return;
    let cancelled = false;
    api
      .worktreePullRequest(runId)
      .then((r) => !cancelled && setPr(r.pr))
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [runId, pushed]);

  const working = active || st.busy;
  const uncommitted = st.uncommitted.length;
  const wait = working ? "Claude is still working in this session." : null;

  async function act(what: Exclude<Busy, null>, fn: () => Promise<void>) {
    setBusy(what);
    setNotice(null);
    try {
      await fn();
    } catch (e) {
      setNotice({ kind: "error", text: e instanceof Error ? e.message : String(e) });
      onRefresh();
    } finally {
      setBusy(null);
    }
  }

  const commit = () =>
    act("commit", async () => {
      const r = await api.worktreeCommit(runId, message);
      onStatus(r.status);
      setMessage("");
      setNotice({ kind: "info", text: `Committed ${r.sha} on ${st.branch}.` });
    });

  const generate = () => act("generate", async () => setMessage((await api.worktreeGenerateMessage(runId)).message));

  const merge = () =>
    act("merge", async () => {
      const r = await api.worktreeMerge(runId);
      onStatus(r.status);
      if (r.merged) {
        setConflicts(null);
        setNotice({ kind: "info", text: `Merged ${st.branch} into ${st.base} in the main folder.` });
      } else {
        setConflicts(r.conflicts ?? []);
      }
    });

  const openPr = () =>
    act("pr", async () => {
      if (!prForm) return;
      const r = await api.worktreeOpenPullRequest(runId, prForm);
      onStatus(r.status);
      setPrForm(null);
      setNotice({ kind: "info", text: r.created ? "Pushed and opened a PR:" : "Pushed. This branch already has a PR:", url: r.url });
    });

  const nothingLost = st.ahead === 0 && uncommitted === 0;
  const discard = () => {
    const lost = [st.ahead > 0 && plural(st.ahead, `commit not in ${st.base}`, `commits not in ${st.base}`), uncommitted > 0 && plural(uncommitted, "uncommitted file")]
      .filter(Boolean)
      .join(" and ");
    const text = nothingLost
      ? `Remove this session's worktree and delete the branch ${st.branch}? Everything on it is already in ${st.base}.`
      : `Discard this session's work? This deletes the worktree folder and the branch ${st.branch}, with ${lost}. This can't be undone.` +
        (st.upstream ? `\n\nThe pushed copy, ${st.upstream}, stays on the remote.` : "");
    if (!window.confirm(text)) return;
    void act("discard", async () => {
      onStatus(await api.worktreeDiscard(runId));
      setConflicts(null);
      setPrForm(null);
    });
  };

  // ---- the worktree or branch is gone
  if (!st.branch_exists) {
    return (
      <div className="wt-finish">
        <div className="wt-line">
          <span className="wt-branch gone">⎇ {st.branch}</span>
        </div>
        <p className="faint wt-summary">
          {st.exists ? "This branch was deleted." : "This session's worktree and branch have been removed, so it can't continue."}
        </p>
      </div>
    );
  }

  const mainElsewhere = st.base_is_branch && st.main_branch !== st.base;
  const mergeBlock =
    wait ??
    (!st.base_is_branch
      ? `This session started from commit ${st.base}, not a branch.`
      : mainElsewhere
        ? `The main folder is ${st.main_branch ? `on ${st.main_branch}` : "not on a branch"}. Switch it back to ${st.base} to merge.`
        : uncommitted > 0
          ? "Commit the changes first."
          : st.ahead === 0
            ? `${st.base} already has everything on this branch.`
            : null);
  const prBlock =
    wait ??
    (!st.exists
      ? "The worktree folder is gone."
      : !st.base_is_branch
        ? `This session started from commit ${st.base}, not a branch.`
        : st.remotes.length === 0
          ? "This repository has no remote to push to."
          : uncommitted > 0
            ? "Commit the changes first."
            : st.ahead === 0
              ? "There are no commits to open a PR for."
              : null);

  const summary = [
    st.ahead > 0 ? plural(st.ahead, `commit not in ${st.base}`, `commits not in ${st.base}`) : null,
    uncommitted > 0 ? plural(uncommitted, "uncommitted file") : null,
    st.behind > 0 ? `${st.base} has ${plural(st.behind, "newer commit")}` : null,
    st.unpushed ? `${st.unpushed} not pushed` : null,
  ].filter(Boolean);

  return (
    <div className="wt-finish">
      <div className="wt-line">
        <span className="wt-branch" title={st.path ?? undefined}>
          ⎇ {st.branch}
        </span>
        <span className="faint">→ {st.base}</span>
        <span className="spacer" />
        {pr && (
          <a
            href={pr.url}
            className="wt-pr"
            onClick={(e) => (e.preventDefault(), openExternal(pr.url))}
            title={`${pr.title}\nOpen on GitHub`}
          >
            PR #{pr.number} · {pr.isDraft ? "draft" : pr.state.toLowerCase()}
          </a>
        )}
        <button className="btn small ghost" disabled={busy !== null} onClick={onRefresh} title="Refresh">
          ⟳
        </button>
      </div>
      <p className="faint wt-summary">
        {summary.length ? summary.join(" · ") : `Nothing here that isn't in ${st.base} yet.`}
        {!st.exists && " The worktree folder is gone, but the branch is still there."}
      </p>

      {st.commits.length > 0 && (
        <details className="wt-commits">
          <summary className="faint">{plural(st.commits.length, "commit")} on this branch</summary>
          <ul>
            {st.commits.map((c) => (
              <li key={c.sha}>
                <code>{c.sha}</code> {c.subject}
              </li>
            ))}
          </ul>
        </details>
      )}

      {uncommitted > 0 && st.exists && (
        <div className="scm-commit">
          <div className="scm-message">
            <textarea
              value={message}
              placeholder={`Message (Ctrl+Enter to commit all ${plural(uncommitted, "file")} on ${st.branch})`}
              onChange={(e) => setMessage(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && message.trim() && !working && busy === null) {
                  e.preventDefault();
                  void commit();
                }
              }}
              disabled={busy === "generate"}
            />
            <button className="btn small ghost scm-generate" onClick={() => void generate()} disabled={busy !== null} title="Write a message for these changes with Claude">
              {busy === "generate" ? "Writing…" : "✨ Generate"}
            </button>
          </div>
          <button className="btn" disabled={busy !== null || working || !message.trim()} onClick={() => void commit()} title={wait ?? "Stage and commit every change in the worktree"}>
            {busy === "commit" ? "Committing…" : `✓ Commit all ${uncommitted}`}
          </button>
        </div>
      )}

      <div className="wt-actions">
        <button className="btn primary small" disabled={busy !== null || !!mergeBlock} onClick={() => void merge()} title={mergeBlock ?? `Merge ${st.branch} into ${st.base} in the main folder`}>
          {busy === "merge" ? "Merging…" : `Merge into ${st.base}`}
        </button>
        <button
          className="btn small"
          disabled={busy !== null || !!prBlock}
          onClick={() => setPrForm(prForm ? null : { title: prTitle || st.commits[st.commits.length - 1]?.subject || "", body: "" })}
          title={prBlock ?? `Push ${st.branch} and open a pull request into ${st.base}`}
        >
          Push + open PR
        </button>
        <span className="spacer" />
        <button className={`btn small ${nothingLost ? "" : "danger"}`} disabled={busy !== null || working} onClick={discard} title={wait ?? "Delete the worktree folder and the branch"}>
          {busy === "discard" ? "Removing…" : nothingLost ? "Remove worktree" : "Discard"}
        </button>
      </div>
      {mergeBlock && mainElsewhere && !wait && <p className="faint wt-summary">{mergeBlock}</p>}

      {prForm && (
        <div className="wt-pr-form">
          <input value={prForm.title} placeholder="Title (empty: gh fills it in from the commits)" onChange={(e) => setPrForm({ ...prForm, title: e.target.value })} />
          <textarea value={prForm.body} placeholder="Description (optional)" onChange={(e) => setPrForm({ ...prForm, body: e.target.value })} />
          <div className="row">
            <button className="btn primary small" disabled={busy !== null} onClick={() => void openPr()}>
              {busy === "pr" ? "Pushing…" : "Push and open PR"}
            </button>
            <button className="btn small ghost" disabled={busy !== null} onClick={() => setPrForm(null)}>
              Cancel
            </button>
          </div>
        </div>
      )}

      {conflicts && (
        <div className="wt-conflicts">
          <b>Merging would conflict, so nothing was merged.</b>
          <p>
            {st.branch} and {st.base} both changed {conflicts.length === 1 ? "this file" : "these files"}:
          </p>
          <ul>
            {conflicts.map((f) => (
              <li key={f}>
                <code>{f}</code>
              </li>
            ))}
          </ul>
          <p className="faint">Resolve them on the branch, then merge again. You can ask Claude to do it in the worktree:</p>
          <div className="row">
            <button
              className="btn small"
              onClick={() => {
                onAskClaude(
                  `Merge ${st.base} into this branch (${st.branch}) and resolve the conflicts in ${conflicts.join(", ")}. ` +
                    `Keep what both sides meant, and ask me if a conflict isn't clear. Commit the merge when you're done.`,
                );
                setConflicts(null);
              }}
            >
              Ask Claude to resolve
            </button>
            <button className="btn small ghost" onClick={() => setConflicts(null)}>
              Dismiss
            </button>
          </div>
        </div>
      )}

      {notice && (
        <div className={`scm-notice ${notice.kind}`}>
          <pre>
            {notice.text}
            {notice.url && (
              <>
                {" "}
                <a href={notice.url} onClick={(e) => (e.preventDefault(), openExternal(notice.url!))}>
                  {notice.url}
                </a>
              </>
            )}
          </pre>
          <button className="btn small ghost" onClick={() => setNotice(null)} title="Dismiss">
            ✕
          </button>
        </div>
      )}
    </div>
  );
}
