import { useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import { api, ApiError } from "../api";
import { timeAgo, useLoader, usePolling } from "../hooks";
import { docRef } from "../refs";
import { MAX_RULE_CHARS, RULE_LEVELS, levelLabel, shorten } from "../rules";
import type { DocListItem, Project, Rule, RuleLength, RuleLevel, RuleSuggestion, RuleSuggestionAccept } from "../types";
import { DocModal } from "./DocModal";
import { DocLinkContext, Markdown, type DocLinks } from "./Markdown";
import { NoticedRules } from "./RuleSuggestions";

// Agents add and change rules mid-run (add_rule / update_rule), so keep the list current.
const POLL_MS = 5000;

/** Which rules to show: all of them, the ones for every project, or what one project's sessions get. */
type Filter = "all" | "everywhere" | number;

interface PanelProps {
  /** Open the session a rule was learned in. */
  onOpenRun: (projectId: number, runId: number) => void;
  /** Start filtered to this project (opened from its Overview). A new nonce applies it again. */
  focus?: { projectId: number | null; nonce: number } | null;
  /** A doc pop-up's "Open in Docs": that project's Docs tab, showing the doc. */
  onOpenDoc: (projectId: number, docId: number) => void;
}

/**
 * "What Mercury remembers" (Settings): the user's rules from every project in one list, by level, with the
 * suggestions waiting for an answer on top. Agents record rules when the user corrects them; here the user can
 * add, edit, forget, change a level, and move one between a project and every project.
 */
export function RememberedPanel({ onOpenRun, focus, onOpenDoc }: PanelProps) {
  const rules = useLoader(() => api.allRules(), []);
  const projects = useLoader(() => api.projects(), []);
  const [filter, setFilter] = useState<Filter>(focus?.projectId ?? "all");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (focus) setFilter(focus.projectId ?? "all");
  }, [focus]);

  const reloadRules = rules.reload;
  usePolling(reloadRules, POLL_MS);

  const projectList = useMemo(() => projects.data ?? [], [projects.data]);
  const projectNames = useMemo(() => new Map(projectList.map((p) => [p.id, p.name])), [projectList]);
  const selected = typeof filter === "number" ? projectList.find((p) => p.id === filter) ?? null : null;

  // How long the rules get, and what's cut: reloaded when the rules change, not on every poll.
  const rulesKey = (rules.data ?? []).map((r) => `${r.id}:${r.updated_at}:${r.project_id}`).join(",");
  const lengths = useLoader(async () => {
    if (filter === "all") {
      const all = await api.projects();
      return Promise.all(all.map(async (p) => ({ name: p.name, length: await api.rulesLength(p.id) })));
    }
    return [{ name: null, length: await api.rulesLength(filter === "everywhere" ? null : filter) }];
  }, [filter, rulesKey]);

  // Every project's docs, so doc refs (MER-D3) in rules and the rules docs list open the doc, as in a project's
  // tabs. Settings is outside any project, so it can't use ProjectView's DocLinksProvider.
  const allDocs = useLoader(async () => {
    const ps = await api.projects();
    const lists = await Promise.all(ps.map((p) => api.docs(p.id).catch(() => [] as DocListItem[])));
    return new Map(ps.map((p, i) => [p.id, lists[i]]));
  }, [rulesKey]);
  const [openDoc, setOpenDoc] = useState<{ projectId: number; docId: number } | null>(null);
  const linksFor = useCallback(
    (projectId: number | null | undefined): DocLinks | null => {
      const project = projectId != null ? projectList.find((p) => p.id === projectId) : undefined;
      if (!project) return null;
      const docs = allDocs.data?.get(project.id);
      return {
        projectKey: project.key,
        byRef: docs ? new Map(docs.map((d) => [docRef(project.key, d), d])) : null,
        open: (d) => setOpenDoc({ projectId: project.id, docId: d.id }),
      };
    },
    [projectList, allDocs.data],
  );

  // The project's rules docs, which its sessions get too (from before rules were separate items).
  const rulesDocs = (selected ? allDocs.data?.get(selected.id) ?? [] : []).filter(
    (d) => d.kind === "rules" && (d.status === "current" || d.status === "draft"),
  );

  /** Run a change, then reload. Returns whether it worked, so forms know to clear. */
  async function act(fn: () => Promise<unknown>): Promise<boolean> {
    try {
      await fn();
      setError(null);
      return true;
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      return false;
    } finally {
      void reloadRules();
    }
  }

  const list = (rules.data ?? []).filter((r) =>
    filter === "all" ? true : filter === "everywhere" ? r.project_id === null : r.project_id === filter || r.project_id === null,
  );

  return (
    <div className="rules">
      <p className="faint rules-intro">
        How you like to work, as agents have picked it up. Every session gets these. Agents add to this when you correct
        them or say how you want things done; change or forget anything here.
      </p>

      <NoticedRules
        project={null}
        projectNames={projectNames}
        docLinksFor={linksFor}
        onOpenRun={onOpenRun}
        onAnswered={() => void reloadRules()}
      />

      <div className="row rules-filter">
        <label htmlFor="rules-filter">Show</label>
        <select
          id="rules-filter"
          className="small"
          value={String(filter)}
          onChange={(e) => {
            const v = e.target.value;
            setFilter(v === "all" || v === "everywhere" ? v : Number(v));
          }}
        >
          <option value="all">Everything</option>
          <option value="everywhere">Just what every project gets</option>
          {projectList.map((p) => (
            <option key={p.id} value={p.id}>
              What {p.name} sessions get
            </option>
          ))}
        </select>
      </div>

      <AddRule
        projects={projectList}
        defaultProjectId={typeof filter === "number" ? filter : null}
        onAdd={(body) => act(() => api.createRule(body))}
      />
      {error && <p className="error-text">{error}</p>}
      {lengths.data?.map(({ name, length }, i) => (
        <LengthNotice key={name ?? i} length={length} project={name} quiet={filter === "all"} />
      ))}

      {!rules.data ? (
        rules.error ? <p className="error-text">Couldn't load: {rules.error}</p> : <p className="faint">Loading…</p>
      ) : list.length === 0 ? (
        <p className="faint rules-empty">
          Nothing yet. Agents add things here when you correct how they work or say how you like things done, or add one
          above.
        </p>
      ) : (
        RULE_LEVELS.map((level) => {
          const items = list.filter((r) => r.level === level.value);
          if (!items.length) return null;
          return (
            <section key={level.value} className="rules-level">
              <h4>
                {level.label} <span className="badge">{items.length}</span>
              </h4>
              <p className="faint rules-level-hint">{level.hint}</p>
              <ul className="rules-list">
                {items.map((r) => (
                  // Refs link to the rule's project's docs; an app-wide rule's, to where it was learned.
                  <DocLinkContext.Provider key={r.id} value={linksFor(r.project_id ?? r.source_project_id)}>
                    <RuleItem
                      rule={r}
                      projects={projectList}
                      projectNames={projectNames}
                      onOpenRun={onOpenRun}
                      onChange={(changes) => act(() => api.updateRule(r.id, changes))}
                      onDelete={() => act(() => api.deleteRule(r.id))}
                    />
                  </DocLinkContext.Provider>
                ))}
              </ul>
            </section>
          );
        })
      )}

      {selected && rulesDocs.length > 0 && (
        <div className="rules-docs faint">
          <DocLinkContext.Provider value={linksFor(selected.id)}>
            <Markdown>
              {`${selected.name} sessions also get ${rulesDocs.length === 1 ? "this rules doc" : `these ${rulesDocs.length} rules docs`}, ` +
                "from before Mercury kept these as separate items. You can copy them in here and then archive the docs.\n\n" +
                rulesDocs.map((d) => `- ${docRef(selected.key, d)} ${d.title}`).join("\n")}
            </Markdown>
          </DocLinkContext.Provider>
        </div>
      )}

      {openDoc && (
        // Refs inside the pop-up switch it to that doc, within the same project.
        <DocLinkContext.Provider value={linksFor(openDoc.projectId)}>
          <DocModal
            key={openDoc.docId}
            docId={openDoc.docId}
            projectKey={projectList.find((p) => p.id === openDoc.projectId)?.key ?? ""}
            docs={allDocs.data?.get(openDoc.projectId) ?? []}
            onOpen={(docId) => setOpenDoc({ ...openDoc, docId })}
            onOpenInDocs={() => {
              setOpenDoc(null);
              onOpenDoc(openDoc.projectId, openDoc.docId);
            }}
            onClose={() => setOpenDoc(null)}
          />
        </DocLinkContext.Provider>
      )}
    </div>
  );
}

