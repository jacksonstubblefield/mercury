import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api";
import type { SkillInfo } from "../types";

/*
 * Skills in the message box. The user can't type /skill into a terminal in Mercury, so the
 * composers list the skills Claude Code would load for the project: a "Skills" button to browse
 * them, and a menu while a message starts with "/". Picking one puts "/name " at the start of
 * the message; Claude Code expands it when the message is sent, as it does in the terminal.
 */

const CACHE_MS = 120_000;
const cache = new Map<number, { at: number; skills: Promise<SkillInfo[]> }>();

/** The project's skills, shared by every composer and kept for a couple of minutes. */
function loadSkills(projectId: number, refresh = false): Promise<SkillInfo[]> {
  const hit = cache.get(projectId);
  if (hit && !refresh && Date.now() - hit.at < CACHE_MS) return hit.skills;
  const skills = api.skills(projectId, refresh);
  cache.set(projectId, { at: Date.now(), skills });
  skills.catch(() => cache.get(projectId)?.skills === skills && cache.delete(projectId)); // try again next time
  return skills;
}

type Loaded = { state: "idle" | "loading" } | { state: "ready"; skills: SkillInfo[] } | { state: "error"; message: string };

function useProjectSkills(projectId: number) {
  const [loaded, setLoaded] = useState<Loaded>({ state: "idle" });
  const current = useRef(projectId);
  current.current = projectId;

  useEffect(() => setLoaded({ state: "idle" }), [projectId]);

  const load = useCallback(
    (refresh = false) => {
      setLoaded((now) => (now.state === "ready" && !refresh ? now : { state: "loading" }));
      loadSkills(projectId, refresh).then(
        (skills) => current.current === projectId && setLoaded({ state: "ready", skills }),
        (e: unknown) =>
          current.current === projectId &&
          setLoaded({ state: "error", message: e instanceof Error ? e.message : String(e) }),
      );
    },
    [projectId],
  );
  return { loaded, load };
}

/** While the message is just "/" and a (partial) name, that name. */
function slashQuery(text: string): string | null {
  const m = /^\/([^\s/]*)$/.exec(text);
  return m ? m[1] : null;
}

/** Skills matching `query`: names starting with it first, then names containing it, then (when browsing) descriptions. */
function matching(skills: SkillInfo[], query: string, descriptions: boolean): SkillInfo[] {
  const q = query.trim().toLowerCase();
  if (!q) return skills;
  const starts: SkillInfo[] = [];
  const contains: SkillInfo[] = [];
  const described: SkillInfo[] = [];
  for (const s of skills) {
    const name = s.name.toLowerCase();
    if (name.startsWith(q)) starts.push(s);
    else if (name.includes(q)) contains.push(s);
    else if (descriptions && s.description.toLowerCase().includes(q)) described.push(s);
  }
  return [...starts, ...contains, ...described];
}

/** Puts "/name " at the start of the message, in place of any /command already there. */
function withSkill(text: string, name: string): { text: string; cursor: number } {
  const rest = text.replace(/^\/\S*\s*/, "");
  const head = `/${name} `;
  return { text: head + rest, cursor: head.length };
}

/**
 * The skill picker for one message box. Render `button` with the composer's buttons and `menu`
 * inside a `.skill-anchor` wrapper around the textarea, and call `onKeyDown` first in the textarea's
 * key handler: it returns true when it used the key (arrows, Enter or Tab to pick, Escape).
 */
