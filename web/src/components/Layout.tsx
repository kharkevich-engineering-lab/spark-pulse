/** The app shell: a console.
 *
 * A sidebar listing every kind of thing this control plane manages — runs,
 * nodes, recipes, models, engines, collections — grouped as Operate, Library
 * and System, and the page beside it. It replaced a centred header of five
 * groups, which hid half the object types behind tabs: in a console every
 * object type is one click away and the address names it.
 *
 * There is no bar of the shell's own above a page on a wide screen: the
 * page's header is the top row, and the shell hands it the command palette's
 * search box to close that row with (`ui/ShellHeader`). The shell draws its
 * bar only while no header is on screen — a page still loading — so the
 * search is never missing and never there twice.
 *
 * From 900px to 1199px the sidebar is a rail of icons, so the page gets the
 * width. From 1200px it has its words, and a button folds it to the same rail:
 * the choice is kept in this browser.
 *
 * Under 900px the sidebar folds into a menu button in that bar, always drawn
 * there, whose panel opens beneath it (Escape closes it, a route change closes
 * it, the body scroll locks, focus goes in and comes back).
 */

import { useAuth } from "@/lib/auth";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { useConfig } from "@/lib/config";
import { BrandFooter } from "@/components/BrandFooter";
import { UpdateMark } from "@/components/UpdateMark";
import { fetchUpdate } from "@/lib/api";
import type { UpdateStatus } from "@/lib/types";
import { useMediaQuery, useWideLayout } from "@/hooks/useMediaQuery";
import { ShellHeaderContext, Tip, type ShellHeaderSlot } from "@/ui";
import {
  BookOpen,
  Box,
  Cpu,
  FlaskConical,
  Gauge,
  LayoutDashboard,
  LogOut,
  Menu,
  PanelLeftClose,
  PanelLeftOpen,
  Puzzle,
  Search,
  Server,
  Settings,
  Terminal,
  User,
  X,
  type LucideIcon,
} from "lucide-react";
import CommandPalette, { openCommandPalette, paletteShortcut } from "@/components/CommandPalette";
import { PulseIcon } from "@/components/BrandIcons";
import { lazy, Suspense, useCallback, useEffect, useRef, useState, useMemo, useSyncExternalStore } from "react";
import { runningCalls, watchAll } from "@/lib/playgroundStore";
import { Link, useLocation } from "react-router-dom";
import { useAssistant } from "@/lib/assistant";

/** One sidebar entry: where it takes you, and which routes it speaks for.
 *
 * `routes` is why this is more than a list of links — `/mcp` is Settings
 * whether or not it has its own entry, and an operator reading it should see
 * Settings lit rather than nothing at all. `flag` hides an entry whose
 * feature the backend has switched off.
 */
export interface NavGroup {
  href: string;
  labelKey: string;
  /** What the page is for, shown on hover and focus of the entry. */
  tipKey: string;
  routes: string[];
  icon: LucideIcon;
  section: "operate" | "library" | "system";
  flag?: "benchmarking_enabled" | "playground_enabled";
}

export const NAV_GROUPS: NavGroup[] = [
  { href: "/", labelKey: "nav.overview", tipKey: "tips.nav.overview", routes: ["/"], icon: LayoutDashboard, section: "operate" },
  { href: "/jobs", labelKey: "nav.runs", tipKey: "tips.nav.runs", routes: ["/jobs"], icon: Terminal, section: "operate" },
  {
    href: "/benchmarking",
    labelKey: "nav.benchmarks",
    tipKey: "tips.nav.benchmarks",
    routes: ["/benchmarking"],
    icon: Gauge,
    section: "operate",
    flag: "benchmarking_enabled",
  },
  {
    href: "/playground",
    labelKey: "nav.playground",
    tipKey: "tips.nav.playground",
    routes: ["/playground"],
    icon: FlaskConical,
    section: "operate",
    flag: "playground_enabled",
  },
  { href: "/cluster", labelKey: "nav.nodes", tipKey: "tips.nav.nodes", routes: ["/cluster", "/monitoring"], icon: Server, section: "operate" },
  { href: "/recipes", labelKey: "nav.recipes", tipKey: "tips.nav.recipes", routes: ["/recipes", "/oci"], icon: BookOpen, section: "library" },
  { href: "/models", labelKey: "nav.models", tipKey: "tips.nav.models", routes: ["/models", "/cache"], icon: Box, section: "library" },
  { href: "/engines", labelKey: "nav.engines", tipKey: "tips.nav.engines", routes: ["/engines"], icon: Cpu, section: "library" },
  { href: "/mods", labelKey: "nav.mods", tipKey: "tips.nav.mods", routes: ["/mods"], icon: Puzzle, section: "library" },
  { href: "/settings", labelKey: "nav.settings", tipKey: "tips.nav.settings", routes: ["/settings", "/mcp"], icon: Settings, section: "system" },
];