/** quiet: only speak up when something is long or cut (the "Everything" view checks every project). */
function LengthNotice({ length: l, project, quiet }: { length: RuleLength; project: string | null; quiet: boolean }) {
  if (l.rules === 0 && l.docs === 0) return null;
  if (quiet && l.status !== "cut" && l.status !== "long") return null;
  const whose = project ? `${project}: ` : "";
  const size = `${l.total_chars.toLocaleString()} characters`;
  const what = `${l.rules} item${l.rules === 1 ? "" : "s"}${l.docs ? ` and ${l.docs} rules doc${l.docs === 1 ? "" : "s"}` : ""}, ${size}`;
  const tidy = "Tidy up: merge ones that say the same thing, shorten long ones, and forget ones that don't matter anymore.";
  if (l.status === "cut") {
    const parts = [];
    if (l.cut_rules) parts.push(`${l.cut_rules} left out`);
    if (l.cut_whys) parts.push(`${l.cut_whys} sent without ${l.cut_whys === 1 ? "its" : "their"} why`);
    return (
      <div className="rules-notice cut">
        <b>{whose}Not everything reaches sessions in full</b> ({parts.join(", ")}). Usually and Leaning share{" "}
        {l.budget.toLocaleString()} characters, and Leaning goes first; Always is never cut. {tidy}
        <div className="faint">{what} before the cut.</div>
      </div>
    );
  }
  if (l.status === "long") {
    return (
      <div className="rules-notice long">
        <b>{whose}This is getting long</b> ({what}). Long lists get followed less reliably. {tidy}
      </div>
    );
  }
  return <p className="faint rules-size">{what} in every session.</p>;
}

