import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api";
import type { ClaudeAuthStatus, ClaudeLogin } from "../types";

const POLL_MS = 1000;

function errorText(e: unknown) {
  return e instanceof Error ? e.message : String(e);
}

function whenExpires(iso: string): string {
  const date = new Date(iso);
  const days = Math.round((date.getTime() - Date.now()) / 86_400_000);
  const day = date.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
  return days > 0 && days <= 30 ? `${day} (in ${days} day${days === 1 ? "" : "s"})` : day;
}

/**
 * Claude Code's sign-in, which every agent run uses, and a way to sign in again without a terminal.
 * Mercury runs `claude auth login`: the browser opens, and once the user has signed in there it's done.
 * If the page shows a code instead, it can be pasted here.
 */
export function ClaudeSignIn({
  signedInAction,
  onSignedIn,
}: {
  /** Shown next to "Signed in as …", e.g. a button to retry what failed. */
  signedInAction?: React.ReactNode;
  /** After an in-app sign-in succeeds. */
  onSignedIn?: () => void;
}) {
  const [status, setStatus] = useState<ClaudeAuthStatus | null>(null);
  const [login, setLogin] = useState<ClaudeLogin | null>(null);
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [justSignedIn, setJustSignedIn] = useState(false);
  const onSignedInRef = useRef(onSignedIn);
  onSignedInRef.current = onSignedIn;

  const loadStatus = useCallback(async () => {
    try {
      const s = await api.claudeAuth();
      setStatus(s);
      setLogin(s.login);
    } catch (e) {
      setError(`Couldn't check the Claude sign-in: ${errorText(e)}`);
    }
  }, []);

  useEffect(() => {
    void loadStatus();
  }, [loadStatus]);

  // While a sign-in runs, follow it until it ends.
  const running = login?.state === "running";
  useEffect(() => {
    if (!running) return;
    let stopped = false;
    const timer = setInterval(async () => {
      try {
        const next = await api.claudeLogin();
        if (stopped) return;
        setLogin(next);
        if (next.state === "succeeded") {
          setCode("");
          setJustSignedIn(true);
          await loadStatus();
          onSignedInRef.current?.();
        }
      } catch {
        /* a missed poll is retried on the next tick */
      }
    }, POLL_MS);
    return () => {
      stopped = true;
      clearInterval(timer);
    };
  }, [running, loadStatus]);

  async function act(fn: () => Promise<ClaudeLogin>) {
    setError(null);
    setBusy(true);
    try {
      setLogin(await fn());
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }

  if (!status || !login) {
    return error ? <p className="error-text">{error}</p> : <p className="faint">Checking your Claude sign-in…</p>;
  }

  if (running) {
    return (
      <div className="signin">
        <p>
          {login.code_sent ? "Checking the code…" : "Finish signing in to Claude in your browser."}{" "}
          {login.url && (
            <a href={login.url} target="_blank" rel="noreferrer">
              Open the sign-in page
            </a>
          )}
        </p>
        <form
          className="row signin-code"
          onSubmit={(e) => {
            e.preventDefault();
            if (code.trim()) void act(() => api.sendClaudeLoginCode(code));
          }}
        >
          <input
            value={code}
            onChange={(e) => setCode(e.target.value)}
            placeholder="If the page shows a code, paste it here"
            aria-label="Sign-in code"
            disabled={busy || login.code_sent}
          />
          <button className="btn primary small" type="submit" disabled={busy || login.code_sent || !code.trim()}>
            Sign in
          </button>
          <button className="btn small" type="button" disabled={busy} onClick={() => void act(api.cancelClaudeLogin)}>
            Cancel
          </button>
        </form>
        {error && <p className="error-text">{error}</p>}
      </div>
    );
  }

  const failed = login.state === "failed" && login.message;
  return (
    <div className="signin">
      {status.signed_in ? (
        <div className="row">
          <span>
            {justSignedIn ? "✓ Signed in" : "Signed in"}
            {status.email ? ` as ${status.email}` : ""}
            {status.plan ? ` · ${status.plan[0].toUpperCase()}${status.plan.slice(1)} plan` : ""}
            {status.expires_at && <span className="faint"> · until {whenExpires(status.expires_at)}</span>}
          </span>
          <span className="spacer" />
          {/* also when signedInAction is there: a sign-in can look fine here and still be refused */}
          <button className="btn small" disabled={busy} onClick={() => void act(api.startClaudeLogin)}>
            Sign in again
          </button>
          {signedInAction}
        </div>
      ) : (
        <div className="row">
          <span>
            {status.error
              ? status.error
              : status.expired
                ? "Your Claude sign-in has run out."
                : "Claude Code isn't signed in."}
          </span>
          <span className="spacer" />
          <button className="btn primary small" disabled={busy} onClick={() => void act(api.startClaudeLogin)}>
            Sign in to Claude
          </button>
        </div>
      )}
      {failed && <p className="error-text">{login.message}</p>}
      {error && <p className="error-text">{error}</p>}
    </div>
  );
}
