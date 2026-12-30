/** Install or reinstall the privileged helper on a node, over one SSH login.
 *
 * The way back when the helper is missing, stopped, or cannot update itself.
 * A node onboarded from here is reached with the control plane's own key, so
 * only sudo is asked for; any other node, the control node included, asks for
 * a login. The host key is read when the dialog opens and shown above the
 * button that sends anything: the install refuses a node that offers another.
 */

import { useCallback, useEffect, useState } from "react";
import { Wrench } from "lucide-react";
import { fetchNodeHostKey, installNodeHelper } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import type { ClusterNode, HelperInstallResult, NodeHelper, NodeHostKey } from "@/lib/types";
import { Button, ErrorLine, Field, Input, Modal, NodeState, Spinner, Toggle } from "@/ui";

/** Whether the helper needs putting right: a unit that is not running, or one
 *  that is not the build this control plane ships. */
export function helperNeedsInstall(helper: NodeHelper | null): boolean {
  return (helper?.units ?? []).some(
    (u) => (u.state !== "RUNNING" && u.state !== "UNKNOWN") || (u.state === "RUNNING" && u.currency === "out_of_date"),
  );
}

export interface HelperInstallDialogProps {
  node: Pick<ClusterNode, "id" | "name" | "address" | "ssh_user">;
  helper: NodeHelper | null;
  onClose: () => void;
  /** The install ran: whoever shows the helper reads it again. */
  onInstalled: () => void;
}