function AddRule({
  projects,
  defaultProjectId,
  onAdd,
}: {
  projects: Project[];
  defaultProjectId: number | null;
  onAdd: (body: Parameters<typeof api.createRule>[0]) => Promise<boolean>;
}) {
  const [text, setText] = useState("");
  const [why, setWhy] = useState("");
  const [level, setLevel] = useState<RuleLevel>("usually");
  const [projectId, setProjectId] = useState<number | null>(defaultProjectId);
  const [busy, setBusy] = useState(false);

  useEffect(() => setProjectId(defaultProjectId), [defaultProjectId]);

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!text.trim()) return;
    setBusy(true);
    const ok = await onAdd({ text, why, level, project_id: projectId });
    setBusy(false);
    if (ok) {
      setText("");
      setWhy("");
    }
  }

  return (
    <form className="card rules-add" onSubmit={submit}>
      <input
        placeholder="Tell Mercury something to remember, e.g. “Run the tests before finishing”"
        value={text}
        maxLength={MAX_RULE_CHARS}
        onChange={(e) => setText(e.target.value)}
      />
      {text.trim() && (
        <input placeholder="Why (optional, helps agents with edge cases)" value={why} maxLength={MAX_RULE_CHARS} onChange={(e) => setWhy(e.target.value)} />
      )}
      <div className="row">
        <select className="small" value={level} onChange={(e) => setLevel(e.target.value as RuleLevel)} aria-label="Level">
          {RULE_LEVELS.map((l) => (
            <option key={l.value} value={l.value}>
              {l.label}
            </option>
          ))}
        </select>
        <ScopeSelect projects={projects} value={projectId} onChange={setProjectId} />
        <span className="spacer" />
        <button className="btn primary small" type="submit" disabled={busy || !text.trim()}>
          Remember
        </button>
      </div>
    </form>
  );
}

function ScopeSelect({ projects, value, onChange }: { projects: Project[]; value: number | null; onChange: (id: number | null) => void }) {
  return (
    <select
      className="small"
      value={value ?? ""}
      onChange={(e) => onChange(e.target.value ? Number(e.target.value) : null)}
      aria-label="Applies to"
      title="Applies to"
    >
      <option value="">Every project</option>
      {projects.map((p) => (
        <option key={p.id} value={p.id}>
          Only {p.name}
        </option>
      ))}
    </select>
  );
}