const SECTIONS: { id: NavGroup["section"]; labelKey: string }[] = [
  { id: "operate", labelKey: "nav.sectionOperate" },
  { id: "library", labelKey: "nav.sectionLibrary" },
  { id: "system", labelKey: "nav.sectionSystem" },
];

/** Which entry a path belongs to, or "" for a path no entry claims. A page
 *  under a route (a run, a node, a benchmark) belongs to its list's entry. */
export function activeGroup(pathname: string): string {
  const claims = (route: string) => pathname === route || (route !== "/" && pathname.startsWith(`${route}/`));
  return NAV_GROUPS.find((g) => g.routes.some(claims))?.href ?? "";
}

/** The header's hover wash, the hub's `color-mix(in srgb, var(--text) 7%)`. */
const HOVER = "hover:bg-[color-mix(in_srgb,var(--text)_7%,transparent)]";

/** 40×40, borderless, centred — the hub's `.icon-button`. */
const ICON_BUTTON = cn(
  "grid place-items-center w-10 h-10 rounded-sm border-0 bg-transparent text-muted transition-colors",
  HOVER,
  "hover:text-text",
);


const FOLDED_KEY = "spark-pulse-sidebar-folded";

/** Read only when it is opened: it brings the Markdown renderer with it. */
const AssistantPanel = lazy(() => import("@/components/assistant/AssistantPanel"));

/** Who is signed in, and the way out. Renders nothing when auth is off. */
function UserChip({ className, rail = false }: { className?: string; rail?: boolean }) {
  const { isAuthenticated, user, logout } = useAuth();
  const { config } = useConfig();
  const t = useT();

  if (!(config?.auth_enabled ?? false) || !isAuthenticated) return null;

  return (
    <div className={cn("flex items-center gap-1", rail && "justify-center", className)}>
      <span
        className={cn(
          "inline-flex items-center gap-1.5 px-2 py-1 rounded-sm text-[13px] text-muted",
          rail && "hidden",
        )}
      >
        <User size={14} />
        {user?.name || user?.email || "User"}
      </span>
      <Tip text={t("tips.layout.signOut")}><button type="button" onClick={logout} className={ICON_BUTTON} aria-label={t("a11y.logout")} title={t("a11y.logout")}>
        <LogOut size={18} />
      </button></Tip>
    </div>
  );
}

const AGENT_LAYER_REPAIR_URL =
  "https://spark-pulse.kharkevich.com/docs/architecture/control-plane-ha/";

