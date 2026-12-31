import { useState } from "react";
import { api } from "../api";
import type { Project, SetupQuestion } from "../types";

/**
 * Right after a project is created (MER-74): two or three optional questions, different for code and personal
 * projects. Each picked answer becomes something Mercury remembers (a usually rule) for this project, or for every
 * project when ticked. Anything can be skipped. Shown inside the New project modal, in place of the form.
 */
export function SetupQuestions({
  project,
  questions,
  onDone,
}: {
  project: Project;
  questions: SetupQuestion[];
  onDone: () => void;
}) {
  const [picked, setPicked] = useState<Record<string, string>>({});
  const [everywhere, setEverywhere] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const answered = Object.keys(picked).length;

  const pick = (q: string, c: string) =>
    setPicked((all) => {
      const next = { ...all };
      if (next[q] === c) delete next[q]; // a second click un-picks it
      else next[q] = c;
      return next;
    });

  async function save() {
    setSaving(true);
    setError(null);
    try {
      await api.answerSetupQuestions(project.id, { answers: picked, everywhere });
      onDone();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setSaving(false);
    }
  }

  return (
    <>
      <h2>A few quick questions</h2>
      <p className="faint setup-intro">
        All optional. Agents in {project.name} will remember your answers. Change them anytime in Settings.
      </p>
      {questions.map((q) => {
        const choice = q.choices.find((c) => c.id === picked[q.id]);
        return (
          <div key={q.id} className="setup-q">
            <label>{q.question}</label>
            <div className="seg setup-choices">
              {q.choices.map((c) => (
                <button key={c.id} className={picked[q.id] === c.id ? "active" : ""} onClick={() => pick(q.id, c.id)} title={c.rule}>
                  {c.label}
                </button>
              ))}
            </div>
            {choice && <p className="faint setup-rule">Agents get: “{choice.rule}”</p>}
          </div>
        );
      })}
      <label className="check setup-everywhere">
        <input type="checkbox" checked={everywhere} onChange={(e) => setEverywhere(e.target.checked)} />
        Use these answers for all my projects (and don't ask again)
      </label>
      {error && <p className="error-text">{error}</p>}
      <div className="modal-actions">
        <span className="spacer" />
        <button className="btn" disabled={saving} onClick={onDone}>
          Skip
        </button>
        <button className="btn primary" disabled={!answered || saving} onClick={() => void save()}>
          Save {answered === 1 ? "answer" : "answers"}
        </button>
      </div>
    </>
  );
}
