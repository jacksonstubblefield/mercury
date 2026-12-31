import { useState } from "react";
import { api } from "../api";
import type { TaskSuggestion } from "../types";

const CHOICES = [
  { minutes: 15, label: "15 min" },
  { minutes: 30, label: "30 min" },
  { minutes: 60, label: "1 hour" },
  { minutes: 120, label: "2 hours" },
];

interface Props {
  projectId: number;
  onOpenTask: (taskId: number) => void;
  onClose: () => void;
}

/**
 * "I have some time": pick how long, get one task and a small first step. Kept calm on purpose: no priority,
 * countdown or list, and what's passed over is forgotten when the panel closes.
 */
export function HaveTime({ projectId, onOpenTask, onClose }: Props) {
  const [minutes, setMinutes] = useState<number | null>(null);
  const [custom, setCustom] = useState("");
  const [passed, setPassed] = useState<number[]>([]);
  // undefined: not asked yet. null: nothing (left) to pick from.
  const [pick, setPick] = useState<TaskSuggestion | null | undefined>(undefined);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function ask(mins: number, exclude: number[]) {
    setMinutes(mins);
    setPassed(exclude);
    setBusy(true);
    setError(null);
    try {
      setPick(await api.suggestTask(projectId, mins, exclude));
    } catch (e) {
      setPick(undefined);
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  const customMinutes = Number(custom);
  const customOk = Number.isInteger(customMinutes) && customMinutes >= 5 && customMinutes <= 480;

  return (
    <div className="card have-time">
      <div className="row">
        <strong>{pick ? "How about this?" : "How long do you have?"}</strong>
        <span className="spacer" />
        <button className="btn ghost small" onClick={onClose} title="Close">
          ✕
        </button>
      </div>

      {busy ? (
        <p className="row faint">
          <span className="organizer-spin" aria-hidden /> Finding something good…
        </p>
      ) : pick ? (
        <>
          <div className="have-time-title">
            {pick.title} <span className="faint">{pick.ref}</span>
          </div>
          {pick.why && <p>{pick.why}</p>}
          {pick.first_step && (
            <p className="have-time-step">
              <b>Start with:</b> {pick.first_step}
            </p>
          )}
          <div className="row">
            <button className="btn small primary" onClick={() => onOpenTask(pick.task_id)}>
              Open task
            </button>
            <button className="btn small" onClick={() => minutes !== null && void ask(minutes, [...passed, pick.task_id])}>
              Something else
            </button>
            <button className="btn ghost small" onClick={() => setPick(undefined)}>
              Change time
            </button>
          </div>
        </>
      ) : (
        <>
          {/* Says what the panel is for, so the first click isn't a mystery (MER-50). */}
          <p className="muted">
            Say how long you've got and Mercury picks one task from this board that fits, with a small first step to get
            going. Nothing gets scheduled or saved.
          </p>
          {pick === null && (
            <p className="faint">
              {passed.length > 0 ? "Those are all the ideas for now. Pick a time to go through them again." : "Nothing to pick from right now. Enjoy your time!"}
            </p>
          )}
          <form
            className="row have-time-choices"
            onSubmit={(e) => {
              e.preventDefault();
              if (customOk) void ask(customMinutes, []);
            }}
          >
            {CHOICES.map((c) => (
              <button key={c.minutes} type="button" className="btn small" onClick={() => void ask(c.minutes, [])}>
                {c.label}
              </button>
            ))}
            <input
              type="number"
              min={5}
              max={480}
              placeholder="minutes"
              aria-label="Minutes"
              value={custom}
              onChange={(e) => setCustom(e.target.value)}
            />
            <button className="btn small" disabled={!customOk}>
              Go
            </button>
          </form>
        </>
      )}
      {error && <span className="error-text">{error}</span>}
    </div>
  );
}
