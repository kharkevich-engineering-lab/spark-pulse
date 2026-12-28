import { useEffect } from "react";
import { AlertTriangle } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { fetchControlPlaneHealth, type ControlPlaneProblem as Problem } from "@/lib/api";
import { useQuery } from "@/hooks/useQuery";
import ReadError from "@/components/ReadError";

/** How often the page asks again, so the line goes when the cause does. */
const REFRESH_MS = 30000;

/** One problem in plain words. */
function describe(problem: Problem, t: ReturnType<typeof useI18n>["t"]): string {
  if (problem.kind === "database") return t("overview.controlPlane.database");
  if (problem.kind === "agent") {
    if (problem.why === "dying") return t("overview.controlPlane.agentDying");
    return t(problem.why === "unreachable" ? "overview.controlPlane.agentUnreachable" : "overview.controlPlane.agentDown");
  }
  return t(problem.why === "failing" ? "overview.controlPlane.loopFailing" : "overview.controlPlane.loopLate", {
    name: problem.name,
  });
}

/** One line, only when the control plane itself is failing: the first problem,
 *  and how many more. A healthy control plane draws nothing; one whose health
 *  cannot be read says that, because silence here reads as healthy. */
export default function ControlPlaneProblem() {
  const { t, plural } = useI18n();
  const { data, error, refetch } = useQuery(fetchControlPlaneHealth);

  useEffect(() => {
    const timer = setInterval(() => void refetch(), REFRESH_MS);
    return () => clearInterval(timer);
  }, [refetch]);

  if (error) return <ReadError what={t("readErrors.controlPlane")} error={error} onRetry={refetch} />;
  const problems = data?.problems ?? [];
  if (problems.length === 0) return null;
  const first = describe(problems[0], t);
  const what = problems.length > 1 ? plural("overview.controlPlane.more", problems.length - 1, { what: first }) : first;
  return (
    <div
      data-testid="control-plane-problem"
      role="alert"
      className="flex items-center gap-x-3 rounded-md border border-warn/40 bg-warn/10 px-3 py-2 text-[13px]"
    >
      <AlertTriangle size={15} className="shrink-0 text-warn" aria-hidden="true" />
      <span className="min-w-0 flex-1">{t("overview.controlPlane.failing", { what })}</span>
    </div>
  );
}
