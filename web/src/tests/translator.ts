import { loadLanguage, translate, translatePlural, type Language, type Translator } from "@/lib/i18n";

/** A `Translator` bound to one language, for tests of helpers that take one. */
export function translatorFor(language: Language): Translator {
  return {
    t: (key, vars) => translate(language, key, vars),
    plural: (key, count, vars) => translatePlural(language, key, count, vars),
  };
}

// French is fetched on demand; a test that asks for it by name has it by the
// time it runs.
await loadLanguage("fr");
