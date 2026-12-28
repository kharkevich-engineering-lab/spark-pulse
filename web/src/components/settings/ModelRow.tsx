/** A row drawn entirely from its definition: a switch, a number, a choice or a
 *  list of lines. The rows with something of their own (the port range, the
 *  registry host, the token) are drawn by the section that owns them, inside
 *  the same `SettingRowView`. */

import { useI18n } from "@/lib/i18n";
import { getAt, rowById, valueOf, type RowDef } from "@/lib/settingsModel";
import { Select, Toggle } from "@/ui";
import { LinesField, NumberField } from "./fields";
import { SettingRowView, useSettingsForm } from "./form";

export default function ModelRow({ id, hidden }: { id: string; hidden?: boolean }) {
  const row = rowById(id);
  if (hidden) return null;
  return <ModelRowBody row={row} />;
}

function ModelRowBody({ row }: { row: RowDef }) {
  const { t } = useI18n();
  const { form, set } = useSettingsForm();
  const path = row.paths[0];
  const name = t(`settingsForm.rows.${row.id}.name`);
  const value = valueOf(form, row);

  if (row.kind === "toggle") {
    return (
      <SettingRowView row={row} end>
        {(wiring) => (
          <div className="min-[760px]:flex min-[760px]:justify-end">
            <Toggle id={wiring.id} on={Boolean(value)} onChange={(next) => set(path, next)} label={name} disabled={wiring.disabled} />
          </div>
        )}
      </SettingRowView>
    );
  }
  if (row.kind === "number") {
    return (
      <SettingRowView row={row}>
        {(wiring) => (
          <NumberField
            row={row}
            name={name}
            wiring={wiring}
            value={value as number | null | undefined}
            onChange={(next) => set(path, next)}
          />
        )}
      </SettingRowView>
    );
  }
  if (row.kind === "choice") {
    return (
      <SettingRowView row={row}>
        {(wiring) => (
          <Select {...wiring} className="!py-0" aria-label={name} value={String(value)} onChange={(e) => set(path, e.target.value)}>
            {row.options.map((o) => (
              <option key={o} value={o}>
                {t(`settingsForm.options.${row.id}.${o}`)}
              </option>
            ))}
          </Select>
        )}
      </SettingRowView>
    );
  }
  if (row.kind === "lines") {
    return (
      <SettingRowView row={row}>
        {(wiring) => (
          <LinesField
            wiring={wiring}
            name={name}
            value={(getAt(form, path) as string[] | undefined) ?? []}
            onChange={(next) => set(path, next)}
          />
        )}
      </SettingRowView>
    );
  }
  return null;
}
