/** Nodes: how the machines are kept: their agents, their health, the services
 *  each could do without, and where to find what is set on one machine. */

import { Link } from "react-router-dom";
import { Button, Toggle, matchesQuery } from "@/ui";
import SettingsSection, { SettingRow } from "@/components/SettingsSection";
import { useI18n } from "@/lib/i18n";
import { NODE_TUNING_IDS } from "@/lib/types";
import type { ClusterNode, NodeTuningId } from "@/lib/types";
import { rowApplies, rowById, someMachineUses, valueOf, type MachineNeed } from "@/lib/settingsModel";
import ModelRow from "./ModelRow";
import { AdvancedFold, MachineTag, useSettingsForm, useVisibleRows } from "./form";

const TUNING = ["memory", "node_tuning"] as const;

/** The one check that is not for every Linux machine. */
const cleanupNeed = (id: NodeTuningId): MachineNeed => (id === "dgx_dashboard" ? "spark" : "linux");

/** The clean-ups the doctor checks on every node. "Enable all" here turns on
 *  these and nothing else: it used to sit on Memory and also switched on the
 *  experimental NCCL option. */
function NodeCleanup({ first }: { first: boolean }) {
  const { t } = useI18n();
  const { form, set, query, settings } = useSettingsForm();
  const on = (valueOf(form, rowById("node_cleanup")) as NodeTuningId[] | undefined) ?? [];
  // One no machine has is left out, unless it is on: that must stay in sight.
  const offered = NODE_TUNING_IDS.filter((id) => on.includes(id) || someMachineUses(cleanupNeed(id), settings.environment?.machines));
  const choose = (ids: NodeTuningId[]) => set(TUNING, NODE_TUNING_IDS.filter((i) => ids.includes(i)));
  const groupMatches = matchesQuery(query, t("settingsForm.rows.node_cleanup.name"), t("settingsForm.rows.node_cleanup.help"));
  const items = offered.filter(
    (id) => groupMatches || matchesQuery(query, t(`nodeCleanup.items.${id}.name`), t(`nodeCleanup.items.${id}.help`)),
  );
  if (items.length === 0 || !rowApplies(rowById("node_cleanup"), settings)) return null;
  return (
    <SettingsSection
      first={first}
      title={t("settingsForm.rows.node_cleanup.name")}
      tag={<MachineTag need="linux" />}
      hint={t("settingsForm.rows.node_cleanup.help")}
      actions={
        <>
          <Button tip={t("tips.nodesSection.enableAllCleanup")} size="sm" variant="ghost" onClick={() => choose(offered)} disabled={on.length === offered.length}>
            {t("memorySettings.enableAll")}
          </Button>
          <Button tip={t("tips.nodesSection.turnAllCleanupOff")} size="sm" variant="ghost" onClick={() => choose([])} disabled={on.length === 0}>
            {t("settingsForm.turnAllOff")}
          </Button>
        </>
      }
    >
      {items.map((id) => {
        const name = t(`nodeCleanup.items.${id}.name`);
        return (
          <SettingRow
            key={id}
            label={
              <>
                {name}
                {cleanupNeed(id) === "spark" && <MachineTag need="spark" />}
              </>
            }
            hint={t(`nodeCleanup.items.${id}.help`)}
            end
          >
            {(wiring) => (
              <div className="min-[760px]:flex min-[760px]:justify-end">
                <Toggle tip={t("tips.nodesSection.cleanupCheck")}
                  id={wiring.id}
                  on={on.includes(id)}
                  label={name}
                  onChange={(next) => choose(next ? [...on, id] : on.filter((i) => i !== id))}
                />
              </div>
            )}
          </SettingRow>
        );
      })}
    </SettingsSection>
  );
}

/** What is set on one machine and not for all: named here, because this is
 *  where people look for it, and kept on that node's page. */
function PerMachine() {
  const { t } = useI18n();
  const { nodes, query } = useSettingsForm();
  const settingOf = (n: ClusterNode) =>
    n.platform?.startsWith("darwin/") ? "gpuMemory" : n.platform === "linux/amd64" ? null : "gpuClock";
  const rows = (nodes ?? [])
    .filter((n) => n.state !== "awaiting_approval")
    .map((n) => ({ node: n, setting: settingOf(n) }))
    .filter((r): r is { node: ClusterNode; setting: "gpuMemory" | "gpuClock" } => r.setting !== null)
    .filter((r) => matchesQuery(query, t("settingsForm.cards.perMachine"), t(`settingsForm.perMachine.${r.setting}`), r.node.name));
  if (rows.length === 0) return null;
  return (
    <SettingsSection title={t("settingsForm.cards.perMachine")} hint={t("settingsForm.perMachine.hint")}>
      {rows.map(({ node, setting }) => (
        <div key={node.id} className="flex flex-wrap items-center justify-between gap-x-8 gap-y-1">
          <span className="text-[13.5px] font-medium">{node.name || node.address}</span>
          <Link to={`/cluster/${encodeURIComponent(node.id)}`} className="text-[13.5px] text-blue2 hover:underline">
            {t(`settingsForm.perMachine.${setting}`)}
          </Link>
        </div>
      ))}
    </SettingsSection>
  );
}

export default function NodesSection() {
  const { t } = useI18n();
  const rows = useVisibleRows("nodes", false).filter((r) => r.id !== "node_cleanup");
  const advanced = useVisibleRows("nodes", true);
  const main = rows.length + advanced.length > 0;

  return (
    <>
      {main && (
        <SettingsSection first title={t("settingsForm.cards.nodes")} hint={t("settingsForm.nodesHint")}>
          {rows.map((r) => (
            <ModelRow key={r.id} id={r.id} />
          ))}
          {advanced.length > 0 && (
            <AdvancedFold section="nodes">
              {advanced.map((r) => (
                <ModelRow key={r.id} id={r.id} />
              ))}
            </AdvancedFold>
          )}
        </SettingsSection>
      )}
      <NodeCleanup first={!main} />
      <PerMachine />
    </>
  );
}
