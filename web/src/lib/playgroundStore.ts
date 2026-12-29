/** What the Playground keeps, and the requests it has under way.
 *
 * A panel's state lives here and not in the panel, by run and by name, so it
 * is there when the page is left for another and come back to. It is written
 * to this browser's IndexedDB as well, so it is there after a reload or
 * another day: a history that stays on this computer and that the server never
 * sees. Clearing it is one button on the page (`clearKept`).
 *
 * A request does not end when its panel goes: it belongs to the run, finishes
 * in the background, and writes its answer here. `stop` ends a run's requests.
 */

/** What is written and read back; IndexedDB in a browser, a Map in a test. */
export interface KeptDisk {
  all(): Promise<{ key: string; value: unknown; at: number; bytes: number }[]>;
  put(key: string, value: unknown, at: number, bytes: number): Promise<void>;
  remove(keys: string[]): Promise<void>;
  clear(): Promise<void>;
}

/** One value is not kept past this: it stays in the page and can be saved by hand. */
export const MAX_VALUE_BYTES = 64 * 1024 * 1024;
/** All of it together; past this the values untouched longest go first. */
export const MAX_KEPT_BYTES = 256 * 1024 * 1024;
/** A feed of earlier results trims itself to this, to stay one value that is kept. */
export const MAX_FEED_BYTES = 48 * 1024 * 1024;
/** Names never written: what is true only while a request runs. */
const LIVE_ONLY = new Set(["busy"]);
const WRITE_DELAY_MS = 300;

type Listener = () => void;

const values = new Map<string, unknown>();
const stamps = new Map<string, { at: number; bytes: number }>();
const watchers = new Map<string, Set<Listener>>();
const everything = new Set<Listener>();
const calls = new Map<string, Set<AbortController>>();
const pending = new Map<string, ReturnType<typeof setTimeout>>();
let disk: KeptDisk | null = null;
let restored: Promise<void> | null = null;

const keyOf = (run: string, name: string) => `${run}\u0000${name}`;

/** Roughly what a value weighs: strings and blobs are nearly all of it. */
export function weigh(value: unknown): number {
  if (typeof value === "string") return value.length * 2;
  if (value instanceof Blob) return value.size;
  if (Array.isArray(value)) return value.reduce((sum: number, v) => sum + weigh(v), 16);
  if (value && typeof value === "object") return Object.values(value).reduce((sum: number, v) => sum + weigh(v), 16);
  return 8;
}

function tell(key: string) {
  watchers.get(key)?.forEach((fn) => fn());
  everything.forEach((fn) => fn());
}

export function readKept<T>(run: string, name: string, initial: T): T {
  const key = keyOf(run, name);
  return values.has(key) ? (values.get(key) as T) : initial;
}

export function writeKept<T>(run: string, name: string, next: T | ((was: T) => T), initial: T): void {
  const key = keyOf(run, name);
  const was = values.has(key) ? (values.get(key) as T) : initial;
  const value = typeof next === "function" ? (next as (was: T) => T)(was) : next;
  if (Object.is(value, was) && values.has(key)) return;
  values.set(key, value);
  tell(key);
  if (!LIVE_ONLY.has(name)) later(key);
}

export function watchKept(run: string, name: string, fn: Listener): () => void {
  const key = keyOf(run, name);
  let set = watchers.get(key);
  if (!set) watchers.set(key, (set = new Set()));
  set.add(fn);
  return () => void set.delete(fn);
}

/** Anything at all changed: for the line that says how much is kept. */
export function watchAll(fn: Listener): () => void {
  everything.add(fn);
  return () => void everything.delete(fn);
}

export const keptBytes = (): number => [...stamps.values()].reduce((sum, s) => sum + s.bytes, 0);

// ── Writing ──────────────────────────────────────────────────────────────────

function later(key: string) {
  if (!disk) return;
  clearTimeout(pending.get(key));
  pending.set(
    key,
    setTimeout(() => {
      pending.delete(key);
      void write(key);
    }, WRITE_DELAY_MS),
  );
}

async function write(key: string) {
  if (!disk || !values.has(key)) return;
  const value = values.get(key);
  const bytes = weigh(value);
  try {
    if (bytes > MAX_VALUE_BYTES) {
      // Too large to keep: it stays in the page, and an older copy must not come back in its place.
      stamps.delete(key);
      await disk.remove([key]);
    } else {
      stamps.set(key, { at: Date.now(), bytes });
      await disk.put(key, value, Date.now(), bytes);
      await trim();
    }
  } catch {
    // A value the browser cannot store (a full disk, a private window): it is
    // still in the page, which is all the page promises without a history.
    stamps.delete(key);
  }
  everything.forEach((fn) => fn());
}

