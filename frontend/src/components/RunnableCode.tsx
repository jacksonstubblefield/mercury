import { createContext, useEffect, useRef, useState, type ReactNode } from "react";
import { api, ApiError } from "../api";
import type { CommandRun, CommandShell } from "../types";

/**
 * Gives shell code blocks in Markdown below it a Run button (MER-43). Docs and task descriptions
 * provide it; agent transcripts don't, so a command only runs from text the user keeps.
 */
export const CommandContext = createContext<{ projectId: number } | null>(null);

export function CommandsProvider({ projectId, children }: { projectId: number; children: ReactNode }) {
  return <CommandContext.Provider value={{ projectId }}>{children}</CommandContext.Provider>;
}

const SHELLS: Record<string, CommandShell> = {
  powershell: "powershell",
  ps: "powershell",
  ps1: "powershell",
  pwsh: "powershell",
  posh: "powershell",
  cmd: "cmd",
  bat: "cmd",
  batch: "cmd",
  bash: "bash",
  sh: "bash",
  shell: "bash",
  zsh: "bash",
  console: "bash",
  terminal: "bash",
  shellsession: "bash",
};

/** The shell for a code block's language, or null if it isn't a shell block. */
export function shellFor(language: string | undefined): CommandShell | null {
  return (language && SHELLS[language.toLowerCase()]) || null;
}

/** The Markdown has a fenced shell block, so it has something to run. */
export function hasShellBlock(markdown: string): boolean {
  for (const m of markdown.matchAll(/^ {0,3}(?:```|~~~)\s*([\w+-]+)/gm)) if (shellFor(m[1])) return true;
  return false;
}

// `$ npm test`,`PS> git status`, `PS C:\src> ...`, `C:\src> ...`
const PROMPT = /^\s*(?:\$|PS(?: [^>]*)?>|[A-Za-z]:\\[^>]*>)\s?/;

/** The command in a code block. A block with prompts is a transcript: only the prompted lines run. */
export function commandText(code: string): string {
  const lines = code.replace(/\r\n/g, "\n").replace(/\n+$/, "").split("\n");
  if (!lines.some((l) => PROMPT.test(l))) return lines.join("\n").trim();
  return lines
    .filter((l) => PROMPT.test(l))
    .map((l) => l.replace(PROMPT, ""))
    .join("\n")
    .trim();
}

const SHELL_NAMES: Record<CommandShell, string> = { powershell: "PowerShell", cmd: "cmd", bash: "bash" };
const MAX_OUTPUT = 200_000;
const POLL_MS = 300;

// Each block's latest run, so its output is still there after switching docs or tabs.
const lastRuns = new Map<string, number>();

interface Shown {
  run: CommandRun;
  output: string;
  truncated: boolean;
}

/** A shell code block with a Run button, and its output under it once it has run. */
export function RunnableCode({
  projectId,
  shell,
  code,
  children,
}: {
  projectId: number;
  shell: CommandShell;
  /** The block's text. */
  code: string;
  /** The rendered <pre>. */
  children: ReactNode;
}) {
  const command = commandText(code);
  const key = `${projectId}\u0000${command}`;
  const [runId, setRunId] = useState<number | null>(() => lastRuns.get(key) ?? null);
  const [shown, setShown] = useState<Shown | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const since = useRef(0);
  const outputEl = useRef<HTMLPreElement>(null);
  const stuckToBottom = useRef(true);

  // Follow the run: poll for new output until it ends.
  useEffect(() => {
    if (runId === null) return;
    let cancelled = false;
    let timer: number | undefined;
    since.current = 0;
    async function poll() {
      try {
        const run = await api.command(runId!, since.current);
        if (cancelled) return;
        since.current = run.total;
        setShown((prev) => {
          let output = (prev && prev.run.id === run.id ? prev.output : "") + run.output;
          let truncated = run.truncated || (prev?.run.id === run.id && prev.truncated);
          if (output.length > MAX_OUTPUT) {
            output = output.slice(output.length - MAX_OUTPUT);
            truncated = true;
          }
          return { run, output, truncated };
        });
        if (run.status === "running") timer = window.setTimeout(poll, POLL_MS);
      } catch (e) {
        if (cancelled) return;
        if (e instanceof ApiError && e.status === 404) {
          // Mercury restarted since: the run is gone.
          lastRuns.delete(key);
          setRunId(null);
          setShown(null);
        } else {
          timer = window.setTimeout(poll, 2000);
        }
      }
    }
    poll();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [runId, key]);

  useEffect(() => {
    const el = outputEl.current;
    if (el && stuckToBottom.current) el.scrollTop = el.scrollHeight;
  }, [shown?.output]);

  const running = shown?.run.status === "running" || busy;

  async function run() {
    setBusy(true);
    setError(null);
    try {
      const started = await api.runCommand(projectId, command, shell);
      lastRuns.set(key, started.id);
      stuckToBottom.current = true;
      setShown({ run: started, output: "", truncated: false });
      setRunId(started.id);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  async function stop() {
    if (!shown) return;
    try {
      await api.stopCommand(shown.run.id, since.current);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  function dismiss() {
    lastRuns.delete(key);
    setRunId(null);
    setShown(null);
    setError(null);
  }

  const r = shown?.run;
  return (
    // Double-clicking a doc or a task description opens its editor; not from here.
    <div className="runnable-code" onDoubleClick={(e) => e.stopPropagation()}>
      <div className="runnable-code-block">
        {children}
        <div className="code-actions">
          {running ? (
            <button className="btn small danger" onClick={stop} disabled={busy} title="Stop the command">
              ■ Stop
            </button>
          ) : (
            <button
              className="btn small"
              onClick={run}
              title={`Run in ${SHELL_NAMES[shell]}, in the project's folder${command.includes("\n") ? " (every line, in order)" : ""}`}
            >
              ▶ Run
            </button>
          )}
        </div>
      </div>
      {error && <div className="command-output-error">{error}</div>}
      {r && (
        <div className="command-output">
          <div className="command-output-head">
            <span className={`command-status ${r.status}`}>
              {r.status === "running"
                ? "Running…"
                : r.status === "succeeded"
                  ? "✓ Done"
                  : r.status === "stopped"
                    ? "Stopped"
                    : r.exit_code === null
                      ? "Couldn't start"
                      : `✗ Exit code ${r.exit_code}`}
            </span>
            <span className="faint command-where" title={r.cwd}>
              {SHELL_NAMES[r.shell]}
              {r.shell !== shell && ` (no ${SHELL_NAMES[shell]} here)`} in <code>{r.cwd}</code>
            </span>
            <span className="spacer" />
            {!running && (
              <button className="btn small ghost" onClick={dismiss} title="Hide the output">
                ✕
              </button>
            )}
          </div>
          {(shown.output || shown.truncated) && (
            <pre
              ref={outputEl}
              onScroll={(e) => {
                const el = e.currentTarget;
                stuckToBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
              }}
            >
              {shown.truncated && <span className="faint">… earlier output dropped{"\n"}</span>}
              {display(shown.output)}
            </pre>
          )}
        </div>
      )}
    </div>
  );
}

/** What a terminal would show: a carriage return starts its line over (progress bars, spinners). */
function display(output: string): string {
  return output
    .split("\n")
    .map((line) => {
      line = line.replace(/\r+$/, "");
      const i = line.lastIndexOf("\r");
      return i === -1 ? line : line.slice(i + 1);
    })
    .join("\n");
}
