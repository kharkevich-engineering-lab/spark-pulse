/** A GB10's graphics clock limit: what is set, and the choices to change it.
 *
 *  Nothing is applied but by a click. The limit shown is the one this app set:
 *  the driver reports no locked clock, so a limit set by hand is not seen, and
 *  whether it is in effect is read from the graphics clock under load. */

import { useCallback, useEffect, useState } from "react";
import { useQuery } from "@/hooks/useQuery";
import { clockEffect } from "@/lib/gpuClock";
import { fetchGpuClockLimit, setGpuClockLimit } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import type { GpuClockLimit as GpuClockLimitRead, NodeStats } from "@/lib/types";
import SettingTrial from "@/components/nodes/SettingTrial";
import { Button, ErrorLine, InfoTip, Input, Section, Spinner } from "@/ui";
import ReadError from "@/components/ReadError";

/** The reasons the server names, as literal keys so each is visible to the i18n lint. */
const REASON: Record<string, string> = {
  no_helper: "gpuClock.reason.no_helper",
  helper_down: "gpuClock.reason.helper_down",
  helper_old: "gpuClock.reason.helper_old",
  no_gpu: "gpuClock.reason.no_gpu",
  unreachable: "gpuClock.reason.unreachable",
  failed: "gpuClock.reason.failed",
};

/** The other GB10 nodes a run could share this one with. */
export interface ClockPeer {
  id: string;
  name: string;
}

export default function GpuClockLimit({
  nodeId,
  nodeName,
  peers = [],
  stats,
  onChanged,
}: {
  nodeId: string;
  nodeName?: string;
  peers?: ClockPeer[];
  stats: NodeStats;
  onChanged?: () => void;
}) {
  const { t, language } = useI18n();
  const read = useCallback((signal?: AbortSignal) => fetchGpuClockLimit(nodeId, signal), [nodeId]);
  const { data, loading, error: readError, refetch } = useQuery<GpuClockLimitRead>(read);
  const [draft, setDraft] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  // What each peer holds, to say when a run over several nodes would not get
  // the same clock on all of them. Only a warning: the nodes may differ on purpose.
  const [others, setOthers] = useState<{ name: string; mhz: number }[]>([]);
  const peerKey = peers.map((p) => p.id).join(",");
  const seen = data?.limit_mhz ?? 0;
  useEffect(() => {
    let live = true;
    void Promise.all(
      peers.map((p) =>
        fetchGpuClockLimit(p.id)
          .then((r) => (r.supported ? { name: p.name, mhz: r.limit_mhz ?? 0 } : null))
          .catch(() => null),
      ),
    ).then((rows) => {
      if (live) setOthers(rows.filter((r): r is { name: string; mhz: number } => r !== null));
    });
    return () => {
      live = false;
    };
    // The peers are read again when this node's own limit changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [peerKey, seen]);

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
        <ReadError what={t("readErrors.clockLimit")} error={readError} onRetry={refetch} />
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
  // Set, and kept, but not applied since the node last started: it failed at boot.
  const idle = limit > 0 && data.persisted === true && data.active === false;
  const effect = idle ? ({ kind: "none" } as const) : clockEffect(limit, stats.gpu[0]);
  const mhz = (n: number) => new Intl.NumberFormat(language).format(n);
  const describe = (name: string, n: number) =>
    n > 0 ? t("gpuClock.peerAt", { name, mhz: mhz(n) }) : t("gpuClock.peerNone", { name });
  const differ = others.some((o) => o.mhz !== limit);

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
          {limit > 0
            ? idle
              ? t("gpuClock.notApplied", { mhz: mhz(limit) })
              : t("gpuClock.limited", { mhz: mhz(limit) })
            : t("gpuClock.none")}
          {limit > 0 && !idle && data.persisted === true && (
            <span className="ml-2 font-normal text-muted">{t("gpuClock.kept")}</span>
          )}
        </p>
        {effect.kind === "wait" && <p className="text-[12.5px] text-muted">{t("gpuClock.effect.wait")}</p>}
        {effect.kind === "in" && <p className="text-[12.5px] text-muted">{t("gpuClock.effect.in", { mhz: mhz(effect.mhz) })}</p>}
        {effect.kind === "not" && (
          <p className="text-[12.5px] text-warn" role="status">
            {t("gpuClock.effect.not", { mhz: mhz(effect.mhz) })}
          </p>
        )}
        {data.measuring && (
          <p className="text-[12.5px] text-warn" role="status" data-testid="gpu-clock-measuring">
            {t("gpuClock.measuring")}
          </p>
        )}
        {!data.measuring && (
        <div className="flex flex-wrap items-center gap-2">
          <Button tip={t("tips.gpuClockLimit.applyRecommended")}
            size="sm"
            disabled={busy || limit === data.recommended_mhz}
            onClick={() => void apply(data.recommended_mhz)}
          >
            {t("gpuClock.applyRecommended", { mhz: mhz(data.recommended_mhz) })}
          </Button>
          {draft === null && (
            <Button tip={t("tips.gpuClockLimit.otherValue")} size="sm" disabled={busy} onClick={() => setDraft(limit > 0 ? String(limit) : "")}>
              {t("gpuClock.other")}
            </Button>
          )}
          {idle && (
            <Button tip={t("tips.gpuClockLimit.applyAgain")} size="sm" disabled={busy} onClick={() => void apply(limit)}>
              {t("gpuClock.applyAgain")}
            </Button>
          )}
          {limit > 0 ? (
            <Button tip={t("tips.gpuClockLimit.removeLimit")} size="sm" disabled={busy} onClick={() => void apply(0)}>
              {t("gpuClock.remove")}
            </Button>
          ) : (
            <Button tip={t("tips.gpuClockLimit.resetClocks")} size="sm" disabled={busy} onClick={() => void apply(0)}>
              {t("gpuClock.reset")}
            </Button>
          )}
        </div>
        )}
        {draft !== null && !data.measuring && (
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
            <Button tip={t("tips.gpuClockLimit.applyTyped")} size="sm" type="submit" disabled={busy || !inRange}>
              {t("gpuClock.apply")}
            </Button>
            <Button tip={null} size="sm" disabled={busy} onClick={() => { setDraft(null); setError(""); }}>
              {t("common.cancel")}
            </Button>
            <span className="text-[12.5px] text-muted">{t("gpuClock.range", { min: mhz(data.min_mhz), max: mhz(max) })}</span>
          </form>
        )}
        {differ && (
          <p className="text-[12.5px] text-warn" data-testid="gpu-clock-differs">
            {t("gpuClock.differ", {
              nodes: [describe(nodeName ?? nodeId, limit), ...others.map((o) => describe(o.name, o.mhz))].join(", "),
            })}
          </p>
        )}
        {limit === 0 && <p className="text-[12.5px] text-muted">{t("gpuClock.resetNote")}</p>}
        {!idle && (
          <SettingTrial
            nodeId={nodeId}
            limit={limit}
            tryMhz={data.recommended_mhz}
            onChanged={() => {
              void refetch();
              onChanged?.();
            }}
          />
        )}
        <ErrorLine>{error}</ErrorLine>
      </div>
    </Section>
  );
}
