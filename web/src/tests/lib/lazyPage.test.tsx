/** A page chunk that is gone after an upgrade: one reload, then the error. */

import { Suspense } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { ErrorBoundary } from "@/components/ErrorBoundary";
import { lazyPage } from "@/lib/lazyPage";

const reload = vi.fn();

function show(load: () => Promise<{ default: () => React.ReactElement }>) {
  const Page = lazyPage(load);
  return render(
    <ErrorBoundary fallback={<p>could not load</p>}>
      <Suspense fallback={<p>loading</p>}>
        <Page />
      </Suspense>
    </ErrorBoundary>,
  );
}

describe("lazyPage", () => {
  beforeEach(() => {
    sessionStorage.clear();
    reload.mockReset();
    vi.stubGlobal("location", { ...window.location, reload });
    vi.spyOn(console, "error").mockImplementation(() => {});
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("draws the page when its chunk loads", async () => {
    show(() => Promise.resolve({ default: () => <p>the page</p> }));
    expect(await screen.findByText("the page")).toBeInTheDocument();
    expect(reload).not.toHaveBeenCalled();
  });

  it("reloads once when the chunk is gone, and draws nothing meanwhile", async () => {
    show(() => Promise.reject(new Error("Failed to fetch dynamically imported module")));
    await vi.waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
    expect(screen.queryByText("could not load")).toBeNull();
    expect(sessionStorage.getItem("spark-pulse-chunk-reload")).toBe("1");
  });

  it("shows the error, not another reload, when it fails again after one", async () => {
    sessionStorage.setItem("spark-pulse-chunk-reload", "1");
    show(() => Promise.reject(new Error("gone")));
    expect(await screen.findByText("could not load")).toBeInTheDocument();
    expect(reload).not.toHaveBeenCalled();
  });

  it("allows a reload again after a chunk has loaded", async () => {
    sessionStorage.setItem("spark-pulse-chunk-reload", "1");
    show(() => Promise.resolve({ default: () => <p>the page</p> }));
    await screen.findByText("the page");
    expect(sessionStorage.getItem("spark-pulse-chunk-reload")).toBeNull();
  });
});
