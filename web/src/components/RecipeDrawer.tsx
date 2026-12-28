/** Recipe drawer — uses SlideDrawer for layout, RecipeForm for content. */

import { useState, useEffect, useRef, useCallback } from "react";
import { useI18n } from "@/lib/i18n";
import RecipeForm from "./RecipeForm";
import DeployOptions, { EngineSelect, deployParams, type DeployOptionsValue } from "./DeployOptions";
import { Button, ConfirmModal } from "@/ui";
import { X } from "lucide-react";
import { Link } from "react-router-dom";
import SlideDrawer from "./SlideDrawer";
import ServesChip from "./ServesChip";
import type { RecipeDetail, RecipeCustomization, RecipeFormRef } from "@/lib/types";
import { wontRunHere } from "@/lib/types";

export default function RecipeDrawer({ recipe, customization, isRunning, clusterAvailable, onClose, onError, onDeploy, onSaveCustomization, onReset, onUninstall }: {
  recipe: RecipeDetail;
  customization: RecipeCustomization;
  isRunning: boolean;
  /** Whether this install can run a `cluster_only` recipe at all. */
  clusterAvailable: boolean;
  onClose: () => void;
  onError: (msg: string) => void;
  onDeploy?: (name: string, params: Record<string, unknown>, options?: DeployOptionsValue) => Promise<void | boolean>;
  onSaveCustomization?: (fields: Partial<RecipeCustomization>) => void;
  onReset?: () => void | Promise<void>;
  /** Uninstalls a recipe installed from a collection; only passed for one. */
  onUninstall?: () => void;
}) {
  const { t } = useI18n();
  const formRef = useRef<RecipeFormRef>(null);
  const [deployOptions, setDeployOptions] = useState<DeployOptionsValue>({});
  const clusterBlocked = recipe.cluster_only && !clusterAvailable;
  // The backend's answer, from the nodes' platforms and the engine images
  // (#172). Readable, not deployable: the plan would refuse it anyway, after
  // the operator had filled the form in.
  const notHere = wontRunHere(recipe) ? recipe.fit?.reason || "" : "";
  const hasCustomization = customization && Object.keys(customization).length > 0;
  const [isEditing, setIsEditing] = useState(false);
  const [deploying, setDeploying] = useState(false);
  const [nodesUnreadable, setNodesUnreadable] = useState(false);
  const [resetConfirm, setResetConfirm] = useState(false);

  useEffect(() => {
    setIsEditing(false);
  }, [recipe.id]); // Reset edit state when recipe changes

  const handleDeploy = async () => {
    if (!onDeploy) return;
    setDeploying(true);
    try {
      const name = formRef.current?.getDeployName() || recipe.name;
      // The parallelism the form is showing, not an empty dict: it is what
      // the Preview was planned against, and a deploy that quietly dropped it
      // would start something other than what the operator was shown.
      // `false`: the page parked the deploy behind a dialog and the options
      // are still wanted.
      if ((await onDeploy(name, deployParams(recipe, deployOptions), deployOptions)) !== false) onClose();
    } catch (e) { onError(e instanceof Error ? e.message : t("recipes.deployFailed")); }
    finally { setDeploying(false); }
  };

  const handleSave = async (fields: Partial<RecipeCustomization>) => {
    if (!onSaveCustomization) return;
    try {
      await onSaveCustomization(fields);
      setIsEditing(false);
    } catch (e) { onError(e instanceof Error ? e.message : t("recipes.saveCustomizationFailed")); }
  };

  const handleReset = useCallback(async () => {
    await onReset?.();
    setIsEditing(false);
  }, [onReset]);

  return (
    <SlideDrawer
      open={!!recipe}
      onClose={onClose}
      header={
        <div>
          <div className="flex items-center gap-2">
            <h3 className="text-xl font-bold truncate">{recipe.name}</h3>
            <ServesChip serves={recipe.serves} className="shrink-0" />
            {isRunning && <span className="flex items-center gap-1.5 text-xs text-success font-medium px-2 py-0.5 rounded-full bg-success/15 shrink-0"><span className="w-1.5 h-1.5 rounded-full bg-success animate-pulse" />{t("recipeCard.running")}</span>}
          </div>
          <p className="text-sm text-text-muted mt-1 truncate">{recipe.model}</p>
        </div>
      }
      actions={
        <button type="button" onClick={onClose} className="p-1.5 rounded-md hover:bg-surface-hover transition-colors" aria-label={t("common.close")}>
          <X size={18} />
        </button>
      }
      footer={
        <>
          {/* Removing it is the one action that is not about using it: on
              its own at the left, away from Deploy. */}
          {!isEditing && onUninstall && (
            <Button size="sm" variant="danger" onClick={onUninstall}>
              {t("recipes.uninstall")}
            </Button>
          )}
          <div className="ml-auto flex flex-wrap items-center gap-2">
            {/* Not editing: Customize + Deploy, the primary action last */}
            {!isEditing && (
              <>
                {onSaveCustomization && !hasCustomization && (
                  <Button size="sm" onClick={() => setIsEditing(true)} disabled={isRunning || clusterBlocked}>
                    {t("common.customize")}
                  </Button>
                )}
                {onSaveCustomization && hasCustomization && (
                  <Button size="sm" onClick={() => setIsEditing(true)} disabled={isRunning || clusterBlocked}>
                    {t("recipeCard.editCustom")}
                  </Button>
                )}
                {onDeploy && (
                  <Button
                    size="sm"
                    variant="primary"
                    onClick={handleDeploy}
                    disabled={deploying || isRunning || clusterBlocked || nodesUnreadable || Boolean(notHere)}
                    title={notHere ? t("recipeCard.notHere", { reason: notHere }) : undefined}
                  >
                    {deploying ? "…" : t("recipes.deploy")}
                  </Button>
                )}
              </>
            )}
            {/* Editing: Reset + Save */}
            {isEditing && (
              <>
                {hasCustomization && onSaveCustomization && (
                  <Button size="sm" onClick={() => setResetConfirm(true)}>
                    {t("common.reset")}
                  </Button>
                )}
                <Button size="sm" variant="primary" onClick={() => formRef.current?.save()}>
                  {t("common.save")}
                </Button>
              </>
            )}
          </div>
        </>
      }
    >
      {notHere && (
        <div className="px-6 py-3 border-b border-border" data-testid="recipe-not-here">
          <div className="flex items-start gap-3 p-3 rounded-sm bg-warning/10 border border-warning/30">
            <p className="text-sm text-warning">{t("recipeCard.notHereBanner", { reason: notHere })}</p>
          </div>
        </div>
      )}
      {clusterBlocked && (
        <div className="px-6 py-3 border-b border-border">
          <div className="flex items-start gap-3 p-3 rounded-sm bg-warning/10 border border-warning/30">
            <p className="text-sm text-warning">
              {t("recipeCard.clusterRequired")}{" "}
              <Link to="/cluster" className="text-blue2 hover:underline">{t("recipeCard.joinNode")}</Link>
            </p>
          </div>
        </div>
      )}
      {onDeploy && !isEditing && (
        <DeployOptions recipe={recipe} value={deployOptions} onChange={setDeployOptions} onNodesUnreadable={setNodesUnreadable} />
      )}
      <RecipeForm
        ref={formRef}
        recipe={recipe}
        customization={customization}
        onDeploy={handleDeploy}
        onSaveCustomization={handleSave}
        isRunning={isRunning}
        clusterBlocked={clusterBlocked}
        isEditing={isEditing}
        engineField={
          onDeploy && !isEditing ? (
            <EngineSelect
              recipe={recipe}
              value={deployOptions.engine}
              onChange={(engine) => setDeployOptions({ ...deployOptions, engine })}
            />
          ) : undefined
        }
      />

      {/* Reset confirmation modal — rendered inside drawer, below content */}
      {resetConfirm && (
        <div className="absolute inset-0 z-10 flex items-center justify-center bg-black/30">
          <div className="pointer-events-auto">
            <ConfirmModal
              open={resetConfirm}
              onClose={() => setResetConfirm(false)}
              onConfirm={() => {
                void handleReset();
                setResetConfirm(false);
              }}
              title={t("recipes.resetTitle")}
              message={t("recipes.resetBody", { name: recipe.name })}
              confirmLabel={t("recipes.reset")}
              confirmVariant="danger"
            />
          </div>
        </div>
      )}
    </SlideDrawer>
  );
}
