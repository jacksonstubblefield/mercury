import type { AgentRun, RunStatus, SessionAttention } from "./types";

export const ACTIVE_STATUSES: ReadonlySet<RunStatus> = new Set(["queued", "running", "waiting_approval"]);

/** How to name a run in lists: its prompt, or its images when the user only pasted those. */
export function runLabel(run: AgentRun): string {
  return label(run.prompt, run.images?.length ?? 0);
}

/** The same, for a session in the sidebar's Sessions list. */
export function attentionLabel(a: SessionAttention): string {
  return label(a.title, a.image_count) || "Untitled session";
}

function label(prompt: string, images: number): string {
  const text = prompt.trim();
  if (text) return text;
  return images ? `[${images === 1 ? "image" : `${images} images`}]` : "";
}

/** What a session in the Sessions list is doing, from the user's point of view. */
export type AttentionState = "needs_you" | "done" | "failed" | "limit_hit" | "working";

export function attentionState(a: SessionAttention): AttentionState {
  if (a.status === "waiting_approval") return "needs_you";
  if (a.status === "succeeded") return "done";
  if (a.status === "failed") return "failed";
  if (a.status === "limit_hit") return "limit_hit";
  return "working";
}

/** One line on what a session is doing or waiting for. */
export function attentionDetail(a: SessionAttention): string {
  switch (attentionState(a)) {
    case "needs_you":
      return a.pending_tool === "AskUserQuestion"
        ? "Has a question"
        : a.pending_tool
          ? `Needs approval: ${toolName(a.pending_tool)}`
          : "Needs you";
    case "done":
      return "Done";
    case "failed":
      return "Failed";
    case "limit_hit":
      return "Limit hit";
    default:
      return a.status === "queued" ? "Starting…" : "Working…";
  }
}

/** mcp__mercury__update_task -> update_task; built-in tools are shown as they are. */
function toolName(tool: string): string {
  return tool.startsWith("mcp__") ? tool.split("__").slice(2).join("__") || tool : tool;
}

/** A session is a run plus its chain of follow-ups (which resume the same Claude session). */
export interface Session {
  rootId: number;
  runs: AgentRun[]; // oldest first
  latest: AgentRun;
}

/** Group runs into sessions, newest activity first. */
export function groupSessions(runs: AgentRun[]): Session[] {
  const byId = new Map(runs.map((r) => [r.id, r]));
  const rootOf = (run: AgentRun) => {
    let cur = run;
    for (let hops = 0; cur.parent_run_id != null && byId.has(cur.parent_run_id) && hops < runs.length; hops++) {
      cur = byId.get(cur.parent_run_id)!;
    }
    return cur.id;
  };
  const groups = new Map<number, AgentRun[]>();
  for (const run of runs) {
    const root = rootOf(run);
    groups.set(root, [...(groups.get(root) ?? []), run]);
  }
  return [...groups]
    .map(([rootId, rs]) => {
      rs.sort((a, b) => a.id - b.id);
      return { rootId, runs: rs, latest: rs[rs.length - 1] };
    })
    .sort((a, b) => b.latest.id - a.latest.id);
}

export function sessionCost(session: Session): number {
  return session.runs.reduce((sum, r) => sum + (r.cost_usd ?? 0), 0);
}

export interface SessionSummary {
  kind: "result" | "error" | "limit" | "none";
  /** The agent's own wrap-up (the newest turn's final message), or the error it failed with. */
  text: string;
  /** A short plain-language summary of the session, written by Mercury from the wrap-ups; null until written. */
  headline: string | null;
  /** The run the wrap-up comes from. */
  run: AgentRun | null;
}

/** How a session ended, from the newest run that has something to say. */
export function sessionSummary(session: Session): SessionSummary {
  for (const run of [...session.runs].reverse()) {
    if (run.status === "failed" && run.error) {
      const text = resultAuthFailed({ is_error: true, result: run.error })
        ? "Claude's sign-in has run out. Open the session to sign in again."
        : run.error;
      return { kind: "error", text, headline: null, run };
    }
    if (run.status === "limit_hit") return { kind: "limit", text: run.error || "Hit a Claude usage limit.", headline: null, run };
    if (run.result?.trim()) return { kind: "result", text: run.result.trim(), headline: run.summary?.trim() || null, run };
  }
  return { kind: "none", text: "", headline: null, run: null };
}

/** The run to ask Mercury to summarize, when a finished session's wrap-up has no summary yet. */
export function runNeedingSummary(session: Session): AgentRun | null {
  const { kind, headline, run } = sessionSummary(session);
  if (kind !== "result" || headline || !run || run.status !== "succeeded" || run.task_id == null) return null;
  return ACTIVE_STATUSES.has(session.latest.status) ? null : run;
}

/** Whether a result event says the turn stopped at a Claude usage limit (older events only have the text). */
export function resultHitLimit(p: { is_error?: boolean; limit_hit?: boolean; result?: string | null }): boolean {
  return !!p.is_error && (p.limit_hit ?? /\bhit your\b.*\blimit\b/i.test(p.result ?? ""));
}

// What the CLI says when its sign-in ran out or is missing (older result events have only the text).
const AUTH_TEXT = /\bfailed to authenticate\b|\bnot logged in\b|\bclaude auth login\b|\boauth token has expired\b|\binvalid api key\b/i;

/** Whether a result event says Claude Code couldn't sign in, so the user has to sign in again. */
export function resultAuthFailed(p: { is_error?: boolean; auth_failed?: boolean; result?: string | null }): boolean {
  return !!p.is_error && (p.auth_failed ?? AUTH_TEXT.test(p.result ?? ""));
}

/** Flatten Markdown to one line of plain text for a preview. */
export function plainExcerpt(markdown: string, max = 220): string {
  const text = markdown
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/^\s{0,3}(#{1,6}\s+|>\s?|[-*+]\s+|\d+[.)]\s+)/gm, "")
    .replace(/(\*\*|__|`)/g, "") // not single * or _: they'd mangle snake_case names
    .replace(/\s+/g, " ")
    .trim();
  return text.length > max ? text.slice(0, max).replace(/\s+\S*$/, "") + "…" : text;
}
