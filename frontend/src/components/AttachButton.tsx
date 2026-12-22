/** Puts `paths` where the cursor is (over any selection), quoted and set off from the text around them. */
function insertPaths(box: HTMLTextAreaElement, paths: string[]) {
  const { selectionStart: start, selectionEnd: end, value } = box;
  const before = start > 0 && !/\s/.test(value[start - 1]) ? " " : "";
  const after = /^\s/.test(value.slice(end)) ? "" : " ";
  // Quoted because Windows paths often have spaces; one per line when there are several.
  box.setRangeText(before + paths.map((p) => `"${p}"`).join("\n") + after, start, end, "end");
}

/**
 * `text` with `paths` added at the end, quoted, one per line. A blank line sets them off from the text
 * before, unless that ends with paths already.
 */
export function appendPaths(text: string, paths: string[]): string {
  const quoted = paths.map((p) => `"${p}"`).join("\n");
  const rest = text.replace(/\s+$/, "");
  if (!rest) return quoted;
  return `${rest}${/(^|\n)"[^"\n]+"$/.test(rest) ? "\n" : "\n\n"}${quoted}`;
}

/**
 * "Attach" for a message box: pick files and add their paths to the message, for the agent to open
 * itself. Nothing is uploaded or copied. Needs the desktop shell, so it's absent in a plain browser.
 * Pass `onPaths` to place the paths yourself instead.
 */
export function AttachButton({
  textarea,
  onChange,
  onPaths,
  className = "",
  disabled,
  title = "Add a file's path to your message, for Claude to open",
}: {
  textarea?: React.RefObject<HTMLTextAreaElement | null>;
  /** Gets the message box's new text. */
  onChange?: (text: string) => void;
  onPaths?: (paths: string[]) => void;
  className?: string;
  disabled?: boolean;
  title?: string;
}) {
  if (!window.mercury?.pickFiles) return null;

  async function attach() {
    const paths = await window.mercury!.pickFiles();
    if (!paths.length) return;
    if (onPaths) return onPaths(paths);
    const box = textarea?.current; // gone if the user switched sessions in the meantime
    if (!box) return;
    insertPaths(box, paths);
    onChange?.(box.value);
    box.focus();
  }

  return (
    <button type="button" className={`btn ${className}`} disabled={disabled} onClick={() => void attach()} title={title}>
      📎 Attach
    </button>
  );
}
