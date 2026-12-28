/** General: what is yours and what is the control plane's, kept apart.
 *
 * The theme and the language live in this browser and nothing here is sent
 * anywhere, so they sit under a heading that says so instead of among the
 * server's settings. The Hugging Face token is a secret and is saved on its
 * own: it is never part of the form, never returned whole, and a save of the
 * form does not touch it.
 */

import { useEffect, useRef, useState } from "react";
import { Check, Eye, EyeOff, KeyRound, Moon, Sun, Trash2 } from "lucide-react";
import { deleteSecret, fetchSecrets, saveSecrets } from "@/lib/api";
import { useQuery } from "@/hooks/useQuery";
import ReadError from "@/components/ReadError";
import { SunMoonIcon } from "@/components/BrandIcons";
import SettingsSection, { SettingRow } from "@/components/SettingsSection";
import { LANGUAGES, useI18n } from "@/lib/i18n";
import { type ThemeMode, getTheme, setTheme } from "@/lib/theme";
import { Button, ErrorLine, IconButton, Input } from "@/ui";
import ModelRow from "./ModelRow";
import { rowMatches, useSettingsForm } from "./form";
import { rowById, rowsOf } from "@/lib/settingsModel";

/** The colour theme, as three explicit choices rather than a cycler. "System"
 *  follows the operating system, which is why it wears the half-sun mark. */
const THEMES: ThemeMode[] = ["system", "light", "dark"];

function ThemePicker({ name }: { name: string }) {
  const { t } = useI18n();
  const [mode, setMode] = useState<ThemeMode>(getTheme);
  return (
    <div role="group" aria-label={name} className="grid grid-cols-3 gap-2">
      {THEMES.map((id) => {
        const active = mode === id;
        return (
          <button
            key={id}
            type="button"
            aria-pressed={active}
            title={t(`settingsForm.theme.${id}Hint`)}
            onClick={() => {
              setMode(id);
              setTheme(id);
            }}
            className={`flex items-center justify-center gap-2 rounded-sm border px-2 py-2.5 text-[13.5px] font-medium transition-colors duration-200 ${
              active ? "border-line-strong bg-blue/10 text-text" : "border-line text-muted hover:border-line-strong hover:text-text"
            }`}
          >
            {id === "system" ? <SunMoonIcon size={16} /> : id === "light" ? <Sun size={16} /> : <Moon size={16} />}
            {t(`settingsForm.theme.${id}`)}
          </button>
        );
      })}
    </div>
  );
}

/** Each language in its own name: somebody looking for French looks for "Français". */
function LanguagePicker({ name }: { name: string }) {
  const { language, setLanguage, t } = useI18n();
  const [failed, setFailed] = useState(false);
  return (
    <>
      <div role="group" aria-label={name} className="grid grid-cols-2 gap-2">
        {LANGUAGES.map(({ id, endonym }) => (
          <button
            key={id}
            type="button"
            lang={id}
            aria-pressed={language === id}
            onClick={() => void setLanguage(id).then((ok) => setFailed(!ok))}
            className={`rounded-sm border px-2 py-2.5 text-[13.5px] font-medium transition-colors duration-200 ${
              language === id ? "border-line-strong bg-blue/10 text-text" : "border-line text-muted hover:border-line-strong hover:text-text"
            }`}
          >
            {endonym}
          </button>
        ))}
      </div>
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
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const set = Boolean(secrets?.hf_token);
  const name = t("settingsForm.rows.hf_token.name");

  const save = async () => {
    setSaving(true);
    setSaved(false);
    setError(null);
    try {
      await saveSecrets({ hf_token: token });
      setToken("");
      setSaved(true);
      setTimeout(() => setSaved(false), 3000);
      void refetch();
    } catch (e) {
      setError(e instanceof Error ? e.message : t("settings.tokenSaveFailed"));
    } finally {
      setSaving(false);
    }
  };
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
              <button
                type="button"
                onClick={() => setShow((v) => !v)}
                aria-label={show ? t("settings.hideToken") : t("settings.showToken")}
                className="absolute right-2.5 top-1/2 -translate-y-1/2 text-muted transition-colors hover:text-text"
              >
                {show ? <EyeOff size={15} /> : <Eye size={15} />}
              </button>
            </div>
            <Button size="sm" variant="primary" icon={saved ? Check : KeyRound} loading={saving} disabled={!token.trim()} onClick={() => void save()}>
              {saved ? t("common.saved") : t("common.save")}
            </Button>
            {set && <IconButton size="sm" variant="danger" icon={Trash2} label={t("settings.clearToken")} onClick={() => void clear()} />}
          </div>
        )}
      </SettingRow>
    </div>
  );
}

export default function GeneralSection() {
  const { t } = useI18n();
  const { query } = useSettingsForm();
  const show = (id: string) => rowMatches(rowById(id), query, t);
  const browserRows = ["theme", "language"].filter(show);
  const serverRows = rowsOf("general", false).filter((r) => r.id !== "theme" && r.id !== "language" && show(r.id));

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
              <LanguagePicker name={t("settingsForm.rows.language.name")} />
            </SettingRow>
          )}
        </SettingsSection>
      )}
      {serverRows.length > 0 && (
        <SettingsSection first={browserRows.length === 0} title={t("settingsForm.controlPlane")}>
          {serverRows.some((r) => r.id === "hf_token") && <HfTokenRow />}
          {serverRows
            .filter((r) => r.id !== "hf_token")
            .map((r) => (
              <ModelRow key={r.id} id={r.id} />
            ))}
        </SettingsSection>
      )}
    </>
  );
}
