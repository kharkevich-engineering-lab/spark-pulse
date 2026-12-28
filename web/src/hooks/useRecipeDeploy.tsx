/** Deploying a recipe, and the three ways it can stop on a question.
 *
 * A create can be refused for a reason the operator can answer: the pre-flight
 * found something, the memory does not add up, or the model is not here yet.
 * Each keeps the exact request that was refused, so answering re-issues the
 * very same deploy with one thing added, never an approximation of it.
 */

import { useState } from "react";
import { Download } from "lucide-react";
import { ApiError, createDeployment, failureText, fetchPlacement, fetchRecipe, memoryRefusal, scheduleDeploy } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import type { Deployment, PreflightReport } from "@/lib/types";
import { Button, Modal } from "@/ui";
import PreflightPanel from "@/components/PreflightPanel";
import { deployParams, occupancy, recipeParallelism } from "@/components/DeployOptions";

export type DeployRequest = Parameters<typeof createDeployment>[0];

type Stop = { request: DeployRequest } & (
  | { kind: "preflight"; report: PreflightReport }
  | { kind: "memory"; reason: string }
  | { kind: "model"; model: string }
);

function field(value: unknown, key: string): unknown {
  return value && typeof value === "object" ? (value as Record<string, unknown>)[key] : undefined;
}

/** The question a refusal asks, or null when it is an ordinary failure. One
 *  that was already gone past is not asked again. */
function stopOf(error: unknown, request: DeployRequest): Stop | null {
  if (!(error instanceof ApiError)) return null;
  const detail = field(error.payload, "detail");
  if (error.status === 409 && !request.skip_preflight) {
    const report = field(detail, "preflight");
    if (report && typeof report === "object") return { kind: "preflight", request, report: report as PreflightReport };
  }
  if (error.status === 400) {
    const reason = memoryRefusal(error);
    if (reason && !request.skip_memory_fit) return { kind: "memory", request, reason };
    const model = field(field(detail, "missing_model"), "model");
    if (typeof model === "string" && model) return { kind: "model", request, model };
  }
  return null;
}

export function useRecipeDeploy({
  onStarted,
  onScheduled,
  onError,
}: {
  onStarted: (run: Deployment) => void;
  onScheduled: (model: string, name: string) => void;
  onError: (message: string) => void;
}) {
  const { t } = useI18n();
  const [stop, setStop] = useState<Stop | null>(null);
  const [busy, setBusy] = useState(false);

  const deploy = async (request: DeployRequest) => {
    setBusy(true);
    try {
      const run = await createDeployment(request);
      setStop(null);
      onStarted(run);
    } catch (e) {
      const asked = stopOf(e, request);
      setStop(asked);
      if (!asked) onError(failureText(e) ?? t("recipes.deployFailed"));
    } finally {
      setBusy(false);
    }
  };

  /** The recipe as its page opens: its own values, on the nodes Automatic
   *  picks. Several nodes are asked for by name, as the page does, because the
   *  control plane never spreads a run nobody asked to spread. */
  const deployDefaults = async (id: string) => {
    setBusy(true);
    try {
      const recipe = await fetchRecipe(id);
      const params = deployParams(recipe, {});
      const spread = occupancy(recipeParallelism(recipe));
      const placed = spread > 1 ? await fetchPlacement({ recipe_id: id, params, spread }) : null;
      const nodes = placed?.automatic ? placed.nodes : undefined;
      await deploy({ recipe_id: id, name: recipe.name, params, nodes, automatic: nodes ? true : undefined });
    } catch (e) {
      onError(memoryRefusal(e) ?? failureText(e) ?? t("recipes.deployFailed"));
    } finally {
      setBusy(false);
    }
  };

  const downloadFirst = async (request: DeployRequest, model: string) => {
    const { skip_preflight: _asked, ...rest } = request;
    setBusy(true);
    try {
      await scheduleDeploy({ ...rest, model: request.model || model });
      onScheduled(model, request.name);
    } catch (e) {
      onError(failureText(e) ?? t("recipes.downloadFailed"));
    } finally {
      setStop(null);
      setBusy(false);
    }
  };

  const cancel = (
    <Button size="sm" onClick={() => setStop(null)}>
      {t("common.cancel")}
    </Button>
  );
  const anyway = (skip: Partial<DeployRequest>) => (
    <>
      {cancel}
      <Button size="sm" variant="danger" loading={busy} onClick={() => stop && void deploy({ ...stop.request, ...skip })}>
        {t("recipes.deployAnyway")}
      </Button>
    </>
  );

  const dialog = stop && (
    <div data-testid={{ preflight: "preflight-block-modal", memory: "memory-fit-modal", model: "missing-model-modal" }[stop.kind]}>
      {stop.kind === "preflight" && (
        <Modal open size="md" onClose={() => setStop(null)} title={t("recipes.preflightBlocked")} actions={anyway({ skip_preflight: true })}>
          <PreflightPanel report={stop.report} />
        </Modal>
      )}
      {stop.kind === "memory" && (
        <Modal open size="md" onClose={() => setStop(null)} title={t("recipes.memoryFitTitle")} actions={anyway({ skip_memory_fit: true })}>
          <div className="space-y-3 text-[14px]">
            <p>{t("recipes.memoryFitBody", { name: stop.request.name, reason: stop.reason })}</p>
            <p className="text-muted">{t("recipes.memoryFitRisk")}</p>
          </div>
        </Modal>
      )}
      {stop.kind === "model" && (
        <Modal
          open
          size="md"
          onClose={() => setStop(null)}
          title={t("recipes.missingModelTitle")}
          actions={
            <>
              {cancel}
              <Button
                size="sm"
                variant="primary"
                icon={Download}
                loading={busy}
                onClick={() => void downloadFirst(stop.request, stop.model)}
              >
                {t("recipes.downloadAndDeploy")}
              </Button>
            </>
          }
        >
          <div className="space-y-3 text-[14px] text-muted">
            <p>{t("recipes.missingModelBody", { model: stop.model, name: stop.request.name })}</p>
            <p>{t("recipes.missingModelWait")}</p>
          </div>
        </Modal>
      )}
    </div>
  );

  return { deploy, deployDefaults, busy, dialog };
}
