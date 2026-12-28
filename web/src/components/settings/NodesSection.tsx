/** Nodes: how the machines are kept: their agents, their health, the registry
 *  their images come from and the services each could do without. */

import { Button, Select, Toggle, matchesQuery } from "@/ui";
import SettingsSection, { SettingRow } from "@/components/SettingsSection";
import { useI18n } from "@/lib/i18n";
import { NODE_TUNING_IDS } from "@/lib/types";
import type { NodeTuningId } from "@/lib/types";
import { getAt, rowById, rowsOf, valueOf } from "@/lib/settingsModel";
import ModelRow from "./ModelRow";
import { AdvancedFold, SettingRowView, rowMatches, useSettingsForm, useVisibleRows } from "./form";

const TUNING = ["memory", "node_tuning"] as const;

function RegistryHostRow() {
  const { t } = useI18n();
  const { form, settings, nodes, set } = useSettingsForm();
  const row = rowById("registry_host");
  const host = String(getAt(form, ["image_registry", "host"]) ?? "");
  // Admitted nodes only, as the server accepts: one awaiting approval hosts nothing.
  const peers = (nodes ?? []).filter((n) => !n.is_control_plane && n.state !== "awaiting_approval");
  // A saved node that has since been removed stays selectable, as what it is,
  // rather than the select silently showing another value. Not judged until
  // the nodes have loaded: before that every saved node would read as unregistered.
  const unknown = nodes && host && host !== "control" && host !== "off" && !peers.some((n) => n.id === host) ? host : null;
  const report = settings.environment?.image_registry;
  const where = report?.mode
    ? `${report.mode} · ${report.address}:${report.port}`
    : report?.available === false
      ? t("settingsForm.registryNone")
      : null;

  return (
    <SettingRowView
      row={row}
      note={
        <>
          {where && <span className="block">{t("settingsForm.registryNow", { where })}</span>}
          {report?.mode === "proxy" && <span className="block">{t("settings.imageRegistryProxy", { upstream: report.upstream || t("settings.theUpstream") })}</span>}
          {report?.available === false && report.reason && (
            <span className="block">
              {report.reason === "control_only"
                ? t("settings.registryControlOnly")
                : report.reason === "off"
                  ? t("settings.registryOff")
                  : t("settings.registryHostUnavailable", { reason: report.reason })}
            </span>
          )}
          {report?.host_warning && <span className="block">{t("settings.registryHaWarning")}</span>}
        </>
      }
    >
      {(wiring) => (
        <Select
          {...wiring}
          className="!py-0"
          aria-label={t("settingsForm.rows.registry_host.name")}
          value={host}
          onChange={(e) => set(["image_registry", "host"], e.target.value)}
        >
          <option value="">{report?.host_default === "off" ? t("settings.registryHostDefaultOff") : t("settings.registryHostDefault")}</option>
          <option value="control">{t("settings.registryHostControl")}</option>
          <option value="off">{t("settings.registryHostOff")}</option>
          {peers.map((n) => (
            <option key={n.id} value={n.id}>
              {n.name || n.address}
            </option>
          ))}
          {unknown && <option value={host}>{t("settings.registryHostUnknown", { id: unknown })}</option>}
        </Select>
      )}
    </SettingRowView>
  );
}

/** The clean-ups the doctor checks on every node. "Enable all" here turns on
 *  these and nothing else: it used to sit on Memory and also switched on the
 *  experimental NCCL option. */
function NodeCleanup({ first }: { first: boolean }) {
  const { t } = useI18n();
  const { form, set, query } = useSettingsForm();
  const on = (valueOf(form, rowById("node_cleanup")) as NodeTuningId[] | undefined) ?? [];
  const choose = (ids: NodeTuningId[]) => set(TUNING, NODE_TUNING_IDS.filter((i) => ids.includes(i)));
  const groupMatches = matchesQuery(query, t("settingsForm.rows.node_cleanup.name"), t("settingsForm.rows.node_cleanup.help"));
  const items = NODE_TUNING_IDS.filter(
    (id) => groupMatches || matchesQuery(query, t(`nodeCleanup.items.${id}.name`), t(`nodeCleanup.items.${id}.help`)),
  );
  if (items.length === 0) return null;
  return (
    <SettingsSection
      first={first}
      title={t("settingsForm.rows.node_cleanup.name")}
      hint={t("settingsForm.rows.node_cleanup.help")}
      actions={
        <>
          <Button size="sm" variant="ghost" onClick={() => choose([...NODE_TUNING_IDS])} disabled={on.length === NODE_TUNING_IDS.length}>
            {t("memorySettings.enableAll")}
          </Button>
          <Button size="sm" variant="ghost" onClick={() => choose([])} disabled={on.length === 0}>
            {t("settingsForm.turnAllOff")}
          </Button>
        </>
      }
    >
      {items.map((id) => {
        const name = t(`nodeCleanup.items.${id}.name`);
        return (
          <SettingRow key={id} label={name} hint={t(`nodeCleanup.items.${id}.help`)} end>
            {(wiring) => (
              <div className="min-[760px]:flex min-[760px]:justify-end">
                <Toggle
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

export default function NodesSection() {
  const { t } = useI18n();
  const { query } = useSettingsForm();
  const open = useVisibleRows("nodes", false);
  const has = (id: string) => open.some((r) => r.id === id);
  const advanced = rowsOf("nodes", true).filter((r) => rowMatches(r, query, t));
  const main = has("agent_auto_update") || has("sweep") || has("memory_guard") || has("registry_host") || advanced.length > 0;

  return (
    <>
      {main && (
        <SettingsSection first title={t("settingsForm.cards.nodes")} hint={t("settingsForm.nodesHint")}>
          {has("agent_auto_update") && <ModelRow id="agent_auto_update" />}
          {has("sweep") && <ModelRow id="sweep" />}
          {has("memory_guard") && <ModelRow id="memory_guard" />}
          {has("registry_host") && <RegistryHostRow />}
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
    </>
  );
}
