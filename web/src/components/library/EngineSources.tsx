/** Where engines come from: the indexes, the default, how long a fetch is kept.
 *
 * What Settings → Library used to hold for engines. Every engine on the
 * catalogue next door comes from one of these indexes, so the list says what
 * each one last published and whether it is being read at all. Edits are held
 * here and written by this section's own save bar: only the three keys it
 * owns, which the server merges into settings.
 */

import { useEffect, useMemo, useRef, useState } from "react";
import { RefreshCw, X } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { fetchEngines, fetchNodes, fetchSettings, refreshEngines, updateSettings } from "@/lib/api";
import { useQuery } from "@/hooks/useQuery";
import ReadError from "@/components/ReadError";
import { Button, ErrorLine, IconButton, Input, Select, Spinner } from "@/ui";
import SettingsSection, { SettingRow } from "@/components/SettingsSection";
import { someMachineUses } from "@/lib/settingsModel";
import RegistryHost from "./RegistryHost";
import SourcesSaveBar from "./SourcesSaveBar";

interface EngineSourcesForm {
  default_engine: string;
  engine_indexes: string[];
  engine_index_cache_ttl_seconds: number;
  /** `image_registry.host`; empty is the default. */
  registry_host: string;
}

const message = (e: unknown, fallback: string) => (e instanceof Error ? e.message : fallback);

export interface EngineSourcesProps {
  /** The header's *Add index* bumps this; each change appends an empty line. */
  addTick?: number;
}

