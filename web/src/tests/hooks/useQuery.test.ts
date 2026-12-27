/** useQuery: the three states every page renders from, and the rules that keep
 * a poll from flickering or from overwriting itself.
 *
 * Nearly every page in the app is `const { data, loading, error, refetch } =
 * useQuery(fetchSomething)` on a 10–15s interval, so two of these properties
 * are the ones an operator actually feels: a refresh must not blank the list
 * back to a spinner, and a slow response must not land on top of a newer one.
 *
 * Every fetcher below is a stable reference, because `refetch` is memoised on
 * the fetcher's identity and the effect re-runs whenever it changes — which is
 * what every real call site does by passing an imported function.
 */

import { describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { useQuery } from "@/hooks/useQuery";

/** A promise plus the handles to settle it, so a test can control ordering. */
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe("useQuery", () => {
  it("lets a caller wait for the refetch to land", async () => {
    const d = deferred<string>();
    const fetcher = vi.fn().mockResolvedValueOnce("old").mockReturnValueOnce(d.promise);
    const { result } = renderHook(() => useQuery(fetcher));
    await waitFor(() => expect(result.current.data).toBe("old"));

    let landed = false;
    let done: Promise<void> | undefined;
    act(() => {
      done = result.current.refetch().then(() => {
        landed = true;
      });
    });
    await Promise.resolve();
    expect(landed).toBe(false);

    await act(async () => {
      d.resolve("new");
      await done;
    });
    expect(result.current.data).toBe("new");
  });

  it("says whether the refetch brought fresh data", async () => {
    const fetcher = vi.fn().mockResolvedValueOnce("old").mockRejectedValueOnce(new Error("down"));
    const { result } = renderHook(() => useQuery(fetcher));
    await waitFor(() => expect(result.current.data).toBe("old"));

    let landed: boolean | undefined;
    await act(async () => {
      landed = await result.current.refetch();
    });
    expect(landed).toBe(false);
  });

  it("starts loading with nothing to show", () => {
    const never = () => new Promise<string[]>(() => {});
    const { result } = renderHook(() => useQuery(never));

    expect(result.current.loading).toBe(true);
    expect(result.current.data).toBeNull();
    expect(result.current.error).toBeNull();
  });

  it("hands back what the fetcher resolved and stops loading", async () => {
    const fetcher = async () => ["a", "b"];
    const { result } = renderHook(() => useQuery(fetcher));

    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.data).toEqual(["a", "b"]);
    expect(result.current.error).toBeNull();
  });

  it("surfaces the failure's message rather than the failure object", async () => {
    const fetcher = async () => {
      throw new Error("API 500: internal server error");
    };
    const { result } = renderHook(() => useQuery(fetcher));

    await waitFor(() => expect(result.current.error).toBe("API 500: internal server error"));
    expect(result.current.loading).toBe(false);
    expect(result.current.data).toBeNull();
  });

  it("fetches once on mount, not once per render", async () => {
    const fetcher = vi.fn(async () => "once");
    const { result, rerender } = renderHook(() => useQuery(fetcher));

    await waitFor(() => expect(result.current.data).toBe("once"));
    rerender();
    rerender();

    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it("re-runs the fetcher on refetch", async () => {
    let calls = 0;
    const fetcher = vi.fn(async () => ++calls);
    const { result } = renderHook(() => useQuery(fetcher));

    await waitFor(() => expect(result.current.data).toBe(1));

    await act(async () => {
      void result.current.refetch();
    });

    await waitFor(() => expect(result.current.data).toBe(2));
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  /** The polling property. Once a page has a list, a background refresh must
   *  not swap it for a spinner every ten seconds — the list stays on screen
   *  and is replaced in place. */
  it("does not go back to loading once it has data", async () => {
    const pending = deferred<string[]>();
    const fetcher = vi
      .fn<() => Promise<string[]>>()
      .mockResolvedValueOnce(["a"])
      .mockImplementation(() => pending.promise);
    const { result } = renderHook(() => useQuery(fetcher));

    await waitFor(() => expect(result.current.data).toEqual(["a"]));

    await act(async () => {
      void result.current.refetch();
    });

    expect(result.current.loading).toBe(false);
    expect(result.current.data).toEqual(["a"]);

    await act(async () => {
      pending.resolve(["a", "b"]);
      await pending.promise;
    });
    expect(result.current.data).toEqual(["a", "b"]);
  });

  /** A refetch that overtakes a slow one must win. Otherwise a stop that
   *  finished fast is undone on screen by the list request it raced. */
  it("discards a superseded response that arrives late", async () => {
    const slow = deferred<string[]>();
    const fetcher = vi
      .fn<() => Promise<string[]>>()
      .mockImplementationOnce(() => slow.promise)
      .mockResolvedValue(["fresh"]);
    const { result } = renderHook(() => useQuery(fetcher));

    await act(async () => {
      void result.current.refetch();
    });
    await waitFor(() => expect(result.current.data).toEqual(["fresh"]));

    await act(async () => {
      slow.resolve(["stale"]);
      await slow.promise;
    });

    expect(result.current.data).toEqual(["fresh"]);
  });

  /** Same rule for a failure: the aborted request's rejection is not the
   *  operator's problem, so it must not paint an error over good data. */
  it("does not report an error from a request that was superseded", async () => {
    const slow = deferred<string[]>();
    const fetcher = vi
      .fn<() => Promise<string[]>>()
      .mockImplementationOnce(() => slow.promise)
      .mockResolvedValue(["fresh"]);
    const { result } = renderHook(() => useQuery(fetcher));

    await act(async () => {
      void result.current.refetch();
    });
    await waitFor(() => expect(result.current.data).toEqual(["fresh"]));

    await act(async () => {
      slow.reject(new Error("connection reset"));
      await slow.promise.catch(() => undefined);
    });

    expect(result.current.error).toBeNull();
    expect(result.current.data).toEqual(["fresh"]);
  });

  /** An abort is the app's own doing, not a fault to show an operator. */
  it("stays silent when a fetch rejects with an AbortError", async () => {
    const abort = new Error("aborted");
    abort.name = "AbortError";
    const fetcher = () => Promise.reject(abort);
    const { result } = renderHook(() => useQuery(fetcher));

    await act(async () => {
      await Promise.resolve();
    });

    expect(result.current.error).toBeNull();
  });

  it("clears a previous error when a refetch succeeds", async () => {
    const fetcher = vi
      .fn<() => Promise<string>>()
      .mockRejectedValueOnce(new Error("nope"))
      .mockResolvedValue("ok");
    const { result } = renderHook(() => useQuery(fetcher));

    await waitFor(() => expect(result.current.error).toBe("nope"));

    await act(async () => {
      void result.current.refetch();
    });

    await waitFor(() => expect(result.current.data).toBe("ok"));
    expect(result.current.error).toBeNull();
  });
});

describe("useQuery, one request in flight per fetcher", () => {
  it("makes one request for two hooks reading the same fetcher at once", async () => {
    const d = deferred<string>();
    const fetcher = vi.fn(() => d.promise);
    const a = renderHook(() => useQuery(fetcher));
    const b = renderHook(() => useQuery(fetcher));

    expect(fetcher).toHaveBeenCalledTimes(1);
    await act(async () => d.resolve("nodes"));
    expect(a.result.current.data).toBe("nodes");
    expect(b.result.current.data).toBe("nodes");
  });

  it("hands readers an answer that cannot be sorted in place under the others", async () => {
    const fetcher = vi.fn<() => Promise<{ id: string }[]>>().mockResolvedValue([{ id: "b" }, { id: "a" }]);
    const first = renderHook(() => useQuery(fetcher));
    const second = renderHook(() => useQuery(fetcher));
    await waitFor(() => expect(first.result.current.data).not.toBeNull());
    await waitFor(() => expect(second.result.current.data).not.toBeNull());

    expect(() => first.result.current.data!.sort((x, y) => x.id.localeCompare(y.id))).toThrow();
    // A copy is the way to order it.
    expect([...first.result.current.data!].sort((x, y) => x.id.localeCompare(y.id))[0].id).toBe("a");
    expect(second.result.current.data![0].id).toBe("b");
  });

  it("keeps nothing once the request has settled: the next reader asks again", async () => {
    const fetcher = vi.fn().mockResolvedValueOnce("one").mockResolvedValueOnce("two");
    const a = renderHook(() => useQuery(fetcher));
    await waitFor(() => expect(a.result.current.data).toBe("one"));

    const b = renderHook(() => useQuery(fetcher));
    await waitFor(() => expect(b.result.current.data).toBe("two"));
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it("does not hand a refetch an answer that began before it", async () => {
    const stale = deferred<string>();
    const fetcher = vi.fn().mockReturnValueOnce(stale.promise).mockResolvedValueOnce("after the change");
    const { result } = renderHook(() => useQuery(fetcher));

    await act(async () => void result.current.refetch());
    expect(fetcher).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(result.current.data).toBe("after the change"));
    await act(async () => stale.resolve("before the change"));
    expect(result.current.data).toBe("after the change");
  });

  it("cancels the request only when every reader has left", async () => {
    let signal: AbortSignal | undefined;
    const fetcher = vi.fn((s?: AbortSignal) => {
      signal = s;
      return new Promise<string>(() => {});
    });
    const a = renderHook(() => useQuery(fetcher));
    const b = renderHook(() => useQuery(fetcher));

    a.unmount();
    expect(signal?.aborted).toBe(false);
    b.unmount();
    expect(signal?.aborted).toBe(true);

    // A cancelled request is not joined by the next reader.
    renderHook(() => useQuery(fetcher));
    expect(fetcher).toHaveBeenCalledTimes(2);
  });
});
