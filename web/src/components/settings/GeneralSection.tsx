/** General: what is yours and what is the control plane's, kept apart.
 *
 * The theme and the language live in this browser and nothing here is sent
 * anywhere, so they sit under a heading that says so instead of among the
 * server's settings. The Hugging Face token is a secret: it
 * is never returned whole, and the save bar sends it to an endpoint of its own.
 */

import { useEffect, useRef, useState } from "react";
import { Eye, EyeOff, Monitor, Moon, Sun, Trash2 } from "lucide-react";
import { deleteSecret, fetchSecrets } from "@/lib/api";
import { useQuery } from "@/hooks/useQuery";
import ReadError from "@/components/ReadError";
import SettingsSection, { SettingRow } from "@/components/SettingsSection";
import { LANGUAGES, useI18n } from "@/lib/i18n";
import { type ThemeMode, getTheme, setTheme } from "@/lib/theme";
import { ErrorLine, IconButton, Input, Segmented, Select, Tip } from "@/ui";
import AssistantModelRow from "./AssistantModelRow";
import ModelRow from "./ModelRow";
import { rowMatches, useSettingsForm } from "./form";
import { rowById } from "@/lib/settingsModel";

/** The colour theme, as three explicit choices rather than a cycler. "System"
 *  follows the operating system, which is why it wears the half-sun mark. */
const THEMES: ThemeMode[] = ["system", "light", "dark"];

function ThemePicker({ name }: { name: string }) {
  const { t } = useI18n();
  const [mode, setMode] = useState<ThemeMode>(getTheme);
  return (
    <Segmented tip={t("tips.generalSection.themeChoice")}
      label={name}
      value={mode}
      onChange={(id) => {
        setMode(id);
        setTheme(id);
      }}
      options={THEMES.map((id) => ({
        id,
        label: t(`settingsForm.theme.${id}`),
        icon: id === "system" ? Monitor : id === "light" ? Sun : Moon,
      }))}
    />
  );
}

/** Each language in its own name: somebody looking for French looks for "Français". */
function LanguagePicker({ name, id }: { name: string; id: string }) {
  const { language, setLanguage, t } = useI18n();
  const [failed, setFailed] = useState(false);
  return (
    <>
      <Select id={id} aria-label={name} value={language} onChange={(e) => void setLanguage(e.target.value as typeof language).then((ok) => setFailed(!ok))}>
        {LANGUAGES.map(({ id: code, endonym }) => (
          <option key={code} value={code} lang={code}>
            {endonym}
          </option>
        ))}
      </Select>
      {failed && <ErrorLine>{t("settingsForm.languageFailed")}</ErrorLine>}
    </>
  );
}

function HfTokenRow() {
  const { t } = useI18n();
  const { data: secrets, error: secretsError, refetch } = useQuery(fetchSecrets);
  const { token: typed } = useSettingsForm();
  // The bar's Save can save the token too: the row then reads the new state.
  const seenSaves = useRef(typed.savedCount);
  useEffect(() => {
    if (typed.savedCount === seenSaves.current) return;
    seenSaves.current = typed.savedCount;
    void refetch();
  }, [typed.savedCount, refetch]);
  const token = typed.value;
  const setToken = typed.set;
  const [show, setShow] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const set = Boolean(secrets?.hf_token);
  const name = t("settingsForm.rows.hf_token.name");

  const clear = async () => {
    setError(null);
    try {
      await deleteSecret("hf_token");
      setToken("");
      void refetch();
    } catch (e) {
      setError(e instanceof Error ? e.message : t("settings.tokenClearFailed"));
    }
  };

  return (
    <div data-row="hf_token">
      <SettingRow
        label={name}
        error={error}
        hint={
          <>
            {t("settingsForm.rows.hf_token.help")}
            <span className="mt-1 block">
              {secretsError ? (
                <ReadError what={t("readErrors.token")} error={secretsError} onRetry={refetch} />
              ) : set ? (
                <span className="text-good">{t("settings.hfActive", { tail: (secrets?.hf_token ?? "").slice(-4) })}</span>
              ) : (
                t("settingsForm.hfNotSet")
              )}
            </span>
          </>
        }
      >
        {(control) => (
          <div className="flex gap-2">
            <div className="relative min-w-0 flex-1">
              <Input
                {...control}
                mono
                type={show ? "text" : "password"}
                value={token}
                onChange={(e) => setToken(e.target.value)}
                placeholder={set ? t("settings.hfReplace") : "hf_…"}
                className="pr-9"
                autoComplete="off"
                aria-label={name}
              />
              <Tip text={t("tips.generalSection.revealToken")}><button
                type="button"
                onClick={() => setShow((v) => !v)}
                aria-label={show ? t("settings.hideToken") : t("settings.showToken")}
                className="absolute right-2.5 top-1/2 -translate-y-1/2 text-muted transition-colors hover:text-text"
              >
                {show ? <EyeOff size={15} /> : <Eye size={15} />}
              </button></Tip>
            </div>
            {set && <IconButton variant="danger" icon={Trash2} label={t("settings.clearToken")} onClick={() => void clear()} />}
          </div>
        )}
      </SettingRow>
    </div>
  );
}

export default function GeneralSection() {
  const { t } = useI18n();
  const { query, settings } = useSettingsForm();
  const show = (id: string) => rowMatches(rowById(id), query, t, settings);
  const browserRows = ["theme", "language"].filter(show);
  const serverRows = ["hf_token", "retention", "update_check", "self_update"].filter(show);
  const pageRows = ["benchmarking", "playground", "assistant"].filter(show);

  const askRows = settings?.assistant_enabled ? ["assistant_model", "assistant_approval", "assistant_memory"].filter(show) : [];

  return (
    <>
      {browserRows.length > 0 && (
        <SettingsSection first title={t("settingsForm.thisBrowser")} hint={t("settingsForm.thisBrowserHint")}>
          {browserRows.includes("theme") && (
            <SettingRow label={t("settingsForm.rows.theme.name")} hint={t("settingsForm.rows.theme.help")}>
              <ThemePicker name={t("settingsForm.rows.theme.name")} />
            </SettingRow>
          )}
          {browserRows.includes("language") && (
            <SettingRow label={t("settingsForm.rows.language.name")} hint={t("settingsForm.rows.language.help")}>
              {({ id }) => <LanguagePicker id={id} name={t("settingsForm.rows.language.name")} />}
            </SettingRow>
          )}
        </SettingsSection>
      )}
      {serverRows.length > 0 && (
        <SettingsSection first={browserRows.length === 0} title={t("settingsForm.controlPlane")}>
          {serverRows.includes("hf_token") && <HfTokenRow />}
          {serverRows.includes("retention") && <ModelRow id="retention" />}
          {serverRows.includes("update_check") && <ModelRow id="update_check" />}
          {serverRows.includes("self_update") && <ModelRow id="self_update" />}
        </SettingsSection>
      )}
      {(pageRows.length > 0 || askRows.length > 0) && (
        <SettingsSection
          first={browserRows.length + serverRows.length === 0}
          title={t("settingsForm.cards.pages")}
          hint={t("settingsForm.pagesHint")}
        >
          {pageRows.map((id) => (
            <ModelRow key={id} id={id} />
          ))}
          {askRows.map((id) => (id === "assistant_model" ? <AssistantModelRow key={id} /> : <ModelRow key={id} id={id} />))}
        </SettingsSection>
      )}
    </>
  );
}
