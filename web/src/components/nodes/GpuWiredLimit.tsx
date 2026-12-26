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
  const gib = Number(draft);

  const apply = async (mb: number) => {
    setBusy(true);
    setError("");
    try {
      await setGpuWiredLimit(nodeId, mb);
      setDraft(null);
      onChanged?.();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-1.5" data-testid={`gpu-wired-limit-${nodeId}`}>
      <div className="flex flex-wrap items-center gap-2">
        {limitMb > 0 ? <span className="font-mono tabular-nums">{formatMb(limitMb)}</span> : t("nodeGpu.wiredLimitDefault")}
        {canSet && draft === null && (
          <Button size="sm" onClick={() => setDraft(limitMb > 0 ? String(limitMb / 1024) : "")}>
            {t("nodeGpu.wiredLimitChange")}
          </Button>
        )}
      </div>
      {draft !== null && (
        <form
          className="flex flex-wrap items-center gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            void apply(Math.round(gib * 1024));
          }}
        >
          <Input
            type="number"
            min={1}
            step={0.5}
            autoFocus
            className="w-24"
            aria-label={t("nodeGpu.wiredLimitGb")}
            placeholder={t("nodeGpu.gb")}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
          />
          <Button size="sm" type="submit" disabled={busy || !(gib > 0)}>
            {t("nodeGpu.wiredLimitApply")}
          </Button>
          {limitMb > 0 && (
            <Button size="sm" disabled={busy} onClick={() => void apply(0)}>
              {t("nodeGpu.wiredLimitReset")}
            </Button>
          )}
          <Button size="sm" disabled={busy} onClick={() => { setDraft(null); setError(""); }}>
            {t("common.cancel")}
          </Button>
        </form>
      )}
      <ErrorLine>{error}</ErrorLine>
    </div>
  );
}
