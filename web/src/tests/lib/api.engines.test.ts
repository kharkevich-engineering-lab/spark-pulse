import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { fetchEngines, refreshEngines } from "@/lib/api";

const ok = (body: unknown) =>
  Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) } as Response);

describe("engine api", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn());
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  const fetchMock = () => globalThis.fetch as unknown as ReturnType<typeof vi.fn>;

  it("fetchEngines GETs /api/engines", async () => {
    fetchMock().mockReturnValue(ok({ default_engine: "vllm", engines: [] }));
    const data = await fetchEngines();
    expect(data.default_engine).toBe("vllm");
    const [url, init] = fetchMock().mock.calls[0];
    expect(url).toBe("/api/engines");
    expect((init?.method ?? "GET").toUpperCase()).toBe("GET");
  });

  it("refreshEngines POSTs /api/engines/refresh", async () => {
    fetchMock().mockReturnValue(ok({ refreshed: true, engines: 2, indexes: [] }));
    const result = await refreshEngines();
    expect(result.refreshed).toBe(true);
    const [url, init] = fetchMock().mock.calls[0];
    expect(url).toBe("/api/engines/refresh");
    expect(init?.method).toBe("POST");
  });

  it("throws on a non-ok response", async () => {
    fetchMock().mockReturnValue(
      Promise.resolve({
        ok: false,
        status: 404,
        text: () => Promise.resolve("not found"),
      } as Response),
    );
    await expect(fetchEngines()).rejects.toThrow("API 404");
  });
});
