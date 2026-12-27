/** A GB10's graphics clock limit: what is set, and the choices to change it.
 *
 *  Nothing is applied but by a click. The limit shown is the one this app set:
 *  the driver reports no locked clock, so a limit set by hand is not seen, and
 *  whether it is in effect is read from the graphics clock under load. */

import { useCallback, useState } from "react";
import { useQuery } from "@/hooks/useQuery";
import { clockEffect } from "@/lib/gpuClock";
import { fetchGpuClockLimit, setGpuClockLimit } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import type { GpuClockLimit as GpuClockLimitRead, NodeStats } from "@/lib/types";
import { Button, ErrorLine, InfoTip, Input, Section, Spinner } from "@/ui";

/** The reasons the server names, as literal keys so each is visible to the i18n lint. */
const REASON: Record<string, string> = {
  no_helper: "gpuClock.reason.no_helper",
  helper_down: "gpuClock.reason.helper_down",
  helper_old: "gpuClock.reason.helper_old",
  no_gpu: "gpuClock.reason.no_gpu",
  unreachable: "gpuClock.reason.unreachable",
  failed: "gpuClock.reason.failed",
};

export default function GpuClockLimit({
  nodeId,
  stats,
  onChanged,
}: {
  nodeId: string;
  stats: NodeStats;
  onChanged?: () => void;
}) {
  const { t, language } = useI18n();
  const read = useCallback((signal?: AbortSignal) => fetchGpuClockLimit(nodeId, signal), [nodeId]);
  const { data, loading, refetch } = useQuery<GpuClockLimitRead>(read);
  const [draft, setDraft] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const apply = async (mhz: number) => {
    setBusy(true);
    setError("");
    try {
      await setGpuClockLimit(nodeId, mhz);
      setDraft(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
      // After a failure too: the helper can set a limit and fail to say so.
      await refetch();
      onChanged?.();
    }
  };

  const title = t("gpuClock.title");
  if (!data) {
    return (
      <Section title={title} data-testid={`gpu-clock-${nodeId}`}>
        {loading ? <Spinner size="sm" label={t("common.loading")} /> : null}
      </Section>
    );
  }
  if (!data.supported) {
    // A Mac, or a node with no NVIDIA driver, has nothing to say about it.
    if (data.reason === "not_linux" || data.reason === "no_gpu") return null;
    return (
      <Section title={title} data-testid={`gpu-clock-${nodeId}`}>
        <p className="text-[12.5px] text-muted">
          {t(REASON[data.reason] ?? REASON.failed, { detail: data.detail })}
        </p>
      </Section>
    );
  }

  const limit = data.limit_mhz ?? 0;
  const max = data.max_mhz ?? 0;
  const draftMhz = Math.round(Number(draft));
  const inRange = draftMhz >= data.min_mhz && (max === 0 || draftMhz <= max);
  const effect = clockEffect(limit, stats.gpu[0]);
  const mhz = (n: number) => new Intl.NumberFormat(language).format(n);

  return (
    <Section
      title={title}
      description={t("gpuClock.subtitle")}
      data-testid={`gpu-clock-${nodeId}`}
      actions={
        <InfoTip label={t("gpuClock.aboutLabel")}>
          <span className="block max-w-xs">{t("gpuClock.about")}</span>
        </InfoTip>
      }
    >
      <div className="space-y-2">
        <p className="font-medium tabular-nums" data-testid="gpu-clock-state">
          {limit > 0 ? t("gpuClock.limited", { mhz: mhz(limit) }) : t("gpuClock.none")}
          {limit > 0 && data.persisted && <span className="ml-2 font-normal text-muted">{t("gpuClock.kept")}</span>}
        </p>
        {effect.kind === "wait" && <p className="text-[12.5px] text-muted">{t("gpuClock.effect.wait")}</p>}
        {effect.kind === "in" && <p className="text-[12.5px] text-muted">{t("gpuClock.effect.in", { mhz: mhz(effect.mhz) })}</p>}
        {effect.kind === "not" && (
          <p className="text-[12.5px] text-warn" role="status">
            {t("gpuClock.effect.not", { mhz: mhz(effect.mhz) })}
          </p>
        )}
        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            disabled={busy || limit === data.recommended_mhz}
            onClick={() => void apply(data.recommended_mhz)}
          >
            {t("gpuClock.applyRecommended", { mhz: mhz(data.recommended_mhz) })}
          </Button>
          {draft === null && (
            <Button size="sm" disabled={busy} onClick={() => setDraft(limit > 0 ? String(limit) : "")}>
              {t("gpuClock.other")}
            </Button>
          )}
          {limit > 0 && (
            <Button size="sm" disabled={busy} onClick={() => void apply(0)}>
              {t("gpuClock.remove")}
            </Button>
          )}
        </div>
        {draft !== null && (
          <form
            className="flex flex-wrap items-center gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              void apply(draftMhz);
            }}
          >
            <Input
              type="number"
              min={data.min_mhz}
              max={max || undefined}
              // eslint-disable-next-line jsx-a11y/no-autofocus -- the field appears because the operator asked to fill it in, so focus follows
              autoFocus
              className="w-28"
              aria-label={t("gpuClock.mhzLabel")}
              placeholder={t("gpuClock.mhz")}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
            />
            <Button size="sm" type="submit" disabled={busy || !inRange}>
              {t("gpuClock.apply")}
            </Button>
            <Button size="sm" disabled={busy} onClick={() => { setDraft(null); setError(""); }}>
              {t("common.cancel")}
            </Button>
            <span className="text-[12.5px] text-muted">{t("gpuClock.range", { min: mhz(data.min_mhz), max: mhz(max) })}</span>
          </form>
        )}
        <ErrorLine>{error}</ErrorLine>
      </div>
    </Section>
  );
}
