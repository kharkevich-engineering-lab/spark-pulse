/** A doctor check in words: its id is what the code and the docs call it. */

import type { Translator } from "@/lib/i18n";

/** `docker-socket` → "Docker access". A check this build has no words for (a
 *  newer control plane's) keeps its id. */
export function checkName(t: Translator["t"], id: string): string {
  const slug = id.replace(/-/g, "_");
  const name = t(`nodes.doctor.checks.${slug}`);
  return name === `nodes.doctor.checks.${slug}` ? id : name;
}
