import { type ClassValue, clsx } from "clsx";

export function cn(...inputs: ClassValue[]) {
  return clsx(inputs);
}

export function formatSize(bytes: number): string {
  if (bytes === 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const i = Math.floor(Math.log(bytes) / Math.log(1024));
  return `${(bytes / Math.pow(1024, i)).toFixed(1)} ${units[i]}`;
}

export function formatDuration(seconds: number): string {
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  return `${h}h ${m}m`;
}

/** Whether a recipe or a run serves chat — the default, and what absence means.
 *
 * A record written before `serves` existed carries nothing and was started as
 * chat, since nothing else could be. */
export function servesChat(serves?: string | null): boolean {
  return !serves || serves === "chat";
}

/** What a benchmark of a run that serves `serves` measures, or null when
 * nothing measures it.
 *
 * A chat run is driven by llama-benchy; a run that serves pictures or clips is
 * timed over its own API (seconds for one), and one that serves embeddings by
 * batches of texts (texts a second), one that serves speech by spoken phrases
 * and one that transcribes by a packaged recording (seconds of work a second
 * of audio), and one that makes music by songs (seconds of work a second of
 * track), and one that decides by packaged typed questions (accuracy,
 * calibration, seconds a question). A kind this build does not know has no driver, and the Benchmark
 * action is not offered for it. The server holds the same rule
 * (`benchmarking.DRIVERS`); a kind added there is added here. */
export type BenchmarkKind =
  | "chat"
  | "image"
  | "video"
  | "embedding"
  | "speech"
  | "transcription"
  | "music"
  | "decision";
const MEASURED: readonly string[] = ["image", "video", "embedding", "speech", "transcription", "music", "decision"];
export function benchmarkKind(serves?: string | null): BenchmarkKind | null {
  if (servesChat(serves)) return "chat";
  return MEASURED.includes(serves as string) ? (serves as BenchmarkKind) : null;
}

/** `text` as a regular expression that matches exactly that text: every
 *  character with a meaning in a pattern is escaped, backslash included. */
export function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}
