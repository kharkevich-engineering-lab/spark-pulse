/** Recipe card — uses BaseCard with recipe-specific badges and actions. */

import { Ban, Cpu, Download, RefreshCw, Gauge, Layers, Network, Package, RotateCcw, Rocket, Zap } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { Button, Tip } from "@/ui";
import { LibraryStateChip } from "@/components/library/LibraryState";
import BaseCard from "./BaseCard";
import type { RecipeLibrary } from "./RecipesTable";
import ServesChip from "./ServesChip";
import type { RecipeSummary } from "@/lib/types";

/** Engines that can actually run this recipe, as the API reports them. */
function usableEngines(r: RecipeSummary): string[] {
  if (r.engine_support?.length) {
    return r.engine_support.filter((e) => e.supported && e.enabled).map((e) => e.engine);
  }
  return r.engines ?? [];
}

export default function RecipeCard({ r, isRunning, isQueued, clusterBlocked, notHere, tight, onSelect, onReset, onDeploy, deployingId, library }: {
  r: RecipeSummary;
  isRunning: boolean;
  /** A deploy of it is waiting on its model download (Runs shows it). */
  isQueued?: boolean;
  clusterBlocked: boolean;
  /** Why it does not run on this fleet (`fit.reason`). The card is dimmed and
   *  says so, and still opens: the recipe is worth reading. */
  notHere?: string;
  /** Why it runs only just (`fit.reason` of a `tight` verdict): within 10% of
   *  a node's memory. Said on the card, not dimmed — it does run. */
  tight?: string;
  onSelect: () => void;
  onReset?: () => void;
  /** Starts the recipe with its defaults. */
  onDeploy: () => void;
  /** The recipe being started from this page; no other is started meanwhile. */
  deployingId?: string | null;
  /** Where it stands in the library, with the install or update it offers. */
  library?: RecipeLibrary;
}) {
  const { t } = useI18n();
  const engines = usableEngines(r);
  /** Shipped with the package, so the operator cannot edit the file behind it.
   *  `unknown` — an id no source claims — is not managed: nothing here knows
   *  where it came from, and claiming otherwise would be a guess. */
  const isManaged = r.source === "bundled";
  // Two lines, always: what it is and what runs it, then how it runs. The
  // wrapping row put Solo and Cluster wherever they happened to fit.
  const badges = (
    <>
      <div className="flex flex-wrap gap-1.5" data-testid={`recipe-line1-${r.id}`}>
        {library && <LibraryStateChip state={library.state} heldAs="installed" />}
        {r.source && r.source !== "unknown" && (
          <span className="inline-flex items-center gap-1 py-0.5 text-xs text-text-muted">
            <Package size={11} />{r.source}
          </span>
        )}
        {/* Which engines can run it, one or several: a single-engine recipe
            (the llama.cpp one) used to say nothing at all. */}
        {engines.length > 0 && (
          <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded border border-line text-xs text-text-muted font-mono">
            <Layers size={11} />{engines.join(" · ")}
          </span>
        )}
      </div>
      <div className="flex flex-wrap gap-1.5" data-testid={`recipe-line2-${r.id}`}>
        {/* One or more nodes is the ordinary case and is not said. */}
        {r.solo_only && (
          <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded border border-line text-xs text-text-muted">
            <Cpu size={11} />{t("recipeCard.solo")}
          </span>
        )}
        {r.cluster_only && (
          <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded border border-line text-xs text-text-muted">
            <Network size={11} />{t("recipeCard.cluster")}
          </span>
        )}
        <ServesChip serves={r.serves} />
        {r.is_customized && (
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-xs bg-amber/20 text-amber">
            <Zap size={11} />{t("recipeCard.custom")}
          </span>
        )}
        {tight && (
          <span
            data-testid={`tight-${r.id}`}
            title={tight}
            className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-xs bg-warn/15 text-warn"
          >
            <Gauge size={11} />{t("recipeCard.tight")}
          </span>
        )}
        {notHere && (
          <span
            data-testid={`not-here-${r.id}`}
            className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-xs bg-tag-bg text-text-muted"
          >
            <Ban size={11} />{t("recipeCard.notHere", { reason: notHere })}
          </span>
        )}
      </div>
    </>
  );

  const icon = (
    <div className="flex items-center gap-2 shrink-0">
      <Zap size={16} className={isRunning ? "text-success" : "text-blue2"} />
      {isRunning && <span className="flex items-center gap-1 text-xs text-success font-medium"><span className="w-1.5 h-1.5 rounded-full bg-success animate-pulse" />{t("recipeCard.running")}</span>}
      {!isRunning && isQueued && (
        <span data-testid={`queued-${r.id}`} className="flex items-center gap-1 text-xs text-blue2 font-medium">
          <span className="w-1.5 h-1.5 rounded-full bg-blue2 animate-pulse" />{t("recipeCard.queued")}
        </span>
      )}
      {clusterBlocked && <span className="text-xs text-text-muted">{t("recipeCard.clusterOnly")}</span>}
      {r.is_customized && onReset && (
        <Tip text={t("tips.recipeCard.resetCustomizationCard")}><button onClick={(e) => { e.stopPropagation(); onReset(); }} className="p-1 rounded hover:bg-warning/15 text-warning transition-colors" title={t("recipeCard.resetToOriginal")}>
          <RotateCcw size={14} />
        </button></Tip>
      )}
    </div>
  );

  return (
    <BaseCard
      icon={icon}
      title={r.name}
      description={r.description || r.model}
      badges={badges}
      onClick={library?.offered ? () => {} : onSelect}
      disabled={clusterBlocked && !library?.offered}
      footer={
        <div className="flex flex-wrap gap-2">
          {library?.action && (
          <Button tip={t("tips.recipeCard.installOrUpdate")}
            size="sm"
            icon={library.action === "install" ? Download : RefreshCw}
            loading={library.busy}
            disabled={library.busy}
            aria-label={t(library.action === "install" ? "recipesTable.installFor" : "recipesTable.updateFor", {
              name: r.name,
            })}
            onClick={library.onAction}
          >
            {t(library.action === "install" ? "oci.install" : "oci.update")}
          </Button>
          )}
          {!library?.offered && (
            <>
              <Button tip={t("tips.recipeCard.quickDeploy")}
                size="sm"
                icon={Zap}
                loading={deployingId === r.id}
                disabled={clusterBlocked || Boolean(notHere) || Boolean(deployingId)}
                aria-label={t("recipesTable.quickDeployFor", { name: r.name })}
                onClick={onDeploy}
              >
                {t("recipesTable.quickDeploy")}
              </Button>
              <Button tip={t("tips.recipeCard.openDeploy")}
                size="sm"
                icon={Rocket}
                disabled={clusterBlocked}
                aria-label={t("recipesTable.deployFor", { name: r.name })}
                onClick={onSelect}
              >
                {t("recipes.deploy")}
              </Button>
            </>
          )}
        </div>
      }
      dimmed={Boolean(notHere)}
      hint={isManaged ? t("recipes.managedRecipe") : undefined}
    />
  );
}
