import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";

/**
 * Focus mode (MER-67): only the conversation with the agent on screen, for narrow (e.g. vertical) monitors.
 * The app sidebar, project header, session list, usage gauge and Files changed panel are hidden.
 *
 * The user's choice is remembered, but it only applies while a conversation is open: anything that
 * leaves the conversation (Set up run…, Open in Docs) shows the normal layout again, so the user is
 * never stuck on a page without its navigation.
 */
interface FocusMode {
  /** The user turned focus mode on (it shows only while a conversation is open). */
  on: boolean;
  setOn: (on: boolean) => void;
  /** A conversation is on screen; call the returned function when it goes away. */
  register: () => () => void;
}

const FOCUS_KEY = "mercury.focusMode";

const FocusModeContext = createContext<FocusMode>({ on: false, setOn: () => {}, register: () => () => {} });

export const FocusModeProvider = FocusModeContext.Provider;

export function useFocusMode(): FocusMode {
  return useContext(FocusModeContext);
}

/** App-level state. `active` is true while focus mode is on and a conversation is open. */
export function useFocusModeState(): { value: FocusMode; active: boolean } {
  const [on, setOnState] = useState(() => {
    try {
      return localStorage.getItem(FOCUS_KEY) === "1";
    } catch {
      return false;
    }
  });
  const [shown, setShown] = useState(0);
  const setOn = useCallback((next: boolean) => {
    setOnState(next);
    try {
      localStorage.setItem(FOCUS_KEY, next ? "1" : "0");
    } catch {
      /* storage unavailable: it just won't be remembered */
    }
  }, []);
  const register = useCallback(() => {
    setShown((n) => n + 1);
    return () => setShown((n) => n - 1);
  }, []);
  const value = useMemo(() => ({ on, setOn, register }), [on, setOn, register]);
  return { value, active: on && shown > 0 };
}

/** Ctrl+Shift+F (Cmd+Shift+F on a Mac) toggles focus mode while a conversation is open. */
export function useFocusShortcut() {
  const { on, setOn } = useFocusMode();
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.shiftKey && !e.altKey && e.key.toLowerCase() === "f") {
        e.preventDefault();
        setOn(!on);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [on, setOn]);
}
