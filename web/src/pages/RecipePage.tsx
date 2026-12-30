/** One recipe: where it would run, what that would do, and Deploy.
 *
 * The choices are on the left and what they lead to is beside them, so an
 * operator sees the memory left on a node change as they pick it. Customize
 * turns the page into the recipe's own form.
 */

import { useCallback, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { Pencil, Trash2 } from "lucide-react";
import {
  deleteRecipeCustomization,
  fetchRecipe,
  fetchRecipeCustomization,
  fetchSettings,
  saveRecipeCustomization,
  uninstallOciRecipe,
} from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import { wontRunHere, type RecipeCustomization, type RecipeDetail, type RecipeFormRef } from "@/lib/types";
import { isLiveRun, useDeployments } from "@/hooks/useDeployments";
import { useQuery } from "@/hooks/useQuery";
import { useRecipeDeploy } from "@/hooks/useRecipeDeploy";
import { AlertModal, Button, ConfirmModal, DetailHeader, Section, Skeleton } from "@/ui";
import type { AlertTone } from "@/ui";
import LoraList from "@/components/LoraList";
import DeployOptions, { deployParams, requestAutomatic, requestNodes, type DeployOptionsValue } from "@/components/DeployOptions";
import ReadError from "@/components/ReadError";
import RecipeFacts from "@/components/RecipeFacts";
import RecipeForm from "@/components/RecipeForm";
import ServesChip from "@/components/ServesChip";

/** ``oci-`` is the prefix of a recipe a collection installed; the uninstall
 *  takes the file name after it. */
const OCI_ID_PREFIX = "oci-";

export default function RecipePage() {
  const { "*": id = "" } = useParams();
  // Another recipe is another page: nothing typed for one carries over.
  return <Recipe key={id} id={id} />;
}

function Recipe({ id }: { id: string }) {
  const { t } = useI18n();
  const navigate = useNavigate();
  const load = useCallback(
    async (): Promise<{ recipe: RecipeDetail; customization: RecipeCustomization }> => {
      const [recipe, customization] = await Promise.all([fetchRecipe(id), fetchRecipeCustomization(id)]);
      return { recipe, customization };
    },
    [id],
  );
  const { data, loading, error, refetch } = useQuery(load);
  const { data: settings, error: settingsError, refetch: refetchSettings } = useQuery(fetchSettings);
  const { deployments } = useDeployments();
  const formRef = useRef<RecipeFormRef>(null);
  const [options, setOptions] = useState<DeployOptionsValue>({});
  const [editing, setEditing] = useState(false);
  const [version, setVersion] = useState(0);
  const [confirm, setConfirm] = useState<"reset" | "uninstall" | null>(null);
  const [alert, setAlert] = useState<{ title: string; message: string; tone?: AlertTone } | null>(null);

  const fail = (message: string) => setAlert({ title: t("common.error"), message });
  const { deploy, busy, dialog } = useRecipeDeploy({
    onStarted: (run) => void navigate(`/jobs/${encodeURIComponent(run.id)}`),
    onScheduled: (model, name) =>
      setAlert({ title: t("recipes.downloadStarted"), message: t("recipes.downloadStartedBody", { model, name }), tone: "info" }),
    onError: fail,
  });

  const running = useMemo(
    () => (deployments ?? []).find((run) => run.recipe_id === id && isLiveRun(run)),
    [deployments, id],
  );
  const back = { backTo: "/recipes", backLabel: t("nav.recipes") };

  if (!data) {
    return (
      <div>
        <DetailHeader {...back} title={id} />
        {loading && <Skeleton variant="cards" label={t("common.loading")} />}
        <ReadError what={t("readErrors.recipe")} error={error} onRetry={refetch} />
      </div>
    );
  }

  const { recipe, customization } = data;
  const customized = Object.keys(customization ?? {}).length > 0;
  const clusterBlocked = recipe.cluster_only && settings !== null && !settings.cluster?.available;
  // The backend's answer, from the nodes' platforms and the engine images
  // (#172). Readable, not deployable: the plan would refuse it anyway.
  const notHere = wontRunHere(recipe) ? recipe.fit?.reason || "" : "";

  const start = () =>
    deploy({
      recipe_id: recipe.id,
      name: recipe.name,
      // What the form shows, not an empty dict: it is what the preview was
      // planned against.
      params: deployParams(recipe, options),
      nodes: requestNodes(options),
      automatic: requestAutomatic(options),
      engine: options.engine,
      model: options.model,
      extra_args: options.extra_args?.length ? options.extra_args : undefined,
    });

  const save = async (fields: Partial<RecipeCustomization>) => {
    try {
      await saveRecipeCustomization(recipe.id, fields);
      await refetch();
      setOptions({});
      setVersion((v) => v + 1);
      setEditing(false);
    } catch (e) {
      fail(e instanceof Error ? e.message : t("recipes.saveCustomizationFailed"));
    }
  };

  const reset = async () => {
    setConfirm(null);
    try {
      await deleteRecipeCustomization(recipe.id);
      await refetch();
      setOptions({});
      setVersion((v) => v + 1);
      setEditing(false);
    } catch (e) {
      fail(e instanceof Error ? e.message : t("recipes.resetCustomizationFailed"));
    }
  };

  const uninstall = async () => {
    setConfirm(null);
    try {
      await uninstallOciRecipe(recipe.id.startsWith(OCI_ID_PREFIX) ? recipe.id.slice(OCI_ID_PREFIX.length) : recipe.id);
      void navigate("/recipes");
    } catch (e) {
      setAlert({
        title: t("recipes.uninstallFailed", { name: recipe.name }),
        message: e instanceof Error ? e.message : t("common.unknownError"),
      });
    }
  };

  return (
    <div>
      <DetailHeader
        {...back}
        title={recipe.name}
        badge={<ServesChip serves={recipe.serves} showChat />}
        subtitle={
          <>
            <span className="break-all font-mono text-[12.5px]">{recipe.model}</span>
            {recipe.description && <p className="mt-1 max-w-[900px]">{recipe.description}</p>}
          </>
        }
        actions={
          editing ? (
            <>
              {customized && <Button tip={t("tips.recipePage.resetCustomization")} onClick={() => setConfirm("reset")}>{t("common.reset")}</Button>}
              <Button tip={null} onClick={() => setEditing(false)}>{t("common.cancel")}</Button>
              <Button tip={t("tips.recipePage.saveCustomization")} variant="primary" onClick={() => formRef.current?.save()}>
                {t("common.save")}
              </Button>
            </>
          ) : (
            <>
              {recipe.source === "oci" && (
                <Button tip={t("tips.recipePage.uninstallRecipe")} variant="danger" icon={Trash2} onClick={() => setConfirm("uninstall")}>
                  {t("recipes.uninstall")}
                </Button>
              )}
              <Button tip={t("tips.recipePage.customize")} icon={Pencil} onClick={() => setEditing(true)}>
                {t(customized ? "recipeCard.editCustom" : "common.customize")}
              </Button>
            </>
          )
        }
      />

      <ReadError what={t("readErrors.recipe")} error={error} onRetry={refetch} />
      <ReadError what={t("readErrors.settings")} error={settingsError} onRetry={refetchSettings} />
      {running && !editing && (
        <p className="mb-4 text-[13.5px] text-muted" data-testid="recipe-running">
          {t("recipes.alreadyRunning")}{" "}
          <Link to={`/jobs/${encodeURIComponent(running.id)}`} className="text-blue2 hover:underline">
            {t("recipes.openRun")}
          </Link>
        </p>
      )}
      {clusterBlocked && (
        <p className="mb-4 text-[13.5px]">
          <Link to="/cluster" className="text-blue2 hover:underline">
            {t("recipeCard.joinNode")}
          </Link>
        </p>
      )}

      {editing && (
        <Section title={t("common.customize")}>
          <RecipeForm ref={formRef} recipe={recipe} onSaveCustomization={save} />
        </Section>
      )}
      {/* Kept while the recipe is edited, so Cancel comes back to the node and
          options already chosen; a saved change starts the form again. */}
      <div hidden={editing}>
        <DeployOptions
          key={version}
          recipe={recipe}
          value={options}
          onChange={setOptions}
          onDeploy={() => void start()}
          deploying={busy}
          held={
            notHere
              ? t("recipeCard.notHere", { reason: notHere })
              : clusterBlocked
                ? t("recipeCard.clusterRequired")
                : undefined
          }
        >
          {/* One cell of the form's grid, or the second section would start under Deploy. */}
          <div className="min-w-0 space-y-4">
            <Section title={t("recipes.details")}>
              <RecipeFacts recipe={recipe} />
            </Section>
            <LoraList loras={recipe.loras} data-testid="recipe-loras" />
          </div>
        </DeployOptions>
      </div>

      {dialog}
      {alert && <AlertModal open onClose={() => setAlert(null)} title={alert.title} message={alert.message} tone={alert.tone} />}
      {confirm === "reset" && (
        <ConfirmModal
          open
          onClose={() => setConfirm(null)}
          onConfirm={reset}
          title={t("recipes.resetTitle")}
          message={t("recipes.resetBody", { name: recipe.name })}
          confirmLabel={t("recipes.reset")}
          confirmVariant="danger"
        />
      )}
      {confirm === "uninstall" && (
        <ConfirmModal
          open
          onClose={() => setConfirm(null)}
          onConfirm={uninstall}
          title={t("recipes.uninstallRecipeTitle")}
          message={t("recipes.uninstallBody", { name: recipe.name })}
          confirmLabel={t("common.uninstall")}
          confirmVariant="danger"
        />
      )}
    </div>
  );
}
