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
vi.mock("@/pages/RunsPage", () => ({
  default: ({ initialTab }: { initialTab?: string }) => <div>runs page {initialTab ?? "live"}</div>,
}));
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
  ["/jobs", "runs page live"],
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
      cluster_enabled: false,
      benchmarking_enabled: false,
      simulation_mode: true,
      runtime: "native",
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
    expect(window.location.hash).toBe("#mcp");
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
    expect(screen.queryByText("runs page benchmarks")).toBeNull();
  });

  it("routes to /benchmarking once the backend enables it", async () => {
    config = { ...config!, benchmarking_enabled: true };
    renderAt("/benchmarking");

    expect(await screen.findByText("runs page benchmarks")).toBeInTheDocument();
  });

  /** Config arrives a tick after the first render. The gate stays shut while
   *  it is null — no flash of a page the backend may refuse — but it does not
   *  answer *no* either: redirecting on an unanswered question is what sent
   *  every bookmark of /benchmarking home before it had been asked. */
  it("keeps the gate shut, and sends nobody home, while config has not arrived", async () => {
    config = null;
    renderAt("/benchmarking");

    await waitFor(() => expect(screen.getByTestId("shell")).toBeInTheDocument());
    expect(screen.queryByText("runs page benchmarks")).toBeNull();
    expect(screen.queryByText("overview page")).toBeNull();
  });
});
