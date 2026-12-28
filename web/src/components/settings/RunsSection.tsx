/** Runs: what happens between pressing Deploy and a run answering, as three
 *  cards: starting one, the memory it needs, and the container it runs in.
 *
 *  What is only ever tuned for one model is behind Advanced, counted when it is
 *  not at its default. On an install of Macs alone the containers card is gone:
 *  a Mac runs its engines without one.
 */

import SettingsSection from "@/components/SettingsSection";
import { useI18n } from "@/lib/i18n";
import { rowById, valueOf, type NumberRow } from "@/lib/settingsModel";
import { NumberField } from "./fields";
import ModelRow from "./ModelRow";
import { AdvancedFold, MachineTag, SettingRowView, useSettingsForm, useVisibleRows } from "./form";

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
  const { form } = useSettingsForm();
  const checkOn = Boolean(valueOf(form, rowById("memory_check")));
  const open = useVisibleRows("runs", false);
  const advanced = useVisibleRows("runs", true);
  const cards = (["starting", "memory", "containers"] as const)
    .map((card) => ({
      card,
      // The wait is how long the check waits, so it is shown only while the check is on.
      rows: open.filter((r) => r.card === card && (r.id !== "launch_wait" || checkOn)),
      folded: advanced.filter((r) => r.card === card),
    }))
    .filter(({ rows, folded }) => rows.length + folded.length > 0);

  return (
    <>
      {cards.map(({ card, rows, folded }, i) => (
        <SettingsSection
          key={card}
          first={i === 0}
          title={t(`settingsForm.cards.${card}`)}
          tag={card === "containers" && <MachineTag need="linux" />}
          hint={t(`settingsForm.cardHints.${card}`)}
        >
          {rows.map((r) => (r.id === "port_range" ? <PortRangeRow key={r.id} /> : <ModelRow key={r.id} id={r.id} untagged={card === "containers"} />))}
          {folded.length > 0 && (
            <AdvancedFold section="runs">
              {folded.map((r) => (
                <ModelRow key={r.id} id={r.id} untagged={card === "containers"} />
              ))}
            </AdvancedFold>
          )}
        </SettingsSection>
      ))}
    </>
  );
}