export default function Layout({ children }: { children: React.ReactNode }) {
  const t = useT();
  const { config } = useConfig();
  // A Playground request goes on when its page is left: the menu says one is under way.
  const running = useSyncExternalStore(watchAll, runningCalls);
  const [open, setOpen] = useState(false);
  const location = useLocation();
  const [version, setVersion] = useState("");
  const [update, setUpdate] = useState<UpdateStatus | null>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const menuButtonRef = useRef<HTMLButtonElement>(null);
  const wide = useWideLayout();
  const roomy = useMediaQuery("(min-width: 1200px)");
  const [folded, setFolded] = useState(() => localStorage.getItem(FOLDED_KEY) === "1");
  const rail = wide && (folded || !roomy);
  const fold = () => {
    localStorage.setItem(FOLDED_KEY, folded ? "0" : "1");
    setFolded(!folded);
  };
  const assistantOn = Boolean(config?.assistant_enabled);
  const asking = useAssistant((s) => s.open) && assistantOn;
  const askWide = useAssistant((s) => s.wide);
  const setAsking = useAssistant((s) => s.setOpen);
  const [headers, setHeaders] = useState(0);
  const register = useCallback(() => {
    setHeaders((n) => n + 1);
    return () => setHeaders((n) => n - 1);
  }, []);

  useEffect(() => {
    fetch("/version")
      .then((r) => r.json())
      .then((d) => setVersion(d.version))
      .catch(() => {});
    fetchUpdate()
      .then(setUpdate)
      .catch(() => {});
  }, []);

  const current = useMemo(() => activeGroup(location.pathname), [location.pathname]);
  const groups = useMemo(
    () => NAV_GROUPS.filter((g) => !g.flag || Boolean(config?.[g.flag])),
    [config],
  );

  // A route change puts the menu away: it covers the page it just navigated to.
  useEffect(() => {
    setOpen(false);
  }, [location.pathname]);

  // Escape closes it, the same key that closes every dialog in the app.
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open]);

  // ⌘I or Ctrl+I opens the assistant and puts it away.
  useEffect(() => {
    if (!assistantOn) return;
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === "i") {
        e.preventDefault();
        setAsking(!useAssistant.getState().open);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [assistantOn, setAsking]);

  // The page behind an open menu must not scroll under it.
  useEffect(() => {
    if (!open) return;
    const previous = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.body.style.overflow = previous;
    };
  }, [open]);

  // Focus follows the menu in and back out again.
  const wasOpen = useRef(false);
  useEffect(() => {
    if (open) {
      menuRef.current?.querySelector<HTMLElement>("a, button")?.focus();
    } else if (wasOpen.current) {
      menuButtonRef.current?.focus();
    }
    wasOpen.current = open;
  }, [open]);

  const renderNav = useCallback(
    (testId: string) => (
      <nav data-testid={testId} aria-label={t("a11y.primaryNav")} className="flex flex-col gap-4">
        {SECTIONS.map((section) => {
          const items = groups.filter((g) => g.section === section.id);
          if (items.length === 0) return null;
          return (
            <div key={section.id} className="flex flex-col gap-0.5">
              <p className={cn("px-2.5 pb-1 text-[10.5px] font-semibold uppercase tracking-[0.1em] text-muted", rail && "sr-only")}>
                {t(section.labelKey)}
              </p>
              {rail && section.id !== SECTIONS[0].id && <div aria-hidden="true" className="mx-2 mb-1.5 h-px bg-line" />}
              {items.map((group) => {
                const active = current === group.href;
                const Icon = group.icon;
                return (
                  // What the page is for, not its name again. Folded to icons, the
                  // name is not in sight, so the tip gives it first.
                  <Tip key={group.href} side="right" text={rail ? `${t(group.labelKey)}. ${t(group.tipKey)}` : t(group.tipKey)}>
                  <Link
                    to={group.href}
                    aria-current={active ? "page" : undefined}
                    className={cn(
                      "relative flex items-center gap-2.5 rounded-sm px-2.5 py-1.5 text-[13.5px] font-medium no-underline hover:no-underline transition-colors",
                      rail && "justify-center px-0 py-2",
                      active ? "bg-surface text-text shadow-[inset_2px_0_0_var(--blue)]" : cn("text-muted hover:text-text", HOVER),
                    )}
                  >
                    <Icon size={16} aria-hidden="true" className="shrink-0" />
                    <span className={cn(rail && "sr-only")}>{t(group.labelKey)}</span>
                    {group.href === "/playground" && running > 0 && (
                      <span role="status" aria-label={t("playground.running")} title={t("playground.running")} className={cn("h-2 w-2 shrink-0 animate-pulse rounded-full bg-blue", rail ? "absolute right-2 top-1.5" : "ml-auto")} data-testid="playground-running" />
                    )}
                  </Link>
                  </Tip>
                );
              })}
            </div>
          );
        })}
      </nav>
    ),
    [current, groups, rail, running, t],
  );

  // The mark is a button, so it sits beside the home link and not inside it.
  const brand = (
    <div className={cn("flex items-center gap-2", rail && "flex-col gap-1")}>
      <Link
        to="/"
        aria-label={t("a11y.home")}
        className="inline-flex items-center gap-2.5 text-text no-underline hover:no-underline"
      >
        <PulseIcon className="text-blue2 shrink-0" size={26} />
        <span className={cn("flex flex-col leading-[1.05]", rail && "hidden")}>
          <strong className="text-[14.5px] font-bold tracking-[-0.01em] whitespace-nowrap">{t("brand.product")}</strong>
          {version && (
            <small className="mt-[3px] text-[9.5px] font-medium uppercase tracking-[0.2em] text-muted">{version}</small>
          )}
        </span>
      </Link>
      <UpdateMark update={update} compact={rail} />
    </div>
  );

  const askButton = useMemo(
    () =>
      assistantOn ? (
        <Tip text={t("tips.layout.toggleAssistant")}><button
          type="button"
          onClick={() => setAsking(!useAssistant.getState().open)}
          aria-expanded={asking}
          title={t("assistant.open")}
          aria-keyshortcuts="Meta+I Control+I"
          className={cn(
            "inline-flex h-9 shrink-0 items-center gap-1.5 rounded-sm border border-line px-2.5 text-[13px] font-medium transition-colors",
            asking ? "bg-surface text-text" : cn("text-muted hover:text-text", HOVER),
          )}
        >
          <PulseIcon size={16} className="shrink-0 text-blue2" />
          {t("assistant.ask")}
          {wide && <kbd aria-hidden="true" className="ml-1 hidden rounded border border-line px-1 font-mono text-[10px] min-[1200px]:inline">{paletteShortcut().replace("K", "I")}</kbd>}
        </button></Tip>
      ) : null,
    [assistantOn, asking, setAsking, t, wide],
  );

  // The wide search box, for the end of a page's header row or the shell's own bar.
  const searchButton = useMemo(
    () => (
      <Tip text={t("tips.layout.openPalette")}><button
        type="button"
        onClick={openCommandPalette}
        aria-label={t("palette.open")}
        className={cn(
          // Under 1200px an icon: a page's own title and buttons need the room.
          "inline-flex shrink-0 items-center justify-center gap-2 h-9 w-9 min-[1200px]:w-[220px] min-[1280px]:w-[280px] rounded-sm border border-line",
          "bg-[color-mix(in_srgb,var(--text)_3%,transparent)] px-2.5 text-[13px] text-muted transition-colors",
          HOVER,
          "hover:text-text",
        )}
      >
        <Search size={15} aria-hidden="true" className="shrink-0" />
        <span className="hidden truncate min-[1200px]:inline">{t("palette.trigger")}</span>
        <kbd className="ml-auto hidden rounded border border-line px-1 font-mono text-[10px] min-[1200px]:inline">{paletteShortcut()}</kbd>
      </button></Tip>
    ),
    [t],
  );

  const slot = useMemo<ShellHeaderSlot | null>(
    () => (wide ? { search: <>{searchButton}{askButton}</>, register } : null),
    [wide, register, searchButton, askButton],
  );
  const showBar = !wide || headers === 0;

  return (
    // On the 64px rail each link keeps its name for a screen reader and as a
    // tooltip, and the page gets 156px back.
    <div className={cn("min-h-screen bg-bg text-text min-[900px]:grid", rail ? "min-[900px]:grid-cols-[64px_minmax(0,1fr)]" : "min-[900px]:grid-cols-[220px_minmax(0,1fr)]", asking && !askWide && "min-[1700px]:pr-[420px]")}>
      <aside className={cn("hidden min-[900px]:flex sticky top-0 h-screen flex-col gap-6 overflow-y-auto border-r border-line bg-bg2 py-4", rail ? "px-2" : "px-3")}>
        {/* The height of the page's header row, with its rule: one line across the top. */}
        <div className={cn("-mt-4 flex h-14 shrink-0 items-center border-b border-line", rail ? "-mx-2 justify-center" : "-mx-3 px-[18px]")}>
          {brand}
        </div>
        {renderNav("primary-nav")}
        <div className={cn("mt-auto flex flex-col gap-3", !rail && "px-1")}>
          {roomy && (
            <Tip text={t("tips.layout.foldSidebar")}><button
              type="button"
              onClick={fold}
              aria-expanded={!folded}
              title={t(folded ? "nav.unfold" : "nav.fold")}
              className={cn(
                "flex items-center gap-2.5 rounded-sm py-1.5 text-[13px] text-muted transition-colors hover:text-text",
                HOVER,
                rail ? "justify-center py-2" : "px-1.5",
              )}
            >
              {folded ? <PanelLeftOpen size={16} aria-hidden="true" /> : <PanelLeftClose size={16} aria-hidden="true" />}
              <span className={cn(rail && "sr-only")}>{t(folded ? "nav.unfold" : "nav.fold")}</span>
            </button></Tip>
          )}
          <UserChip rail={rail} />
          {!rail && <BrandFooter compact />}
        </div>
      </aside>

      <div className="flex min-h-screen min-w-0 flex-col">
        {showBar && (
          <header
            className={cn(
              "sticky top-0 z-50 flex items-center gap-2 h-14 px-4 min-[900px]:px-6",
              "bg-[color-mix(in_srgb,var(--bg)_86%,transparent)] backdrop-blur-[18px] border-b border-line",
            )}
          >
            <div className="min-[900px]:hidden">{brand}</div>
            {wide ? <div className="ml-auto flex items-center gap-3">{searchButton}{askButton}</div> : (
              <Tip text={t("tips.layout.openPaletteNarrow")}><button
                type="button"
                onClick={openCommandPalette}
                aria-label={t("palette.open")}
                className={cn("ml-auto", ICON_BUTTON)}
              >
                <Search size={18} aria-hidden="true" />
              </button></Tip>
            )}
            {!wide && askButton}
            <Tip text={t("tips.layout.toggleMobileMenu")}><button
              ref={menuButtonRef}
              type="button"
              className={cn(ICON_BUTTON, "min-[900px]:hidden")}
              aria-label={t("a11y.menu")}
              aria-expanded={open}
              aria-controls="mobile-menu"
              onClick={() => setOpen((o) => !o)}
            >
              {open ? <X size={22} /> : <Menu size={22} />}
            </button></Tip>
          </header>
        )}

        {open && (
          <div
            id="mobile-menu"
            ref={menuRef}
            className={cn(
              "fixed top-14 left-0 right-0 z-40 flex flex-col gap-4 min-[900px]:hidden",
              "bg-bg border-b border-line px-4 pt-3 pb-5 max-h-[calc(100vh-56px)] overflow-y-auto",
            )}
          >
            {renderNav("mobile-nav")}
            <div className="flex items-center justify-between gap-2 border-t border-line pt-3 empty:hidden">
              <UserChip />
            </div>
            <BrandFooter compact />
          </div>
        )}

        <main className="flex-1 w-full max-w-[1600px] px-4 pt-5 pb-12 min-[900px]:px-6 min-[900px]:pt-5 min-[900px]:pb-14">
          {config?.agent_layer && !config.agent_layer.available && (
            <div
              role="alert"
              data-testid="agent-layer-banner"
              className="mb-4 flex flex-wrap items-baseline gap-x-3 gap-y-1 rounded-md border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-text"
            >
              <span>
                {config.agent_layer.error
                  ? t("agentLayer.down", { error: config.agent_layer.error })
                  : t("agentLayer.downNoReason")}
              </span>
              <span>{t("agentLayer.step")}</span>
              <a className="underline" href={AGENT_LAYER_REPAIR_URL} target="_blank" rel="noreferrer">
                {t("agentLayer.repair")}
              </a>
            </div>
          )}
          <ShellHeaderContext.Provider value={slot}>{children}</ShellHeaderContext.Provider>
        </main>
      </div>

      {asking && (
        <Suspense fallback={null}>
          <AssistantPanel />
        </Suspense>
      )}
      <CommandPalette />
    </div>
  );
}
