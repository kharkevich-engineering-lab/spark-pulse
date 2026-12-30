/** What the Playground keeps: in the page, on a disk, and the calls under way. */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  CLEARED,
  MAX_FEED_BYTES,
  MAX_KEPT_BYTES,
  MAX_VALUE_BYTES,
  addToFeed,
  beginCall,
  clearKept,
  endCall,
  forgetForTests,
  keptBytes,
  readKept,
  restoreKept,
  runningCalls,
  stopCalls,
  watchAll,
  watchKept,
  weigh,
  writeKept,
  type KeptDisk,
} from "@/lib/playgroundStore";

type Record = { key: string; value: unknown; at: number; bytes: number };

/** A disk that is a Map, and can be told to fail. */
function disk(start: Record[] = []) {
  const held = new Map(start.map((r) => [r.key, r]));
  const it: KeptDisk & { held: Map<string, Record>; broken: boolean } = {
    held,
    broken: false,
    all: async () => {
      if (it.broken) throw new Error("no disk");
      return [...held.values()];
    },
    put: async (key, value, at, bytes) => {
      if (it.broken) throw new Error("full");
      held.set(key, { key, value, at, bytes });
    },
    remove: async (keys) => keys.forEach((k) => held.delete(k)),
    clear: async () => {
      if (it.broken) throw new Error("no disk");
      held.clear();
    },
  };
  return it;
}

const key = (run: string, name: string) => `${run}\u0000${name}`;
const settle = () => vi.advanceTimersByTimeAsync(400);

beforeEach(() => {
  forgetForTests();
  vi.useFakeTimers();
});
afterEach(() => vi.useRealTimers());

describe("a value", () => {
  it("is the initial one until written, by run and by name, and tells who watches", () => {
    const seen = vi.fn();
    const stop = watchKept("r1", "prompt", seen);
    expect(readKept("r1", "prompt", "")).toBe("");
    writeKept("r1", "prompt", "a dog", "");
    writeKept("r1", "prompt", (was: string) => `${was}!`, "");
    expect(readKept("r1", "prompt", "")).toBe("a dog!");
    expect(readKept("r2", "prompt", "none")).toBe("none");
    expect(seen).toHaveBeenCalledTimes(2);
    // The same value again is no change.
    writeKept("r1", "prompt", "a dog!", "");
    expect(seen).toHaveBeenCalledTimes(2);
    stop();
    writeKept("r1", "prompt", "x", "");
    expect(seen).toHaveBeenCalledTimes(2);
  });

  it("weighs strings, blobs and what holds them", () => {
    expect(weigh("abcd")).toBe(8);
    expect(weigh(new Blob(["12345"]))).toBe(5);
    expect(weigh({ a: "ab", b: [1, "c"] })).toBe(16 + 4 + 16 + 8 + 2);
    expect(weigh(null)).toBe(8);
  });
});