export function useSkillPicker({
  projectId,
  textarea,
  text,
  onChange,
  disabled,
  placement = "above",
  small,
}: {
  projectId: number;
  textarea: React.RefObject<HTMLTextAreaElement | null>;
  text: string;
  onChange: (text: string) => void;
  disabled?: boolean;
  /** Where the menu opens relative to the textarea. */
  placement?: "above" | "below";
  small?: boolean;
}) {
  const { loaded, load } = useProjectSkills(projectId);
  const [browsing, setBrowsing] = useState(false);
  const [search, setSearch] = useState("");
  const [dismissed, setDismissed] = useState<string | null>(null); // the text the "/" menu was closed at
  const [focused, setFocused] = useState(false);
  const [active, setActive] = useState(0);
  const list = useRef<HTMLDivElement>(null);
  const wrapper = useRef<HTMLDivElement>(null);

  const typed = slashQuery(text);
  const slashOpen = !disabled && !browsing && focused && typed !== null && dismissed !== text;
  const open = !disabled && (browsing || slashOpen);
  const query = browsing ? search : typed ?? "";

  const skills = loaded.state === "ready" ? loaded.skills : [];
  const shown = useMemo(() => matching(skills, query, browsing), [skills, query, browsing]);

  useEffect(() => {
    if (open && loaded.state === "idle") load();
  }, [open, loaded.state, load]);
  useEffect(() => setActive(0), [query, browsing]);
  useEffect(() => {
    list.current?.querySelector(".skill-item.active")?.scrollIntoView({ block: "nearest" });
  }, [active]);

  // Track the textarea's focus, so the "/" menu only shows while the user is typing there.
  useEffect(() => {
    const box = textarea.current;
    if (!box) return;
    const onFocus = () => {
      setFocused(true);
      if (slashQuery(box.value) !== null && loaded.state === "idle") load();
    };
    const onBlur = () => setFocused(false);
    box.addEventListener("focus", onFocus);
    box.addEventListener("blur", onBlur);
    if (document.activeElement === box) setFocused(true);
    return () => {
      box.removeEventListener("focus", onFocus);
      box.removeEventListener("blur", onBlur);
    };
  }, [textarea, load, loaded.state]);

  // Clicking anywhere else closes the browser.
  useEffect(() => {
    if (!browsing) return;
    const onDown = (e: MouseEvent) => {
      const target = e.target as Node;
      if (wrapper.current?.contains(target) || (e.target as HTMLElement).closest?.(".skill-button")) return;
      setBrowsing(false);
    };
    document.addEventListener("mousedown", onDown);
    return () => document.removeEventListener("mousedown", onDown);
  }, [browsing]);

  function pick(skill: SkillInfo) {
    const box = textarea.current;
    const next = withSkill(box?.value ?? text, skill.name);
    onChange(next.text);
    setBrowsing(false);
    setSearch("");
    setDismissed(next.text);
    requestAnimationFrame(() => {
      const b = textarea.current;
      if (!b) return;
      b.focus();
      b.setSelectionRange(next.cursor, next.cursor);
    });
  }

  function close() {
    if (browsing) {
      setBrowsing(false);
      setSearch("");
      textarea.current?.focus();
    } else {
      setDismissed(text);
    }
  }

  /** Keys for the open menu; true if the key was used. */
  function navigate(e: React.KeyboardEvent): boolean {
    if (!open) return false;
    if (e.key === "Escape") {
      e.preventDefault();
      close();
      return true;
    }
    if (!shown.length) return false;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      const step = e.key === "ArrowDown" ? 1 : -1;
      setActive((i) => (i + step + shown.length) % shown.length);
      return true;
    }
    if ((e.key === "Enter" && !e.shiftKey) || e.key === "Tab") {
      e.preventDefault();
      pick(shown[Math.min(active, shown.length - 1)]);
      return true;
    }
    return false;
  }

  const button = (
    <button
      type="button"
      className={`btn skill-button ${small ? "small" : ""} ${browsing ? "active" : ""}`}
      disabled={disabled}
      onClick={() => {
        if (browsing) return close();
        setBrowsing(true);
        if (loaded.state === "error") load();
      }}
      title="Use one of Claude's skills (or type / in the message)"
    >
      / Skills
    </button>
  );

  const menu = open ? (
    <div className={`skill-menu ${placement}`} ref={wrapper} onMouseDown={(e) => !browsing && e.preventDefault()}>
      {browsing && (
        <div className="skill-search">
          <input
            autoFocus
            value={search}
            placeholder="Search skills…"
            onChange={(e) => setSearch(e.target.value)}
            onKeyDown={(e) => void navigate(e)}
          />
          <button
            type="button"
            className="btn small ghost"
            title="Look for new or changed skills"
            disabled={loaded.state === "loading"}
            onClick={() => load(true)}
          >
            ↻
          </button>
        </div>
      )}
      <div className="skill-list" ref={list}>
        {loaded.state === "loading" || loaded.state === "idle" ? (
          <p className="faint skill-note">Loading skills…</p>
        ) : loaded.state === "error" ? (
          <p className="error-text skill-note">
            {loaded.message}{" "}
            <a href="#" onClick={(e) => (e.preventDefault(), load(true))}>
              Try again
            </a>
          </p>
        ) : !skills.length ? (
          <p className="faint skill-note">
            No skills yet. Claude Code finds them in ~/.claude/skills and in the project's .claude/skills folder.
          </p>
        ) : !shown.length ? (
          <p className="faint skill-note">No skills match “{query}”.</p>
        ) : (
          shown.map((s, i) => (
            <button
              type="button"
              key={s.name}
              className={`skill-item ${i === active ? "active" : ""}`}
              onMouseEnter={() => setActive(i)}
              onClick={() => pick(s)}
              title={s.description}
            >
              <span className="skill-name">
                /{s.name}
                {s.argument_hint && <span className="faint"> {s.argument_hint}</span>}
                {s.source && <span className="skill-source">{s.source}</span>}
              </span>
              {s.description && <span className="skill-desc faint">{s.description}</span>}
            </button>
          ))
        )}
      </div>
      {!browsing && shown.length > 0 && (
        <p className="faint skill-note skill-keys">↑↓ to choose · Enter or Tab to use · Esc to close</p>
      )}
    </div>
  ) : null;

  return { button, menu, onKeyDown: navigate };
}
