import { useState } from "react";
import { api } from "../api";
import type { AgentRun, Project } from "../types";

/** Scratch only: starts a conversation that helps move something (or, without `what`, anything) to a project. */
export function MoveOutButton({
  project,
  what = {},
  label = "Move to a project",
  ghost = false,
  onStarted,
}: {
  project: Project;
  what?: { task_id?: number; doc_id?: number; run_id?: number };
  label?: string;
  ghost?: boolean;
  onStarted: (run: AgentRun) => void;
}) {
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function start() {
    setStarting(true);
    setError(null);
    try {
      onStarted(await api.moveOut(project.id, what));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setStarting(false);
    }
  }

  return (
    <>
      <button
        className={`btn small ${ghost ? "ghost" : ""}`}
        disabled={starting}
        title="Start a conversation that works out with you where this should go: a new project, an existing one, or nowhere"
        onClick={() => void start()}
      >
        {starting ? "Starting…" : label}
      </button>
      {error && (
        <span className="error-text" title={error}>
          Couldn't start: {error}
        </span>
      )}
    </>
  );
}