function RuleItem({
  rule,
  projects,
  projectNames,
  onOpenRun,
  onChange,
  onDelete,
}: {
  rule: Rule;
  projects: Project[];
  projectNames: Map<number, string>;
  onOpenRun: (projectId: number, runId: number) => void;
  onChange: (changes: Parameters<typeof api.updateRule>[1]) => Promise<boolean>;
  onDelete: () => Promise<boolean>;
}) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(rule.text);
  const [why, setWhy] = useState(rule.why);

  function startEdit() {
    setText(rule.text);
    setWhy(rule.why);
    setEditing(true);
  }

  async function save(e: FormEvent) {
    e.preventDefault();
    if (await onChange({ text, why })) setEditing(false);
  }

  if (editing) {
    return (
      <li className="rule-item editing">
        <form onSubmit={save} onKeyDown={(e) => e.key === "Escape" && setEditing(false)}>
          <input value={text} maxLength={MAX_RULE_CHARS} onChange={(e) => setText(e.target.value)} autoFocus aria-label="Wording" />
          <input value={why} maxLength={MAX_RULE_CHARS} placeholder="Why (optional)" onChange={(e) => setWhy(e.target.value)} aria-label="Why" />
          <div className="row">
            <span className="spacer" />
            <button className="btn small" type="button" onClick={() => setEditing(false)}>
              Cancel
            </button>
            <button className="btn primary small" type="submit" disabled={!text.trim()}>
              Save
            </button>
          </div>
        </form>
      </li>
    );
  }

  const sourceProject = rule.source_project_id != null ? projectNames.get(rule.source_project_id) : undefined;
  const learnedIn =
    rule.source_run_id != null && rule.source_project_id != null ? (
      <>
        Learned in{" "}
        <button className="link-btn" title="Open the session" onClick={() => onOpenRun(rule.source_project_id!, rule.source_run_id!)}>
          {shorten(rule.source_title || "a session", 70)}
        </button>
        {sourceProject && <> in {sourceProject}</>}
        {" · "}
      </>
    ) : (
      "Added "
    );

  return (
    <li className="rule-item">
      <div className="rule-body">
        <div className="rule-text">
          <Markdown inline>{rule.text}</Markdown>
        </div>
        {rule.why && (
          <div className="rule-why faint">
            <Markdown inline>{`Why: ${rule.why}`}</Markdown>
          </div>
        )}
        <div className="rule-meta faint">
          <span>
            {learnedIn}
            {timeAgo(rule.created_at)}
          </span>
        </div>
      </div>
      <div className="rule-actions">
        <select
          className="small"
          value={rule.level}
          onChange={(e) => void onChange({ level: e.target.value as RuleLevel })}
          aria-label="Level"
          title="Level"
        >
          {RULE_LEVELS.map((l) => (
            <option key={l.value} value={l.value}>
              {l.label}
            </option>
          ))}
        </select>
        <ScopeSelect projects={projects} value={rule.project_id} onChange={(id) => void onChange({ project_id: id })} />
        <button className="btn small ghost" onClick={startEdit} title="Edit">
          Edit
        </button>
        <button
          className="btn small ghost danger"
          onClick={() => confirm(`Forget this?\n\n${rule.text}`) && void onDelete()}
          title="Mercury stops telling agents this"
        >
          Forget
        </button>
      </div>
    </li>
  );
}

// --------------------------------------------------------------------------- in a session

/** The rule an add_rule / update_rule call returned (its JSON), or null. */
function ruleOf(content: unknown): { id: number; text?: string; why?: string; level?: RuleLevel; scope?: string } | null {
  if (typeof content !== "string") return null;
  try {
    const data = JSON.parse(content);
    if (data && typeof data.id === "number") return data;
  } catch {
    /* not JSON */
  }
  return null;
}

/**
 * In place of an agent's add_rule / update_rule call: what Mercury will remember, as it is now, with Edit and
 * Undo (for one just added) or Forget. So the user sees it happen where it happens, without a separate page.
 */