export default function EngineSources({ addTick = 0 }: EngineSourcesProps) {
  const { t } = useI18n();
  const { data: registry, error: registryError, refetch: refetchEngines } = useQuery(fetchEngines);
  const { data: nodes } = useQuery(fetchNodes); // silent-read: the sources are the same without the fleet beside them
  const { data: settings, error: settingsError, refetch: refetchSettings } = useQuery(fetchSettings);

  const saved = useMemo<EngineSourcesForm | null>(
    () =>
      settings
        ? {
            default_engine: settings.default_engine ?? "",
            engine_indexes: settings.engine_indexes ?? [],
            engine_index_cache_ttl_seconds: settings.engine_index_cache_ttl_seconds ?? 3600,
            registry_host: settings.image_registry?.host ?? "",
          }
        : null,
    [settings],
  );
  const [draft, setDraft] = useState<EngineSourcesForm | null>(null);
  const form = draft ?? saved;

  const [refreshing, setRefreshing] = useState(false);
  const [refreshError, setRefreshError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  const indexesFromEnv = registry?.indexes_env_managed === true;
  const defaultIndexes = registry?.default_indexes ?? [];

  const edit = (patch: Partial<EngineSourcesForm>) => {
    if (form) setDraft({ ...form, ...patch });
  };

  // The header's button: a new empty line, once per press.
  const seenTick = useRef(addTick);
  useEffect(() => {
    if (addTick === seenTick.current) return;
    seenTick.current = addTick;
    if (!form || indexesFromEnv) return;
    setDraft({ ...form, engine_indexes: [...form.engine_indexes, ""] });
    // The form is read at the moment of the press, not a dependency.
  // eslint-disable-next-line react-hooks/exhaustive-deps -- the form is read at the moment of the press, not a trigger
  }, [addTick]);

  const trimmed = (f: EngineSourcesForm): EngineSourcesForm => ({
    ...f,
    engine_indexes: f.engine_indexes.map((l) => l.trim()).filter(Boolean),
  });
  const dirty = useMemo(
    () => !!draft && !!saved && JSON.stringify(trimmed(draft)) !== JSON.stringify(saved),
    [draft, saved],
  );

  // Every engine the indexes publish, plus whatever is set now, so a value
  // nothing publishes yet stays visible instead of reading as the first option.
  const engineNames = useMemo(() => {
    const names = new Set((registry?.engines ?? []).map((e) => e.engine));
    if (form?.default_engine) names.add(form.default_engine);
    return [...names].sort();
  }, [registry, form?.default_engine]);

  const statusOf = (ref: string) => (registry?.indexes ?? []).find((i) => i.ref === ref);

  const refresh = async () => {
    setRefreshing(true);
    setRefreshError(null);
    try {
      await refreshEngines();
    } catch (e) {
      setRefreshError(message(e, t("engines.saveFailed")));
    } finally {
      setRefreshing(false);
      void refetchEngines();
    }
  };

  const save = async () => {
    if (!draft) return;
    setSaving(true);
    setSaveError(null);
    try {
      const { registry_host, ...engines } = trimmed(draft);
      // The registry moves when its host is written, so it is sent only when it changed.
      await updateSettings(registry_host === saved?.registry_host ? engines : { ...engines, image_registry: { host: registry_host } });
      // The draft is dropped once the saved values are back, not before:
      // until then the form would read the old ones and look unsaved.
      const fresh = await Promise.all([refetchSettings(), refetchEngines()]);
      // Only when both re-reads landed: a failed one leaves the old values,
      // and dropping the edit then would show them as if the save had not taken.
      if (fresh.every(Boolean)) setDraft(null);
    } catch (e) {
      setSaveError(message(e, t("engines.saveFailed")));
    } finally {
      setSaving(false);
    }
  };

  if (!form && settingsError) {
    return <ReadError what={t("readErrors.settings")} error={settingsError} onRetry={refetchSettings} />;
  }
  if (!form) {
    return (
      <div className="flex justify-center py-16">
        <Spinner size="lg" label={t("common.loading")} />
      </div>
    );
  }

  const isDefault =
    defaultIndexes.length > 0 &&
    form.engine_indexes.length === defaultIndexes.length &&
    form.engine_indexes.every((ref, i) => ref === defaultIndexes[i]);

  return (
    <div data-testid="engine-sources">
      <ReadError what={t("readErrors.engines")} error={registryError} onRetry={refetchEngines} />
      <SettingsSection
        first
        title={t("engines.indexes")}
        hint={t("engines.indexesHelp")}
        actions={
          <Button tip={t("tips.engineSources.refreshIndexes")} size="sm" icon={RefreshCw} loading={refreshing} onClick={refresh}>
            {t("engines.refreshIndex")}
          </Button>
        }
      >
        <div className="space-y-3">
          {form.engine_indexes.length === 0 && (
            <p className="text-[14px] text-muted">{t("engines.noIndexes")}</p>
          )}
          {form.engine_indexes.map((ref, i) => {
            const status = statusOf(ref.trim());
            return (
              <div key={i} data-testid="index-row" className="space-y-1">
                <div className="flex items-center gap-2">
                  <Input
                    mono
                    aria-label={t("engines.indexLabel", { n: i + 1 })}
                    disabled={indexesFromEnv}
                    value={ref}
                    onChange={(e) =>
                      edit({
                        engine_indexes: form.engine_indexes.map((r, idx) => (idx === i ? e.target.value : r)),
                      })
                    }
                  />
                  <IconButton
                    icon={X}
                    label={t("engines.removeIndex", { n: i + 1 })}
                    disabled={indexesFromEnv}
                    onClick={() => edit({ engine_indexes: form.engine_indexes.filter((_, idx) => idx !== i) })}
                  />
                </div>
                {status && (
                  <div className="text-[13px] text-muted">
                    {status.fetched_at
                      ? t("settingsPage.indexFetched", {
                          count: status.engines,
                          time: new Date(status.fetched_at * 1000).toLocaleString(),
                        })
                      : t("settingsPage.indexNeverFetched")}
                    {status.error && <ErrorLine>{status.error}</ErrorLine>}
                  </div>
                )}
              </div>
            );
          })}
          {indexesFromEnv && (
            <p className="text-[13px] text-muted" data-testid="indexes-from-env">
              {t("settingsPage.indexesFromEnv")}
            </p>
          )}
          {!indexesFromEnv && defaultIndexes.length > 0 && !isDefault && (
            <Button tip={t("tips.engineSources.useDefaultIndexes")} size="sm" variant="ghost" onClick={() => edit({ engine_indexes: [...defaultIndexes] })}>
              {t("settingsPage.useDefaultIndex")}
            </Button>
          )}
          <ErrorLine>{refreshError}</ErrorLine>
        </div>

        <SettingRow label={t("engines.defaultEngine")} hint={t("settingsPage.defaultEngineHint")}>
          {(control) =>
            engineNames.length > 0 ? (
              <Select
                {...control}
                                value={form.default_engine}
                onChange={(e) => edit({ default_engine: e.target.value })}
              >
                {engineNames.map((name) => (
                  <option key={name} value={name}>
                    {name}
                  </option>
                ))}
              </Select>
            ) : (
              <Input
                {...control}
                mono
                value={form.default_engine}
                onChange={(e) => edit({ default_engine: e.target.value })}
                placeholder="vllm"
              />
            )
          }
        </SettingRow>

        <SettingRow label={t("engines.indexTtl")} hint={t("settingsPage.indexTtlHint")}>
          {(control) => (
            <div className="relative">
                <Input
                  {...control}
                  mono
                  className="no-spin !pr-20"
                  type="number"
                  min="0"
                  value={form.engine_index_cache_ttl_seconds}
                  onChange={(e) => edit({ engine_index_cache_ttl_seconds: parseInt(e.target.value) || 0 })}
                />
              <span className="pointer-events-none absolute inset-y-0 right-3 flex items-center text-[13px] text-muted">{t("common.seconds")}</span>
            </div>
          )}
        </SettingRow>
      </SettingsSection>

      {someMachineUses("linux", settings?.environment?.machines) && (
        <RegistryHost
          host={form.registry_host}
          onChange={(registry_host) => edit({ registry_host })}
          nodes={nodes}
          report={settings?.environment?.image_registry}
          fixedBy={settings?.env_fixed?.["image_registry.host"]}
        />
      )}

      <SourcesSaveBar
        dirty={dirty}
        saving={saving}
        error={saveError}
        onSave={save}
        onDiscard={() => {
          setDraft(null);
          setSaveError(null);
        }}
      />
    </div>
  );
}
