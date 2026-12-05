import { useRef, useState } from "react";

const isAbsolute = (p: string) => /^([a-zA-Z]:)?[\\/]/.test(p);

/** Give up waiting for VS Code to come to the front after this long (a cold start takes a few seconds). */
const FOCUS_TIMEOUT_MS = 20000;

/**
 * Resolves when Mercury's window loses focus, which is when VS Code's window comes to the front,
 * or after `ms`. Nothing else tells us VS Code has actually shown the file.
 */
function waitForBlur(ms: number): Promise<void> {
  return new Promise((resolve) => {
    const done = () => {
      window.removeEventListener("blur", done);
      window.clearTimeout(timer);
      resolve();
    };
    const timer = window.setTimeout(done, ms);
    window.addEventListener("blur", done);
  });
}

/**
 * Opens a file in VS Code. Passing the project's folder makes VS Code use the window that has it
 * open (or open a new one) rather than whichever window was used last. Desktop app only.
 */
export function OpenInVSCode({
  path,
  folder,
  variant = "button",
}: {
  /** Absolute, or relative to `folder`. */
  path: string;
  folder: string | null;
  /** "icon" for the hover actions on file rows. */
  variant?: "button" | "icon";
}) {
  const [error, setError] = useState<string | null>(null);
  const [opening, setOpening] = useState(false);
  const busy = useRef(false);
  const bridge = window.mercury;
  if (!bridge) return null;

  const file = isAbsolute(path) || !folder ? path : `${folder.replace(/[\\/]+$/, "")}/${path}`;
  const open = async (e: React.MouseEvent) => {
    e.preventDefault();
    e.stopPropagation(); // rows select their file on click
    if (busy.current) return;
    busy.current = true;
    setOpening(true);
    setError(null);
    // Listen before launching: when VS Code is already running it can take focus before the launch call returns.
    const focusLeft = waitForBlur(FOCUS_TIMEOUT_MS);
    const res = await bridge.openInVSCode(file, folder).catch((err: unknown) => ({ error: String(err) }));
    if (res.error) {
      setError(res.error);
      window.setTimeout(() => setError(null), 6000);
    } else {
      await focusLeft;
    }
    busy.current = false;
    setOpening(false);
  };
  const title = opening ? "Opening in VS Code…" : (error ?? `Open in VS Code\n${file}`);
  const spinner = <span className="organizer-spin" aria-hidden />;

  return (
    <>
      {variant === "icon" ? (
        <button className={`scm-icon open-vscode-icon ${opening ? "opening" : ""}`} title={title} onClick={open} aria-busy={opening}>
          {opening ? spinner : "↗"}
        </button>
      ) : (
        <button className="btn small ghost open-vscode-btn" title={title} onClick={open} aria-busy={opening}>
          {opening && spinner}
          {opening ? "Opening…" : "Open in VS Code"}
        </button>
      )}
      {error && <span className="error-text open-error">{error}</span>}
    </>
  );
}
