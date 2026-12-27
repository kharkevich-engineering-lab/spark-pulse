import { useEffect, useMemo, useState } from "react";
import { Navigate, useLocation, useNavigate } from "react-router-dom";
import {
  deleteSecret,
  fetchNodes,
  fetchSecrets,
  fetchSettings,
  saveSecrets,
  updateSettings,
} from "@/lib/api";
import { NODE_TUNING_IDS } from "@/lib/types";
import type { DockerSettings, DoctorSettings, MemorySettings, NodeTuningId } from "@/lib/types";
import { useQuery } from "@/hooks/useQuery";
import { useMediaQuery } from "@/hooks/useMediaQuery";
import {
  Bot,
  Check,
  Eye,
  EyeOff,
  KeyRound,
  Lock,
  Moon,
  Network,
  Sun,
  Trash2,
  FlaskConical,
  Undo2,
} from "lucide-react";
import { SunMoonIcon } from "@/components/BrandIcons";
import { type ThemeMode, getTheme, setTheme } from "@/lib/theme";
import { LANGUAGES, useI18n, useT } from "@/lib/i18n";
import { getConfig, useConfig } from "@/lib/config";
import SettingsSection, { SettingRow } from "@/components/SettingsSection";
import Brief from "@/components/Brief";
import SettingsMcp from "@/components/SettingsMcp";
import {
  Button,
  Code,
  ErrorLine,
  IconButton,
  Input,
  Select,
  PageHeader,
  Spinner,
  Tabs,
  Textarea,
  Toggle,
} from "@/ui";

/** The tabs, in the order an operator meets them.
 *
 * One scrolling page put "how much VRAM per deployment" beside "which origins
 * may call this API", which are not the same kind of decision and are never
 * made at the same time. Grouping by *when you go looking* is what the tabs
 * are for.
 *
 * There is no Library tab any more. Where engines, models, recipes and mods
 * come from is the **Sources** section of each kind's own page
 * (`/engines#sources`, …), beside the catalogue those sources fill — a tab
 * here that listed three of the four, with a Collections page repeating one
 * of them, was the thing the operator had to learn to find. `#library` still
 * arrives somewhere true: the engines' sources. **MCP** was a route of its
 * own that an operator visited once to copy a snippet; it is a way *in* to
 * this control plane, so it belongs beside authentication and the allowed
 * origins.
 *
 * There is deliberately no Cluster tab. Its switch survives — `cluster_enabled`
 * forces a `cluster_only` recipe on below two nodes — but it is a feature
 * switch, so it sits with the others. The rest of that tab described the
 * machines, which are managed on the Cluster page.
 */
const TABS = [
  { id: "deployment", labelKey: "settings.tabDeployment" },
  { id: "containers", labelKey: "settings.tabContainers" },
  { id: "memory", labelKey: "memorySettings.tab" },
  { id: "features", labelKey: "settings.tabFeatures" },
  { id: "mcp", labelKey: "settingsPage.tabMcp" },
  { id: "preferences", labelKey: "settings.tabPreferences" },
  { id: "secrets", labelKey: "settings.tabSecrets" },
  { id: "environment", labelKey: "settings.tabEnvironment" },
] as const;

type TabId = (typeof TABS)[number]["id"];

const isTabId = (v: string): v is TabId => TABS.some((t) => t.id === v);

/** How long "Saved" stays on screen. */
const SAID_FOR_MS = 3000;

/** Where the operator was last looking, so a save does not send them back to
 *  the first tab. Per-browser and disposable — a lost value costs one click. */
const TAB_STORAGE_KEY = "spark-pulse:settings-tab";

function storedTab(): TabId | null {
  try {
    const saved = localStorage.getItem(TAB_STORAGE_KEY);
    if (saved && isTabId(saved)) return saved;
  } catch {
    // A private window, or site data turned off. The default is fine.
  }
  return null;
}

/** One read-only fact about how this process is configured: a row like any
 *  setting, with the value where a control would be. */
function Fact({ label, value, hint }: { label: string; value: React.ReactNode; hint?: React.ReactNode }) {
  return (
    <div className="grid grid-cols-1 gap-x-8 gap-y-1.5 min-[760px]:grid-cols-[minmax(0,45fr)_minmax(0,55fr)] min-[760px]:items-start">
      <div className="min-w-0">
        <p className="text-[13.5px] font-medium">{label}</p>
        {hint && <p className="mt-0.5 text-[12.5px] leading-snug text-muted">{hint}</p>}
      </div>
      <div className="flex min-w-0 flex-wrap items-center gap-2 break-all min-[760px]:justify-end min-[760px]:text-right">{value}</div>
    </div>
  );
}

/** A switch with its name and its one line of explanation, as a row. */
function SwitchRow({
  label,
  hint,
  icon: Icon,
  on,
  onChange,
}: {
  label: string;
  hint: React.ReactNode;
  icon?: typeof Bot;
  on: boolean;
  onChange: (next: boolean) => void;
}) {
  return (
    <div className="flex items-start justify-between gap-6">
      <div className="min-w-0">
        <p className="flex items-center gap-1.5 text-[13.5px] font-medium">
          {Icon && <Icon size={14} className="text-muted" />}
          {label}
        </p>
        <p className="mt-0.5 text-[12.5px] leading-snug text-muted">{hint}</p>
      </div>
      <Toggle on={on} onChange={onChange} label={label} />
    </div>
  );
}

/** The colour theme, as three explicit choices rather than a cycler.
 *
 * "System" is the default and follows the operating system, which is why it
 * gets the half-sun-half-moon mark rather than a third unrelated symbol.
 */
const THEMES: { id: ThemeMode; key: string }[] = [
  { id: "system", key: "System" },
  { id: "light", key: "Light" },
  { id: "dark", key: "Dark" },
];

