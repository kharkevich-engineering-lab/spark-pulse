/** How much of a Mac's memory its GPU may keep: what it is now, and a form to
 *  change it when the node's helper can. The helper holds the bounds and says
 *  them when a figure is outside, so none are repeated here. */

import { useState } from "react";
import { setGpuWiredLimit } from "@/lib/api";
import { formatMb } from "@/lib/memoryLayout";
import { useI18n } from "@/lib/i18n";
import { Button, ErrorLine, Input } from "@/ui";

export default function GpuWiredLimit({
  nodeId,
  limitMb,
  canSet,
  onChanged,
}: {
  nodeId: string;
  /** 0 is macOS's own choice. */
  limitMb: number;
  canSet: boolean;
  onChanged?: () => void;
}) {
  const { t } = useI18n();
  const [draft, setDraft] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const draftMb = Math.round(Number(draft) * 1024);

  const apply = async (mb: number) => {
    setBusy(true);
    setError("");
    try {
      await setGpuWiredLimit(nodeId, mb);
      setDraft(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
      // After a failure too: the helper can set a limit and fail to record it.
      onChanged?.();
    }
  };

  return (
    <div className="space-y-1.5" data-testid={`gpu-wired-limit-${nodeId}`}>
      <div className="flex flex-wrap items-center gap-2">
        {limitMb > 0 ? <span className="font-mono tabular-nums">{formatMb(limitMb)}</span> : t("nodeGpu.wiredLimitDefault")}
        {canSet && draft === null && (
          <Button tip={t("tips.gpuWiredLimit.change")} size="sm" onClick={() => setDraft(limitMb > 0 ? String(limitMb / 1024) : "")}>
            {t("nodeGpu.wiredLimitChange")}
          </Button>
        )}
      </div>
      {draft !== null && (
        <form
          className="flex flex-wrap items-center gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            void apply(draftMb);
          }}
        >
          <Input
            type="number"
            min={0}
            // A limit set elsewhere need not be a round figure of GB.
            step="any"
            // eslint-disable-next-line jsx-a11y/no-autofocus -- the field appears because the operator asked to fill it in, so focus follows
            autoFocus
            className="w-24"
            aria-label={t("nodeGpu.wiredLimitGb")}
            placeholder={t("nodeGpu.gb")}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
          />
          <Button tip={t("tips.gpuWiredLimit.apply")} size="sm" type="submit" disabled={busy || !(draftMb > 0)}>
            {t("nodeGpu.wiredLimitApply")}
          </Button>
          {limitMb > 0 && (
            <Button tip={t("tips.gpuWiredLimit.letMacosChoose")} size="sm" disabled={busy} onClick={() => void apply(0)}>
              {t("nodeGpu.wiredLimitReset")}
            </Button>
          )}
          <Button tip={null} size="sm" disabled={busy} onClick={() => { setDraft(null); setError(""); }}>
            {t("common.cancel")}
          </Button>
        </form>
      )}
      <ErrorLine>{error}</ErrorLine>
    </div>
  );
}
