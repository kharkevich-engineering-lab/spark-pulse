/** Access: who can reach this control plane, and the way an MCP client does.
 *
 * Sign-in is reported, not switched: it is turned on with an identity provider
 * and a restart, which a form field would only pretend to do. When it is off
 * the page says what that means as a plain fact and links to how it is turned
 * on. There is no warning colour and no repeated prompt: running without it is
 * a choice, and the page is not the place to argue with it.
 */

import SettingsSection from "@/components/SettingsSection";
import { useConfig, getConfig } from "@/lib/config";
import { useI18n } from "@/lib/i18n";
import { Code } from "@/ui";
import McpPanel from "./McpPanel";
import { FactView, rowMatches, useSettingsForm } from "./form";
import { rowById } from "@/lib/settingsModel";

/** Where the sign-in page of the documentation lives. */
export const AUTH_DOCS_URL = "https://spark-pulse.kharkevich.com/docs/authentication/";

export default function AccessSection() {
  const { t } = useI18n();
  const { settings, query } = useSettingsForm();
  const { config } = useConfig();
  const env = settings.environment;
  // What this process reports, then the app config the rest of the SPA reads.
  const mcpEnabled = env?.mcp_enabled ?? config?.mcp_enabled ?? getConfig().mcp_enabled;
  const authEnabled = env?.auth_enabled ?? config?.auth_enabled ?? getConfig().auth_enabled;
  const show = (id: string) => rowMatches(rowById(id), query, t, settings);
  const reach = ["sign_in", "external_url", "origins"].filter(show);

  return (
    <>
      {reach.length > 0 && (
        <SettingsSection
          first
          title={t("settingsForm.reach")}
          hint={t("settingsForm.reachHint", { path: env?.settings_path ?? "~/.config/spark-pulse/settings.json" })}
        >
          {reach.includes("sign_in") && (
            <FactView
              id="sign_in"
              decides="auth_enabled"
              help={
                <>
                  {authEnabled ? t("settingsForm.signInOn") : t("settingsForm.signInOff")}{" "}
                  <a href={AUTH_DOCS_URL} target="_blank" rel="noopener" className="text-blue2 hover:underline">
                    {t("settingsForm.signInDocs")}
                  </a>
                </>
              }
            >
              <span className="text-[13px] font-medium">{authEnabled ? t("common.on") : t("common.off")}</span>
              {authEnabled && env?.oidc_provider_url && <Code>{env.oidc_provider_url}</Code>}
            </FactView>
          )}
          {reach.includes("external_url") && (
            <FactView id="external_url">
              {env?.external_url ? <Code>{env.external_url}</Code> : <span className="text-[13px] text-muted">{t("settings.notPinned")}</span>}
            </FactView>
          )}
          {reach.includes("origins") && (
            <FactView id="origins">
              <div className="space-y-0.5">
                {(env?.cors_allowed_origins ?? []).map((o) => (
                  <div key={o}>
                    <Code>{o}</Code>
                  </div>
                ))}
              </div>
            </FactView>
          )}
        </SettingsSection>
      )}
      {show("mcp") && (
        <SettingsSection
          first={reach.length === 0}
          title={t("settingsForm.rows.mcp.name")}
          hint={t("settingsForm.rows.mcp.help")}
          actions={
            <span
              className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[13px] font-medium ${
                mcpEnabled ? "bg-good/15 text-good" : "border border-line text-muted"
              }`}
            >
              <span className={`h-1.5 w-1.5 rounded-full ${mcpEnabled ? "bg-good" : "bg-muted"}`} />
              {mcpEnabled ? t("mcp.active") : t("mcp.disabled")}
            </span>
          }
        >
          <McpPanel enabled={mcpEnabled} authEnabled={authEnabled} port={Number(settings.webui_port ?? 8100)} />
        </SettingsSection>
      )}
    </>
  );
}