export default function HelperInstallDialog({ node, helper, onClose, onInstalled }: HelperInstallDialogProps) {
  const { t } = useI18n();
  const name = node.name || node.address;
  const [stored, setStored] = useState(Boolean(node.ssh_user));
  const [username, setUsername] = useState(node.ssh_user || "");
  const [password, setPassword] = useState("");
  const [sudoPassword, setSudoPassword] = useState("");
  // A plain install leaves a healthy, current helper alone, so asking for one
  // there is asking to replace it. A newer one is replaced only on purpose.
  const newer = (helper?.units ?? []).some((u) => u.currency === "newer");
  const running = (helper?.units ?? []).length > 0 && (helper?.units ?? []).every((u) => u.state === "RUNNING");
  const [force, setForce] = useState(running && !newer && !helperNeedsInstall(helper));
  const [hostKey, setHostKey] = useState<NodeHostKey | null>(null);
  const [installing, setInstalling] = useState(false);
  const [result, setResult] = useState<HelperInstallResult | null>(null);
  const [error, setError] = useState<string | null>(null);

  const readHostKey = useCallback(async () => {
    setHostKey(null);
    setError(null);
    try {
      setHostKey(await fetchNodeHostKey(node.id));
    } catch (e) {
      setError(e instanceof Error ? e.message : t("nodes.hostKeyFailed"));
    }
  }, [node.id, t]);

  useEffect(() => {
    void readHostKey();
  }, [readHostKey]);

  const ready = hostKey !== null && (stored || (username.trim() !== "" && password !== ""));

  const install = async () => {
    if (!hostKey || !ready || installing) return;
    setInstalling(true);
    setError(null);
    setResult(null);
    try {
      const done = await installNodeHelper(node.id, {
        username: stored ? node.ssh_user : username.trim(),
        auth: stored ? "control_plane_key" : "password",
        host_key_fingerprint: hostKey.fingerprint,
        ...(stored ? {} : { password }),
        ...(sudoPassword ? { sudo_password: sudoPassword } : {}),
        force_helper: force,
      });
      setResult(done);
      onInstalled();
    } catch (e) {
      setError(e instanceof Error ? e.message : t("helper.install.failed"));
    } finally {
      setInstalling(false);
    }
  };

  const done = result?.status === "installed" || result?.status === "unchanged";
  const secret = (label: string, hint: string, value: string, set: (v: string) => void, autoFocus = false) => (
    <Field label={label} hint={hint}>
      {(control) => (
        <Input
          {...control}
          type="password"
          autoComplete="off"
          // eslint-disable-next-line jsx-a11y/no-autofocus -- the field appears because the operator asked to fill it in, so focus follows
          autoFocus={autoFocus}
          value={value}
          onChange={(e) => set(e.target.value)}
          disabled={installing}
        />
      )}
    </Field>
  );

  return (
    <Modal
      open
      onClose={installing ? () => {} : onClose}
      size="md"
      title={t("helper.install.title", { node: name })}
      icon={<Wrench size={20} className="text-blue2" />}
      actions={
        done ? (
          <Button tip={null} size="sm" variant="primary" onClick={onClose}>
            {t("common.close")}
          </Button>
        ) : (
          <>
            <Button tip={null} size="sm" onClick={onClose} disabled={installing}>
              {t("common.cancel")}
            </Button>
            <Button tip={t("tips.helperInstallDialog.install")} size="sm" variant="primary" type="submit" form="helper-install" loading={installing} disabled={!ready}>
              {t(helperNeedsInstall(helper) ? "helper.install.install" : "helper.install.reinstall")}
            </Button>
          </>
        )
      }
    >
      <form
        id="helper-install"
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          void install();
        }}
      >
        {result && (
          <div role="status" data-testid="helper-install-result" className="space-y-1 text-[13px]">
            <NodeState state={done ? "ok" : "warn"} label={t(`helper.install.status.${result.status}`, { version: result.version })} />
            {result.reason && <p className="break-words text-muted">{result.reason}</p>}
            {result.refused === "downgrade" && <p className="text-muted">{t("helper.install.downgrade")}</p>}
          </div>
        )}
        {!done && (
          <>
            <p className="text-[13px] text-muted">{t("helper.install.intro")}</p>
            {stored ? (
              <p className="flex flex-wrap items-center justify-between gap-2 text-[13px]">
                <span>{t("helper.install.storedLogin", { user: node.ssh_user })}</span>
                <Button tip={t("tips.helperInstallDialog.otherLogin")} size="sm" variant="ghost" onClick={() => setStored(false)} disabled={installing}>
                  {t("helper.install.otherLogin")}
                </Button>
              </p>
            ) : (
              <>
                <Field label={t("helper.install.user")} hint={t("helper.install.userHint")}>
                  {(control) => (
                    <Input
                      {...control}
                      autoComplete="off"
                      // eslint-disable-next-line jsx-a11y/no-autofocus -- the field appears because the operator asked to fill it in, so focus follows
                      autoFocus
                      value={username}
                      onChange={(e) => setUsername(e.target.value)}
                      disabled={installing}
                    />
                  )}
                </Field>
                {secret(t("helper.install.password"), t("helper.install.passwordHint"), password, setPassword)}
              </>
            )}
            {secret(
              t("nodes.doctor.sudoPassword"),
              t(stored ? "helper.install.sudoHint" : "helper.install.sudoHintLogin"),
              sudoPassword,
              setSudoPassword,
              stored,
            )}
            <div className="flex items-center justify-between gap-3">
              <div>
                <p className="text-[13px] font-medium">{t("helper.install.force")}</p>
                <p className="text-[13px] text-muted">{t("helper.install.forceHint")}</p>
              </div>
              <Toggle tip={t("tips.helperInstallDialog.forceHelper")} on={force} onChange={setForce} label={t("helper.install.force")} disabled={installing} />
            </div>
            <div className="rounded-md border border-line p-3 text-[13px]" data-testid="helper-host-key">
              <p className="font-medium">{t("nodes.install.hostKey")}</p>
              {hostKey ? (
                <>
                  <p className="mt-1 break-all font-mono text-[12.5px]">
                    {hostKey.algorithm} {hostKey.fingerprint}
                  </p>
                  <p className="mt-1 text-muted">
                    {t("nodes.install.hostKeyHint", { command: "ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub" })}
                  </p>
                </>
              ) : error ? (
                <Button tip={t("tips.helperInstallDialog.checkHostKey")} size="sm" className="mt-2" onClick={() => void readHostKey()}>
                  {t("nodes.install.checkHostKey")}
                </Button>
              ) : (
                <Spinner size="sm" label={t("nodes.install.checking")} />
              )}
            </div>
            {installing && <p className="text-[13px] text-muted">{t("helper.install.running")}</p>}
          </>
        )}
        <ErrorLine>{error}</ErrorLine>
      </form>
    </Modal>
  );
}
