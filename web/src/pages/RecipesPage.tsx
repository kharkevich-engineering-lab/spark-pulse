import { useState, useMemo } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useI18n } from "@/lib/i18n";
import { fetchRecipes, fetchSettings, deleteRecipeCustomization, listCustomRecipes, saveCustomRecipe, deleteCustomRecipe, fetchOciRegistries } from "@/lib/api";
import { tightHere, wontRunHere } from "@/lib/types";
import { recipePath } from "@/lib/recipePath";
import { countKinds, kindLabel } from "@/lib/serves";
import type { Deployment, OciCollectionApplyResult, OciCollectionState, OciRecipeState, RecipeSummary, CustomRecipeInfo } from "@/lib/types";
import { useQuery } from "@/hooks/useQuery";
import { servesChat } from "@/lib/utils";
import { useDeployments } from "@/hooks/useDeployments";
import { useRecipeDeploy } from "@/hooks/useRecipeDeploy";
import { AlertModal, Button, ConfirmModal, EmptyRow, ErrorLine, IconButton, SearchInput, Section, Select, Spinner, Table, Tabs, Td, Th, THead, Toolbar, Tr, matchesQuery, Skeleton, Tip, tabTips } from "@/ui";
import type { AlertTone } from "@/ui";
import { ChevronDown, Pencil, Plus, RefreshCw, Rocket, Trash2, Zap } from "lucide-react";
import RecipeCard from "@/components/RecipeCard";
import RecipesTable, { type RecipeLibrary } from "@/components/RecipesTable";
import LibraryKindPage from "@/components/library/LibraryKindPage";
import RecipeSources from "@/components/library/RecipeSources";
import { libraryFilterTabs, matchesFilter, type LibraryFilter, type LibraryState } from "@/components/library/LibraryState";
import {
  actionOf,
  applyRecipes,
  describeOutcome,
  libraryStateOf,
  summaryFromOffered,
  useCollectionStates,
  type RecipeAction,
} from "@/components/library/recipeCollections";
import { useMediaQuery } from "@/hooks/useMediaQuery";
import { useWaitingDeploys } from "@/hooks/useWaitingDeploys";
import CustomRecipeDrawer from "@/components/CustomRecipeDrawer";
import NewRecipeModal from "@/components/NewRecipeModal";
import ReadError from "@/components/ReadError";

/** Where a recipe came from, as the source filter names it. */
type RecipeSource = "all" | "bundled" | "oci" | "custom";

function inSource(r: RecipeSummary, source: RecipeSource): boolean {
  if (source === "all") return true;
  if (source === "custom") return r.source === "custom" || r.id.startsWith("custom-");
  if (source === "oci") return r.source === "oci" || r.id.startsWith("oci-");
  return r.source === "bundled" || r.id.startsWith("bundled/");
}

/** What a recipe serves, as the kind filter names it: absent is chat. */
function kindOf(r: RecipeSummary): string {
  return servesChat(r.serves) ? "chat" : (r.serves as string);
}

/** One line of the catalogue: a recipe held here, or one a collection offers.
 *  `oci` is what the collection says of it — absent for a bundled or custom
 *  recipe, and for one installed from a collection that could not be read. */
interface CatalogueRow {
  summary: RecipeSummary;
  library: LibraryState;
  oci?: { collection: OciCollectionState; recipe: OciRecipeState };
  action: RecipeAction | null;
  /** False for a recipe only a collection knows of: its facts are not the
   *  listing's, so what a node could or could not run is not judged. */
  listed: boolean;
}

/** The installed recipes with the collections' state laid over them, and
 *  every recipe a collection offers that nothing here holds. */
