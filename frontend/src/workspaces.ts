import { useEffect, useState } from "react";
import { api } from "./api";
import type { Project, RunWorkspace, WorktreeSupport } from "./types";

/** Where a session runs (MER-82). Shared folder is the default. */
export const WORKSPACES: { value: RunWorkspace; label: string; hint: string }[] = [
  { value: "shared", label: "Shared folder", hint: "Works in the project's folder, alongside any other sessions there." },
  {
    value: "worktree",
    label: "Worktree",
    hint: "Works in its own git worktree on its own branch, so sessions running side by side don't edit the same files.",
  },
];

export const workspaceInfo = (w: RunWorkspace) => WORKSPACES.find((x) => x.value === w);

/**
 * Whether the project's sessions can run in a worktree: a coding project whose folder is a git repo with a commit.
 * Null while it's being checked (or can't be), so the choice only shows once it's known to apply.
 */
export function useWorktreeSupport(project: Project | undefined): WorktreeSupport | null {
  const [support, setSupport] = useState<WorktreeSupport | null>(null);
  const id = project?.id;
  const possible = !!project && !project.scratch && project.kind === "code" && !!project.repo_path;
  const folder = project?.repo_path;
  useEffect(() => {
    setSupport(null);
    if (!possible || id == null) return;
    let live = true;
    api
      .worktreeSupport(id)
      .then((s) => live && setSupport(s))
      .catch(() => {}); // leave the choice hidden
    return () => {
      live = false;
    };
  }, [id, possible, folder]);
  return support;
}
