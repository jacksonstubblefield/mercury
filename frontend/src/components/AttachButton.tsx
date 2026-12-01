/** Puts `paths` where the cursor is (over any selection), quoted and set off from the text around them. */
function insertPaths(box: HTMLTextAreaElement, paths: string[]) {
  const { selectionStart: start, selectionEnd: end, value } = box;
  const before = start > 0 && !/\s/.test(value[start - 1]) ? " " : "";
  const after = /^\s/.test(value.slice(end)) ? "" : " ";
  // Quoted because Windows paths often have spaces; one per line when there are several.
  box.setRangeText(before + paths.map((p) => `"${p}"`).join("\n") + after, start, end, "end");
}

/**
 * "Attach" for a message box: pick files and add their paths to the message, for the agent to open
 * itself. Nothing is uploaded or copied. Needs the desktop shell, so it's absent in a plain browser.
 */
export function AttachButton({
  textarea,
  onChange,
  className = "",
  disabled,
}: {
  textarea: React.RefObject<HTMLTextAreaElement | null>;
  /** Gets the message box's new text. */
  onChange: (text: string) => void;
  className?: string;
  disabled?: boolean;
}) {
  if (!window.mercury?.pickFiles) return null;

  async function attach() {
    const paths = await window.mercury!.pickFiles();
    const box = textarea.current; // gone if the user switched sessions in the meantime
    if (!box || !paths.length) return;
    insertPaths(box, paths);
    onChange(box.value);
    box.focus();
  }

  return (
    <button
      type="button"
      className={`btn ${className}`}
      disabled={disabled}
      onClick={() => void attach()}
      title="Add a file's path to your message, for Claude to open"
    >
      📎 Attach
    </button>
  );
}
