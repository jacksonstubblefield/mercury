import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api";
import { useLoader, usePolling } from "../hooks";
import { MODES, modeInfo } from "../permissions";
import { AGENT_MODELS, modelInfo } from "../agentModels";
import { ClaudeSignIn } from "./ClaudeSignIn";
import { RememberedPanel } from "./Remembered";
import type { AgentModel, AgentSettingsAccess, PermissionMode, Preferences, RuleLearning, SessionOpenScroll } from "../types";

// Agents can change settings too (get_settings / update_settings), so keep the page current.
const POLL_MS = 5000;

const ACCESS: { value: AgentSettingsAccess; label: string; hint: string }[] = [
  {
    value: "change",
    label: "Read and change",
    hint: "Agents can read settings and change them when you ask. In Full auto changes apply straight away; otherwise you approve each one in the session.",
  },
  { value: "read", label: "Read only", hint: "Agents can see the settings but not change them." },
  { value: "off", label: "No access", hint: "Agents can't see or change the settings." },
];

const LEARNING: { value: RuleLearning; label: string; hint: string }[] = [
  {
    value: "ask",
    label: "Learn and ask (default)",
    hint: "Mercury suggests things to remember after sessions, asks a few questions when you make a project, and agents can offer to remember your answers.",
  },
  {
    value: "quiet",
    label: "Learn quietly",
    hint: "Suggestions wait on the project's Overview for when you want them. Nothing asks you.",
  },
  {
    value: "off",
    label: "Off",
    hint: "No suggestions or questions. Agents only remember something when you tell them to.",
  },
];

const OPEN_SCROLL: { value: SessionOpenScroll; label: string; hint: string }[] = [
  { value: "top", label: "Start at the top", hint: "Sessions open scrolled to the top." },
  {
    value: "last_message",
    label: "Start at my last message (default)",
    hint: "Sessions open at the last message you sent, with Claude's reply below it.",
  },
  {
    value: "bottom",
    label: "Start at the bottom",
    hint: "Sessions open scrolled to the bottom, where the latest output, summary or question is.",
  },
];

// Days a task stays in Done; 0 never archives.
const ARCHIVE_AFTER = [1, 3, 7, 14, 30, 90, 0];

function archiveLabel(days: number): string {
  if (days === 0) return "Never";
  return `After ${days} day${days === 1 ? "" : "s"}${days === 7 ? " (default)" : ""}`;
}

type SaveStatus ="idle" | "saving" | "saved" | "error";

