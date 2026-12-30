/** Nodes that enrolled with a join token and wait for a decision.
 *
 * Each row says what the node said about itself and its hardware fingerprint,
 * and offers Admit and Deny. Until admitted a node is not connected and is
 * never offered for a run.
 */

import { useState } from "react";
import { Check, X } from "lucide-react";
import { admitNode, denyNode } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import { formatSize } from "@/lib/utils";
import type { ClusterNode } from "@/lib/types";
import { Button, Code, ConfirmModal, ErrorLine, KeyValues, NodeState, Section } from "@/ui";

export interface AwaitingNodesProps {
  nodes: ClusterNode[];
  onChanged: () => void;
}

export default function AwaitingNodes({ nodes, onChanged }: AwaitingNodesProps) {
  const { t } = useI18n();
  const [busy, setBusy] = useState<string | null>(null);
  const [denying, setDenying] = useState<ClusterNode | null>(null);
  const [error, setError] = useState<string | null>(null);

  if (nodes.length === 0) return null;

  const admit = async (node: ClusterNode) => {
    setBusy(node.id);
    setError(null);
    try {
      await admitNode(node.id);
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : t("nodes.awaiting.admitFailed"));
    } finally {
      setBusy(null);
    }
  };

  const deny = async () => {
    if (!denying) return;
    const node = denying;
    setDenying(null);
    setBusy(node.id);
    setError(null);
    try {
      await denyNode(node.id);
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : t("nodes.awaiting.denyFailed"));
    } finally {
      setBusy(null);
    }
  };

  return (
    <Section title={t("nodes.awaiting.heading")} meta={String(nodes.length)}>
      <ErrorLine>{error}</ErrorLine>
      <ul className="divide-y divide-line" data-testid="awaiting-nodes">
        {nodes.map((node) => {
          const a = node.awaiting;
          const f = a?.facts ?? {};
          const items: [React.ReactNode, React.ReactNode][] = [
            [t("nodes.awaiting.fingerprint"), <Code key="fp">{a?.fingerprint || "—"}</Code>],
          ];
          if (f.hostname) items.push([t("nodes.awaiting.host"), f.hostname]);
          if (f.platform) items.push([t("nodes.awaiting.platform"), f.platform]);
          if (f.kernel) items.push([t("nodes.awaiting.kernel"), f.kernel]);
          if (f.cpu_count) items.push([t("nodes.awaiting.cores"), String(f.cpu_count)]);
          if (f.memory_bytes) items.push([t("nodes.awaiting.memory"), formatSize(f.memory_bytes)]);
          if (f.agent_version) items.push([t("nodesPage.agent"), f.agent_version]);
          return (
            <li
              key={node.id}
              data-testid={`awaiting-row-${node.id}`}
              className="flex flex-col gap-3 py-3 sm:flex-row sm:items-start sm:justify-between"
            >
              <div className="min-w-0 space-y-2">
                <p className="text-[14px]">
                  <span className="font-semibold">{node.name}</span>
                  <span className="text-muted"> · {node.address || "—"}</span>
                </p>
                <NodeState
                  state="warn"
                  label={t("nodes.awaiting.state")}
                  title={t("nodes.awaiting.stateTitle")}
                />
                <KeyValues items={items} />
              </div>
              <div className="flex shrink-0 gap-2">
                <Button tip={t("tips.awaitingNodes.admitNode")}
                  size="sm"
                  variant="primary"
                  icon={Check}
                  loading={busy === node.id}
                  aria-label={t("nodes.awaiting.admitFor", { name: node.name })}
                  onClick={() => admit(node)}
                >
                  {t("nodes.awaiting.admit")}
                </Button>
                <Button tip={t("tips.awaitingNodes.denyNode")}
                  size="sm"
                  variant="danger"
                  icon={X}
                  disabled={busy === node.id}
                  aria-label={t("nodes.awaiting.denyFor", { name: node.name })}
                  onClick={() => setDenying(node)}
                >
                  {t("nodes.awaiting.deny")}
                </Button>
              </div>
            </li>
          );
        })}
      </ul>
      {denying && (
        <ConfirmModal
          open
          onClose={() => setDenying(null)}
          title={t("nodes.awaiting.denyTitle", { name: denying.name })}
          message={t("nodes.awaiting.denyBody")}
          confirmLabel={t("nodes.awaiting.deny")}
          confirmVariant="danger"
          onConfirm={deny}
        />
      )}
    </Section>
  );
}
