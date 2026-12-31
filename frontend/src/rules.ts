// Shared bits for the user's rules, shown to people as "What Mercury remembers" (agents still call them rules).
import type { RuleLevel } from "./types";

export const MAX_RULE_CHARS = 500; // services/rules.py MAX_TEXT_CHARS / MAX_WHY_CHARS

export const RULE_LEVELS: { value: RuleLevel; label: string; hint: string }[] = [
  {
    value: "always",
    label: "Always",
    hint: "Followed every time. When an agent can't, it stops and asks you.",
  },
  {
    value: "usually",
    label: "Usually",
    hint: "The default. An agent can go another way for a good reason, and says so.",
  },
  {
    value: "leaning",
    label: "Leaning",
    hint: "Tie-breakers, never a reason to go against what you ask. Dropped first if the list gets long.",
  },
];

export const levelLabel = (l: RuleLevel) => RULE_LEVELS.find((x) => x.value === l)?.label ?? l;

export function shorten(text: string, n: number): string {
  const one = text.split("\n")[0].trim();
  return one.length > n ? one.slice(0, n - 1) + "…" : one;
}
