/** About: how this process is set up, as it is. Read-only and short: these are
 *  fixed by the file, the database or the environment, and a browser that could
 *  change them would be one more way to lock yourself out. */

import SettingsSection from "@/components/SettingsSection";
import { useI18n } from "@/lib/i18n";
import { Code } from "@/ui";
import { rowById, ROWS } from "@/lib/settingsModel";
import { FactView, rowMatches, useSettingsForm } from "./form";

export default function AboutSection() {
  const { t } = useI18n();
  const { settings, query } = useSettingsForm();
  const env = settings.environment;
  const show = (id: string) => rowMatches(rowById(id), query, t);
  const ids = ROWS.filter((r) => r.section === "about" && show(r.id)).map((r) => r.id);
  const decided = Object.entries(env?.environment_decides ?? {});
  if (!env || ids.length === 0) return null;

  return (
    <SettingsSection first title={t("settingsForm.cards.about")}>
      {ids.includes("version") && (
        <FactView id="version">
          <Code>{env.version ?? "—"}</Code>
        </FactView>
      )}
      {ids.includes("database") && (
        <FactView id="database" decides="database">
          <Code>{env.database_url || t("settings.defaultPath", { backend: env.database_backend })}</Code>
        </FactView>
      )}
      {ids.includes("config_file") && (
        <FactView id="config_file">
          <Code>{env.settings_path ?? "~/.config/spark-pulse/settings.json"}</Code>
        </FactView>
      )}
      {ids.includes("webui_port") && (
        <FactView id="webui_port" decides="webui_port">
          <Code>{String(settings.webui_port)}</Code>
        </FactView>
      )}
      {ids.includes("control_agent") && env.control_agent && (
        <FactView id="control_agent" decides="control_agent">
          <span>{env.control_agent === "off" ? t("settingsForm.controlAgentOff") : t("settingsForm.controlAgentAuto")}</span>
        </FactView>
      )}
      {ids.includes("environment") && (
        <FactView id="environment">
          {decided.length === 0 ? (
            <span className="text-[13px] text-muted">{t("settingsForm.nothingFixed")}</span>
          ) : (
            <div className="space-y-0.5">
              {decided.map(([, variable]) => (
                <div key={variable}>
                  <Code>{variable}</Code>
                </div>
              ))}
            </div>
          )}
        </FactView>
      )}
    </SettingsSection>
  );
}
