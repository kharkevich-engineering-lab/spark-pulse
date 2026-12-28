/** Which model answers in the assistant: Automatic, or one by its name. A
 *  model that was chosen and is not running now stays on the list, said so. */

import { useI18n } from "@/lib/i18n";
import { useQuery } from "@/hooks/useQuery";
import { fetchAssistant } from "@/lib/assistant";
import ReadError from "@/components/ReadError";
import { getAt, rowById } from "@/lib/settingsModel";
import { Select } from "@/ui";
import { SettingRowView, useSettingsForm } from "./form";

const ROW = rowById("assistant_model");

export default function AssistantModelRow() {
  const { t } = useI18n();
  const { form, set } = useSettingsForm();
  const { data, error, refetch } = useQuery(fetchAssistant);
  const value = String(getAt(form, ROW.paths[0]) ?? "");
  const models = [...new Map((data?.models ?? []).map((m) => [m.model, m])).values()];
  return (
    <SettingRowView row={ROW}>
      {(wiring) => (
        <>
          <Select {...wiring} aria-label={t("settingsForm.rows.assistant_model.name")} value={value} onChange={(e) => set(ROW.paths[0], e.target.value)}>
            <option value="">{t("assistant.automatic")}</option>
            {models.map((m) => (
              <option key={m.model} value={m.model} disabled={m.tools === false}>
                {m.tools === false ? t("assistant.cannotUse", { model: m.model }) : m.model}
              </option>
            ))}
            {value && data && !models.some((m) => m.model === value) && <option value={value}>{t("assistant.notRunning", { model: value })}</option>}
          </Select>
          <ReadError what={t("readErrors.assistant")} error={error} onRetry={refetch} />
        </>
      )}
    </SettingRowView>
  );
}
