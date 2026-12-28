/** Translation, the same shape kharkevich.com uses.
 *
 * Nested JSON per language, addressed by dotted key, with the choice kept in
 * `localStorage`. What differs is only what has to: that site substitutes at
 * build time and ships one HTML file per language, which a single-page app
 * cannot do — the language has to be switchable without a reload, so the
 * dictionaries are bundled and selection happens at runtime.
 *
 * **A missing key renders its own key, and says so once in the console.**
 * Not the English fallback: a French page silently showing English reads as a
 * translation someone chose, and nothing ever reports it. `nav.recipes`
 * appearing on screen is unmistakable, and it is the string a developer greps
 * for.
 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import en from "@/i18n/en.json";
import { Spinner } from "@/ui/Spinner";

/** The languages this build carries. */
export const LANGUAGES = [
  { id: "en", label: "English", endonym: "English" },
  { id: "fr", label: "French", endonym: "Français" },
] as const;

export type Language = (typeof LANGUAGES)[number]["id"];

/** The dictionaries in memory. English is always one: it is the language a
 *  component outside a provider speaks, and what the build starts from. Every
 *  other language is a chunk of its own, fetched when somebody chooses it, so
 *  a visitor reading English never downloads French. */
const DICTIONARIES: Partial<Record<Language, unknown>> = { en };

/** Exported so a test can hold or fail a load; nothing else touches it. */
export const LOADERS: Record<Exclude<Language, "en">, () => Promise<{ default: unknown }>> = {
  fr: () => import("@/i18n/fr.json"),
};

/** Fetch a language's dictionary if it is not held yet. */
export async function loadLanguage(language: Language): Promise<void> {
  if (DICTIONARIES[language]) return;
  if (language === "en") return;
  DICTIONARIES[language] = (await LOADERS[language]()).default;
}

/** How long a stored language may keep the page back before English is shown
 *  instead: a chunk that does not arrive must not be a blank screen. */
export const LOAD_TIMEOUT_MS = 5000;

const STORAGE_KEY = "spark-pulse-lang";

/** Values a translation may interpolate. */
export type Vars = Record<string, string | number>;

function isLanguage(value: unknown): value is Language {
  return LANGUAGES.some((l) => l.id === value);
}

/** The stored choice, else the browser's, else English.
 *
 * The browser's own preference is consulted before falling back, because an
 * operator whose machine is set to French should not have to find a setting to
 * be addressed in it.
 */
export function detectLanguage(): Language {
  try {
    const stored = localStorage.getItem(STORAGE_KEY);
    if (isLanguage(stored)) return stored;
  } catch {
    // A private window, or site data turned off.
  }
  const preferred = typeof navigator === "undefined" ? [] : (navigator.languages ?? []);
  for (const tag of preferred) {
    const base = tag.split("-")[0];
    if (isLanguage(base)) return base;
  }
  return "en";
}

const warned = new Set<string>();

/** Walk a dotted key into a dictionary. */
function lookup(dictionary: unknown, key: string): string | undefined {
  let node: unknown = dictionary;
  for (const part of key.split(".")) {
    if (node === null || typeof node !== "object") return undefined;
    node = (node as Record<string, unknown>)[part];
  }
  return typeof node === "string" ? node : undefined;
}

/** Substitute `{name}` placeholders. A missing variable is left visible. */
function interpolate(template: string, vars?: Vars): string {
  if (!vars) return template;
  return template.replace(/\{(\w+)\}/g, (whole, name: string) =>
    name in vars ? String(vars[name]) : whole,
  );
}

export function translate(language: Language, key: string, vars?: Vars): string {
  const value = lookup(DICTIONARIES[language], key);
  if (value === undefined) {
    const id = `${language}:${key}`;
    if (!warned.has(id)) {
      warned.add(id);
      // Reported once per key: a translation gap is a bug to fix, not a
      // condition to live with, and a per-render log would bury it.
      console.warn(`[i18n] no ${language} translation for "${key}"`);
    }
    return key;
  }
  return interpolate(value, vars);
}

/** Pick the plural form for `count` and translate it.
 *
 * `key.one` when there is exactly one, `key.other` otherwise, with `{count}`
 * available to both. English and French agree on this split, which is why two
 * forms are enough for the languages this build carries — a language with more
 * (Polish, Russian, Arabic) would need its own rule here rather than another
 * key, and that is a deliberate thing to notice when one is added.
 */
