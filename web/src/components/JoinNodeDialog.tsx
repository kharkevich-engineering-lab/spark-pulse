/** Join a node without SSH: name it, pick a lifetime, copy one command.
 *
 * The token is single use. It is shown here, beside the command and never in
 * it, and nowhere else: it is held in this dialog's state for as long as the dialog is open
 * and is never written to storage or logged. The node that runs it lands under
 * *Awaiting approval* unless the token was minted pre-approved.
 */

import { useRef, useState } from "react";
import { Check, Copy, KeyRound } from "lucide-react";
import { createJoinToken, revokeJoinToken } from "@/lib/api";
import { useConfig } from "@/lib/config";
import { useI18n } from "@/lib/i18n";
import type { JoinToken } from "@/lib/types";
import { Button, ErrorLine, Field, Input, Modal, Select, Toggle } from "@/ui";

const TTLS = [
  { seconds: 900, key: "nodes.join.expiry15" },
  { seconds: 3600, key: "nodes.join.expiry60" },
] as const;

export interface JoinNodeDialogProps {
  /** The command made, if any: only then is a join to watch for. */
  onClose: (minted: JoinToken | null) => void;
}

export default function JoinNodeDialog({ onClose }: JoinNodeDialogProps) {
  const { t } = useI18n();
  // With sign-in off every caller on the LAN is the operator, so a node waits
  // for approval: the server refuses a pre-approved token then.
  const authOn = useConfig().config?.auth_enabled ?? false;
  const [name, setName] = useState("");
  const [ttl, setTtl] = useState<number>(TTLS[0].seconds);
  const [preapproved, setPreapproved] = useState(false);
  const [sudoers, setSudoers] = useState(true);
  const [helper, setHelper] = useState(false);
  const [minting, setMinting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [minted, setMinted] = useState<JoinToken | null>(null);
  const [copied, setCopied] = useState(false);
  const [copyFailed, setCopyFailed] = useState(false);
  const commandRef = useRef<HTMLPreElement>(null);

  /** Select the command text and copy the selection; false if the browser refuses. */
  const copySelected = (): boolean => {
    const node = commandRef.current;
    if (!node) return false;
    const selection = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(node);
    selection?.removeAllRanges();
    selection?.addRange(range);
    try {
      return document.execCommand("copy");
    } catch {
      return false;
    }
  };

  const create = async () => {
    setMinting(true);
    setError(null);
    try {
      setMinted(await createJoinToken({ name: name.trim(), ttl_seconds: ttl, preapproved: authOn && preapproved, sudoers, helper }));
    } catch (e) {
      setError(e instanceof Error ? e.message : t("nodes.join.failed"));
    } finally {
      setMinting(false);
    }
  };

  /** Ends the command just made, for an operator who will not run it. Closing
   *  with Done leaves it live: they have copied it. */
  const revoke = async () => {
    if (!minted) return;
    try {
      await revokeJoinToken(minted.id);
      onClose(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : t("nodes.join.failed"));
    }
  };

  const copy = async () => {
    if (!minted) return;
    setCopyFailed(false);
    try {
      await navigator.clipboard.writeText(minted.command);
    } catch {
      // No async clipboard outside a secure context: select the text and ask
      // the browser to copy the selection.
      if (!copySelected()) {
        setCopied(false);
        setCopyFailed(true);
        return;
      }
    }
    setCopied(true);
    setTimeout(() => setCopied(false), 1800);
  };

  return (
    <Modal
      open
      onClose={() => onClose(minted)}
      size="md"
      title={t("nodes.join.title")}
      icon={<KeyRound size={20} className="text-blue2" />}
      actions={
        minted ? (
          <>
            <Button size="sm" icon={copied ? Check : Copy} onClick={copy}>
              {copied ? t("common.copied") : t("common.copy")}
            </Button>
            <Button size="sm" onClick={revoke}>
              {t("nodes.join.revoke")}
            </Button>
            <Button size="sm" variant="primary" onClick={() => onClose(minted)}>
              {t("nodes.join.done")}
            </Button>
          </>
        ) : (
          <>
            <Button size="sm" onClick={() => onClose(null)}>
              {t("common.cancel")}
            </Button>
            <Button size="sm" variant="primary" loading={minting} disabled={!name.trim()} onClick={create}>
              {t("nodes.join.create")}
            </Button>
          </>
        )
      }
    >
      {minted ? (
        <div className="space-y-3">
          <p className="text-[14px] text-muted">{t("nodes.join.once")}</p>
          <pre
            ref={commandRef}
            aria-label={t("nodes.join.command")}
            tabIndex={0}
            data-testid="join-command"
            className="max-h-48 overflow-auto whitespace-pre-wrap break-all rounded-md border border-line bg-bg p-3 font-mono text-[12.5px]"
          >
            {minted.command}
          </pre>
          <div className="space-y-1">
            <p className="text-[13px] text-muted">{t("nodes.join.tokenHint")}</p>
            <div className="flex items-center gap-2">
              <pre
                aria-label={t("nodes.join.token")}
                tabIndex={0}
                data-testid="join-token"
                className="min-w-0 flex-1 overflow-auto whitespace-pre-wrap break-all rounded-md border border-line bg-bg p-3 font-mono text-[12.5px]"
              >
                {minted.token}
              </pre>
              <Button size="sm" icon={Copy} onClick={() => void navigator.clipboard?.writeText(minted.token).catch(() => undefined)}>
                {t("nodes.join.copyToken")}
              </Button>
            </div>
          </div>
          <p className="text-[13px] text-muted">
            {t("nodes.join.expires", { time: new Date(minted.expires_at).toLocaleString() })}
          </p>
          <ErrorLine>{error}</ErrorLine>
          {copyFailed && <p className="text-[13px] text-warn">{t("nodes.join.copyFailed")}</p>}
          {minted.warning && <p className="text-[13px] text-warn">{minted.warning}</p>}
          {!minted.preapproved && <p className="text-[13px] text-muted">{t("nodes.join.next")}</p>}
        </div>
      ) : (
        <div className="space-y-4">
          <p className="text-[14px] text-muted">{t("nodes.join.intro")}</p>
          <Field label={t("nodes.join.name")}>
            {(control) => (
              <Input
                {...control}
                type="text"
                autoFocus
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder={t("nodes.join.namePlaceholder")}
              />
            )}
          </Field>
          <Field label={t("nodes.join.expiry")}>
            {(control) => (
              <Select {...control} value={String(ttl)} onChange={(e) => setTtl(Number(e.target.value))}>
                {TTLS.map((o) => (
                  <option key={o.seconds} value={o.seconds}>
                    {t(o.key)}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <div className="flex items-start justify-between gap-4">
            <div className="min-w-0">
              <p className="text-[13px] font-medium">{t("nodes.join.preapproved")}</p>
              <p className="text-[13px] leading-snug text-muted">
                {authOn ? t("nodes.join.preapprovedHint") : t("nodes.join.preapprovedNeedsAuth")}
              </p>
            </div>
            <Toggle
              on={authOn && preapproved}
              onChange={setPreapproved}
              disabled={!authOn}
              label={t("nodes.join.preapproved")}
            />
          </div>
          <div className="flex items-start justify-between gap-4">
            <div className="min-w-0">
              <p className="text-[13px] font-medium">{t("nodes.join.sudoers")}</p>
              <p className="text-[13px] leading-snug text-muted">{t("nodes.join.sudoersHint")}</p>
            </div>
            <Toggle on={sudoers} onChange={setSudoers} label={t("nodes.join.sudoers")} />
          </div>
          <div className="flex items-start justify-between gap-4">
            <div className="min-w-0">
              <p className="text-[13px] font-medium">{t("nodes.join.helper")}</p>
              <p className="text-[13px] leading-snug text-muted">{t("nodes.join.helperHint")}</p>
            </div>
            <Toggle on={helper} onChange={setHelper} label={t("nodes.join.helper")} />
          </div>
          <ErrorLine>{error}</ErrorLine>
        </div>
      )}
    </Modal>
  );
}