/** App-wide settings. Theme settings live on the Appearance page. */
export function SettingsPage({
  onOpenRun,
  rememberedFocus,
  onOpenDoc,
}: {
  onOpenRun: (projectId: number, runId: number) => void;
  /** Opened from a project's Overview: scroll to "What Mercury remembers", showing that project. */
  rememberedFocus?: { projectId: number | null; nonce: number } | null;
  /** Show a doc in its project's Docs tab. */
  onOpenDoc: (projectId: number, docId: number) => void;
}) {
  const prefs = useLoader(() => api.preferences(), []);
  const [status, setStatus] = useState<SaveStatus>("idle");
  const [error, setError] = useState<string | null>(null);

  const { reload, setData } = prefs;
  const refresh = useCallback(() => {
    if (status !== "saving") void reload();
  }, [reload, status]);
  usePolling(refresh, POLL_MS);

  async function change(changes: Partial<Preferences>) {
    if (prefs.data) setData({ ...prefs.data, ...changes });
    setStatus("saving");
    try {
      setData(await api.updatePreferences(changes));
      setStatus("saved");
      setError(null);
    } catch (e) {
      setStatus("error");
      setError(e instanceof Error ? e.message : String(e));
      void reload();
    }
  }

  const p = prefs.data;

  // Opened from a project's Overview: bring "What Mercury remembers" into view once the page has loaded.
  const rememberedRef = useRef<HTMLDivElement>(null);
  const loaded = !!p;
  useEffect(() => {
    if (rememberedFocus && loaded) rememberedRef.current?.scrollIntoView({ block: "start" });
  }, [rememberedFocus, loaded]);
  return (
    <>
      <header className="project-header" style={{ paddingBottom: 16 }}>
        <h1>Settings</h1>
        <div className="meta">
          <span>App-wide settings for Mercury</span>
          {status === "saving" && <span className="faint">Saving…</span>}
          {status === "saved" && <span className="faint">Saved</span>}
          {status === "error" && <span className="error-text">Couldn't save: {error}</span>}
        </div>
      </header>
      <section className="content">
        {!p ? (
          prefs.error ? <p className="error-text">Couldn't load settings: {prefs.error}</p> : <p className="faint">Loading…</p>
        ) : (
          <div className="settings">
            <div className="card">
              <h3>Claude account</h3>
              <ClaudeSignIn />
              <p className="faint settings-hint">Every agent session runs on this sign-in.</p>
            </div>

            <div className="card">
              <h3>Agent sessions</h3>
              <label htmlFor="default-model">Default model for new sessions</label>
              <select
                id="default-model"
                value={p.default_model}
                onChange={(e) => void change({ default_model: e.target.value as AgentModel })}
              >
                {AGENT_MODELS.map((m) => (
                  <option key={m.value} value={m.value}>
                    {m.label}
                  </option>
                ))}
              </select>
              <p className="faint settings-hint">
                {modelInfo(p.default_model)?.hint} Projects can override this in Project settings, and you can pick
                another model for each session.
              </p>
              <label htmlFor="default-mode">Default permissions for new sessions</label>
              <select
                id="default-mode"
                value={p.default_permission_mode}
                onChange={(e) => void change({ default_permission_mode: e.target.value as PermissionMode })}
              >
                {MODES.map((m) => (
                  <option key={m.value} value={m.value}>
                    {m.label}
                  </option>
                ))}
              </select>
              <p className="faint settings-hint">
                {modeInfo(p.default_permission_mode)?.hint} Projects can override this in Project settings.
              </p>
              <label htmlFor="open-scroll">When you open a session</label>
              <select
                id="open-scroll"
                value={p.session_open_scroll}
                onChange={(e) => void change({ session_open_scroll: e.target.value as SessionOpenScroll })}
              >
                {OPEN_SCROLL.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label}
                  </option>
                ))}
              </select>
              <p className="faint settings-hint">
                {OPEN_SCROLL.find((o) => o.value === p.session_open_scroll)?.hint} Links to a specific message still
                open at that message.
              </p>
              <label className="settings-choice" style={{ marginTop: 12 }}>
                <input
                  type="checkbox"
                  checked={p.agent_notifications}
                  onChange={(e) => void change({ agent_notifications: e.target.checked })}
                />
                <span>
                  <b>Desktop notifications</b>
                  <span className="faint">
                    Notify me when a session finishes or needs my answer while Mercury is in the background.
                  </span>
                </span>
              </label>
              <label className="settings-choice" style={{ marginTop: 12 }}>
                <input
                  type="checkbox"
                  checked={p.agent_browser}
                  onChange={(e) => void change({ agent_browser: e.target.checked })}
                />
                <span>
                  <b>Browser for agents</b>
                  <span className="faint">
                    Agents can open a Chrome window to browse, click around and take screenshots. It uses a fresh
                    profile, not your logins. Needs Node.js; starts from the next message. Only you can turn this on.
                  </span>
                </span>
              </label>
            </div>

            <div className="card" ref={rememberedRef}>
              <h3>What Mercury remembers</h3>
              <div className="settings-choices" role="radiogroup" aria-label="Learning what you like">
                {LEARNING.map((o) => (
                  <label key={o.value} className={`settings-choice ${p.rule_learning === o.value ? "active" : ""}`}>
                    <input
                      type="radio"
                      name="rule-learning"
                      checked={p.rule_learning === o.value}
                      onChange={() => void change({ rule_learning: o.value })}
                    />
                    <span>
                      <b>{o.label}</b>
                      <span className="faint">{o.hint}</span>
                    </span>
                  </label>
                ))}
              </div>
              <p className="faint settings-hint" style={{ marginBottom: 16 }}>
                What Mercury already remembers keeps applying either way. Only you can change this.
              </p>
              <RememberedPanel onOpenRun={onOpenRun} focus={rememberedFocus} onOpenDoc={onOpenDoc} />
            </div>

            <div className="card">
              <h3>Board</h3>
              <label htmlFor="archive-after">Archive done tasks</label>
              <select
                id="archive-after"
                value={p.archive_done_tasks_after_days}
                onChange={(e) => void change({ archive_done_tasks_after_days: Number(e.target.value) })}
              >
                {/* An agent may have set a number that isn't one of the choices. */}
                {[...new Set([p.archive_done_tasks_after_days, ...ARCHIVE_AFTER])]
                  .sort((a, b) => (a || Infinity) - (b || Infinity))
                  .map((days) => (
                    <option key={days} value={days}>
                      {archiveLabel(days)}
                    </option>
                  ))}
              </select>
              <p className="faint settings-hint">
                {p.archive_done_tasks_after_days === 0
                  ? "Done tasks stay on the board."
                  : "Archived tasks leave the board but aren't deleted. Show them from the bottom of the Done column."}
              </p>
            </div>

            <div className="card">
              <h3>Agent access to settings</h3>
              <div className="settings-choices" role="radiogroup" aria-label="Agent access to settings">
                {ACCESS.map((a) => (
                  <label key={a.value} className={`settings-choice ${p.agent_settings_access === a.value ? "active" : ""}`}>
                    <input
                      type="radio"
                      name="agent-settings-access"
                      checked={p.agent_settings_access === a.value}
                      onChange={() => void change({ agent_settings_access: a.value })}
                    />
                    <span>
                      <b>{a.label}</b>
                      <span className="faint">{a.hint}</span>
                    </span>
                  </label>
                ))}
              </div>
              <p className="faint settings-hint">Only you can change this setting, so an agent can't give itself more access.</p>
            </div>
          </div>
        )}
      </section>
    </>
  );
}