describe("the disk", () => {
  it("gets a value a moment after it is written, once for a burst, and never what is only live", async () => {
    const d = disk();
    await restoreKept(d);
    writeKept("r1", "prompt", "a", "");
    writeKept("r1", "prompt", "ab", "");
    writeKept("r1", "busy", true, false);
    expect(d.held.size).toBe(0);
    await settle();
    expect([...d.held.keys()]).toEqual([key("r1", "prompt")]);
    expect(d.held.get(key("r1", "prompt"))?.value).toBe("ab");
    expect(keptBytes()).toBe(4);
  });

  it("gives back what an earlier visit kept, but not over what the page has set since", async () => {
    const d = disk([
      { key: key("r1", "prompt"), value: "kept", at: 1, bytes: 8 },
      { key: key("r1", "size"), value: "1024x1024", at: 1, bytes: 18 },
    ]);
    writeKept("r1", "prompt", "typed just now", "");
    const seen = vi.fn();
    watchKept("r1", "size", seen);
    await restoreKept(d);
    expect(readKept("r1", "prompt", "")).toBe("typed just now");
    expect(readKept("r1", "size", "")).toBe("1024x1024");
    expect(seen).toHaveBeenCalled();
    // Asked again, it is the same reading and not a second one.
    expect(restoreKept(disk())).toBe(restoreKept(d));
  });

  it("does not keep one value past its limit, and drops an older copy of it", async () => {
    const d = disk([{ key: key("r1", "answer"), value: "old", at: 1, bytes: 6 }]);
    await restoreKept(d);
    writeKept("r1", "answer", new Blob([new Uint8Array(8)]), null as Blob | null);
    await settle();
    expect(d.held.has(key("r1", "answer"))).toBe(true);
    const huge = { size: MAX_VALUE_BYTES + 1 } as Blob;
    Object.setPrototypeOf(huge, Blob.prototype);
    writeKept("r1", "answer", huge, null as Blob | null);
    await settle();
    expect(d.held.has(key("r1", "answer"))).toBe(false);
    // It is still in the page: only the history does not have it.
    expect(readKept("r1", "answer", null)).toBe(huge);
  });

  it("past the total, lets go of what was touched longest ago", async () => {
    const big = Math.floor(MAX_KEPT_BYTES / 2);
    const d = disk([
      { key: key("old", "answer"), value: "o", at: 1, bytes: big },
      { key: key("mid", "answer"), value: "m", at: 2, bytes: big },
    ]);
    await restoreKept(d);
    writeKept("new", "prompt", "abcd", "");
    await settle();
    expect([...d.held.keys()].sort()).toEqual([key("mid", "answer"), key("new", "prompt")].sort());
    expect(keptBytes()).toBeLessThanOrEqual(MAX_KEPT_BYTES);
  });

  it("is done without when it fails: the page keeps what it has", async () => {
    const d = disk();
    await restoreKept(d);
    d.broken = true;
    writeKept("r1", "prompt", "a", "");
    await settle();
    expect(readKept("r1", "prompt", "")).toBe("a");
    expect(keptBytes()).toBe(0);
    await expect(clearKept()).resolves.toBeUndefined();

    forgetForTests();
    const unreadable = disk();
    unreadable.broken = true;
    await restoreKept(unreadable);
    writeKept("r1", "prompt", "b", "");
    await settle();
    expect(unreadable.held.size).toBe(0);
  });

  it("is not needed at all: with none, a value lives in the page", async () => {
    await restoreKept(null);
    writeKept("r1", "prompt", "a", "");
    await settle();
    expect(readKept("r1", "prompt", "")).toBe("a");
  });
});

describe("clearing", () => {
  it("forgets every run in the page and on the disk, and ends what is under way", async () => {
    const d = disk();
    await restoreKept(d);
    writeKept("r1", "prompt", "a", "");
    writeKept("r2", "prompt", "b", "");
    await settle();
    writeKept("r2", "prompt", "not yet written", "");
    const call = beginCall("r1");
    const seen = vi.fn();
    watchKept("r1", "prompt", seen);
    const all = vi.fn();
    const stop = watchAll(all);
    await clearKept();
    await settle();
    expect(readKept("r1", "prompt", "")).toBe("");
    expect(readKept("r2", "prompt", "")).toBe("");
    expect(d.held.size).toBe(0);
    expect(keptBytes()).toBe(0);
    expect(call.signal.aborted).toBe(true);
    expect(call.signal.reason).toBe(CLEARED);
    expect(seen).toHaveBeenCalled();
    expect(all).toHaveBeenCalled();
    stop();
  });
});

describe("calls", () => {
  it("belong to a run, are counted, and end by being done or stopped", () => {
    const all = vi.fn();
    const stop = watchAll(all);
    const a = beginCall("r1");
    const b = beginCall("r1");
    const c = beginCall("r2");
    expect(runningCalls()).toBe(3);
    endCall("r1", a);
    endCall("r1", a);
    expect(runningCalls()).toBe(2);
    stopCalls("r1");
    expect(b.signal.aborted).toBe(true);
    expect(b.signal.reason).not.toBe(CLEARED);
    expect(c.signal.aborted).toBe(false);
    // Stopped already: being done afterwards changes nothing, nor does stopping nothing.
    endCall("r1", b);
    stopCalls("r1");
    endCall("r2", c);
    expect(runningCalls()).toBe(0);
    expect(all).toHaveBeenCalled();
    stop();
  });
});

describe("a feed", () => {
  it("puts the newest first, holds so many, and trims itself to what one value may weigh", () => {
    expect(addToFeed([1, 2], 3, 2)).toEqual([3, 1]);
    const heavy = "x".repeat(Math.floor(MAX_FEED_BYTES / 4));
    const feed = addToFeed([heavy, heavy, heavy], heavy);
    expect(weigh(feed)).toBeLessThanOrEqual(MAX_FEED_BYTES);
    // One that is too heavy by itself is still shown: it is the one just made.
    expect(addToFeed([], "y".repeat(MAX_FEED_BYTES))).toHaveLength(1);
  });
});
