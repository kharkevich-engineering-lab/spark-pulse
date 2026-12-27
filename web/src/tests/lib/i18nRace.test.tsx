/** Choosing a language while another is still arriving, and one that never
 * arrives. The loaders are module state, so each test takes a fresh module. */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen } from "@testing-library/react";

type I18n = typeof import("@/lib/i18n");

async function fresh(): Promise<I18n> {
  vi.resetModules();
  return import("@/lib/i18n");
}

function Probe({ i18n, grab }: { i18n: I18n; grab: (v: ReturnType<I18n["useI18n"]>) => void }) {
  const value = i18n.useI18n();
  grab(value);
  return <p data-testid="probe">{`${value.language}:${value.t("nav.settings")}`}</p>;
}

describe("choosing a language", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.stubGlobal("navigator", { ...navigator, languages: [] });
    vi.spyOn(console, "warn").mockImplementation(() => {});
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("applies only the latest of two quick choices, whatever order the loads finish in", async () => {
    const i18n = await fresh();
    let arrive!: (v: { default: unknown }) => void;
    const french = await import("@/i18n/fr.json");
    i18n.LOADERS.fr = () => new Promise((r) => (arrive = r));

    let current!: ReturnType<I18n["useI18n"]>;
    render(
      <i18n.I18nProvider>
        <Probe i18n={i18n} grab={(v) => (current = v)} />
      </i18n.I18nProvider>,
    );

    let first!: Promise<boolean>;
    act(() => {
      first = current.setLanguage("fr"); // slow
    });
    await act(async () => void (await current.setLanguage("en"))); // quick, and later
    await act(async () => {
      arrive(french);
      await first;
    });

    expect(screen.getByTestId("probe")).toHaveTextContent("en:Settings");
    expect(localStorage.getItem("spark-pulse-lang")).toBe("en");
  });

  it("says so when a language cannot be loaded, and changes nothing", async () => {
    const i18n = await fresh();
    i18n.LOADERS.fr = () => Promise.reject(new Error("404"));
    let current!: ReturnType<I18n["useI18n"]>;
    render(
      <i18n.I18nProvider>
        <Probe i18n={i18n} grab={(v) => (current = v)} />
      </i18n.I18nProvider>,
    );

    let ok: boolean | undefined;
    await act(async () => {
      ok = await current.setLanguage("fr");
    });
    expect(ok).toBe(false);
    expect(screen.getByTestId("probe")).toHaveTextContent("en:Settings");
    expect(localStorage.getItem("spark-pulse-lang")).toBeNull();
  });

  it("shows a loading state while a stored language arrives, then English if it does not in time", async () => {
    vi.useFakeTimers();
    const i18n = await fresh();
    i18n.LOADERS.fr = () => new Promise(() => {});
    localStorage.setItem("spark-pulse-lang", "fr");

    render(
      <i18n.I18nProvider>
        <Probe i18n={i18n} grab={() => {}} />
      </i18n.I18nProvider>,
    );
    expect(screen.getByRole("status")).toBeInTheDocument();
    expect(screen.queryByTestId("probe")).toBeNull();

    await act(async () => void vi.advanceTimersByTime(i18n.LOAD_TIMEOUT_MS + 100));
    expect(screen.getByTestId("probe")).toHaveTextContent("en:Settings");
    expect(localStorage.getItem("spark-pulse-lang")).toBe("fr");
  });
});