export function RememberedCard({
  added,
  content,
  projectId,
}: {
  /** add_rule (Undo deletes it) rather than update_rule. */
  added: boolean;
  /** The tool result's text: the rule as JSON. */
  content: unknown;
  /** The session's project, for "This project". */
  projectId: number;
}) {
  const fromCall = ruleOf(content);
  const [rule, setRule] = useState<Rule | null>(null);
  const [gone, setGone] = useState(false);
  const [undone, setUndone] = useState(false); // forgotten from this card, rather than elsewhere later
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState("");
  const [why, setWhy] = useState("");
  const [error, setError] = useState<string | null>(null);
  const id = fromCall?.id;

  const load = useCallback(async () => {
    if (id == null) return;
    try {
      setRule(await api.rule(id));
      setGone(false);
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) setGone(true);
    }
  }, [id]);
  useEffect(() => void load(), [load]);

  if (!fromCall) return null;
  const shown = {
    text: rule?.text ?? fromCall.text ?? "",
    why: rule?.why ?? fromCall.why ?? "",
    level: rule?.level ?? fromCall.level ?? "usually",
    everywhere: rule ? rule.project_id === null : fromCall.scope === "everywhere",
  };

  async function change(fn: () => Promise<unknown>): Promise<boolean> {
    try {
      await fn();
      setError(null);
      return true;
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      return false;
    } finally {
      await load();
    }
  }

  async function save(e: FormEvent) {
    e.preventDefault();
    if (await change(() => api.updateRule(fromCall!.id, { text, why }))) setEditing(false);
  }

  async function forget() {
    if (!added && !confirm(`Forget this?\n\n${shown.text}`)) return;
    if (await change(() => api.deleteRule(fromCall!.id))) setUndone(true);
  }

  return (
    <div className={`ev-remembered ${gone ? "gone" : ""}`}>
      <div className="ev-remembered-head">
        <span>📌 {gone ? (undone && added ? "Undone" : "Forgotten") : added ? "Mercury will remember" : "Mercury updated what it remembers"}</span>
        {!gone && (
          <>
            <span className="badge" title="Level">{levelLabel(shown.level)}</span>
            <span className="badge">{shown.everywhere ? "Every project" : "This project"}</span>
          </>
        )}
      </div>
      {editing ? (
        <form className="ev-remembered-edit" onSubmit={save} onKeyDown={(e) => e.key === "Escape" && setEditing(false)}>
          <input value={text} maxLength={MAX_RULE_CHARS} onChange={(e) => setText(e.target.value)} autoFocus aria-label="Wording" />
          <input value={why} maxLength={MAX_RULE_CHARS} placeholder="Why (optional)" onChange={(e) => setWhy(e.target.value)} aria-label="Why" />
          <div className="row">
            <select
              className="small"
              value={shown.level}
              onChange={(e) => void change(() => api.updateRule(fromCall.id, { level: e.target.value as RuleLevel }))}
              aria-label="Level"
            >
              {RULE_LEVELS.map((l) => (
                <option key={l.value} value={l.value}>
                  {l.label}
                </option>
              ))}
            </select>
            <select
              className="small"
              value={shown.everywhere ? "all" : "here"}
              onChange={(e) => void change(() => api.updateRule(fromCall.id, { project_id: e.target.value === "all" ? null : projectId }))}
              aria-label="Applies to"
            >
              <option value="here">This project</option>
              <option value="all">Every project</option>
            </select>
            <span className="spacer" />
            <button className="btn small" type="button" onClick={() => setEditing(false)}>
              Cancel
            </button>
            <button className="btn primary small" type="submit" disabled={!text.trim()}>
              Save
            </button>
          </div>
        </form>
      ) : (
        <>
          <div className={`rule-text ${gone ? "faint" : ""}`}>
            <Markdown inline>{shown.text}</Markdown>
          </div>
          {shown.why && !gone && (
            <div className="rule-why faint">
              <Markdown inline>{`Why: ${shown.why}`}</Markdown>
            </div>
          )}
          {!gone && (
            <div className="row ev-remembered-actions">
              <span className="faint">Every session gets this from now on. Change it anytime in Settings.</span>
              <span className="spacer" />
              <button
                className="btn small ghost"
                onClick={() => {
                  setText(shown.text);
                  setWhy(shown.why);
                  setEditing(true);
                }}
              >
                Edit
              </button>
              <button className="btn small ghost" onClick={() => void forget()} title={added ? "Don't remember this" : "Mercury stops telling agents this"}>
                {added ? "Undo" : "Forget"}
              </button>
            </div>
          )}
        </>
      )}
      {error && <p className="error-text">{error}</p>}
    </div>
  );
}

// An offer waits for the user, here or on the project's Overview; look now and then in case it was answered there.
const OFFER_POLL_MS = 20000;

function offerOf(content: unknown): { suggestion: number; text?: string; why?: string; level?: RuleLevel; scope?: string } | null {
  if (typeof content !== "string") return null;
  try {
    const data = JSON.parse(content);
    if (data && typeof data.suggestion === "number") return data;
  } catch {
    /* not JSON */
  }
  return null;
}

/**
 * In place of an agent's offer_rule call (MER-74): "Remember this?" for an answer the user gave to a choice that
 * will come up again, with a level and where it applies. Nothing is kept unless the user says so; once kept, it
 * turns into the usual "Mercury will remember" card. At most one per run (the tool refuses a second).
 */
