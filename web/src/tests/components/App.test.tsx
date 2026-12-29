/** Routing: which URL renders which page, and the two routes that are special.
 *
 * Every page is stubbed here — this file is about the route table, not about
 * what any page draws. The two behaviours worth pinning are the ones a
 * refactor breaks silently:
 *
 * * **The login route renders outside the shell.** It is the one page
 *   reachable without a session, so drawing the sidebar around it would offer
 *   an operator a nav they cannot use, and (worse) mount the pages behind it.
 * * **The benchmarking route is gated on `/api/config`.** Benchmarking ships disabled;
 *   a build that routes to it anyway shows a feature the backend will refuse.
 *   The gate redirects home rather than rendering an error, so the assertion
 *   is that Recipes appears.
 */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import App from "@/App";
import type { AppConfig } from "@/lib/config";

let config: AppConfig | null = null;

vi.mock("@/lib/config", () => ({
  ConfigProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useConfig: () => ({ config, configLoaded: config !== null }),
}));

vi.mock("@/lib/auth", () => ({
  AuthProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useAuth: () => ({ isAuthenticated: false, user: null, logout: vi.fn() }),
}));

vi.mock("@/components/Layout", () => ({
  default: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="shell">{children}</div>
  ),
}));

// Every routed page, stubbed to nothing but its own name. The factories are
// hoisted above every local binding, so each one spells itself out.
vi.mock("@/pages/RecipesPage", () => ({ default: () => <div>recipes page</div> }));
vi.mock("@/pages/ModsPage", () => ({ default: () => <div>mods page</div> }));
vi.mock("@/pages/OverviewPage", () => ({ default: () => <div>overview page</div> }));
vi.mock("@/pages/RunsPage", () => ({ default: () => <div>runs page</div> }));
vi.mock("@/pages/PlaygroundPage", () => ({ default: () => <div>playground page</div> }));
vi.mock("@/pages/BenchmarksPage", () => ({ default: () => <div>benchmarks page</div> }));
vi.mock("@/pages/BenchmarkDetailPage", () => ({ default: () => <div>benchmark detail page</div> }));
vi.mock("@/pages/BenchmarkComparePage", () => ({ default: () => <div>benchmark compare page</div> }));
vi.mock("@/pages/FleetPage", () => ({ default: () => <div>fleet page</div> }));
// One page under four addresses: Library is tabbed, and each tab kept the
// route it had when it was a page of its own.
vi.mock("@/pages/EnginesPage", () => ({ default: () => <div>engines page</div> }));
vi.mock("@/pages/ModelsPage", () => ({ default: () => <div>models page</div> }));
vi.mock("@/pages/SettingsPage", () => ({ default: () => <div>settings page</div> }));
vi.mock("@/pages/LoginPage", () => ({ default: () => <div>login page</div> }));

function renderAt(path: string) {
  window.history.pushState({}, "", path);
  return render(<App />);
}

const ROUTES: [string, string][] = [
  ["/", "overview page"],
  ["/recipes", "recipes page"],
  ["/mods", "mods page"],
  ["/jobs", "runs page"],
  ["/cluster", "fleet page"],
  // Monitoring is a tab of Fleet, so the route renders the same page.
  ["/monitoring", "fleet page"],
  ["/models", "models page"],
  ["/engines", "engines page"],
  ["/cache", "models page"],
  ["/settings", "settings page"],
];

describe("App routing", () => {
  beforeEach(() => {
    config = {
      auth_enabled: false,
      mcp_enabled: true,
      benchmarking_enabled: false,
      playground_enabled: false, assistant_enabled: false,
      simulation_mode: true,
    };
  });

  it.each(ROUTES)("renders %s inside the shell", async (path, content) => {
    renderAt(path);

    // Each page is a chunk of its own, so it arrives a tick after the route.
    expect(await screen.findByText(content)).toBeInTheDocument();
    expect(screen.getByTestId("shell")).toBeInTheDocument();
  });

  /** `/mcp` was a page of its own; its content is a tab of Settings now. The
   *  route stays as a redirect, because it is in the docs, in the nav group
   *  that speaks for it, and in whatever an operator bookmarked. */
  it("sends the old /mcp route to the Settings tab that replaced it", async () => {
    renderAt("/mcp");

    expect(await screen.findByText("settings page")).toBeInTheDocument();
    expect(window.location.pathname).toBe("/settings");
    expect(window.location.hash).toBe("#access");
  });

  /** Collections were a page; they are where recipes come from, which is
   *  the Sources section of Recipes. */
  it("sends the old /oci route to the sources of Recipes", async () => {
    renderAt("/oci");

    expect(await screen.findByText("recipes page")).toBeInTheDocument();
    expect(window.location.pathname).toBe("/recipes");
    expect(window.location.hash).toBe("#sources");
  });

  it("renders the login page with no shell around it", async () => {
    renderAt("/login");

    expect(await screen.findByText("login page")).toBeInTheDocument();
    expect(screen.queryByTestId("shell")).toBeNull();
    expect(screen.queryByText("recipes page")).toBeNull();
  });

  it("sends /benchmarking home while the backend has the feature off", async () => {
    renderAt("/benchmarking");

    await waitFor(() => expect(screen.getByText("overview page")).toBeInTheDocument());
    expect(screen.queryByText("benchmarks page")).toBeNull();
  });

  it("sends a benchmark's own page home too while the feature is off", async () => {
    renderAt("/benchmarking/b1");

    await waitFor(() => expect(screen.getByText("overview page")).toBeInTheDocument());
    expect(screen.queryByText("benchmark detail page")).toBeNull();
  });

  it("sends /playground home while the feature is off, and shows it once on", async () => {
    renderAt("/playground");
    await waitFor(() => expect(screen.getByText("overview page")).toBeInTheDocument());
    expect(screen.queryByText("playground page")).toBeNull();
  });

  it("routes /playground once the backend enables it", async () => {
    config = { ...config!, playground_enabled: true, assistant_enabled: false };
    renderAt("/playground");
    expect(await screen.findByText("playground page")).toBeInTheDocument();
  });

  /** Benchmarks are a page of their own, not a pill of Runs. */
  it.each([
    ["/benchmarking", "benchmarks page"],
    ["/benchmarking/b1", "benchmark detail page"],
    // `compare` is a fixed address and outranks the id beside it.
    ["/benchmarking/compare?ids=a,b", "benchmark compare page"],
  ])("routes %s once the backend enables it", async (path, content) => {
    config = { ...config!, benchmarking_enabled: true };
    renderAt(path);

    expect(await screen.findByText(content)).toBeInTheDocument();
  });

  /** Config arrives a tick after the first render. The gate stays shut while
   *  it is null — no flash of a page the backend may refuse — but it does not
   *  answer *no* either: redirecting on an unanswered question is what sent
   *  every bookmark of /benchmarking home before it had been asked. */
  it("keeps the gate shut, and sends nobody home, while config has not arrived", async () => {
    config = null;
    renderAt("/benchmarking");

    await waitFor(() => expect(screen.getByTestId("shell")).toBeInTheDocument());
    expect(screen.queryByText("benchmarks page")).toBeNull();
    expect(screen.queryByText("overview page")).toBeNull();
  });
});
