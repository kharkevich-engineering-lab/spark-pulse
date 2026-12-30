/** Tidy a node's memory by hand: drop the page cache and compact free memory.
 *
 * Beside the node's memory shape and beside the pre-flight's memory-shape
 * warning. It is the agent's own operation (the helper first, the sudo rule
 * second), so the page does not guess which path will do it: the answer says
 * what was done, by which path and what the memory looked like before and
 * after. The typed command is only the fallback for a node with neither path.
 *
 * With a run on the node it asks first, in one line: dropping cached files
 * makes builds and model loads read from disk again for a while, and the
 * running model may pause briefly. How a serving engine takes it under load is
 * not measured, so the line says "may".
 */

import { useEffect, useRef, useState } from "react";
import { Sparkles } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { fetchDeployments, tidyNodeMemory } from "@/lib/api";
import { formatSize } from "@/lib/utils";
import { Button } from "@/ui";
import type { ClusterNode, Deployment, MemoryTidy } from "@/lib/types";

/** What an operator types when neither the helper nor the sudo rule is there. */
export const TIDY_COMMAND =
  "sudo sh -c 'sync; echo 3 > /proc/sys/vm/drop_caches; echo 1 > /proc/sys/vm/compact_memory'";

/** A run counts as on the node in every phase but a finished one: `starting`
 *  and `stopping` are on it, and so is one whose phase is not known. */
const FINISHED = new Set(["stopped", "error"]);

/** The names of the runs on `node`: an unfinished run with a rank there. The
 *  control node carries a run that names no address. */
export function runsOnNode(
  deployments: Deployment[],
  node: Pick<ClusterNode, "address" | "is_control_plane">,
): string[] {
  return deployments
    .filter((d) => !FINISHED.has(String(d.phase ?? d.status)))
    .filter((d) => {
      const at = d.nodes ?? [];
      return at.length === 0 ? node.is_control_plane : at.includes(node.address);
    })
    .map((d) => d.name);
}

/** A Mac has no page cache to drop and nothing to compact: not offered. */
export function canTidy(node: Pick<ClusterNode, "platform">): boolean {
  return !(node.platform ?? "").startsWith("darwin/");
}

type Phase = "idle" | "asking" | "busy";

/** The result, in one short line: the figures with their basis. The path and
 *  the seconds are in the title, for a pointer, not in the column. */
export function TidyResult({ answer }: { answer: MemoryTidy }) {
  const { t } = useI18n();
  const via =
    answer.via === "helper" ? t("tidy.viaHelper") : answer.via === "sudo" ? t("tidy.viaSudo") : t("tidy.viaUnknown");
  const title = t("tidy.detail", { via, seconds: answer.seconds < 1 ? "< 1" : String(answer.seconds) });
  if (answer.status === "tidied") {
    return (
      <p className="text-[12.5px] text-good" role="status" title={title} data-testid="tidy-memory-done">
        {answer.before && answer.after
          ? t("tidy.done", {
              before: formatSize(answer.before.unbroken_bytes),
              after: formatSize(answer.after.unbroken_bytes),
              basis: t(answer.after.basis === "all_zones" ? "tidy.basisAll" : "tidy.basisZone"),
            })
          : t("tidy.doneNoShape")}
      </p>
    );
  }
  if (answer.status === "not_confirmed") {
    return (
      <p className="text-[12.5px] text-warn" role="status" title={answer.detail} data-testid="tidy-memory-unconfirmed">
        {t("tidy.notConfirmed")}
      </p>
    );
  }
  return (
    <div className="space-y-1" role="status" data-testid="tidy-memory-failed">
      <p className="text-[12.5px] text-bad" title={answer.detail}>
        {t("tidy.failed", { detail: answer.detail })}
      </p>
      {answer.via === "none" && (
        <p className="text-[12.5px] text-muted">
          {t("tidy.fallback")}{" "}
          <code className="font-mono break-all" data-testid="tidy-memory-command">
            {TIDY_COMMAND}
          </code>
        </p>
      )}
    </div>
  );
}

export default function TidyMemory({
  node,
  onTidied,
  onResult,
  showResult = true,
}: {
  node: Pick<ClusterNode, "id" | "name" | "address" | "is_control_plane" | "platform">;
  /** Called after a tidy that was done or not confirmed (the write may have
   *  happened), so the caller reads the memory again. */
  onTidied?: () => void;
  /** Hands the answer to a parent that draws it where it survives a re-read. */
  onResult?: (answer: MemoryTidy) => void;
  /** False when the parent draws the result itself. */
  showResult?: boolean;
}) {
  const { t } = useI18n();
  const [phase, setPhase] = useState<Phase>("idle");
  const [runs, setRuns] = useState<string[]>([]);
  const [answer, setAnswer] = useState<MemoryTidy | null>(null);
  const [error, setError] = useState<string | null>(null);
  const button = useRef<HTMLButtonElement>(null);
  const confirm = useRef<HTMLDivElement>(null);
  // Focus follows the question: onto the confirmation when it opens, and back
  // onto the button when it is cancelled or the tidy has finished.
  const focusButton = useRef(false);

  useEffect(() => {
    if (phase === "asking") confirm.current?.focus();
    else if (phase === "idle" && focusButton.current) {
      focusButton.current = false;
      button.current?.focus();
    }
  }, [phase]);

  if (!canTidy(node)) return null;

  const go = async () => {
    focusButton.current = true;
    setPhase("busy");
    setAnswer(null);
    setError(null);
    try {
      const result = await tidyNodeMemory(node.id);
      setAnswer(result);
      onResult?.(result);
      if (result.status !== "failed") onTidied?.();
    } catch (e) {
      setError(e instanceof Error ? e.message : t("tidy.failed", { detail: "" }));
    } finally {
      setPhase("idle");
    }
  };

  const start = async () => {
    setAnswer(null);
    setError(null);
    let found: string[] | null = null;
    try {
      found = runsOnNode(await fetchDeployments(), node);
    } catch {
      // Unknown is not "nothing running": ask, in the general words.
      found = null;
    }
    if (found !== null && found.length === 0) {
      await go();
      return;
    }
    setRuns(found ?? []);
    setPhase("asking");
  };

  const cancel = () => {
    focusButton.current = true;
    setPhase("idle");
  };

  return (
    <div className="space-y-1" data-testid={`tidy-memory-${node.id}`}>
      <Button tip={t("tips.tidyMemory.tidyMemory")}
        ref={button}
        size="sm"
        variant="ghost"
        icon={Sparkles}
        loading={phase === "busy"}
        disabled={phase === "asking"}
        onClick={() => void start()}
        data-testid="tidy-memory-button"
      >
        {t("tidy.button")}
      </Button>

      {phase === "asking" && (
        <div ref={confirm} tabIndex={-1} className="space-y-1 outline-none" data-testid="tidy-memory-confirm" role="alert">
          <p className="text-[12.5px] text-muted">
            {runs.length > 0
              ? t("tidy.confirm", { node: node.name, runs: runs.join(", ") })
              : t("tidy.confirmUnknown", { node: node.name })}
          </p>
          <div className="flex gap-2">
            <Button tip={null} size="sm" onClick={() => void go()} data-testid="tidy-memory-go">
              {t("tidy.go")}
            </Button>
            <Button tip={null} size="sm" variant="ghost" onClick={cancel}>
              {t("tidy.cancel")}
            </Button>
          </div>
        </div>
      )}

      {error && (
        <p className="text-[12.5px] text-bad" data-testid="tidy-memory-error">
          {error}
        </p>
      )}

      {showResult && answer && <TidyResult answer={answer} />}
    </div>
  );
}
