import { Suspense } from "react";
import { BrowserRouter, Routes, Route, useLocation, Navigate, matchPath } from "react-router-dom";
import Layout from "@/components/Layout";
import { AuthProvider } from "@/lib/auth";
import { ConfigProvider, useConfig } from "@/lib/config";
import { I18nProvider, useI18n } from "@/lib/i18n";
import { ErrorBoundary, DefaultErrorFallback } from "@/components/ErrorBoundary";
import { lazyPage } from "@/lib/lazyPage";
import { Skeleton } from "@/ui";

// One chunk per page: the first screen loads its own code, not every page's.
const RecipesPage = lazyPage(() => import("@/pages/RecipesPage"));
const RecipePage = lazyPage(() => import("@/pages/RecipePage"));
const ModsPage = lazyPage(() => import("@/pages/ModsPage"));
const OverviewPage = lazyPage(() => import("@/pages/OverviewPage"));
const RunsPage = lazyPage(() => import("@/pages/RunsPage"));
const PlaygroundPage = lazyPage(() => import("@/pages/PlaygroundPage"));
const BenchmarksPage = lazyPage(() => import("@/pages/BenchmarksPage"));
const BenchmarkDetailPage = lazyPage(() => import("@/pages/BenchmarkDetailPage"));
const BenchmarkComparePage = lazyPage(() => import("@/pages/BenchmarkComparePage"));
const EnginesPage = lazyPage(() => import("@/pages/EnginesPage"));
const ModelsPage = lazyPage(() => import("@/pages/ModelsPage"));
const SettingsPage = lazyPage(() => import("@/pages/SettingsPage"));
const LoginPage = lazyPage(() => import("@/pages/LoginPage"));
const NotFoundPage = lazyPage(() => import("@/pages/NotFoundPage"));
const FleetPage = lazyPage(() => import("@/pages/FleetPage"));
const RunDetailPage = lazyPage(() => import("@/pages/RunDetailPage"));
const NodeDetailPage = lazyPage(() => import("@/pages/NodeDetailPage"));

/** The Benchmarks pages, which exist only while the feature is on.
 *
 * With the feature off there is nothing to list and the launcher refuses, so
 * the route goes home. The wait for the config matters: `/api/config` arrives
 * a tick after the first render, so deciding on a null config sent *every*
 * direct navigation home — a bookmark, a link in the docs, the URL the MCP
 * tools hand back. Nothing renders while the question is open, which is not
 * the same as answering it no. */
function BenchmarkingRoute({ children }: { children: React.ReactNode }) {
  const { config, configLoaded } = useConfig();
  if (!configLoaded) return null;
  return config?.benchmarking_enabled ? <>{children}</> : <Navigate to="/" replace />;
}

/** The Playground page, which exists only while the feature is on: the same
 *  wait for the config as `BenchmarkingRoute`, for the same reason. */
function PlaygroundRoute({ children }: { children: React.ReactNode }) {
  const { config, configLoaded } = useConfig();
  if (!configLoaded) return null;
  return config?.playground_enabled ? <>{children}</> : <Navigate to="/" replace />;
}

/** The application's pages, as data.
 *
 * One list, so "which paths exist" cannot drift from "which paths render".
 * The not-found page needs that question answered — without it an unknown
 * path matched no route and left an empty shell inside the sidebar, which
 * reads as a broken page rather than as a wrong address — and a second,
 * hand-maintained list of paths would have gone stale the first time somebody
 * added a page.
 */
const PAGES: { path: string; element: React.ReactNode }[] = [
  // The overview is home; the recipes moved to their own address.
  { path: "/", element: <OverviewPage /> },
  { path: "/recipes", element: <RecipesPage /> },
  // A recipe's id may hold a slash, so everything after the list is the id.
  { path: "/recipes/*", element: <RecipePage /> },
  { path: "/mods", element: <ModsPage /> },
  { path: "/jobs", element: <RunsPage /> },
  // A run and a node each have a page: too much to say for a panel beside
  // the list, which became a second scrolling column inside the page.
  { path: "/jobs/:id", element: <RunDetailPage /> },
  { path: "/cluster", element: <FleetPage /> },
  { path: "/cluster/:id", element: <NodeDetailPage /> },
  // A benchmark is a page of its own, and so is a comparison of several. The
  // fixed `compare` outranks the `:id` beside it.
  { path: "/playground", element: <PlaygroundRoute><PlaygroundPage /></PlaygroundRoute> },
  { path: "/benchmarking", element: <BenchmarkingRoute><BenchmarksPage /></BenchmarkingRoute> },
  { path: "/benchmarking/compare", element: <BenchmarkingRoute><BenchmarkComparePage /></BenchmarkingRoute> },
  { path: "/benchmarking/:id", element: <BenchmarkingRoute><BenchmarkDetailPage /></BenchmarkingRoute> },
  // Monitoring is a tab of Fleet; the route deep-links to it.
  { path: "/monitoring", element: <FleetPage /> },
  // Four addresses, one page. Library is tabbed, and each tab keeps the
  // route it had as a page so nothing an operator bookmarked stops resolving;
  // `/cache` opens the Models tab at the caches section.
  { path: "/models", element: <ModelsPage /> },
  { path: "/engines", element: <EnginesPage /> },
  { path: "/cache", element: <ModelsPage /> },
  // `/mcp` was a page; its content is a tab of Settings now. The route is
  // kept as a redirect so a bookmark, a link in the docs and the nav group
  // that speaks for it all still land on the same content.
  { path: "/mcp", element: <Navigate to="/settings#access" replace /> },
  // Collections are where recipes come from: the Sources section of Recipes.
  { path: "/oci", element: <Navigate to="/recipes#sources" replace /> },
  { path: "/settings", element: <SettingsPage /> },
];

/** Every address this application answers, login included. */
export const KNOWN_PATHS = ["/login", ...PAGES.map((p) => p.path)];

function AppRoutes() {
  const { t } = useI18n();
  const location = useLocation();
  const isLoginPage = location.pathname === "/login";
  // Rendered outside Layout: a not-found page framed by the application's own
  // navigation invites the reader to believe the page half loaded.
  if (!KNOWN_PATHS.some((path) => matchPath(path, location.pathname))) {
    return (
      <Suspense fallback={null}>
        <NotFoundPage />
      </Suspense>
    );
  }

  return (
    <>
      {/* Login page renders outside Layout — no sidebar */}
      <Suspense fallback={null}>
        <Routes>
          <Route path="/login" element={<LoginPage />} />
        </Routes>
      </Suspense>
      {/* All other pages render inside Layout with sidebar */}
      {!isLoginPage && (
        <Layout>
          {/* The sidebar stays; only the page waits for its chunk. */}
          <Suspense fallback={<Skeleton variant="detail" label={t("common.loading")} />}>
            <Routes>
              {PAGES.map(({ path, element }) => (
                <Route key={path} path={path} element={element} />
              ))}
            </Routes>
          </Suspense>
        </Layout>
      )}
    </>
  );
}

export default function App() {
  return (
    <BrowserRouter>
      <I18nProvider>
        <AuthProvider>
          <ConfigProvider>
            <ErrorBoundary fallback={<DefaultErrorFallback />}>
              <AppRoutes />
            </ErrorBoundary>
          </ConfigProvider>
        </AuthProvider>
      </I18nProvider>
    </BrowserRouter>
  );
}