function ThemePicker() {
  const { t } = useI18n();
  const [mode, setMode] = useState<ThemeMode>(getTheme);

  const choose = (next: ThemeMode) => {
    setMode(next);
    // Persisted to localStorage — a per-browser preference, not something the
    // control plane has an opinion about.
    setTheme(next);
  };

  return (
    <div className="grid grid-cols-1 gap-2 min-[400px]:grid-cols-3">
      {THEMES.map(({ id, key }) => {
        const label = t(`preferences.theme${key}`);
        const hint = t(`preferences.theme${key}Hint`);
        const active = mode === id;
        return (
          <button
            key={id}
            type="button"
            onClick={() => choose(id)}
            aria-pressed={active}
            title={hint}
            className={`flex flex-col items-center gap-2 rounded-sm border px-3 py-4 transition-colors duration-200 ${
              active
                ? "border-line-strong bg-blue/10 text-text"
                : "border-line text-muted hover:border-line-strong hover:text-text"
            }`}
          >
            {id === "system" ? (
              <SunMoonIcon size={20} />
            ) : id === "light" ? (
              <Sun size={20} />
            ) : (
              <Moon size={20} />
            )}
            <span className="text-[14px] font-medium">{label}</span>
          </button>
        );
      })}
    </div>
  );
}

/** The interface language, each offered in its own name — somebody looking for
 *  French looks for "Français". Per browser, like the theme. */
function LanguagePicker() {
  const { language, setLanguage, t } = useI18n();
  const [failed, setFailed] = useState(false);

  return (
    <>
    <div
      className="grid grid-cols-1 gap-2 md:grid-cols-2"
      role="group"
      aria-label={t("preferences.languageLabel")}
    >
      {LANGUAGES.map(({ id, endonym }) => {
        const active = language === id;
        return (
          <button
            key={id}
            type="button"
            onClick={() => void setLanguage(id).then((ok) => setFailed(!ok))}
            aria-pressed={active}
            lang={id}
            className={`rounded-sm border px-3 py-3 text-[14px] font-medium transition-colors duration-200 ${
              active
                ? "border-line-strong bg-blue/10 text-text"
                : "border-line text-muted hover:border-line-strong hover:text-text"
            }`}
          >
            {endonym}
          </button>
        );
      })}
    </div>
    {failed && <ErrorLine>{t("preferences.languageFailed")}</ErrorLine>}
    </>
  );
}

/** The field the environment owns, marked as such. */
function EnvBadge() {
  const t = useT();
  return (
    <span className="ml-1.5 inline-flex items-center gap-1 rounded-sm bg-warn/15 px-1.5 py-0.5 text-[12.5px] font-normal text-warn">
      <Lock size={10} />
      {t("settings.envBadge")}
    </span>
  );
}

/** A single stall long enough to be recorded: 100 ms to a minute. */
function clampStallMs(n: number): number {
  return Math.min(60000, Math.max(100, n));
}

/** The health sweep's interval: 0 is off, otherwise a minute to a day. */
function clampSweepSeconds(n: number): number {
  return n <= 0 ? 0 : Math.min(86400, Math.max(60, n));
}

/** Whether two settings hold the same value, nested blocks included. */
function sameValue(a: unknown, b: unknown): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

