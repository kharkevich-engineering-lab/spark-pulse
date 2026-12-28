/** The kinds a recipe, a run or a model serves: their names and their order. */

export const SERVES_LABEL: Record<string, string> = {
  chat: "serves.chat",
  embedding: "serves.embedding",
  image: "serves.image",
  video: "serves.video",
  speech: "serves.speech",
  transcription: "serves.transcription",
  music: "serves.music",
  decision: "serves.decision",
  unknown: "serves.unknown",
};

/** The order a kind filter lists them in; one this build does not know comes
 *  after these, by name, and the unknown last. */
const KIND_ORDER = ["chat", "embedding", "decision", "image", "video", "speech", "transcription", "music"];

export function kindLabel(kind: string, t: (key: string) => string): string {
  return SERVES_LABEL[kind] ? t(SERVES_LABEL[kind]) : kind;
}

/** How many there are of each kind, in the filter's order. The chosen one stays
 *  listed even when a refresh empties it. */
export function countKinds(kinds: string[], chosen: string): [string, number][] {
  const counts = new Map<string, number>();
  for (const k of kinds) counts.set(k, (counts.get(k) ?? 0) + 1);
  if (chosen !== "all" && !counts.has(chosen)) counts.set(chosen, 0);
  const rank = (k: string) =>
    k === "unknown" ? KIND_ORDER.length + 1 : KIND_ORDER.includes(k) ? KIND_ORDER.indexOf(k) : KIND_ORDER.length;
  return [...counts].sort(([a], [b]) => rank(a) - rank(b) || a.localeCompare(b));
}
