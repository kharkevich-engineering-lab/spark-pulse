/** The verdict of Check this model, in plain words. */

import { CheckCircle2, CircleAlert, XCircle } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { formatNumber } from "@/lib/benchmarks";
import { duration } from "@/lib/playground";
import { cn } from "@/lib/utils";
import type { CheckResult } from "@/lib/playground";

const TONE = {
  works: { icon: CheckCircle2, cls: "text-good" },
  looks_wrong: { icon: CircleAlert, cls: "text-warn" },
  failed: { icon: XCircle, cls: "text-bad" },
} as const;

/** A figure that was not measured is left out, never shown as 0. */
function figures(result: CheckResult, t: (key: string, vars?: Record<string, string | number>) => string): string[] {
  const out: string[] = [];
  if (result.first_token_seconds !== null) out.push(t("playground.check.firstToken", { value: duration(result.first_token_seconds) }));
  if (result.total_seconds !== null) out.push(t("playground.check.total", { value: duration(result.total_seconds) }));
  if (result.tokens_per_second !== null) out.push(t("playground.check.rate", { value: formatNumber(result.tokens_per_second) }));
  if (result.tokens !== null) out.push(t("playground.check.tokens", { value: result.tokens }));
  return out;
}

export default function CheckVerdict({ result }: { result: CheckResult }) {
  const { t } = useI18n();
  const tone = TONE[result.verdict];
  const Icon = tone.icon;
  const line =
    result.verdict === "works"
      ? t("playground.check.works")
      : result.verdict === "looks_wrong"
        ? t("playground.check.looksWrong", { reason: t(`playground.check.reason.${result.reason ?? "unknown"}`) })
        : t("playground.check.failed");
  const facts = figures(result, t);
  return (
    <div data-testid="check-verdict" data-verdict={result.verdict} className="rounded-md border border-line bg-bg2 p-4" role="status">
      <p className={cn("flex items-center gap-2 text-[14px] font-semibold", tone.cls)}>
        <Icon size={18} aria-hidden="true" />
        {line}
      </p>
      {result.error && <p className="mt-2 break-words font-mono text-[12.5px] text-bad">{result.error}</p>}
      {facts.length > 0 && <p className="mt-2 text-[13px] text-muted">{facts.join(" · ")}</p>}
    </div>
  );
}