export default function SettingsPage() {
  const { t } = useI18n();
  const location = useLocation();
  const navigate = useNavigate();
  const { data: settings, loading, error, refetch } = useQuery(fetchSettings);
  const { data: secrets, refetch: refetchSecrets } = useQuery(fetchSecrets);
  const { data: nodes } = useQuery(fetchNodes);
  const [form, setForm] = useState<Record<string, unknown>>({});
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  // The stall threshold as typed: empty while the operator retypes it, clamped
  // when they leave the field. `null` shows what the form holds.
  const [stallText, setStallText] = useState<string | null>(null);
  // The same for the health sweep's interval.
  const [sweepText, setSweepText] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);

  /** The tab, deep-linked by hash so `/settings#mcp` — and the redirect from
   *  the old `/mcp` route — land where they say they do. The hash wins; the
   *  remembered tab is the fallback, so a save (which re-reads the settings
   *  and re-renders the page) does not send the operator back to the first
   *  tab. */
  const hashTab = location.hash.replace(/^#/, "");
  // The Library tab moved onto the pages it governed; an old link lands on
  // the engines' sources rather than on whichever tab was last open.
  const movedToLibrary = hashTab === "library";
  const [fallbackTab, setFallbackTab] = useState<TabId>(() => storedTab() ?? "deployment");
  const tab: TabId = isTabId(hashTab) ? hashTab : fallbackTab;

  const selectTab = (id: TabId) => {
    setFallbackTab(id);
    void navigate({ hash: id }, { replace: true });
    try {
      localStorage.setItem(TAB_STORAGE_KEY, id);
    } catch {
      /* not worth reporting */
    }
  };

  const envManaged = (settings?.env_managed ?? []) as string[];
  const isEnvManaged = (field: string) => envManaged.includes(field);

  // ── The docker: block ──────────────────────────────────────────────────
  //
  // Read from the form, which is seeded from the server — not from literals
  // in the markup. A field showing 110 GB because the JSX says 110 tells the
  // operator nothing about what this machine will actually do.
  const dockerCfg = (form.docker ?? {}) as DockerSettings;
  const setDocker = <K extends keyof DockerSettings>(key: K, val: DockerSettings[K]) =>
    setForm({ ...form, docker: { ...dockerCfg, [key]: val } });

  const memoryCfg = (form.memory ?? {}) as MemorySettings;
  const setMemory = (patch: MemorySettings) => setForm({ ...form, memory: { ...memoryCfg, ...patch } });
  const doctorCfg = (form.doctor ?? {}) as DoctorSettings;
  const setSweep = (seconds: number) => setForm({ ...form, doctor: { ...doctorCfg, sweep_interval_seconds: seconds } });
  const tuningOn = memoryCfg.node_tuning ?? [];
  const toggleTuning = (id: NodeTuningId) =>
    setMemory({
      node_tuning: NODE_TUNING_IDS.filter((i) => (i === id ? !tuningOn.includes(i) : tuningOn.includes(i))),
    });

  const modCfg = (form.mod ?? {}) as { network_policy?: string };
  const registryHost = ((form.image_registry ?? {}) as { host?: string }).host ?? "";
  // Admitted nodes only, as the server accepts: one awaiting approval hosts nothing.
  const registryPeers = (nodes ?? []).filter((n) => !n.is_control_plane && n.state !== "awaiting_approval");
  // A saved node that has since been removed stays selectable, as what it is,
  // rather than the select silently showing another value.
  // Not judged until the nodes have loaded: before that every saved node would
  // read as unregistered.
  const registryHostUnknown =
    nodes &&
    registryHost &&
    registryHost !== "control" &&
    registryHost !== "off" &&
    !registryPeers.some((n) => n.id === registryHost)
      ? registryHost
      : null;
  const environment = settings?.environment;

  // MCP is mounted by `app.py` only when `config.mcp_enabled`, which is what
  // `/api/config` publishes. Outside a ConfigProvider the context is null;
  // `getConfig()` is the same cached answer the rest of the SPA falls back to.
  const { config, reload: reloadConfig } = useConfig();
  const mcpEnabled = config?.mcp_enabled ?? getConfig().mcp_enabled;
  const authEnabled = config?.auth_enabled ?? getConfig().auth_enabled;

  // HF token state
  const [hfToken, setHfToken] = useState("");
  const [showToken, setShowToken] = useState(false);
  const [savingToken, setSavingToken] = useState(false);
  const [savedToken, setSavedToken] = useState(false);
  const [tokenError, setTokenError] = useState<string | null>(null);

  // What the form was seeded from. A save compares against this, not against
  // whatever the server holds by then, so only what this page changed is sent.
  const [base, setBase] = useState<Record<string, unknown> | null>(null);
  const changedKeys = base ? Object.keys(form).filter((k) => !sameValue(form[k], base[k])) : [];
  const settingsDirty = changedKeys.length > 0;
  const isDirty = settingsDirty;

  // Seeded while rendering, not in an effect: an effect runs after the
  // fields are on screen, so an edit made in that gap was overwritten by the
  // seed — the field showed it and the form had forgotten it.
  const [seededSettings, setSeededSettings] = useState<typeof settings>(null);
  if (settings && settings !== seededSettings) {
    setSeededSettings(settings);
    setForm({ ...settings });
    setBase({ ...settings });
  }

  // Cancelled when the page is left, so nothing is set on a page that is gone.
  useEffect(() => {
    if (!saved) return;
    const timer = setTimeout(() => setSaved(false), SAID_FOR_MS);
    return () => clearTimeout(timer);
  }, [saved]);
  useEffect(() => {
    if (!savedToken) return;
    const timer = setTimeout(() => setSavedToken(false), SAID_FOR_MS);
    return () => clearTimeout(timer);
  }, [savedToken]);

  const handleSave = async () => {
    setSaving(true);
    setSaved(false);
    setSaveError(null);
    try {
      if (settingsDirty && base) {
        // Only what was changed here is sent: the whole form wrote back every
        // other key as this page last saw it, undoing a change made from the
        // CLI, MCP or another tab. A key changed here that someone else also
        // changed is not written over unseen.
        const latest = (await fetchSettings()) as unknown as Record<string, unknown>;
        const clash = changedKeys.filter((k) => !sameValue(latest[k], base[k]) && !sameValue(latest[k], form[k]));
        if (clash.length > 0) {
          // What the operator did not touch follows the server, in the form as
          // well as in the base: leaving the form on the old values would make
          // the next save, or Discard, write them back over the other change.
          // What they did touch stays theirs, now measured against the server.
          const touched = new Set(changedKeys);
          setForm((prev) => ({
            ...latest,
            ...Object.fromEntries(Object.keys(prev).filter((k) => touched.has(k)).map((k) => [k, prev[k]])),
          }));
          setBase({ ...latest });
          setSaveError(t("settingsConflict.changedElsewhere", { keys: clash.join(", ") }));
          return;
        }
        const partial = Object.fromEntries(changedKeys.map((k) => [k, form[k]]));
        await updateSettings(partial as Parameters<typeof updateSettings>[0]);
      }
      // Every page reads the app config from one cache; without this a
      // feature switched on here stayed off elsewhere until a reload.
      if (settingsDirty) await reloadConfig();
      setSaved(true);
      void refetch();
    } catch (e) {
      setSaveError(e instanceof Error ? e.message : t("settings.saveFailed"));
    } finally {
      setSaving(false);
    }
  };

  const handleSaveToken = async () => {
    setSavingToken(true);
    setSavedToken(false);
    setTokenError(null);
    try {
      await saveSecrets({ hf_token: hfToken });
      setHfToken("");
      setSavedToken(true);
      void refetchSecrets();
    } catch (e) {
      setTokenError(e instanceof Error ? e.message : t("settings.tokenSaveFailed"));
    } finally {
      setSavingToken(false);
    }
  };

  const handleClearToken = async () => {
    setTokenError(null);
    try {
      await deleteSecret("hf_token");
      setHfToken("");
      void refetchSecrets();
    } catch (e) {
      setTokenError(e instanceof Error ? e.message : t("settings.tokenClearFailed"));
    }
  };

  const wide = useMediaQuery("(min-width: 900px)");

  /** Put every field back to what the server held when it was last read. */
  const discard = () => {
    // The base, not the last fetch: after a clash the base is what the server
    // holds now, and the fetch is older than it.
    if (base) setForm({ ...base });
    setSaveError(null);
  };

  const tabItems = useMemo(
    () => TABS.map(({ id, labelKey }) => ({ id, label: t(labelKey) })),
    [t],
  );

  if (movedToLibrary) return <Navigate to="/engines#sources" replace />;

  if (loading)
    return (
      <div className="flex justify-center py-20">
        <Spinner size="lg" label={t("common.loading")} />
      </div>
    );
  if (error) return <ErrorLine>{error}</ErrorLine>;

  return (
    <div>
      <PageHeader eyebrow={t("nav.settings")} title={t("settings.heading")} />

      <div className="min-[900px]:grid min-[900px]:grid-cols-[180px_minmax(0,1100px)] min-[900px]:items-start min-[900px]:gap-6">
        {wide ? (
          <nav aria-label={t("settings.title")} className="sticky top-[72px]">
          {/* eslint-disable-next-line jsx-a11y/interactive-supports-focus -- focus is on the tabs inside (roving tabindex); arrow keys bubble up to this list */}
          <div
            role="tablist"
            aria-orientation="vertical"
            aria-label={t("settings.title")}
            className="flex flex-col gap-0.5"
            onKeyDown={(e) => {
              const at = TABS.findIndex((x) => x.id === tab);
              let next = at;
              if (e.key === "ArrowDown") next = (at + 1) % TABS.length;
              else if (e.key === "ArrowUp") next = (at - 1 + TABS.length) % TABS.length;
              else return;
              e.preventDefault();
              selectTab(TABS[next].id);
              (e.currentTarget.querySelectorAll<HTMLButtonElement>('[role="tab"]')[next])?.focus();
            }}
          >
            {tabItems.map((item) => {
              const active = item.id === tab;
              return (
                <button
                  key={item.id}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  tabIndex={active ? 0 : -1}
                  onClick={() => selectTab(item.id as TabId)}
                  className={
                    active
                      ? "rounded-sm bg-surface px-2.5 py-1.5 text-left text-[13.5px] font-medium text-text shadow-[inset_2px_0_0_var(--blue)]"
                      : "rounded-sm px-2.5 py-1.5 text-left text-[13.5px] font-medium text-muted transition-colors hover:text-text"
                  }
                >
                  {item.label}
                </button>
              );
            })}
          </div>
          </nav>
        ) : (
          <Tabs
            label={t("settings.title")}
            value={tab}
            onChange={(id) => selectTab(id as TabId)}
            tabs={tabItems}
            className="mb-4"
          />
        )}

        <div className="min-w-0">
      {/* ── Deployment ───────────────────────────────────────────────────── */}
      {tab === "deployment" && (
        <div>
          <SettingsSection first title={t("settings.defaults")}>
            <SettingRow label={t("settings.portRange")} hint={<Brief text={t("settings.portRangeHelp")} />}>
              <div className="flex items-center gap-2">
                <div className="w-28 min-w-0 shrink">
                <Input
                  mono
                  aria-label={t("settings.portRangeStart")}
                  type="number"
                  value={Number(form.default_port_range_start ?? 9000)}
                  onChange={(e) =>
                    setForm({ ...form, default_port_range_start: parseInt(e.target.value) || 9000 })
                  }
                  placeholder="9000"
                />
                </div>
                <span className="shrink-0 text-[14px] text-muted">–</span>
                <div className="w-28 min-w-0 shrink">
                <Input
                  mono
                  aria-label={t("settings.portRangeEnd")}
                  type="number"
                  value={Number(form.default_port_range_end ?? 9100)}
                  onChange={(e) =>
                    setForm({ ...form, default_port_range_end: parseInt(e.target.value) || 9100 })
                  }
                  placeholder="9100"
                />
                </div>
              </div>
            </SettingRow>
          </SettingsSection>

          <SettingsSection title={t("settings.timeouts")}>
            <SettingRow label={t("settings.readyTimeout")} hint={<Brief text={t("settings.readyTimeoutHelp")} />}>
              {(control) => (
                <div className="flex items-center gap-2">
                  {/* The width is on the wrapper, not the control: `Input` is
                      `w-full`, and `cn` is clsx rather than tailwind-merge, so
                      a `w-28` passed to it loses to the base class. */}
                  <div className="w-28 shrink-0">
                    <Input
                      {...control}
                      mono
                      type="number"
                      min="30"
                      max="7200"
                      value={Number(form.deploy_ready_timeout_seconds ?? 600)}
                      onChange={(e) =>
                        setForm({
                          ...form,
                          deploy_ready_timeout_seconds: parseInt(e.target.value) || 600,
                        })
                      }
                    />
                  </div>
                  <span className="shrink-0 text-[14px] text-muted">{t("common.seconds")}</span>
                </div>
              )}
            </SettingRow>

            <SettingRow label={t("settings.pullTimeout")} hint={<Brief text={t("settings.pullTimeoutHelp")} />}>
              {(control) => (
                <div className="flex items-center gap-2">
                  <div className="w-28 shrink-0">
                    <Input
                      {...control}
                      mono
                      type="number"
                      min="30"
                      max="3600"
                      value={Number(form.docker_pull_stall_timeout_seconds ?? 300)}
                      onChange={(e) =>
                        setForm({
                          ...form,
                          docker_pull_stall_timeout_seconds: parseInt(e.target.value) || 300,
                        })
                      }
                    />
                  </div>
                  <span className="shrink-0 text-[14px] text-muted">{t("common.seconds")}</span>
                </div>
              )}
            </SettingRow>

            <SettingRow label={t("settings.retention")} hint={<Brief text={t("settings.retentionHelp")} />}>
              {(control) => (
                <div className="flex items-center gap-2">
                  <div className="w-28 shrink-0">
                    <Input
                      {...control}
                      mono
                      type="number"
                      min="0"
                      max="365"
                      value={Number(form.job_retention_days ?? 7)}
                      onChange={(e) =>
                        setForm({ ...form, job_retention_days: parseInt(e.target.value) || 0 })
                      }
                    />
                  </div>
                  <span className="shrink-0 text-[14px] text-muted">{t("common.days")}</span>
                </div>
              )}
            </SettingRow>
          </SettingsSection>
        </div>
      )}

      {/* ── Containers ───────────────────────────────────────────────────── */}
      {tab === "containers" && (
        <div>
          <SettingsSection first title={t("settings.limits")} hint={<Brief text={t("settings.limitsHelp")} />}>
            <SwitchRow
              label={t("settings.privileged")}
              hint={<Brief text={t("settings.privilegedHelp")} />}
              on={dockerCfg.privileged !== false}
              onChange={() => setDocker("privileged", dockerCfg.privileged === false)}
            />

            <SettingRow label={t("settings.memLimit")} hint={<Brief text={t("settings.memLimitHelp")} />}>
              {(control) => (
                <div className="w-40">
                  <Input
                    {...control}
                    mono
                    type="number"
                    min="0"
                    step="1"
                    value={dockerCfg.memory_limit_gb ?? ""}
                    onChange={(e) =>
                      setDocker(
                        "memory_limit_gb",
                        e.target.value === "" ? null : parseFloat(e.target.value),
                      )
                    }
                    placeholder={t("settings.noLimit")}
                  />
                </div>
              )}
            </SettingRow>

            <SettingRow label={t("settings.swapLimit")} hint={<Brief text={t("settings.swapLimitHelp")} />}>
              {(control) => (
                <div className="w-40">
                  <Input
                    {...control}
                    mono
                    type="number"
                    min="0"
                    step="1"
                    value={dockerCfg.memory_swap_limit_gb ?? ""}
                    onChange={(e) =>
                      setDocker(
                        "memory_swap_limit_gb",
                        e.target.value === "" ? null : parseFloat(e.target.value),
                      )
                    }
                    placeholder={t("settings.noLimit")}
                  />
                </div>
              )}
            </SettingRow>

            <SettingRow label={t("settings.shm")} hint={<Brief text={t("settingsPage.shmHelp")} />}>
              {(control) => (
                <div className="w-40">
                  <Input
                    {...control}
                    mono
                    type="number"
                    min="1"
                    step="1"
                    value={Number(dockerCfg.shm_size_gb ?? 64)}
                    onChange={(e) => setDocker("shm_size_gb", parseInt(e.target.value) || 64)}
                    placeholder="64"
                  />
                </div>
              )}
            </SettingRow>

            <SettingRow label={t("settings.pids")} hint={<Brief text={t("settingsPage.pidsHelp")} />}>
              {(control) => (
                <div className="w-40">
                  <Input
                    {...control}
                    mono
                    type="number"
                    min="64"
                    step="64"
                    value={Number(dockerCfg.pids_limit ?? 4096)}
                    onChange={(e) => setDocker("pids_limit", parseInt(e.target.value) || 4096)}
                    placeholder="4096"
                  />
                </div>
              )}
            </SettingRow>

            <SettingRow label={t("settings.nofile")} hint={<Brief text={t("settingsPage.nofileHelp")} />}>
              {(control) => (
                <div className="w-40">
                  <Input
                    {...control}
                    mono
                    type="number"
                    min="1024"
                    step="1024"
                    value={Number(dockerCfg.nofile_limit ?? 1048576)}
                    onChange={(e) => setDocker("nofile_limit", parseInt(e.target.value) || 1048576)}
                    placeholder="1048576"
                  />
                </div>
              )}
            </SettingRow>
          </SettingsSection>

          <SettingsSection title={t("settings.caches")}>
            <SettingRow label={t("settings.cacheDirs")} hint={<Brief text={t("settings.cacheDirsHelp")} />}>
              {(control) => (
                <Textarea
                  {...control}
                  aria-label={t("settings.cacheDirs")}
                  mono
                  rows={4}
                  value={(dockerCfg.cache_dirs ?? []).join("\n")}
                  onChange={(e) =>
                    setDocker(
                      "cache_dirs",
                      e.target.value.split("\n").map((l) => l.trim()).filter(Boolean),
                    )
                  }
                  placeholder="~/.cache/vllm"
                />
              )}
            </SettingRow>

            <SwitchRow
              label={t("settings.keepEntrypoint")}
              hint={<Brief text={t("settings.keepEntrypointHelp")} />}
              on={!!dockerCfg.keep_entrypoint}
              onChange={() => setDocker("keep_entrypoint", !dockerCfg.keep_entrypoint)}
            />
          </SettingsSection>

          <SettingsSection title={t("settings.registrySection")} hint={<Brief text={t("settings.registrySectionHelp")} />}>
            <SettingRow label={t("settings.registryHost")} hint={<Brief text={t("settings.registryHostHelp")} />}>
              <Select
                aria-label={t("settings.registryHost")}
                value={registryHost}
                onChange={(e) => setForm({ ...form, image_registry: { host: e.target.value } })}
              >
                <option value="">
                  {t("settings.registryHostDefault", {
                    host: settings?.environment?.image_registry?.host_default ?? "control",
                  })}
                </option>
                <option value="control">{t("settings.registryHostControl")}</option>
                <option value="off">{t("settings.registryHostOff")}</option>
                {registryPeers.map((n) => (
                  <option key={n.id} value={n.id}>
                    {n.name || n.address}
                  </option>
                ))}
                {registryHostUnknown && (
                  <option value={registryHost}>{t("settings.registryHostUnknown", { id: registryHostUnknown })}</option>
                )}
              </Select>
            </SettingRow>
            {settings?.environment?.image_registry?.host_warning && (
              <Brief text={t("settings.registryHaWarning")} />
            )}
          </SettingsSection>

          <SettingsSection title={t("settings.mods")}>
            <SettingRow label={t("settings.modPolicy")} hint={<Brief text={t("settings.modPolicyHelp")} />}>
              <Select
                aria-label={t("settings.modPolicyLabel")}
                value={String(modCfg.network_policy ?? "warn")}
                onChange={(e) => setForm({ ...form, mod: { ...modCfg, network_policy: e.target.value } })}
              >
                <option value="allow">{t("settings.modAllow")}</option>
                <option value="warn">{t("settings.modWarn")}</option>
                <option value="deny">{t("settings.modDeny")}</option>
              </Select>
            </SettingRow>
          </SettingsSection>
        </div>
      )}

      {/* ── Memory ───────────────────────────────────────────────────────── */}
      {tab === "memory" && (
        <div>
          <SettingsSection
            first
            title={t("memorySettings.title")}
            hint={<Brief text={t("memorySettings.hint")} />}
            actions={
              <Button
                size="sm"
                variant="ghost"
                onClick={() =>
                  setMemory({
                    compact_before_launch: true,
                    lazy_nccl_communicators: true,
                    node_tuning: [...NODE_TUNING_IDS],
                  })
                }
              >
                {t("memorySettings.enableAll")}
              </Button>
            }
          >
            <SwitchRow
              label={t("memorySettings.compact")}
              hint={<Brief text={t("memorySettings.compactHelp")} />}
              on={!!memoryCfg.compact_before_launch}
              onChange={() => setMemory({ compact_before_launch: !memoryCfg.compact_before_launch })}
            />
            <SwitchRow
              label={t("memorySettings.lazyNccl")}
              hint={<Brief text={t("memorySettings.lazyNcclHelp")} />}
              on={!!memoryCfg.lazy_nccl_communicators}
              onChange={() => setMemory({ lazy_nccl_communicators: !memoryCfg.lazy_nccl_communicators })}
            />
            <SwitchRow
              label={t("memorySettings.checkLaunch")}
              hint={<Brief text={t("memorySettings.checkLaunchHelp")} />}
              on={memoryCfg.check_before_launch ?? true}
              onChange={() => setMemory({ check_before_launch: !(memoryCfg.check_before_launch ?? true) })}
            />
            <SettingRow label={t("memorySettings.launchWait")} hint={<Brief text={t("memorySettings.launchWaitHelp")} />}>
              {(control) => (
                <div className="flex items-center gap-2">
                  <div className="w-28 shrink-0">
                    <Input
                      {...control}
                      mono
                      type="number"
                      min="0"
                      max="3600"
                      disabled={!(memoryCfg.check_before_launch ?? true)}
                      value={memoryCfg.launch_wait_seconds ?? 90}
                      onChange={(e) => {
                        const n = parseInt(e.target.value, 10);
                        setMemory({ launch_wait_seconds: Number.isNaN(n) ? 0 : Math.min(3600, Math.max(0, n)) });
                      }}
                    />
                  </div>
                  <span className="shrink-0 text-[14px] text-muted">{t("common.seconds")}</span>
                </div>
              )}
            </SettingRow>
            <SettingRow label={t("memorySettings.stallEvent")} hint={<Brief text={t("memorySettings.stallEventHelp")} />}>
              {(control) => (
                <div className="flex items-center gap-2">
                  <div className="w-28 shrink-0">
                    <Input
                      {...control}
                      mono
                      type="number"
                      min="100"
                      max="60000"
                      value={stallText ?? String(memoryCfg.stall_event_ms ?? 500)}
                      onChange={(e) => {
                        setStallText(e.target.value);
                        // The form takes only a complete, in-range value; anything else
                        // (empty, "5" on the way to "500") waits for the field to be left.
                        const text = e.target.value.trim();
                        const n = parseInt(text, 10);
                        if (String(n) === text && n >= 100 && n <= 60000) setMemory({ stall_event_ms: n });
                      }}
                      onBlur={() => {
                        const n = parseInt(stallText ?? "", 10);
                        if (stallText !== null) {
                          setMemory({ stall_event_ms: Number.isNaN(n) ? (memoryCfg.stall_event_ms ?? 500) : clampStallMs(n) });
                        }
                        setStallText(null);
                      }}
                    />
                  </div>
                  <span className="shrink-0 text-[14px] text-muted">{t("common.milliseconds")}</span>
                </div>
              )}
            </SettingRow>
          </SettingsSection>
          <SettingsSection title={t("nodeCleanup.title")} hint={<Brief text={t("nodeCleanup.settingsHint")} />}>
            {NODE_TUNING_IDS.map((id) => (
              <SwitchRow
                key={id}
                label={t(`nodeCleanup.items.${id}.name`)}
                hint={<Brief text={t(`nodeCleanup.items.${id}.help`)} />}
                on={tuningOn.includes(id)}
                onChange={() => toggleTuning(id)}
              />
            ))}
          </SettingsSection>
        </div>
      )}

      {/* ── Features ─────────────────────────────────────────────────────── */}
      {tab === "features" && (
        <div>
          <SettingsSection first title={t("settings.features")} hint={<Brief text={t("settings.featuresHelp")} />}>
            <SwitchRow
              icon={FlaskConical}
              label={t("settings.benchmarking")}
              hint={<Brief text={t("settings.benchmarkingHelp")} />}
              on={!!form.benchmarking_enabled}
              onChange={() => setForm({ ...form, benchmarking_enabled: !form.benchmarking_enabled })}
            />

            {/* Cluster mode decides whether recipes marked `cluster_only` are
                offered at all, which is the same kind of decision as
                benchmarking: it changes what the operator is shown, not how a
                a run behaves. The nodes themselves are on /cluster. */}
            <SwitchRow
              icon={Network}
              label={t("settings.clusterMode")}
              hint={<Brief text={t("settings.clusterModeHelp")} />}
              on={!!form.cluster_enabled}
              onChange={() => setForm({ ...form, cluster_enabled: !form.cluster_enabled })}
            />

            <SwitchRow
              label={t("settings.agentAutoUpdate")}
              hint={<Brief text={t("settings.agentAutoUpdateHelp")} />}
              on={form.agent_auto_update !== false}
              onChange={() =>
                setForm({ ...form, agent_auto_update: !(form.agent_auto_update !== false) })
              }
            />

            <SettingRow label={t("settings.healthSweep")} hint={<Brief text={t("settings.healthSweepHelp")} />}>
              {(control) => (
                <div className="flex items-center gap-2">
                  <div className="w-28 shrink-0">
                    <Input
                      {...control}
                      mono
                      type="number"
                      min="0"
                      max="86400"
                      value={sweepText ?? String(doctorCfg.sweep_interval_seconds ?? 600)}
                      onChange={(e) => {
                        setSweepText(e.target.value);
                        // Only a complete, valid value reaches the form: 0, or 60 to 86400.
                        const text = e.target.value.trim();
                        const n = parseInt(text, 10);
                        if (String(n) === text && (n === 0 || (n >= 60 && n <= 86400))) setSweep(n);
                      }}
                      onBlur={() => {
                        const n = parseInt(sweepText ?? "", 10);
                        if (sweepText !== null) {
                          setSweep(Number.isNaN(n) ? (doctorCfg.sweep_interval_seconds ?? 600) : clampSweepSeconds(n));
                        }
                        setSweepText(null);
                      }}
                    />
                  </div>
                  <span className="shrink-0 text-[14px] text-muted">{t("common.seconds")}</span>
                </div>
              )}
            </SettingRow>

            {/* MCP is env-managed, so it is reported rather than switched. What
                it is *for* now has a tab of its own. */}
            <div className="flex items-start justify-between gap-4">
              <div className="min-w-0">
                <p className="flex items-center gap-1.5 text-[13.5px] font-medium">
                  <Bot size={14} className="text-muted" />
                  {t("settings.mcpEndpoint")}
                </p>
                <p className="mt-0.5 text-[12.5px] leading-snug text-muted">
                  {t("settings.mcpFeatureHelp")}
                </p>
              </div>
              {environment?.mcp_enabled ? (
                <Code>{environment.mcp_path}</Code>
              ) : (
                <span className="text-[13px] text-muted">{t("common.disabled")}</span>
              )}
            </div>
          </SettingsSection>
        </div>
      )}

      {/* ── MCP ──────────────────────────────────────────────────────────── */}
      {tab === "mcp" && (
        <div>
          <SettingsMcp
            enabled={mcpEnabled}
            authEnabled={authEnabled}
            port={Number(settings?.webui_port ?? 8100)}
          />
        </div>
      )}

      {/* ── Preferences ──────────────────────────────────────────────────── */}
      {tab === "preferences" && (
        <div>
          <SettingsSection first title={t("preferences.appearance")} hint={<Brief text={t("preferences.themeNote")} />}>
            <SettingRow label={t("preferences.theme")}>
              <ThemePicker />
            </SettingRow>
          </SettingsSection>

          <SettingsSection title={t("preferences.language")} hint={<Brief text={t("preferences.languageNote")} />}>
            <SettingRow label={t("preferences.languageLabel")}>
              <LanguagePicker />
            </SettingRow>
          </SettingsSection>
        </div>
      )}

      {/* ── Secrets ──────────────────────────────────────────────────────── */}
      {tab === "secrets" && (
        <div>
          <SettingsSection
            first
            title={t("settings.secrets")}
            hint={<Brief text={t("settings.hfHelp")} />}
            actions={
              <span className="rounded-sm border border-line bg-bg px-2 py-0.5 font-mono text-[12.5px] text-muted">
                {t("settings.mode600")}
              </span>
            }
          >
            <SettingRow
              label={t("settings.hfToken")}
              error={tokenError}
              hint={
                secrets?.hf_token ? (
                  <span className="text-good">
                    {t("settings.hfActive", { tail: secrets.hf_token.slice(-4) })}
                  </span>
                ) : undefined
              }
            >
              {(control) => (
                <div className="flex gap-2">
                  <div className="relative flex-1">
                    <Input
                      {...control}
                      mono
                      type={showToken ? "text" : "password"}
                      value={hfToken}
                      onChange={(e) => setHfToken(e.target.value)}
                      placeholder={secrets?.hf_token ? t("settings.hfReplace") : "hf_…"}
                      className="pr-9"
                      autoComplete="off"
                      aria-label={t("settings.hfToken")}
                    />
                    <button
                      type="button"
                      onClick={() => setShowToken((v) => !v)}
                      aria-label={showToken ? t("settings.hideToken") : t("settings.showToken")}
                      className="absolute right-2.5 top-1/2 -translate-y-1/2 text-muted transition-colors hover:text-text"
                    >
                      {showToken ? <EyeOff size={15} /> : <Eye size={15} />}
                    </button>
                  </div>
                  <Button
                    size="sm"
                    variant="primary"
                    icon={savedToken ? Check : KeyRound}
                    loading={savingToken}
                    disabled={!hfToken.trim()}
                    onClick={handleSaveToken}
                  >
                    {savedToken ? t("common.saved") : t("common.save")}
                  </Button>
                  {secrets?.hf_token && (
                    <IconButton
                      size="sm"
                      variant="danger"
                      icon={Trash2}
                      label={t("settings.clearToken")}
                      onClick={handleClearToken}
                    />
                  )}
                </div>
              )}
            </SettingRow>
          </SettingsSection>
        </div>
      )}

      {/* ── Environment ──────────────────────────────────────────────────── */}
      {tab === "environment" && environment && (
        <div>
          <SettingsSection first title={t("settings.runtime")} hint={<Brief text={t("settings.runtimeNote")} />}>
              <Fact
                label={t("settings.stateStore")}
                hint={<Brief text={t("settings.stateStoreHelp")} />}
                value={
                  <Code>
                    {environment.database_url ||
                      t("settings.defaultPath", { backend: environment.database_backend })}
                  </Code>
                }
              />
              <Fact
                label={t("settings.runtimeRow")}
                hint={<Brief text={t("settings.runtimeRowHelp")} />}
                value={<Code>{String(form.runtime ?? "native")}</Code>}
              />
              <Fact
                label={t("settings.webuiPort")}
                hint={isEnvManaged("webui_port") ? t("settings.webuiPortEnv") : undefined}
                value={
                  <>
                    <Code>{String(form.webui_port ?? "")}</Code>
                    {isEnvManaged("webui_port") && <EnvBadge />}
                  </>
                }
              />
              <Fact
                label={t("settings.workerThreads")}
                hint={<Brief text={t("settings.workerThreadsHelp")} />}
                value={<Code>{environment.thread_pool_size}</Code>}
              />
              {environment.control_agent && (
                <Fact
                  label={t("settings.controlAgent")}
                  hint={<Brief text={t("settings.controlAgentHelp")} />}
                  value={<Code>{environment.control_agent}</Code>}
                />
              )}
              {environment.image_registry?.available === false && (
                <Fact
                  label={t("settings.imageRegistry")}
                  hint={
                    <Brief
                      text={
                        environment.image_registry.reason === "control_only"
                          ? t("settings.registryControlOnly")
                          : environment.image_registry.reason === "off"
                            ? t("settings.registryOff")
                            : t("settings.registryHostUnavailable", { reason: environment.image_registry.reason ?? "" })
                      }
                    />
                  }
                  value={<Code>{t("common.disabled")}</Code>}
                />
              )}
              {environment.image_registry?.mode && (
                <Fact
                  label={t("settings.imageRegistry")}
                  hint={
                    environment.image_registry.mode === "proxy"
                      ? t("settings.imageRegistryProxy", {
                          upstream: environment.image_registry.upstream || t("settings.theUpstream"),
                        })
                      : t("settings.imageRegistryLocal")
                  }
                  value={
                    <Code>{`${environment.image_registry.mode} · ${environment.image_registry.address}:${environment.image_registry.port}`}</Code>
                  }
                />
              )}
          </SettingsSection>

          <SettingsSection title={t("settings.access")}>
              <Fact
                label={t("settings.auth")}
                hint={environment.auth_enabled ? t("settings.authOn") : t("settings.authOff")}
                value={
                  <span
                    className={`text-[13px] font-medium ${environment.auth_enabled ? "text-good" : "text-warn"}`}
                  >
                    {environment.auth_enabled ? t("common.enabled") : t("common.disabled")}
                  </span>
                }
              />
              {environment.auth_enabled && environment.oidc_provider_url && (
                <Fact label={t("settings.idp")} value={<Code>{environment.oidc_provider_url}</Code>} />
              )}
              <Fact
                label={t("settings.externalUrl")}
                hint={<Brief text={t("settings.externalUrlHelp")} />}
                value={<Code>{environment.external_url || t("settings.notPinned")}</Code>}
              />
              <Fact
                label={t("settings.origins")}
                hint={<Brief text={t("settings.originsHelp")} />}
                value={
                  <div className="space-y-0.5">
                    {environment.cors_allowed_origins.map((o) => (
                      <div key={o}>
                        <Code>{o}</Code>
                      </div>
                    ))}
                  </div>
                }
              />
              <Fact
                label={t("settings.mcpEndpoint")}
                hint={<Brief text={t("settings.mcpHelp")} />}
                value={
                  environment.mcp_enabled ? (
                    <Code>{environment.mcp_path}</Code>
                  ) : (
                    <span className="text-[13px] text-muted">{t("common.disabled")}</span>
                  )
                }
              />
          </SettingsSection>
        </div>
      )}

          {/* The save bar exists only while there is something to save (or
              something to say about the last save): one form across every
              tab, so it follows the operator from tab to tab rather than
              sitting disabled in a header nobody was looking at. */}
          {(isDirty || saving || saved || saveError) && (
            <div
              data-testid="settings-save-bar"
              className="sticky bottom-3 z-30 mt-4 flex flex-wrap items-center gap-3 rounded-md border border-line-strong bg-bg2 px-4 py-2.5 shadow-lg"
            >
              <div className="min-w-0 flex-1 text-[13px]">
                {saveError ? (
                  <ErrorLine>{saveError}</ErrorLine>
                ) : saved ? (
                  <span className="text-good">
                    {t("settings.savedTo")} <Code>~/.config/spark-pulse/settings.json</Code>
                  </span>
                ) : (
                  <span className="text-muted">{t("settings.unsaved")}</span>
                )}
              </div>
              {isDirty && (
                <Button size="sm" variant="ghost" icon={Undo2} onClick={discard} disabled={saving}>
                  {t("settings.discard")}
                </Button>
              )}
              <Button
                size="sm"
                variant="primary"
                icon={saved && !isDirty ? Check : undefined}
                loading={saving}
                disabled={!isDirty}
                onClick={handleSave}
              >
                {saving ? t("common.saving") : t("settings.save")}
              </Button>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