/** Past the total, what was touched longest ago goes: from the disk only. */
async function trim() {
  if (!disk || keptBytes() <= MAX_KEPT_BYTES) return;
  const oldest = [...stamps.entries()].sort((a, b) => a[1].at - b[1].at);
  const gone: string[] = [];
  let total = keptBytes();
  for (const [key, stamp] of oldest) {
    if (total <= MAX_KEPT_BYTES) break;
    total -= stamp.bytes;
    stamps.delete(key);
    gone.push(key);
  }
  await disk.remove(gone);
}

/** Read back what an earlier visit kept. Asked for once; safe to ask again. */
export function restoreKept(from: KeptDisk | null = browserDisk()): Promise<void> {
  if (restored) return restored;
  disk = from;
  restored = (async () => {
    if (!disk) return;
    try {
      for (const record of await disk.all()) {
        stamps.set(record.key, { at: record.at, bytes: record.bytes });
        // What the page has set since it opened is newer than what was kept.
        if (!values.has(record.key)) {
          values.set(record.key, record.value);
          tell(record.key);
        }
      }
    } catch {
      disk = null;
    }
  })();
  return restored;
}

/** Forget everything: every run's state, in the page and in the browser.
 *  Requests under way are ended first, or their answers would come back. */
export async function clearKept(): Promise<void> {
  [...calls.keys()].forEach((run) => stopCalls(run, CLEARED));
  pending.forEach((timer) => clearTimeout(timer));
  pending.clear();
  const keys = [...values.keys()];
  values.clear();
  stamps.clear();
  keys.forEach(tell);
  everything.forEach((fn) => fn());
  try {
    await disk?.clear();
  } catch {
    // Nothing more to do: the page has forgotten.
  }
}

// ── Requests under way ───────────────────────────────────────────────────────

/** A request of this run. It is not ended by its panel going, only by `stopCalls`. */
export function beginCall(run: string): AbortController {
  const controller = new AbortController();
  let set = calls.get(run);
  if (!set) calls.set(run, (set = new Set()));
  set.add(controller);
  everything.forEach((fn) => fn());
  return controller;
}

export function endCall(run: string, controller: AbortController): void {
  const set = calls.get(run);
  if (!set?.delete(controller)) return;
  if (set.size === 0) calls.delete(run);
  everything.forEach((fn) => fn());
}

/** Why a call was ended when what it had drawn so far was thrown away too. */
export const CLEARED = "cleared";

export function stopCalls(run: string, reason?: string): void {
  const set = calls.get(run);
  if (!set) return;
  calls.delete(run);
  // No reason is a plain abort (an AbortError to the caller), which is Stop.
  set.forEach((c) => (reason ? c.abort(reason) : c.abort()));
  everything.forEach((fn) => fn());
}

export const runningCalls = (): number => [...calls.values()].reduce((sum, set) => sum + set.size, 0);

/** Add to a feed of earlier results, newest first, within what one kept value may weigh. */
export function addToFeed<T>(feed: T[], item: T, most = 24): T[] {
  const next = [item, ...feed].slice(0, most);
  while (next.length > 1 && weigh(next) > MAX_FEED_BYTES) next.pop();
  return next;
}

// ── The browser's own store ──────────────────────────────────────────────────

const DB = "spark-pulse-playground";
const STORE = "kept";

function browserDisk(): KeptDisk | null {
  if (typeof indexedDB === "undefined") return null;
  let opened: Promise<IDBDatabase> | null = null;
  const open = () =>
    (opened ??= new Promise<IDBDatabase>((resolve, reject) => {
      const request = indexedDB.open(DB, 1);
      request.onupgradeneeded = () => request.result.createObjectStore(STORE, { keyPath: "key" });
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error ?? new Error("indexedDB"));
    }));
  const run = async <T>(mode: IDBTransactionMode, work: (store: IDBObjectStore) => IDBRequest<T> | void): Promise<T | undefined> => {
    const db = await open();
    return new Promise<T | undefined>((resolve, reject) => {
      const tx = db.transaction(STORE, mode);
      const request = work(tx.objectStore(STORE));
      tx.oncomplete = () => resolve(request ? request.result : undefined);
      tx.onerror = tx.onabort = () => reject(tx.error ?? new Error("indexedDB"));
    });
  };
  return {
    all: async () => (await run<{ key: string; value: unknown; at: number; bytes: number }[]>("readonly", (s) => s.getAll())) ?? [],
    put: async (key, value, at, bytes) => void (await run("readwrite", (s) => s.put({ key, value, at, bytes }))),
    remove: async (keys) => void (await run("readwrite", (s) => keys.forEach((k) => s.delete(k)))),
    clear: async () => void (await run("readwrite", (s) => s.clear())),
  };
}

/** For tests: an empty store that has asked for nothing. */
export function forgetForTests(): void {
  pending.forEach((timer) => clearTimeout(timer));
  pending.clear();
  values.clear();
  stamps.clear();
  calls.clear();
  disk = null;
  restored = null;
}
