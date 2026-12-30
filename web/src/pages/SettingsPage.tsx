import { useEffect, useMemo, useState } from "react";
import { Navigate, useLocation, useNavigate } from "react-router-dom";
import { Check, Undo2 } from "lucide-react";
import { fetchNodes, fetchSettings, saveSecrets, updateSettings } from "@/lib/api";
import { useQuery } from "@/hooks/useQuery";
import ReadError from "@/components/ReadError";
import { useLeaveGuard } from "@/hooks/useLeaveGuard";
import { useI18n } from "@/lib/i18n";
import { useConfig } from "@/lib/config";
import {
  ROWS,
  SECTIONS,
  changeCount,
  changedLeaves,
  clashingLeaves,
  isSectionId,
  resetRow,
  rebased,
  rowRefused,
  saveBody,
  setAt,
  type RowDef,
  type SectionId,
} from "@/lib/settingsModel";
import AboutSection from "@/components/settings/AboutSection";
import AccessSection from "@/components/settings/AccessSection";
import GeneralSection from "@/components/settings/GeneralSection";
import NodesSection from "@/components/settings/NodesSection";
import RunsSection from "@/components/settings/RunsSection";
import { SettingsFormContext, rowMatches } from "@/components/settings/form";
import { Button, Code, ConfirmModal, EmptyState, ErrorLine, PageHeader, SearchInput, Spinner, Tabs, tabTips } from "@/ui";

/** The sections' components, in the order of `SECTIONS`. */
const VIEWS: Record<SectionId, () => React.JSX.Element | null> = {
  general: GeneralSection,
  runs: RunsSection,
  nodes: NodesSection,
  access: AccessSection,
  about: AboutSection,
};

/** Where an address that named one of the old eight tabs lands now. Every old
 *  hash still arrives somewhere true, and is rewritten to the new one. */
const MOVED: Record<string, SectionId> = {
  deployment: "runs",
  containers: "runs",
  memory: "runs",
  features: "general",
  mcp: "access",
  preferences: "general",
  secrets: "general",
  environment: "about",
};

const sectionOf = (hash: string): SectionId | null => (isSectionId(hash) ? hash : (MOVED[hash] ?? null));

/** How long "Saved" stays on screen. */
const SAID_FOR_MS = 3000;

/** Where the operator was last looking, so a save does not send them back to
 *  the first section. Per-browser and disposable: a lost value costs one click. */
const SECTION_STORAGE_KEY = "spark-pulse:settings-tab";

function storedSection(): SectionId | null {
  try {
    const saved = localStorage.getItem(SECTION_STORAGE_KEY);
    return saved ? sectionOf(saved) : null;
  } catch {
    // A private window, or site data turned off. The default is fine.
    return null;
  }
}

