/** Which run to measure, for a benchmark started from the Benchmarks page.
 *
 * A benchmark is always of one live run, so the choice is a list of the runs
 * that are serving, not a box to type an id into. Picking one hands over to
 * the launcher, which says what it will ask of the run.
 */

import { useState } from "react";
import { useI18n } from "@/lib/i18n";
import { benchmarkKind } from "@/lib/utils";
import { isLiveRun } from "@/hooks/useDeployments";
import { Button, Field, Modal, Select } from "@/ui";
import { Flame } from "lucide-react";
import type { Deployment } from "@/lib/types";

export interface NewBenchmarkDialogProps {
  runs: Deployment[];
  onPick: (run: Deployment) => void;
  onClose: () => void;
}

/** The runs a benchmark can be started on: serving now, of a kind with a driver. */
export function measurable(runs: Deployment[]): Deployment[] {
  return runs.filter((run) => isLiveRun(run) && run.status === "running" && benchmarkKind(run.serves) !== null);
}

export default function NewBenchmarkDialog({ runs, onPick, onClose }: NewBenchmarkDialogProps) {
  const { t } = useI18n();
  const options = measurable(runs);
  const [chosen, setChosen] = useState(options[0]?.id ?? "");
  const run = options.find((r) => r.id === chosen);

  return (
    <Modal
      open
      onClose={onClose}
      title={t("benchmarking.pickRun.title")}
      icon={<Flame size={20} className="text-blue2" />}
      actions={
        <>
          <Button tip={null} size="sm" onClick={onClose}>
            {t("common.cancel")}
          </Button>
          <Button tip={t("tips.newBenchmarkDialog.next")} size="sm" variant="primary" disabled={!run} onClick={() => run && onPick(run)}>
            {t("benchmarking.pickRun.next")}
          </Button>
        </>
      }
    >
      {options.length === 0 ? (
        <p className="text-[14px] text-muted" data-testid="pick-run-none">
          {t("benchmarking.pickRun.none")}
        </p>
      ) : (
        <div className="space-y-3">
          <p className="text-[14px] text-muted">{t("benchmarking.pickRun.body")}</p>
          <Field tip={t("tips.newBenchmarkDialog.run")} label={t("nav.runs")}>
            {(control) => (
              <Select {...control} value={chosen} onChange={(e) => setChosen(e.target.value)}>
                {options.map((r) => (
                  <option key={r.id} value={r.id}>
                    {r.name}
                    {r.engine ? ` · ${r.engine}` : ""}
                  </option>
                ))}
              </Select>
            )}
          </Field>
        </div>
      )}
    </Modal>
  );
}