export function RememberOffer({ content, projectId }: { content: unknown; projectId: number }) {
  const offer = offerOf(content);
  const [sug, setSug] = useState<RuleSuggestion | null>(null);
  const [gone, setGone] = useState(false); // its project or the suggestion itself was deleted
  const [level, setLevel] = useState<RuleLevel>(offer?.level ?? "usually");
  const [everywhere, setEverywhere] = useState(offer?.scope === "everywhere");
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(offer?.text ?? "");
  const [why, setWhy] = useState(offer?.why ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const id = offer?.suggestion;

  const load = useCallback(async () => {
    if (id == null) return;
    try {
      setSug(await api.ruleSuggestion(id));
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) setGone(true);
    }
  }, [id]);
  useEffect(() => void load(), [load]);
  usePolling(load, OFFER_POLL_MS, !!sug && sug.status === "pending");

  if (!offer || gone) return null;
  const original = { text: sug?.text ?? offer.text ?? "", why: sug?.why ?? offer.why ?? "" };

  if (sug?.status === "accepted" && sug.rule_id != null) {
    const kept = sug.rule;
    const asCall = JSON.stringify({
      id: sug.rule_id,
      text: kept?.text ?? sug.text,
      why: kept?.why ?? sug.why,
      level: kept?.level ?? sug.level,
      scope: (kept ? kept.project_id === null : sug.everywhere) ? "everywhere" : "project",
    });
    return <RememberedCard added content={asCall} projectId={projectId} />;
  }

  async function answer(fn: () => Promise<unknown>) {
    setBusy(true);
    try {
      await fn();
      setError(null);
      setEditing(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
      await load();
    }
  }

  function remember(e?: FormEvent) {
    e?.preventDefault();
    if (!text.trim() || id == null) return;
    const body: RuleSuggestionAccept = { level, everywhere };
    if (text !== original.text) body.text = text;
    if (why !== original.why) body.why = why;
    void answer(() => api.acceptRuleSuggestion(id, body));
  }

  if (sug?.status === "dismissed") {
    return (
      <div className="ev-remembered gone">
        <div className="ev-remembered-head">
          <span>📌 Not remembered</span>
        </div>
        <div className="rule-text faint">
          <Markdown inline>{original.text}</Markdown>
        </div>
      </div>
    );
  }

  return (
    <div className="ev-remembered offer">
      <div className="ev-remembered-head">
        <span>📌 Remember this for next time?</span>
      </div>
      {editing ? (
        <form className="ev-remembered-edit" onSubmit={remember} onKeyDown={(e) => e.key === "Escape" && setEditing(false)}>
          <input value={text} maxLength={MAX_RULE_CHARS} onChange={(e) => setText(e.target.value)} autoFocus aria-label="Wording" />
          <input value={why} maxLength={MAX_RULE_CHARS} placeholder="Why (optional)" onChange={(e) => setWhy(e.target.value)} aria-label="Why" />
        </form>
      ) : (
        <>
          <div className="rule-text">
            <Markdown inline>{text}</Markdown>
          </div>
          {why && (
            <div className="rule-why faint">
              <Markdown inline>{`Why: ${why}`}</Markdown>
            </div>
          )}
        </>
      )}
      <div className="row ev-remembered-actions">
        <select
          className="small"
          value={level}
          onChange={(e) => setLevel(e.target.value as RuleLevel)}
          aria-label="Level"
          title={RULE_LEVELS.find((l) => l.value === level)?.hint}
        >
          {RULE_LEVELS.map((l) => (
            <option key={l.value} value={l.value}>
              {l.label}
            </option>
          ))}
        </select>
        <select className="small" value={everywhere ? "all" : "here"} onChange={(e) => setEverywhere(e.target.value === "all")} aria-label="Applies to">
          <option value="here">This project</option>
          <option value="all">Every project</option>
        </select>
        <span className="spacer" />
        {!editing && (
          <button className="btn small ghost" disabled={busy} onClick={() => setEditing(true)}>
            Edit
          </button>
        )}
        <button
          className="btn small ghost"
          disabled={busy || id == null}
          title="Don't remember this, and don't offer it again"
          onClick={() => id != null && void answer(() => api.dismissRuleSuggestion(id))}
        >
          No thanks
        </button>
        <button className="btn primary small" disabled={busy || !text.trim()} onClick={() => remember()}>
          Remember
        </button>
      </div>
      {error && <p className="error-text">{error}</p>}
    </div>
  );
}
