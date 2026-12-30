/** The mark beside the version that says a newer release is out (#643).
 *
 * Drawn only when the control plane knows there is one: no release, a check
 * that is off and a PyPI that could not be asked all draw nothing, because the
 * corner of the console is no place for "unknown". It opens the two versions,
 * the release notes, and the upgrade itself: a button where this control plane
 * can upgrade itself, with the work a restart would end said first, and the
 * commands of the upgrade guide where it cannot, with the reasons.
 *
 * An upgrade outlives the server that started it. Once begun the mark keeps
 * asking, dialog open or not: for the step while the old process answers, for
 * nothing while neither does, and it reloads the page when the new version
 * answers, because the page in the browser is the old build's.
 *
 * The shell asks for the release once and hands it in: the brand is drawn
 * twice (the sidebar and the narrow bar), and two marks are not two requests.
 */

import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { ArrowUpCircle, Check, Copy } from "lucide-react";
import { fetchUpgradePlan, startUpgrade } from "@/lib/api";
import { useT } from "@/lib/i18n";
import { useCopy } from "@/hooks/useCopy";
import type { UpdateStatus, UpgradePlan } from "@/lib/types";
import { Button, ErrorLine, Modal, Spinner, Tip } from "@/ui";

const UPGRADE_GUIDE_URL = "https://spark-pulse.kharkevich.com/docs/guide/upgrades/";

/** How often the mark asks while an upgrade runs. */
export const POLL_MS = 1500;

const UNDER_WAY = ["backing_up", "downloading", "installing", "checking", "rolling_back", "restarting"];

export function UpdateMark({ update, compact = false }: { update: UpdateStatus | null; compact?: boolean }) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const [plan, setPlan] = useState<UpgradePlan | null>(null);
  const [going, setGoing] = useState(false);
  const [refused, setRefused] = useState("");
  const commands = useCopy();
  const latest = update?.update_available ? update.latest : null;

  // The plan, each time the dialog opens: what can be done changes under it.
  useEffect(() => {
    if (!open) return;
    fetchUpgradePlan()
      .then((answer) => {
        setPlan(answer);
        setRefused("");
        if (UNDER_WAY.includes(answer.state.state ?? "")) setGoing(true);
      })
      .catch((e) => setRefused(e instanceof Error ? e.message : String(e)));
  }, [open]);

  useEffect(() => {
    if (!going) return;
    const timer = setInterval(async () => {
      try {
        const now = await (await fetch("/version")).json();
        if (now.version === latest) return window.location.reload();
        const answer = await fetchUpgradePlan();
        setPlan(answer);
        if (answer.state.state === "done") return window.location.reload();
        if (answer.state.state === "failed") setGoing(false);
      } catch {
        // Nobody answers between the old process and the new one.
        setPlan((held) => held && { ...held, state: { ...held.state, state: "restarting" } });
      }
    }, POLL_MS);
    return () => clearInterval(timer);
  }, [going, latest]);

  if (!update || !latest) return null;
  const label = t("update.available", { latest });
  const steps: Record<string, string> = {
    backing_up: t("update.step.backingUp"),
    downloading: t("update.step.downloading"),
    installing: t("update.step.installing"),
    checking: t("update.step.checking"),
    rolling_back: t("update.step.rollingBack"),
    restarting: t("update.step.restarting"),
  };
  const commandText = (plan?.commands ?? []).join("\n");
  const busy = plan?.busy ?? {};
  const isBusy = Object.values(busy).some((count) => (count ?? 0) > 0);
  const failed = plan?.state.state === "failed" && plan.state.to === latest ? (plan.state.error ?? "") : "";

  const begin = async () => {
    setRefused("");
    try {
      const state = await startUpgrade(isBusy);
      setPlan((held) => held && { ...held, state });
      setGoing(true);
    } catch (e) {
      setRefused(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <>
      <Tip text={t("tips.updateMark.openRelease")}><button
        type="button"
        onClick={() => setOpen(true)}
        title={label}
        aria-label={label}
        data-testid="update-mark"
        className="inline-flex shrink-0 cursor-pointer items-center gap-1 rounded-full border border-line bg-transparent px-1.5 py-0.5 text-[10px] font-semibold text-blue2 hover:bg-bg"
      >
        <ArrowUpCircle size={12} />
        {!compact && <span>{latest}</span>}
      </button></Tip>
      {/* On the body: the bar and the sidebar it sits in each stack below the page. */}
      {createPortal(
        <Modal
          open={open}
          onClose={() => setOpen(false)}
          title={label}
          icon={<ArrowUpCircle size={18} />}
          size="md"
        >
          <div className="space-y-3 text-[13.5px]">
            <p>{t("update.versions", { current: update.version, latest })}</p>
            {update.release_url && (
              <p>
                <a href={update.release_url} target="_blank" rel="noopener">
                  {t("update.notes")}
                </a>
              </p>
            )}

            {going ? (
              <p className="flex items-center gap-2" role="status" data-testid="update-step">
                <Spinner />
                {steps[plan?.state.state ?? ""] ?? steps.backing_up}
              </p>
            ) : (
              <>
                {failed && <ErrorLine>{t("update.failed", { error: failed })}</ErrorLine>}
                {refused && <ErrorLine>{refused}</ErrorLine>}
                {plan?.can_upgrade && (
                  <>
                    <p className="text-muted">{t("update.what")}</p>
                    {isBusy && (
                      <p data-testid="update-busy">
                        {t("update.busy", {
                          downloads: busy.downloads ?? 0,
                          benchmarks: busy.benchmarks ?? 0,
                          runs: busy.runs_settling ?? 0,
                        })}
                      </p>
                    )}
                    <Button tip={t("tips.updateMark.startUpgrade")} variant="primary" icon={ArrowUpCircle} onClick={() => void begin()}>
                      {isBusy ? t("update.upgradeAnyway") : t("update.upgrade", { latest })}
                    </Button>
                  </>
                )}
                {plan && !plan.can_upgrade && (
                  <div data-testid="update-reasons">
                    <p>{t("update.cannot")}</p>
                    <ul className="list-disc pl-5 text-muted">
                      {plan.reasons.map((reason) => (
                        <li key={reason}>{reason}</li>
                      ))}
                    </ul>
                  </div>
                )}
                {commandText && (
                  <>
                    <p className="text-muted">{t("update.byHand")}</p>
                    <pre
                      aria-label={t("update.commands")}
                      data-testid="update-commands"
                      className="overflow-auto whitespace-pre-wrap break-all rounded-md border border-line bg-bg p-3 font-mono text-[12.5px]"
                    >
                      {commandText}
                    </pre>
                  </>
                )}
                <div className="flex items-center gap-3">
                  {commandText && (
                    <Button tip={null} size="sm" icon={commands.state === "copied" ? Check : Copy} onClick={() => void commands.copy(commandText)}>
                      {commands.state === "copied" ? t("common.copied") : t("common.copy")}
                    </Button>
                  )}
                  <a href={UPGRADE_GUIDE_URL} target="_blank" rel="noopener">
                    {t("update.guide")}
                  </a>
                </div>
              </>
            )}
          </div>
        </Modal>,
        document.body,
      )}
    </>
  );
}

export default UpdateMark;
