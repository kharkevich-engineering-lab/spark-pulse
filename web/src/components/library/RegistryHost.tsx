/** Where engine images are kept: one line of the Engines page's sources, beside
 *  the indexes that say which images there are. */

import { Select } from "@/ui";
import SettingsSection, { SettingRow } from "@/components/SettingsSection";
import { useI18n } from "@/lib/i18n";
import type { ClusterNode, EnvironmentReport } from "@/lib/types";

export interface RegistryHostProps {
  host: string;
  onChange: (host: string) => void;
  nodes: ClusterNode[] | null | undefined;
  report: EnvironmentReport["image_registry"];
  /** The environment variable that fixes it, when one does. */
  fixedBy?: string;
}

export default function RegistryHost({ host, onChange, nodes, report, fixedBy }: RegistryHostProps) {
  const { t } = useI18n();
  // Admitted nodes only, as the server accepts: one awaiting approval hosts
  // nothing, and a Mac runs no container to host it in.
  const peers = (nodes ?? []).filter(
    (n) => !n.is_control_plane && n.state !== "awaiting_approval" && !n.platform?.startsWith("darwin/"),
  );
  // A saved node that has since been removed stays selectable, as what it is,
  // rather than the select silently showing another value. Not judged until
  // the nodes have loaded: before that every saved node would read as unregistered.
  const unknown = nodes && host && host !== "control" && host !== "off" && !peers.some((n) => n.id === host) ? host : null;
  const where = report?.mode
    ? `${report.mode} · ${report.address}:${report.port}`
    : report?.available === false
      ? t("engines.registry.none")
      : null;
  const why =
    report?.available === false && report.reason
      ? report.reason === "control_only"
        ? t("settings.registryControlOnly")
        : report.reason === "off"
          ? t("settings.registryOff")
          : t("settings.registryHostUnavailable", { reason: report.reason })
      : null;

  return (
    <SettingsSection title={t("engines.registry.title")} hint={t("engines.registry.help")}>
      <SettingRow
        label={t("engines.registry.host")}
        hint={
          <>
            {where && <span className="block">{t("engines.registry.now", { where })}</span>}
            {report?.mode === "proxy" && (
              <span className="block">{t("settings.imageRegistryProxy", { upstream: report.upstream || t("settings.theUpstream") })}</span>
            )}
            {why && <span className="block">{why}</span>}
            {report?.host_warning && <span className="block">{t("settings.registryHaWarning")}</span>}
            {fixedBy && <span className="block text-warn">{t("settingsForm.fixedBy", { variable: fixedBy })}</span>}
          </>
        }
      >
        {(control) => (
          <Select {...control} disabled={Boolean(fixedBy)} value={host} onChange={(e) => onChange(e.target.value)}>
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
      </SettingRow>
    </SettingsSection>
  );
}