export function catalogueRows(recipes: RecipeSummary[], collections: OciCollectionState[]): CatalogueRow[] {
  const held = new Set(recipes.map((r) => r.id));
  const byId = new Map<string, { collection: OciCollectionState; recipe: OciRecipeState }>();
  const offered: CatalogueRow[] = [];
  for (const collection of collections) {
    for (const recipe of collection.recipes) {
      if (recipe.state === "not_installed") {
        if (!held.has(recipe.recipe_id)) {
          offered.push({
            summary: summaryFromOffered(recipe),
            library: "available",
            oci: { collection, recipe },
            action: "install",
            listed: false,
          });
        }
      } else if (!byId.has(recipe.recipe_id)) {
        byId.set(recipe.recipe_id, { collection, recipe });
      }
    }
  }
  const installed = recipes.map((summary): CatalogueRow => {
    const oci = byId.get(summary.id);
    if (oci) return { summary, oci, library: libraryStateOf(oci.recipe.state), action: actionOf(oci.recipe), listed: true };
    const own = summary.source === "custom" || summary.id.startsWith("custom-");
    return { summary, library: own ? "local" : "on_nodes", action: null, listed: true };
  });
  return [...installed, ...offered];
}

export default function RecipesPage() {
  const { t, plural } = useI18n();
  const navigate = useNavigate();
  const { data: recipes, loading: recipesLoading, error: recipesError, refetch } = useQuery(fetchRecipes);
  // The same read Runs makes, through the same hook: this page only needs to
  // know which recipes are already serving, and a second fetch of its own is
  // how the badge came to outlive the run it was marking.
  const { deployments } = useDeployments();
  const { data: settings, error: settingsError, refetch: refetchSettings } = useQuery(fetchSettings);
  const registriesQuery = useQuery(fetchOciRegistries); // silent-read: the sources tab gets this query and shows its failure
  const { data: collectionStates, refetch: refetchCollections } = useCollectionStates();
  const [stateFilter, setStateFilter] = useState<LibraryFilter>("all");
  const [busy, setBusy] = useState<Set<string>>(new Set());
  const [bulk, setBulk] = useState(false);
  const [overwriteTarget, setOverwriteTarget] = useState<CatalogueRow | null>(null);
  const [addingSource, setAddingSource] = useState(false);
  const [source, setSource] = useState<RecipeSource>("all");
  const [kind, setKind] = useState("all");
  const [query, setQuery] = useState("");
  const [customRecipes, setCustomRecipes] = useState<CustomRecipeInfo[]>([]);
  const [customLoaded, setCustomLoaded] = useState(false);
  const [customLoading, setCustomLoading] = useState(false);
  const [customError, setCustomError] = useState<string | null>(null);
  const [alertModal, setAlertModal] = useState<{ title: string; message: string; tone?: AlertTone } | null>(null);
  const [showUnavailable, setShowUnavailable] = useState(false);

  // Custom recipe editor state
  const [selectedRecipe, setSelectedRecipe] = useState<CustomRecipeInfo | null>(null);
  const [showRecipeModal, setShowRecipeModal] = useState(false);

  // Confirmation modal state for reset
  const [resetConfirm, setResetConfirm] = useState<{ recipeId: string; recipeName: string } | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<
    { id: string; name: string } | null
  >(null);

  const [showNewRecipe, setShowNewRecipe] = useState(false);

  // What decides whether a `cluster_only` recipe can run is the cluster the
  // control plane actually has: `/api/settings` derives it from the registry.
  // There is no switch to force it on; a recipe that needs more nodes says so
  // and points at joining one.
  const clusterAvailable = settings?.cluster?.available ?? false;
  const clusterNodeCount = settings?.cluster?.node_count ?? 1;

  // Deploys waiting on their model download: the card says "queued" from the
  // moment "Download and deploy" is accepted, rather than looking untouched.
  const { waiting } = useWaitingDeploys();
  const queuedIds = useMemo(() => new Set(waiting.map((w) => w.entry.recipe_id)), [waiting]);

  const runningIds = useMemo(() => {
    if (!deployments) return new Set<string>();
    // The run's one phase (#205); `status` for a server older than it.
    const live = (d: Deployment) =>
      d.phase ? d.phase === "running" || d.phase === "queued" : d.status === "running" || d.status === "pending";
    return new Set(deployments.filter(live).map(d => d.recipe_id));
  }, [deployments]);

  // The source filter and the search narrow the list first; then what does
  // not run here goes last and folded away: the cluster-only ones with no
  // cluster, and the ones the backend says have no image for this fleet's
  // platform or too few nodes (#172). Unfolded, each is dimmed and says why.
  const rows = useMemo(() => catalogueRows(recipes ?? [], collectionStates ?? []), [recipes, collectionStates]);
  const rowById = useMemo(() => new Map(rows.map((row) => [row.summary.id, row])), [rows]);
  // What the source filter and the search leave; the state filter's counts
  // are taken over this, so a tab never promises rows the search has hidden.
  const narrowed = useMemo(
    () =>
      rows.filter(
        ({ summary: r }) =>
          inSource(r, source) &&
          (kind === "all" || kindOf(r) === kind) &&
          matchesQuery(query, r.name, r.model, r.description, (r.engines ?? []).join(" "), r.engine),
      ),
    [rows, source, kind, query],
  );
  const visible = useMemo(
    () => narrowed.filter((row) => matchesFilter(row.library, stateFilter)).map((row) => row.summary),
    [narrowed, stateFilter],
  );
  const { available, unavailable } = useMemo(() => {
    // A recipe only a collection knows of is installed before it is run: it
    // is never folded away for what it would need.
    const blocked = (r: RecipeSummary) =>
      rowById.get(r.id)?.listed !== false && ((r.cluster_only && !clusterAvailable) || wontRunHere(r));
    return { available: visible.filter(r => !blocked(r)), unavailable: visible.filter(blocked) };
  }, [visible, clusterAvailable, rowById]);
  const sourceCounts = useMemo(
    () => ({
      all: rows.length,
      bundled: rows.filter((row) => inSource(row.summary, "bundled")).length,
      oci: rows.filter((row) => inSource(row.summary, "oci")).length,
      custom: rows.filter((row) => inSource(row.summary, "custom")).length,
    }),
    [rows],
  );
  // Only the kinds the catalogue holds, counted over all of it like the
  // source filter; the chosen one stays listed even when a refresh empties it.
  const kindCounts = useMemo(() => countKinds(rows.map((row) => kindOf(row.summary)), kind), [rows, kind]);
  const filterTabs = useMemo(
    () => libraryFilterTabs(t, narrowed.map((row) => row.library), undefined, "installed"),
    [narrowed, t],
  );
  // The button counts the recipes that are plainly behind; one edited here is
  // sent along too and skipped by the server, which the outcome says.
  const updatable = useMemo(() => rows.filter((row) => row.library === "update"), [rows]);
  // The header counts what the filters count — "9 installed · 7 available" —
  // never a third number that matches neither tab.
  const headerCounts = useMemo(
    () => ({
      installed: rows.filter((row) => matchesFilter(row.library, "on_nodes")).length,
      available: rows.filter((row) => matchesFilter(row.library, "available")).length,
    }),
    [rows],
  );
  const anyClusterBlocked = unavailable.some(r => r.cluster_only && !clusterAvailable);


  // Custom recipe files are read straight from ~/.config/spark-pulse, and
  // only once somebody asks to see them: the Custom filter is that ask.
  const loadCustomData = async () => {
    setCustomLoading(true);
    try {
      setCustomRecipes(await listCustomRecipes());
      setCustomError(null);
    } catch (e) {
      setCustomError(e instanceof Error ? e.message : t("recipes.loadCustomFailed"));
    } finally {
      setCustomLoaded(true);
      setCustomLoading(false);
    }
  };

  const chooseSource = (next: string) => {
    setSource(next as RecipeSource);
    if (next === "custom" && !customLoaded) void loadCustomData();
  };

  const handleOpenCustomRecipe = async (recipe: CustomRecipeInfo) => {
    setSelectedRecipe(recipe);
    setShowRecipeModal(true);
  };

  /** A custom recipe is also a recipe: the main list carries it as
   *  `custom-<file>`. Refreshing only the file list left a deleted one on
   *  the recipe list until a reload. */
  const customRecipesChanged = async () => {
    await Promise.all([loadCustomData(), refetch()]);
  };

  const handleSaveCustomRecipe = async (id: string, content: string) => {
    await saveCustomRecipe(id, content);
    await customRecipesChanged();
  };

  const handleDeleteCustomRecipe = async (_id: string) => {
    await deleteCustomRecipe(_id);
    await customRecipesChanged();
  };

  /** Deleting from the list, rather than from inside the editor.
   *
   * The editor drawer has had a delete since custom recipes existed, but it is
   * two clicks and a scroll away from the card, so the list looked as though
   * what it created could not be removed.
   */
  const confirmDelete = (id: string, name: string) => setDeleteTarget({ id, name });

  const runDelete = async () => {
    if (!deleteTarget) return;
    const { id, name } = deleteTarget;
    setDeleteTarget(null);
    try {
      await handleDeleteCustomRecipe(id);
    } catch (e) {
      setAlertModal({
        title: t("recipes.deleteFailed", { name }),
        message: e instanceof Error ? e.message : t("common.unknownError"),
      });
    }
  };

  // ── Install and update, from the collections ────────────────────────────

  const refreshCatalogue = async () => {
    await Promise.all([refetch(), refetchCollections()]);
  };

  const runOne = async (row: CatalogueRow, overwrite = false) => {
    if (!row.oci) return;
    const { collection, recipe } = row.oci;
    setBusy((prev) => new Set(prev).add(row.summary.id));
    try {
      const result = await applyRecipes(collection, [recipe.name], overwrite);
      if (result.results.some((r) => !r.success)) {
        setAlertModal({ title: t("collection.failed"), message: describeOutcome([result], t) });
      }
      await refreshCatalogue();
    } catch (e) {
      setAlertModal({ title: t("collection.failed"), message: e instanceof Error ? e.message : t("common.unknownError") });
    } finally {
      setBusy((prev) => {
        const next = new Set(prev);
        next.delete(row.summary.id);
        return next;
      });
    }
  };

  /** Every recipe that is behind, one call per collection. A recipe edited
   *  here goes along without `overwrite_local`: the server skips it and says
   *  so, which is what the outcome counts. */
  const updateAll = async () => {
    const behind = rows.filter(
      (row) => row.oci && (row.oci.recipe.state === "update" || (row.oci.recipe.state === "local_edits" && row.action === "update")),
    );
    const groups = new Map<OciCollectionState, string[]>();
    for (const row of behind) {
      const names = groups.get(row.oci!.collection) ?? [];
      names.push(row.oci!.recipe.name);
      groups.set(row.oci!.collection, names);
    }
    setBulk(true);
    try {
      const results: OciCollectionApplyResult[] = [];
      for (const [collection, names] of groups) results.push(await applyRecipes(collection, names));
      setAlertModal({
        title: t("collection.updateAllDone"),
        message: describeOutcome(results, t),
        tone: results.some((r) => r.results.some((x) => !x.success)) ? "warning" : "info",
      });
      await refreshCatalogue();
    } catch (e) {
      setAlertModal({ title: t("collection.failed"), message: e instanceof Error ? e.message : t("common.unknownError") });
    } finally {
      setBulk(false);
    }
  };

  const libraryOf = (r: RecipeSummary): RecipeLibrary | undefined => {
    const row = rowById.get(r.id);
    if (!row) return undefined;
    return {
      state: row.library,
      offered: row.library === "available",
      action: row.action ?? undefined,
      busy: busy.has(r.id) || bulk,
      onAction: () => (row.library === "local" ? setOverwriteTarget(row) : void runOne(row)),
    };
  };

  // Quick deploy on a row: the recipe's defaults, without opening its page.
  const [deployingId, setDeployingId] = useState<string | null>(null);
  const [againTarget, setAgainTarget] = useState<RecipeSummary | null>(null);
  const quick = useRecipeDeploy({
    onStarted: (run) => void navigate(`/jobs/${encodeURIComponent(run.id)}`),
    onScheduled: (model, name) =>
      setAlertModal({ title: t("recipes.downloadStarted"), message: t("recipes.downloadStartedBody", { model, name }), tone: "info" }),
    onError: (message) => setAlertModal({ title: t("recipes.deployFailed"), message }),
  });
  const startDefaults = async (recipe: RecipeSummary) => {
    setDeployingId(recipe.id);
    await quick.deployDefaults(recipe.id);
    setDeployingId(null);
  };
  const quickDeploy = (recipe: RecipeSummary) => {
    if (runningIds.has(recipe.id) || queuedIds.has(recipe.id)) setAgainTarget(recipe);
    else void startDefaults(recipe);
  };

  const open = (recipe: RecipeSummary) => navigate(recipePath(recipe.id));
  // A console lists recipes as a table; under 1200px they stay cards.
  const wide = useMediaQuery("(min-width: 1200px)");

  const handleReset = async (recipeId: string) => {
    try {
      await deleteRecipeCustomization(recipeId);
      await refetch();
    } catch (e) {
      setAlertModal({ title: t("common.error"), message: e instanceof Error ? e.message : t("recipes.resetCustomizationFailed") });
    } finally {
      setResetConfirm(null);
    }
  };

  const openResetConfirm = (recipe: RecipeSummary) => {
    setResetConfirm({ recipeId: recipe.id, recipeName: recipe.name });
  };

  const isError = recipesError;

  const stateOf = (r: RecipeSummary) => ({ running: runningIds.has(r.id), queued: queuedIds.has(r.id), tight: tightHere(r) });
  const unavailableStateOf = (r: RecipeSummary) => ({
    clusterBlocked: r.cluster_only && !clusterAvailable,
    notHere: wontRunHere(r) ? r.fit?.reason : undefined,
  });
  const nothingMatches = <>{t("recipes.noMatch")}</>;

  /** The recipe a custom file deploys as: `custom/<stem>` is `custom-<stem>`. */
  const summaryForFile = (file: CustomRecipeInfo) =>
    recipes?.find((r) => r.id === `custom-${file.id.replace(/^custom\//, "")}`);

  return (
    <div>
      <LibraryKindPage
        title={t("recipes.heading")}
        description={recipes ? t("recipes.metaSplit", headerCounts) : undefined}
        action={{ label: t("recipes.newRecipe"), icon: Plus, onClick: () => setShowNewRecipe(true) }}
        sourcesAction={{ label: t("library.addSource"), icon: Plus, onClick: () => setAddingSource(true) }}
        sourcesCount={2 + (registriesQuery.data?.length ?? 0)}
        catalogue={
          <>
      <Toolbar>
        <SearchInput tip={t("tips.recipesPage.searchRecipes")} value={query} onChange={setQuery} label={t("recipes.search")} clearLabel={t("common.clear")} />
        <Tabs
          variant="filter"
          label={t("library.filterLabel")}
          value={stateFilter}
          onChange={(id) => setStateFilter(id as LibraryFilter)}
          tabs={tabTips(filterTabs, { all: t("tips.recipesPage.recipesAll"), on_nodes: t("tips.recipesPage.recipesInstalled"), available: t("tips.recipesPage.recipesAvailable"), updates: t("tips.recipesPage.recipesUpdates") })}
        />
        <Select
          className="py-0! min-[600px]:w-[170px]!"
          aria-label={t("recipes.sourceLabel")}
          value={source}
          onChange={(e) => chooseSource(e.target.value)}
        >
          <option value="all">{`${t("recipes.sourceAll")} (${sourceCounts.all})`}</option>
          <option value="bundled">{`${t("recipes.sourceBundled")} (${sourceCounts.bundled})`}</option>
          <option value="oci">{`${t("recipes.sourceCollections")} (${sourceCounts.oci})`}</option>
          <option value="custom">{`${t("recipes.sourceCustom")} (${sourceCounts.custom})`}</option>
        </Select>
        {kindCounts.length > 1 && (
          <Select
            className="py-0! min-[600px]:w-[170px]!"
            aria-label={t("recipes.kindLabel")}
            value={kind}
            onChange={(e) => setKind(e.target.value)}
          >
            <option value="all">{`${t("recipes.kindAll")} (${rows.length})`}</option>
            {kindCounts.map(([k, n]) => (
              <option key={k} value={k}>{`${kindLabel(k, t)} (${n})`}</option>
            ))}
          </Select>
        )}
        {updatable.length > 0 && (
          <Button tip={t("tips.recipesPage.updateAll")} className="ml-auto" icon={RefreshCw} loading={bulk} disabled={bulk} onClick={() => void updateAll()}>
            {t("collection.updateAll", { count: updatable.length })}
          </Button>
        )}
      </Toolbar>

      {recipesLoading && (
        <Skeleton variant="cards" label={t("common.loading")} />
      )}
      {isError && !recipesLoading && <ReadError what={t("readErrors.recipes")} error={recipesError} onRetry={refetch} />}
      <ReadError what={t("readErrors.settings")} error={settingsError} onRetry={refetchSettings} />

      {!recipesLoading && recipes && (
        <div className="space-y-4">
          {recipes.length === 0 ? (
            <Section>
              <div className="py-10 text-center text-muted">
                <p>{t("recipes.noRecipes")}</p>
                <p className="mt-1 text-[13px]">{t("recipes.noRecipesHint")}</p>
              </div>
            </Section>
          ) : (
            <>
              {available.length === 0 && unavailable.length > 0 && (
                <p className="text-[13px] text-muted" data-testid="nothing-runs-here">
                  {t("recipes.nothingRunsHere")}
                </p>
              )}
              {wide ? (
                (available.length > 0 || unavailable.length === 0) && (
                  <Section flush>
                    <RecipesTable
                      recipes={available}
                      stateOf={stateOf}
                      onSelect={(r) => open(r)}
                      onReset={openResetConfirm}
                      onDeploy={quickDeploy}
                      deployingId={deployingId}
                      libraryOf={libraryOf}
                      empty={nothingMatches}
                    />
                  </Section>
                )
              ) : available.length === 0 && unavailable.length === 0 ? (
                <p className="py-8 text-center text-[13px] text-muted">{nothingMatches}</p>
              ) : (
                <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                  {available.map((r) => (
                    <RecipeCard
                      key={r.id}
                      r={r}
                      isRunning={runningIds.has(r.id)}
                      isQueued={queuedIds.has(r.id)}
                      clusterBlocked={false}
                      tight={tightHere(r)}
                      onSelect={() => open(r)}
                      onReset={() => openResetConfirm(r)}
                      onDeploy={() => quickDeploy(r)}
                      deployingId={deployingId}
                      library={libraryOf(r)}
                    />
                  ))}
                </div>
              )}

              {unavailable.length > 0 && (
                <div>
                  <Tip text={t("tips.recipesPage.toggleNotHere")}><button
                    onClick={() => setShowUnavailable(v => !v)}
                    className="mb-2 flex items-center gap-2 text-[13px] text-muted transition-colors hover:text-text"
                  >
                    <ChevronDown size={15} className={`transition-transform ${showUnavailable ? "rotate-180" : ""}`} />
                    {plural(showUnavailable ? "recipes.hideNotHere" : "recipes.showNotHere", unavailable.length)}
                  </button></Tip>
                  {/* Why they are unavailable, with the two things that would
                      change it: a count beats naming a setting. */}
                  {anyClusterBlocked && (
                    <p className="mb-2 text-[13px] text-muted">
                      {t("recipes.clusterHint", { count: clusterNodeCount })}{" "}
                      <Link to="/cluster" className="text-blue2 hover:underline">{t("recipes.clusterHintAddNode")}</Link>
                    </p>
                  )}
                  {showUnavailable && wide && (
                    <Section flush>
                      <RecipesTable
                        testId="recipes-table-unavailable"
                        recipes={unavailable}
                        stateOf={unavailableStateOf}
                        onSelect={(r) => open(r)}
                        onReset={openResetConfirm}
                        onDeploy={quickDeploy}
                        deployingId={deployingId}
                        libraryOf={libraryOf}
                      />
                    </Section>
                  )}
                  {showUnavailable && !wide && (
                    <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                      {unavailable.map((r) => (
                        <RecipeCard
                          key={r.id}
                          r={r}
                          isRunning={false}
                          clusterBlocked={r.cluster_only && !clusterAvailable}
                          notHere={wontRunHere(r) ? r.fit?.reason : undefined}
                          onSelect={() => open(r)}
                          onReset={() => openResetConfirm(r)}
                          onDeploy={() => quickDeploy(r)}
                          deployingId={deployingId}
                          library={libraryOf(r)}
                        />
                      ))}
                    </div>
                  )}
                </div>
              )}
            </>
          )}

          {/* The operator's own recipe files: the YAML they wrote, editable
              and deletable here. Only under the Custom filter. */}
          {source === "custom" && (
            <Section
              flush
              title={t("recipes.customFiles")}
              meta={customLoaded && !customError ? plural("recipes.customRecipeCount", customRecipes.length) : undefined}
              data-testid="custom-recipe-files"
            >
              {customLoading ? (
                <div className="flex justify-center py-8">
                  <Spinner label={t("common.loading")} />
                </div>
              ) : customError ? (
                <div className="p-4">
                  <ErrorLine>{customError}</ErrorLine>
                </div>
              ) : (
                <Table>
                  <THead>
                    <Th tip={t("tips.recipesPage.colCustomRecipe")}>{t("recipesTable.colRecipe")}</Th>
                    <Th tip={t("tips.recipesPage.colCustomFile")}>{t("recipesTable.colFile")}</Th>
                    <Th srOnly>{t("runs.actions")}</Th>
                  </THead>
                  <tbody>
                    {customRecipes.length === 0 && (
                      <EmptyRow colSpan={3}>
                        <p>{t("recipes.noCustomRecipes")}</p>
                        <p className="mt-1">{t("recipes.noCustomRecipesHint")}</p>
                      </EmptyRow>
                    )}
                    {customRecipes.map((file) => {
                      const deployable = summaryForFile(file);
                      return (
                        <Tr key={file.id} interactive onClick={() => handleOpenCustomRecipe(file)}>
                          <Td>
                            <Tip text={t("tips.recipesPage.openCustomRecipe")}><button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation();
                                void handleOpenCustomRecipe(file);
                              }}
                              className="text-left font-semibold hover:text-blue2"
                            >
                              {file.name}
                            </button></Tip>
                          </Td>
                          <Td mono muted>{file.filename}</Td>
                          <Td actions>
                            <IconButton
                              size="sm"
                              icon={Pencil}
                              label={t("recipes.editRecipe", { name: file.name })}
                              onClick={() => void handleOpenCustomRecipe(file)}
                            />
                            <IconButton
                              size="sm"
                              icon={Trash2}
                              label={t("recipes.deleteRecipe", { name: file.name })}
                              onClick={() => confirmDelete(file.id, file.name)}
                            />
                            {deployable && (
                              <>
                                <Button tip={t("tips.recipesPage.quickDeploy")}
                                  size="sm"
                                  icon={Zap}
                                  loading={deployingId === deployable.id}
                                  disabled={Boolean(deployingId) || wontRunHere(deployable) || (deployable.cluster_only && !clusterAvailable)}
                                  aria-label={t("recipesTable.quickDeployFor", { name: file.name })}
                                  onClick={() => quickDeploy(deployable)}
                                >
                                  {t("recipesTable.quickDeploy")}
                                </Button>
                                <Button tip={t("tips.recipesPage.openDeploy")}
                                  size="sm"
                                  icon={Rocket}
                                  aria-label={t("recipesTable.deployFor", { name: file.name })}
                                  onClick={() => open(deployable)}
                                >
                                  {t("recipes.deploy")}
                                </Button>
                              </>
                            )}
                          </Td>
                        </Tr>
                      );
                    })}
                  </tbody>
                </Table>
              )}
            </Section>
          )}
        </div>
      )}
          </>
        }
        sources={
          <RecipeSources
            registries={registriesQuery}
            recipes={recipes ?? []}
            addOpen={addingSource}
            onAddOpenChange={setAddingSource}
            onChanged={() => void refreshCatalogue()}
          />
        }
      />

      {/* Custom recipe modal */}
      {showRecipeModal && selectedRecipe && (
        <CustomRecipeDrawer
          open={showRecipeModal}
          recipe={selectedRecipe}
          onClose={() => { setShowRecipeModal(false); setSelectedRecipe(null); }}
          onSave={handleSaveCustomRecipe}
          onDelete={handleDeleteCustomRecipe}
          onError={(msg) => setAlertModal({ title: t("common.error"), message: msg })}
        />
      )}

      {/* New recipe modal */}
      {showNewRecipe && (
        <NewRecipeModal
          open={showNewRecipe}
          onClose={() => setShowNewRecipe(false)}
          onSave={async (_id, _name, _content) => {
            await customRecipesChanged();
            setShowNewRecipe(false);
          }}
          onError={(msg) => setAlertModal({ title: t("common.error"), message: msg })}
        />
      )}

      {alertModal && (
        <AlertModal open={!!alertModal} onClose={() => setAlertModal(null)} title={alertModal.title} message={alertModal.message} tone={alertModal.tone} />
      )}

      {deleteTarget && (
        <ConfirmModal
          open={!!deleteTarget}
          onClose={() => setDeleteTarget(null)}
          onConfirm={runDelete}
          title={t("recipes.deleteRecipeTitle")}
          message={t("recipes.deleteBody", { name: deleteTarget.name })}
          confirmLabel={t("common.delete")}
          confirmVariant="danger"
        />
      )}

      {overwriteTarget && (
        <ConfirmModal
          open
          onClose={() => setOverwriteTarget(null)}
          onConfirm={async () => {
            const row = overwriteTarget;
            setOverwriteTarget(null);
            await runOne(row, true);
          }}
          title={t("collection.overwriteTitle")}
          message={t("collection.overwriteConfirm", { name: overwriteTarget.summary.name })}
          confirmLabel={t("oci.update")}
          confirmVariant="danger"
        />
      )}

      {quick.dialog}
      {againTarget && (
        <ConfirmModal
          open
          onClose={() => setAgainTarget(null)}
          onConfirm={() => {
            setAgainTarget(null);
            void startDefaults(againTarget);
          }}
          title={t("recipes.deployAgainTitle")}
          message={t("recipes.deployAgainBody", { name: againTarget.name })}
          confirmLabel={t("recipes.deploy")}
        />
      )}

      {resetConfirm && (
        <ConfirmModal
          open={!!resetConfirm}
          onClose={() => setResetConfirm(null)}
          onConfirm={() => resetConfirm && handleReset(resetConfirm.recipeId)}
          title={t("recipes.resetTitle")}
          message={t("recipes.resetBody", { name: resetConfirm.recipeName })}
          confirmLabel={t("recipes.reset")}
          confirmVariant="danger"
        />
      )}
    </div>
  );
}
