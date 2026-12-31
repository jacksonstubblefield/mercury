import { createContext, useContext, useMemo, type ReactNode } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { Element, ElementContent } from "hast";
import type { Nodes, Parent, PhrasingContent, Root } from "mdast";
import { openExternal } from "../api";
import { taskRef } from "../refs";
import type { DocListItem, Task } from "../types";
import { CommandContext, RunnableCode, shellFor } from "./RunnableCode";

/**
 * Lets Markdown below it turn task refs (MER-12) into links that open the task (MER-26).
 * Views that can show a task (the Agents tab, the board, the task modal) provide it, and ProjectView
 * provides a fallback for the rest, such as docs (useProjectTaskLinks, MER-39).
 */
export interface TaskLinks {
  projectKey: string;
  /** The project's tasks by ref; null until they've loaded. */
  byRef: Map<string, Task> | null;
  open: (task: Task) => void;
}

export const TaskLinkContext = createContext<TaskLinks | null>(null);

export function taskLinks(projectKey: string, tasks: Task[] | null | undefined, open: (task: Task) => void): TaskLinks {
  return { projectKey, byRef: tasks ? new Map(tasks.map((t) => [taskRef(projectKey, t), t])) : null, open };
}

/**
 * The same for doc refs (MER-D3, MER-37): ProjectView provides it, so they open the doc in a pop-up over any tab.
 * The doc's own pop-up and editor drop it from byRef (withoutDoc), so a doc doesn't link to itself.
 */
export interface DocLinks {
  projectKey: string;
  /** The project's docs by ref; null until they've loaded. */
  byRef: Map<string, DocListItem> | null;
  open: (doc: DocListItem) => void;
}

export const DocLinkContext = createContext<DocLinks | null>(null);

export function withoutDoc(links: DocLinks | null, docId: number): DocLinks | null {
  if (!links?.byRef) return links;
  return { ...links, byRef: new Map([...links.byRef].filter(([, d]) => d.id !== docId)) };
}

// The ref travels on the link as a data attribute: react-markdown strips URLs with unknown schemes.
const TASK_ATTR = "data-task-ref";
const DOC_ATTR = "data-doc-ref";

function refLink(ref: string, isDoc: boolean, children: PhrasingContent[]): PhrasingContent {
  const hProperties = isDoc ? { dataDocRef: ref } : { dataTaskRef: ref };
  return { type: "link", url: "", children, data: { hProperties } } as PhrasingContent;
}

/**
 * Remark plugin: wraps this project's task refs (KEY-12) and/or doc refs (KEY-D3) in links,
 * in text and in inline code that is just a ref. Refs already in links, and in code blocks, are left alone.
 */
function remarkRefs(projectKey: string, tasks: boolean, docs: boolean) {
  // The key is 2-4 letters or digits (PROJECT_KEY_RE), so it needs no escaping.
  const num = tasks && docs ? "D?\\d+" : docs ? "D\\d+" : "\\d+";
  const re = new RegExp(`\\b${projectKey}-${num}\\b`, "g");
  const whole = new RegExp(`^${projectKey}-${num}$`);
  const isDoc = (ref: string) => ref.charAt(projectKey.length + 1) === "D";

  function walk(node: Nodes) {
    if (node.type === "link" || node.type === "linkReference" || !("children" in node)) return;
    const parent = node as Parent;
    const out: Nodes[] = [];
    for (const child of parent.children as Nodes[]) {
      if (child.type === "text") {
        let last = 0;
        for (const m of child.value.matchAll(re)) {
          if (m.index > last) out.push({ type: "text", value: child.value.slice(last, m.index) });
          out.push(refLink(m[0], isDoc(m[0]), [{ type: "text", value: m[0] }]));
          last = m.index + m[0].length;
        }
        if (last === 0) out.push(child);
        else if (last < child.value.length) out.push({ type: "text", value: child.value.slice(last) });
      } else if (child.type === "inlineCode" && whole.test(child.value)) {
        out.push(refLink(child.value, isDoc(child.value), [child]));
      } else {
        walk(child);
        out.push(child);
      }
    }
    parent.children = out as Parent["children"];
  }

  return () => (tree: Root) => walk(tree);
}

function RefLink({ title, onOpen, children }: { title: string; onOpen: () => void; children: ReactNode }) {
  return (
    <a
      href="#"
      className="task-ref"
      title={title}
      onClick={(e) => {
        e.preventDefault();
        e.stopPropagation(); // e.g. a session summary that opens its session when clicked
        onOpen();
      }}
    >
      {children}
    </a>
  );
}

function textOf(node: ElementContent): string {
  if (node.type === "text") return node.value;
  return node.type === "element" ? node.children.map(textOf).join("") : "";
}

/** A fenced block tagged with a shell language (```powershell, ```bash, ...): its shell and text. */
function shellBlock(pre: Element | undefined) {
  const code = pre?.children.find((c): c is Element => c.type === "element" && c.tagName === "code");
  const classes = code?.properties.className;
  const lang = Array.isArray(classes)
    ? classes.map(String).find((c) => c.startsWith("language-"))?.slice("language-".length)
    : undefined;
  const shell = shellFor(lang);
  return code && shell ? { shell, code: textOf(code) } : null;
}

/** inline: one short line (a rule, a suggestion) that sits in its own text, without paragraph spacing. */
export function Markdown({ children, inline = false }: { children: string; inline?: boolean }) {
  const links = useContext(TaskLinkContext);
  const docLinks = useContext(DocLinkContext);
  const commands = useContext(CommandContext);
  const key = links?.projectKey ?? docLinks?.projectKey;
  const plugins = useMemo(
    () => (key ? [remarkGfm, remarkRefs(key, !!links, !!docLinks)] : [remarkGfm]),
    [key, !!links, !!docLinks], // eslint-disable-line react-hooks/exhaustive-deps
  );
  return (
    <div className={inline ? "markdown inline" : "markdown"}>
      <ReactMarkdown
        remarkPlugins={plugins}
        components={{
          pre: ({ node, children, ...props }) => {
            const block = commands ? shellBlock(node) : null;
            const pre = <pre {...props}>{children}</pre>;
            if (!commands || !block?.code.trim()) return pre;
            return (
              <RunnableCode projectId={commands.projectId} shell={block.shell} code={block.code}>
                {pre}
              </RunnableCode>
            );
          },
          a: ({ href, children, ...props }) => {
            const attrs = props as Record<string, unknown>;
            const ref = attrs[TASK_ATTR];
            if (typeof ref === "string") {
              const task = links?.byRef?.get(ref);
              // Not on the board (or not loaded yet): plain text, not a dead link.
              if (!task) return <>{children}</>;
              return (
                <RefLink title={`Open ${ref}: ${task.title}`} onOpen={() => links?.open(task)}>
                  {children}
                </RefLink>
              );
            }
            const docRef = attrs[DOC_ATTR];
            if (typeof docRef === "string") {
              const doc = docLinks?.byRef?.get(docRef);
              // Deleted, or the docs haven't loaded yet: plain text.
              if (!doc) return <>{children}</>;
              return (
                <RefLink title={`Open ${docRef}: ${doc.title}`} onOpen={() => docLinks?.open(doc)}>
                  {children}
                </RefLink>
              );
            }
            return (
              <a
                href={href}
                onClick={(e) => {
                  e.preventDefault();
                  if (href) openExternal(href);
                }}
              >
                {children}
              </a>
            );
          },
        }}
      >
        {children}
      </ReactMarkdown>
    </div>
  );
}
