/** Runs: what happens between pressing Deploy and a run answering.
 *
 * The few things most installs set sit in the open; the container limits, the
 * cache directories and the two timeouts that are only ever tuned for one
 * model are behind Advanced, counted when one is not at its default.
 */

import SettingsSection from "@/components/SettingsSection";
import { useI18n } from "@/lib/i18n";
import { rowById, rowsOf, valueOf, type NumberRow } from "@/lib/settingsModel";
import { NumberField } from "./fields";
import ModelRow from "./ModelRow";
import { AdvancedFold, SettingRowView, rowMatches, useSettingsForm, useVisibleRows } from "./form";

const START: NumberRow = { id: "port_range", section: "runs", kind: "number", paths: [["default_port_range_start"]], unit: "count", min: 1, max: 65535 };
const END: NumberRow = { ...START, paths: [["default_port_range_end"]] };

function PortRangeRow() {
  const { t } = useI18n();
  const { form, set } = useSettingsForm();
  const row = rowById("port_range");
  return (
    <SettingRowView row={row}>
      {(wiring) => (
        <div className="flex items-center gap-2">
          <NumberField
            row={START}
            name={t("settingsForm.portStart")}
            wiring={wiring}
            value={Number(form.default_port_range_start)}
            onChange={(n) => set(START.paths[0], n)}
          />
          <span className="shrink-0 text-[14px] text-muted">–</span>
          <NumberField
            row={END}
            name={t("settingsForm.portEnd")}
            wiring={{ ...wiring, id: `${wiring.id}-end`, "aria-describedby": undefined }}
            value={Number(form.default_port_range_end)}
            onChange={(n) => set(END.paths[0], n)}
          />
        </div>
      )}
    </SettingRowView>
  );
}

export default function RunsSection() {
  const { t } = useI18n();
  const { form, query } = useSettingsForm();
  const open = useVisibleRows("runs", false);
  const has = (id: string) => open.some((r) => r.id === id);
  const checkOn = Boolean(valueOf(form, rowById("memory_check")));
  const advanced = rowsOf("runs", true).filter((r) => rowMatches(r, query, t));

  return (
    <SettingsSection first title={t("settingsForm.cards.runs")} hint={t("settingsForm.runsHint")}>
      {has("port_range") && <PortRangeRow />}
      {has("ready_timeout") && <ModelRow id="ready_timeout" />}
      {has("retention") && <ModelRow id="retention" />}
      {has("memory_check") && <ModelRow id="memory_check" />}
      {/* The wait is how long the check waits, so it is shown only while the check is on. */}
      {has("launch_wait") && checkOn && <ModelRow id="launch_wait" />}
      {has("compact") && <ModelRow id="compact" />}
      {has("compact_beside") && <ModelRow id="compact_beside" />}
      {has("mod_policy") && <ModelRow id="mod_policy" />}
      {advanced.length > 0 && (
        <AdvancedFold section="runs">
          {advanced.map((r) => (
            <ModelRow key={r.id} id={r.id} />
          ))}
        </AdvancedFold>
      )}
    </SettingsSection>
  );
}
