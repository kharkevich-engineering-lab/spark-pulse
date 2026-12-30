/** What an answer of the assistant is made of: a step it took, a change it asks for. */

import { useId, useState } from "react";
import { Link } from "react-router-dom";
import { Check, ChevronRight, CircleAlert, X } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { Button, Spinner, Tip } from "@/ui";
import type { ApprovalPart, StepPart } from "@/lib/assistant";

function pretty(text: string): string {
  try {
    return JSON.stringify(JSON.parse(text), null, 2);
  } catch {
    return text;
  }
}

/** One line per tool: what was read, and on request what came back. */
export function Step({ part }: { part: StepPart }) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const title =
    part.tool === "find_tools"
      ? t("assistant.finding", { query: String(part.args.query ?? "") })
      : part.tool === "remember"
        ? t("assistant.remembering", { text: String(part.args.text ?? "") })
        : part.tool === "forget"
          ? t("assistant.forgetting")
          : part.title;
  const args = Object.entries(part.args);
  return (
    <div className="text-[12.5px] text-muted" data-testid={`assistant-step-${part.tool}`}>
      <Tip text={t("tips.assistantParts.stepDetail")}><button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="flex max-w-full items-center gap-1.5 text-left transition-colors hover:text-text"
      >
        {part.state === "running" ? (
          <Spinner size="sm" label={t("assistant.working")} />
        ) : part.state === "failed" ? (
          <CircleAlert size={14} className="shrink-0 text-warn" aria-label={t("assistant.stepFailed")} />
        ) : (
          <Check size={14} className="shrink-0 text-good" aria-hidden="true" />
        )}
        <span className="truncate">{title}</span>
        <ChevronRight size={13} aria-hidden="true" className={cn("shrink-0 transition-transform", open && "rotate-90")} />
      </button></Tip>
      {open && (
        <div className="mt-1.5 space-y-1.5 rounded-md border border-line bg-bg2 p-2.5 font-mono text-[11.5px]">
          <p>
            {part.tool}
            {args.length > 0 && ` ${JSON.stringify(part.args)}`}
          </p>
          {part.text && <pre className="max-h-52 overflow-auto whitespace-pre-wrap break-words">{pretty(part.text)}</pre>}
        </div>
      )}
    </div>
  );
}

/** Values a person reads; nested ones as `name: value`, never as braces. */
function flat(args: Record<string, unknown>, prefix = ""): [string, string][] {
  return Object.entries(args).flatMap(([key, value]): [string, string][] => {
    if (value === null || value === undefined || value === "") return [];
    if (Array.isArray(value)) return [[prefix + key, value.map(String).join(", ")]];
    if (typeof value === "object") return flat(value as Record<string, unknown>, prefix);
    return [[prefix + key, String(value)]];
  });
}

/** A change, waiting for the operator: what it is, on what, and two buttons. */
export function Approval({ part, busy, onDecide }: { part: ApprovalPart; busy: boolean; onDecide: (approve: boolean, always: boolean) => void }) {
  const { t } = useI18n();
  const [always, setAlways] = useState(false);
  const box = useId();
  const { run, node, own_run: ownRun } = part.about;
  const rest = flat(part.args).filter(([, value]) => value !== run?.id && value !== node?.id);

  if (part.state !== "open") {
    const yes = part.state === "approved";
    return (
      <p className="flex items-center gap-1.5 text-[12.5px] text-muted">
        {yes ? <Check size={14} className="shrink-0 text-good" aria-hidden="true" /> : <X size={14} className="shrink-0" aria-hidden="true" />}
        {t(yes ? "assistant.approved" : "assistant.declined", { what: [part.title, run?.name ?? node?.name].filter(Boolean).join(": ") })}
      </p>
    );
  }
  return (
    <div
      role="group"
      aria-label={part.title}
      data-testid="assistant-approval"
      className={cn("rounded-md border bg-surface p-3", part.destructive ? "border-[#ef444466]" : "border-line-strong")}
    >
      <p className="text-[13.5px] font-semibold">{part.title}</p>
      <dl className="mt-1.5 grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-0.5 text-[12.5px]">
        {run && (
          <>
            <dt className="text-muted">{t("assistant.run")}</dt>
            <dd className="truncate"><Link to={`/jobs/${encodeURIComponent(run.id)}`}>{run.name}</Link></dd>
          </>
        )}
        {node && (
          <>
            <dt className="text-muted">{t("assistant.node")}</dt>
            <dd className="truncate"><Link to={`/cluster/${encodeURIComponent(node.id)}`}>{node.name}</Link></dd>
          </>
        )}
        {rest.map(([key, value]) => (
          <div key={key} className="contents">
            <dt className="text-muted">{key}</dt>
            <dd className="break-words font-mono">{value}</dd>
          </div>
        ))}
      </dl>
      {ownRun && <p className="mt-2 text-[12.5px] text-warn">{t("assistant.ownRun")}</p>}
      {part.allowable && (
        <label htmlFor={box} className="mt-2.5 flex items-center gap-2 text-[12.5px] text-muted">
          <Tip text={t("tips.assistantParts.allowAlways")}><input id={box} type="checkbox" className="accent-[var(--blue)]" checked={always} onChange={(e) => setAlways(e.target.checked)} /></Tip>
          {t("assistant.always")}
        </label>
      )}
      <div className="mt-3 flex gap-2">
        <Button tip={t("tips.assistantParts.approve")} size="sm" variant={part.destructive ? "danger" : "primary"} disabled={busy} onClick={() => onDecide(true, always)}>
          {t("assistant.approve")}
        </Button>
        <Button tip={t("tips.assistantParts.decline")} size="sm" disabled={busy} onClick={() => onDecide(false, false)}>
          {t("assistant.decline")}
        </Button>
      </div>
    </div>
  );
}
