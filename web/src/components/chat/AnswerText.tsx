/** A model's words, drawn from Markdown: headings, lists, tables, code.
 *
 * The words are untrusted. HTML in them stays text (react-markdown builds
 * elements, never markup), a picture is named and not loaded, so an answer
 * cannot make the browser call anywhere, and a link to somewhere else opens a
 * new tab. A link to a page of this app moves within it.
 */

import { isValidElement, memo, useState, type ReactNode } from "react";
import Markdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { Link } from "react-router-dom";
import { Check, Copy } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { copyText } from "@/lib/clipboard";
import { cn } from "@/lib/utils";
import { IconButton } from "@/ui";

function plain(node: ReactNode): string {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(plain).join("");
  if (isValidElement<{ children?: ReactNode }>(node)) return plain(node.props.children);
  return "";
}

function CodeBlock({ children }: { children?: ReactNode }) {
  const { t } = useI18n();
  const [copied, setCopied] = useState(false);
  const child = Array.isArray(children) ? children[0] : children;
  const className = isValidElement<{ className?: string }>(child) ? (child.props.className ?? "") : "";
  const language = /language-(\S+)/.exec(className)?.[1] ?? "";
  const text = plain(children).replace(/\n$/, "");
  return (
    <div className="overflow-hidden rounded-md border border-line bg-bg2" data-testid="answer-code">
      <div className="flex items-center justify-between gap-2 border-b border-line py-0.5 pl-2.5 pr-1 text-[12px] text-muted">
        <span>{language}</span>
        <IconButton
          size="sm"
          icon={copied ? Check : Copy}
          label={copied ? t("playground.copied") : t("playground.copy")}
          className="h-7 w-7 border-transparent"
          onClick={() =>
            void copyText(text).then((done) => {
              if (!done) return;
              setCopied(true);
              setTimeout(() => setCopied(false), 1500);
            })
          }
        />
      </div>
      <pre className="overflow-x-auto p-2.5 font-mono text-[12.5px] leading-snug">
        <code>{text}</code>
      </pre>
    </div>
  );
}

/** A page of this app. A model makes up others, and they lead nowhere. */
const PAGE = /^\/(recipes\/[^?#]+|(jobs|cluster|benchmarking)\/[^/?#]+|recipes|mods|jobs|cluster|playground|benchmarking|models|engines|settings)?\/?([?#].*)?$/;

const COMPONENTS: Components = {
  pre: ({ children }) => <CodeBlock>{children}</CodeBlock>,
  code: ({ children }) => <code className="rounded-sm bg-bg2 px-1 py-px font-mono text-[0.92em]">{children}</code>,
  a: ({ href, children }) =>
    href && PAGE.test(href) ? (
      <Link to={href}>{children}</Link>
    ) : href && /^\/(?![/\\]|%5C)/i.test(href) ? (
      <span>{children}</span>
    ) : (
      <a href={href} target="_blank" rel="noreferrer noopener" title={href}>
        {children}
      </a>
    ),
  img: ({ alt }) => <span className="text-muted">[{alt}]</span>,
  // An answer's headings are inside a message: small, whatever their level.
  h1: ({ children }) => <p className="text-[1.08em] font-bold">{children}</p>,
  h2: ({ children }) => <p className="text-[1.05em] font-bold">{children}</p>,
  h3: ({ children }) => <p className="font-bold">{children}</p>,
  h4: ({ children }) => <p className="font-semibold">{children}</p>,
  ul: ({ children }) => <ul className="list-disc space-y-1 pl-5 marker:text-muted">{children}</ul>,
  ol: ({ children, start }) => (
    <ol start={start} className="list-decimal space-y-1 pl-5 marker:text-muted">
      {children}
    </ol>
  ),
  blockquote: ({ children }) => <blockquote className="border-l-2 border-line-strong pl-3 text-muted">{children}</blockquote>,
  hr: () => <hr className="border-line" />,
  table: ({ children }) => (
    <div className="overflow-x-auto rounded-md border border-line">
      <table className="w-full border-collapse text-[0.95em]">{children}</table>
    </div>
  ),
  th: ({ children }) => <th className="whitespace-nowrap border-b border-line bg-bg2 px-2.5 py-1.5 text-left font-semibold">{children}</th>,
  td: ({ children }) => <td className="border-b border-line px-2.5 py-1.5 align-top [tr:last-child>&]:border-b-0">{children}</td>,
};

const PLUGINS = [remarkGfm];

function AnswerText({ text, className }: { text: string; className?: string }) {
  return (
    <div className={cn("space-y-2.5 break-words leading-relaxed", className)} data-testid="answer-text">
      <Markdown remarkPlugins={PLUGINS} components={COMPONENTS}>
        {text}
      </Markdown>
    </div>
  );
}

// A long conversation is not parsed again for each word of the last answer.
export default memo(AnswerText);