export default function SettingsPage() {
  const { t, plural } = useI18n();
  const location = useLocation();
  const navigate = useNavigate();
  const { data: settings, loading, error, refetch } = useQuery(fetchSettings);
  const { data: nodes, error: nodesError, refetch: refetchNodes } = useQuery(fetchNodes);
  const { reload: reloadConfig } = useConfig();

  const [form, setForm] = useState<Record<string, unknown>>({});
  // What the form was seeded from. A save compares against this, not against
  // whatever the server holds by then, so only what this page changed is sent.
  const [base, setBase] = useState<Record<string, unknown> | null>(null);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  // What the server refused, by row: shown at the field, not only in the bar.
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [search, setSearch] = useState("");
  const [epoch, setEpoch] = useState(0);
  const [hfToken, setHfToken] = useState("");
  const [tokenSaves, setTokenSaves] = useState(0);
  const query = search.trim();

  const hash = location.hash.replace(/^#/, "");
  const [fallback, setFallback] = useState<SectionId>(() => storedSection() ?? "general");
  const section: SectionId = sectionOf(hash) ?? fallback;

  const selectSection = (id: SectionId) => {
    setFallback(id);
    void navigate({ hash: id }, { replace: true });
    try {
      localStorage.setItem(SECTION_STORAGE_KEY, id);
    } catch {
      /* not worth reporting */
    }
  };

  // An old address is rewritten to the new one, so a copied link keeps working.
  const movedTo = MOVED[hash];
  useEffect(() => {
    if (movedTo) void navigate({ hash: movedTo }, { replace: true });
  }, [movedTo, navigate]);

  // Seeded while rendering, not in an effect: an effect runs after the fields
  // are on screen, so an edit made in that gap was overwritten by the seed.
  // A later fetch (the one after a save) does not overwrite what was typed
  // since: the server's values come in, and this form's own changes stay on top.
  const [seeded, setSeeded] = useState<typeof settings>(null);
  if (settings && settings !== seeded) {
    setSeeded(settings);
    const fresh = settings as unknown as Record<string, unknown>;
    setForm(base ? rebased(fresh, form, base) : { ...fresh });
    setBase({ ...fresh });
  }

  useEffect(() => {
    if (!saved) return;
    const timer = setTimeout(() => setSaved(false), SAID_FOR_MS);
    return () => clearTimeout(timer);
  }, [saved]);

  const tokenTyped = hfToken.trim() !== "";
  const leavesChanged = changedLeaves(form, base);
  // A token that is typed and not saved is an unsaved change like any other:
  // the bar is up for it, the count includes it and leaving asks first.
  const dirty = leavesChanged.length > 0 || tokenTyped;
  const unsaved = changeCount(form, base) + (tokenTyped ? 1 : 0);
  const guard = useLeaveGuard(dirty);

  const set = (path: readonly string[], value: unknown) => {
    setForm((prev) => setAt(prev, path, value));
    // A refused value is a different value now: its message is stale.
    setErrors((prev) => {
      const row = ROWS.find((r) => r.paths.some((p) => p.join(".") === path.join(".")));
      if (!row || !(row.id in prev)) return prev;
      const rest = { ...prev };
      delete rest[row.id];
      return rest;
    });
  };
  const reset = (row: RowDef) => {
    setForm((prev) => resetRow(prev, row, settings?.defaults));
    setEpoch((n) => n + 1);
  };

  const discard = () => {
    // The base, not the last fetch: after a clash the base is what the server
    // holds now, and the fetch is older than it.
    if (base) setForm({ ...base });
    setHfToken("");
    setEpoch((n) => n + 1);
    setSaveError(null);
    setErrors({});
  };

  const handleSave = async () => {
    if (!base) return;
    setSaving(true);
    setSaved(false);
    setSaveError(null);
    setErrors({});
    try {
      if (tokenTyped) {
        // The secret goes to its own endpoint, before the settings: a refusal
        // of one does not lose the other.
        await saveSecrets({ hf_token: hfToken.trim() });
        setHfToken("");
        setTokenSaves((n) => n + 1);
      }
      if (leavesChanged.length > 0) {
        // Only the leaves changed here are sent, and the server merges them
        // onto what it stores: the whole form wrote back every other value as
        // this page last saw it, undoing a change from the CLI, MCP or another
        // tab. A leaf changed here to a value other than what someone else
        // changed it to is not written over unseen.
        const latest = (await fetchSettings()) as unknown as Record<string, unknown>;
        const clash = clashingLeaves(latest, form, base);
        if (clash.length > 0) {
          // Everything else follows the server; what the operator touched stays
          // theirs, measured against the server now.
          setForm(rebased(latest, form, base));
          setBase({ ...latest });
          setEpoch((n) => n + 1);
          setSaveError(t("settingsConflict.changedElsewhere", { keys: clash.join(", ") }));
          return;
        }
        await updateSettings(saveBody(form, base, settings?.defaults) as Parameters<typeof updateSettings>[0]);
        // What was just written is what the server holds: nothing is unsaved.
        setBase({ ...form });
      }
      setSaved(true);
      // From here the save has happened. Reading it back is a separate matter:
      // a failed read must not be reported as a failed save.
      void refetch();
      // Every page reads the app config from one cache; without this a feature
      // switched on here stayed off elsewhere until a reload.
      await reloadConfig().catch(() => undefined);
    } catch (e) {
      const message = e instanceof Error ? e.message : t("settings.saveFailed");
      const refused = rowRefused(message);
      if (refused) {
        setErrors({ [refused.id]: message.replace(/^API \d+:\s*/, "") });
        setSaveError(t("settingsForm.refused"));
        if (refused.section !== section && !query) selectSection(refused.section);
      } else {
        setSaveError(message);
      }
    } finally {
      setSaving(false);
    }
  };

  const matching = useMemo(
    () => SECTIONS.filter((id) => settings && ROWS.some((r) => r.section === id && rowMatches(r, query, t, settings))),
    [query, t, settings],
  );
  const sectionItems = useMemo(
    () =>
      SECTIONS.map((id) => ({
        id,
        label: t(`settingsForm.sections.${id}`),
        // Only where something matched: a row of zeros is noise, and a badge on
        // every tab would push the last one off a phone's width.
        count: query && settings ? ROWS.filter((r) => r.section === id && rowMatches(r, query, t, settings)).length || undefined : undefined,
      })),
    [t, query, settings],
  );

  if (loading)
    return (
      <div className="flex justify-center py-20">
        <Spinner size="lg" label={t("common.loading")} />
      </div>
    );
  if (error) return <ReadError what={t("readErrors.settings")} error={error} onRetry={refetch} />;
  if (!settings) return null;
  if (hash === "library") return <Navigate to="/engines#sources" replace />;

  const shown: readonly SectionId[] = query ? matching : [section];

  return (
    <SettingsFormContext.Provider value={{ form, settings, nodes, set, reset, errors, query, epoch, token: { value: hfToken, set: setHfToken, savedCount: tokenSaves } }}>
      <div>
        <PageHeader eyebrow={t("nav.settings")} title={t("settings.heading")} />
        <ReadError what={t("readErrors.nodes")} error={nodesError} onRetry={refetchNodes} />

        <div className="mb-4 flex flex-col-reverse gap-x-6 gap-y-3 border-b border-line min-[760px]:flex-row min-[760px]:items-end min-[760px]:justify-between">
          <nav aria-label={t("settings.title")} className="min-w-0">
            <Tabs
              label={t("settings.title")}
              value={section}
              onChange={(id) => {
                setSearch("");
                selectSection(id as SectionId);
              }}
              tabs={tabTips(sectionItems, { general: t("tips.settingsPage.sectionGeneral"), runs: t("tips.settingsPage.sectionRuns"), nodes: t("tips.settingsPage.sectionNodes"), access: t("tips.settingsPage.sectionAccess"), about: t("tips.settingsPage.sectionAbout") })}
              variant="sections"
              className="border-b-0"
            />
          </nav>
          <SearchInput tip={t("tips.settingsPage.searchSettings")}
            value={search}
            onChange={setSearch}
            label={t("settingsForm.search")}
            clearLabel={t("common.clear")}
            className="min-[760px]:-mt-1.5 min-[760px]:mb-1 min-[760px]:!max-w-[360px]"
          />
        </div>

        <div>
            {query && matching.length === 0 && <EmptyState>{t("settingsForm.noMatch", { query })}</EmptyState>}
            {shown.map((id) => {
              const View = VIEWS[id];
              return (
                <div key={id} data-section={id} className={query ? "mb-6" : undefined}>
                  {query && <h2 className="mb-2 text-[15px] font-semibold">{t(`settingsForm.sections.${id}`)}</h2>}
                  <View />
                </div>
              );
            })}

            {(dirty || saving || saved || saveError) && (
              <div
                data-testid="settings-save-bar"
                className="sticky bottom-3 z-30 mt-4 flex flex-wrap items-center gap-3 rounded-md border border-line-strong bg-bg2 px-4 py-2.5 shadow-lg"
              >
                <div className="min-w-0 flex-1 text-[13px]">
                  {saveError ? (
                    <ErrorLine>{saveError}</ErrorLine>
                  ) : saved && !dirty ? (
                    <span className="text-good">
                      {t("settings.savedTo")} <Code>{settings.environment?.settings_path ?? "~/.config/spark-pulse/settings.json"}</Code>
                    </span>
                  ) : (
                    <span className="text-muted">{plural("settingsForm.unsaved", unsaved)}</span>
                  )}
                </div>
                {dirty && (
                  <Button tip={t("tips.settingsPage.discardChanges")} size="sm" variant="ghost" icon={Undo2} onClick={discard} disabled={saving}>
                    {t("settings.discard")}
                  </Button>
                )}
                <Button tip={t("tips.settingsPage.saveSettings")}
                  size="sm"
                  variant="primary"
                  icon={saved && !dirty ? Check : undefined}
                  loading={saving}
                  disabled={!dirty}
                  onClick={() => void handleSave()}
                >
                  {saving ? t("common.saving") : t("settings.save")}
                </Button>
              </div>
            )}
        </div>
      </div>

      <ConfirmModal
        open={guard.pending !== null}
        onClose={guard.stay}
        onConfirm={guard.leave}
        title={t("settingsForm.leaveTitle")}
        message={plural("settingsForm.leaveBody", unsaved)}
        confirmLabel={t("settingsForm.leave")}
        confirmVariant="danger"
      />
    </SettingsFormContext.Provider>
  );
}
