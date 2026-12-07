/** Runtime configuration for the SPA.

Fetches /api/config on startup so the frontend can conditionally render
UI elements (login button, features, etc.) without needing separate builds.
*/

import { createContext, useCallback, useContext, useEffect, useState } from "react";

export interface AppConfig {
  auth_enabled: boolean;
  mcp_enabled: boolean;
  cluster_enabled: boolean;
  benchmarking_enabled: boolean;
  /** Whether llama-benchy is installed, and the command when it is not. */
  benchmarking_tool?: { available: boolean; reason: string; install: string };
  simulation_mode: boolean;
  /** `off` when this control plane runs no agent of its own (control-only). */
  control_agent?: "auto" | "off";
  /** The deployment runtime. "native" — containers we drive ourselves — is the only one. */
  runtime: string;
  /** False when the control plane started without its agent transport; `error` says why. */
  agent_layer?: { available: boolean; error: string | null };
}

const DEFAULT_CONFIG: AppConfig = {
  auth_enabled: false,
  mcp_enabled: true,
  cluster_enabled: false,
  benchmarking_enabled: false,
  simulation_mode: true,
  runtime: "native",
};

let cachedConfig: AppConfig | null = null;

/** Load config from /api/config. Idempotent — second call returns cached value. */
export async function loadConfig(): Promise<AppConfig> {
  if (cachedConfig) return cachedConfig;
  try {
    const response = await fetch("/api/config");
    if (!response.ok) {
      throw new Error(`Failed to load configuration: ${response.statusText}`);
    }
    cachedConfig = await response.json();
    return cachedConfig as AppConfig;
  } catch {
    cachedConfig = { ...DEFAULT_CONFIG };
    return cachedConfig as AppConfig;
  }
}

/** Forget the cached config, so the next `loadConfig` asks again. */
export function invalidateConfig(): void {
  cachedConfig = null;
}

export function getConfig(): AppConfig {
  if (!cachedConfig) {
    return { ...DEFAULT_CONFIG };
  }
  return cachedConfig;
}

// ── React context for config ───────────────────────────────────────────────

interface ConfigContextValue {
  config: AppConfig | null;
  configLoaded: boolean;
  /** Read /api/config again and hand every consumer the new value. Called
   *  after Settings saves: the config was read once per page load, so turning
   *  benchmarking on still read as off on Runs until a reload. */
  reload: () => Promise<void>;
}

const ConfigContext = createContext<ConfigContextValue>({
  config: null,
  configLoaded: false,
  reload: async () => {},
});

/** Provider that fetches /api/config on mount and exposes it via context. */
export function ConfigProvider({ children }: { children: React.ReactNode }) {
  const [cfg, setCfg] = useState<AppConfig | null>(null);
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    let cancelled = false;
    loadConfig()
      .then((c) => { if (!cancelled) { setCfg(c); setLoaded(true); } })
      .catch(() => { if (!cancelled) setLoaded(true); });
    return () => { cancelled = true; };
  }, []);

  const reload = useCallback(async () => {
    invalidateConfig();
    setCfg(await loadConfig());
  }, []);

  return (
    <ConfigContext.Provider value={{ config: cfg, configLoaded: loaded, reload }}>
      {children}
    </ConfigContext.Provider>
  );
}

/** Read config from context. Returns null while loading. */
export function useConfig(): ConfigContextValue {
  return useContext(ConfigContext);
}