export function translatePlural(
  language: Language,
  key: string,
  count: number,
  vars?: Vars,
): string {
  return translate(language, `${key}.${count === 1 ? "one" : "other"}`, { count, ...vars });
}

export interface I18nValue {
  language: Language;
  /** Resolves `false` when the language could not be loaded and nothing
   *  changed, so the caller can say so. Of two quick choices only the latest
   *  applies; the earlier one resolves `true` without doing anything. */
  setLanguage: (next: Language) => Promise<boolean>;
  t: (key: string, vars?: Vars) => string;
  /** `t`, for a string whose wording depends on how many there are. */
  plural: (key: string, count: number, vars?: Vars) => string;
}

/** What a function outside a component needs to speak the operator's language.
 *
 * A helper that returns a sentence — the deploy preview's occupancy line, the
 * pre-flight's cost — has no hooks to call, so the caller hands it the pair.
 * Required rather than defaulted to English: a helper that quietly falls back
 * is how a French page comes to show an English sentence nobody reports.
 */
export type Translator = Pick<I18nValue, "t" | "plural">;

const I18nContext = createContext<I18nValue | null>(null);

export function I18nProvider({ children }: { children: ReactNode }) {
  const [language, setLanguageState] = useState<Language>(detectLanguage);
  // A stored language that is not English has to arrive before anything is
  // drawn: a page rendered without it would show its keys.
  const [ready, setReady] = useState(() => DICTIONARIES[language] !== undefined);
  useEffect(() => {
    if (ready) return;
    let alive = true;
    // Without its dictionary the choice cannot be honoured, now or in time:
    // English is shown, and the stored choice is kept for the next visit.
    const fallBack = () => {
      if (!alive) return;
      setLanguageState("en");
      setReady(true);
    };
    const timer = setTimeout(fallBack, LOAD_TIMEOUT_MS);
    loadLanguage(language).then(() => {
      if (!alive) return;
      clearTimeout(timer);
      setReady(true);
    }, () => {
      clearTimeout(timer);
      fallBack();
    });
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [language, ready]);

  useEffect(() => {
    // The document says which language it is in — screen readers announce it,
    // and the browser's own translation offer stops fighting the page.
    document.documentElement.lang = language;
  }, [language]);

  /** The latest choice made. A load that finishes after a newer choice was
   *  made is dropped: French, asked for first and fetched slowly, must not
   *  overwrite the English chosen after it. */
  const latestChoice = useRef(0);
  const setLanguage = useCallback(async (next: Language): Promise<boolean> => {
    const mine = ++latestChoice.current;
    try {
      // The page stays as it is until the new dictionary is in, so choosing
      // French never shows a frame of keys.
      await loadLanguage(next);
    } catch {
      return mine !== latestChoice.current;
    }
    if (mine !== latestChoice.current) return true;
    setLanguageState(next);
    try {
      localStorage.setItem(STORAGE_KEY, next);
    } catch {
      // Not worth reporting: the choice still applies to this session.
    }
    return true;
  }, []);

  const t = useCallback((key: string, vars?: Vars) => translate(language, key, vars), [language]);
  const plural = useCallback(
    (key: string, count: number, vars?: Vars) => translatePlural(language, key, count, vars),
    [language],
  );

  const value = useMemo(
    () => ({ language, setLanguage, t, plural }),
    [language, setLanguage, t, plural],
  );

  return (
    <I18nContext.Provider value={value}>
      {ready ? (
        children
      ) : (
        // The Spinner module alone, not `@/ui`: the barrel reads this dictionary.
        <div className="flex min-h-screen items-center justify-center text-muted">
          <Spinner size="lg" label="Loading" />
        </div>
      )}
    </I18nContext.Provider>
  );
}

/** What a component gets outside a provider, one rendered in isolation by a
 *  test, say. Translating in English beats throwing: a missing provider must
 *  not be the reason a page fails to render. One value, not one per call: an
 *  effect that depends on `t` would otherwise run again on every render. */
const OUTSIDE: I18nValue = {
  language: "en",
  setLanguage: async () => true,
  t: (key, vars) => translate("en", key, vars),
  plural: (key, count, vars) => translatePlural("en", key, count, vars),
};

/** The translator, the current language, and the way to change it. */
export function useI18n(): I18nValue {
  const value = useContext(I18nContext);
  if (value) return value;
  return OUTSIDE;
}

/** Shorthand for the common case: `const t = useT()`. */
export function useT(): (key: string, vars?: Vars) => string {
  return useI18n().t;
}
