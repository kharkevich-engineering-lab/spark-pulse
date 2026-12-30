/** The MCP part of Settings, under Access: where the endpoint is, and how to
 *  point a client at it.
 *
 * This was a page of its own under `/mcp`, which is a route an operator
 * reached once — to copy a snippet — and never again. It is a way *in* to this
 * control plane, like authentication and the allowed origins, so it belongs
 * with them.
 *
 * Two things here are easy to get wrong and expensive to debug. The endpoint:
 * the SPA can be served by the backend itself or by the Vite dev server on
 * another port, and an operator who copies `http://localhost:3000/mcp` out of
 * the dev server gets a 404 from a server that has no MCP on it — so the
 * endpoint is derived from the *backend's* port, and the page says which
 * situation it is in. And whether MCP is mounted at all: `app.py` mounts it
 * only when `config.mcp_enabled`, so a page that hardcoded "Active" handed the
 * operator an endpoint that answers 404 and no way to find out why.
 *
 * Who may connect follows authentication. Off, `/mcp` is as open as the rest
 * of the API and the snippets carry no credential. On, every client signs in
 * through OAuth — an HTTP client and the stdio bridge alike open the browser,
 * the operator signs in and approves it — and appears under *Connected
 * clients*, where it can be disconnected. There is no static token.
 *
 * The tool list is **asked of the server** (`/api/mcp/tools`, the definitions
 * `tools/list` answers). It used to be a nine-entry array in this file; the server has
 * offered more than twice that for a while, so the page was quietly
 * documenting a subset and nothing could notice. A list that cannot go stale
 * is the only kind worth showing next to "how to connect".
 */

import { useState } from "react";
import { Check, Copy } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { useCopy } from "@/hooks/useCopy";
import { useQuery } from "@/hooks/useQuery";
import { fetchMcpGrants, fetchMcpTools, revokeMcpGrant, type McpGrant } from "@/lib/api";
import { Button, Code, ConfirmModal, EmptyState, ErrorLine, SearchInput, Spinner, matchesQuery } from "@/ui";
import Fold from "@/ui/Fold";

/** The ports `vite.config.ts` and `config.cors_allowed_origins` both name.
 *  A page served from one of these, on a port the backend does not claim, is
 *  the dev server; anything else serving this SPA is the backend. */
const VITE_DEV_PORTS = new Set(["3000", "5173"]);

/** The protocol revision this page speaks, and the newest the server does. */
export const MCP_PROTOCOL_VERSION = "2026-07-28";

function CodeBlock({ code, label }: { code: string; label: string }) {
  const { t } = useI18n();
  const { state, copy } = useCopy();
  const copied = state === "copied";
  return (
    <div className="overflow-hidden rounded-md border border-line bg-surface">
      <div className="flex items-center justify-between gap-3 border-b border-line bg-bg px-4 py-2">
        <span className="font-mono text-[12.5px] text-muted">{label}</span>
        <Button tip={null} size="sm" icon={copied ? Check : Copy} onClick={() => void copy(code)}>
          {copied ? t("common.copied") : state === "failed" ? t("common.copyFailed") : t("common.copy")}
        </Button>
      </div>
      <pre className="overflow-x-auto p-4 font-mono text-[12.5px] leading-relaxed">
        <code>{code}</code>
      </pre>
    </div>
  );
}

/** The MCP clients holding an OAuth grant, each with a way to cut it off. */
function ConnectedClients() {
  const { t } = useI18n();
  const { data, loading, error, refetch } = useQuery(fetchMcpGrants);
  const [busy, setBusy] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  const [asking, setAsking] = useState<McpGrant | null>(null);
  const disconnect = async (grant: McpGrant) => {
    setBusy(grant.client_id);
    setFailed(false);
    try {
      await revokeMcpGrant(grant.client_id, grant.subject);
      void refetch();
    } catch {
      setFailed(true);
    } finally {
      setBusy(null);
    }
  };
  if (loading) {
    return (
      <div className="flex justify-center py-6">
        <Spinner label={t("common.loading")} />
      </div>
    );
  }
  if (error) return <ErrorLine>{t("mcp.clientsFailed")}</ErrorLine>;
  const grants = data?.grants ?? [];
  if (grants.length === 0) return <EmptyState>{t("mcp.noClients")}</EmptyState>;
  return (
    <div className="space-y-2">
      {failed && <ErrorLine>{t("mcp.disconnectFailed")}</ErrorLine>}
      {grants.map((grant) => (
        <div
          key={`${grant.client_id}\u0000${grant.subject ?? ""}`}
          className="flex items-center justify-between gap-3 rounded-md border border-line bg-surface px-4 py-3"
        >
          <div className="min-w-0">
            <p className="truncate text-[14px] font-medium">
              {grant.client_name || grant.client_id}
            </p>
            <p className="truncate text-[12.5px] text-muted">
              {t("mcp.clientLine", {
                user: grant.user,
                when: new Date(grant.renewed_at * 1000).toLocaleString(),
              })}
            </p>
          </div>
          <Button tip={t("tips.mcpPanel.disconnectClient")}
            size="sm"
            variant="danger"
            disabled={busy === grant.client_id}
            onClick={() => setAsking(grant)}
          >
            {t("mcp.disconnect")}
          </Button>
        </div>
      ))}
      {asking && (
        <ConfirmModal
          open
          onClose={() => setAsking(null)}
          onConfirm={() => {
            setAsking(null);
            void disconnect(asking);
          }}
          title={t("mcp.disconnectTitle")}
          message={t("mcp.disconnectBody", { name: asking.client_name || asking.client_id, user: asking.user })}
          confirmLabel={t("mcp.disconnect")}
          confirmVariant="danger"
        />
      )}
    </div>
  );
}

export interface McpPanelProps {
  /** Whether `app.py` mounted the endpoint: `/api/config`'s `mcp_enabled`. */
  enabled: boolean;
  /** Whether sign-in is on. Off, MCP asks nothing of a client; on, clients sign in through OAuth. */
  authEnabled?: boolean;
  /** The port the backend serves on, from `/api/settings`. */
  port: number;
}

/** What the page needs to know to point a client at the backend, however the
 *  page itself was reached. */
export function backendOrigin(port: number): { origin: string; devPort: string | null } {
  const url = typeof window === "undefined" ? undefined : new URL(window.location.href);
  const current = url?.port;
  // The only way the SPA is served by something that is *not* the backend is
  // the Vite dev server, on one of two known ports. Any other origin serving
  // this page is the backend itself, whatever `webui_port` says: a control
  // plane started on another port, or behind a proxy, used to be told its
  // endpoint was on 8100, which answers nothing.
  const isDevServer = current !== undefined && VITE_DEV_PORTS.has(current) && current !== String(port);
  const origin = isDevServer
    ? `${url?.protocol ?? "http:"}//${url?.hostname ?? "127.0.0.1"}:${port}`
    : (url?.origin ?? `http://127.0.0.1:${port}`);
  return { origin, devPort: isDevServer ? (current ?? null) : null };
}

/** The tools the endpoint offers, behind a fold: a hundred and twenty names in
 *  a column were most of the page, and nobody reads them in order. */
function ToolList({ endpoint, count }: { endpoint: string; count: number | null }) {
  const { t, plural } = useI18n();
  const [open, setOpen] = useState(false);
  const [filter, setFilter] = useState("");
  const { data: tools, loading, error } = useQuery(fetchMcpTools);
  const shown = (tools ?? []).filter((tool) => matchesQuery(filter, tool.name, tool.description));
  return (
    <Fold title={plural("settingsForm.mcp.tools", count ?? 0)} open={open} onToggle={() => setOpen((v) => !v)}>
          {loading ? (
            <div className="flex justify-center py-6">
              <Spinner label={t("common.loading")} />
            </div>
          ) : error ? (
            <ErrorLine>{t("settingsPage.toolsFailed", { endpoint })}</ErrorLine>
          ) : (
            <>
              <SearchInput tip={t("tips.mcpPanel.filterTools")}
                value={filter}
                onChange={setFilter}
                label={t("settingsForm.mcp.filterTools")}
                clearLabel={t("common.clear")}
                className="mb-3 !max-w-none"
              />
              {shown.length === 0 ? (
                <EmptyState>{t("settingsForm.mcp.noTool")}</EmptyState>
              ) : (
                <ul className="max-h-96 divide-y divide-line overflow-y-auto rounded-md border border-line">
                  {shown.map((tool) => (
                    <li key={tool.name} className="px-3 py-2.5">
                      <div className="flex items-center justify-between gap-2">
                        <span className="truncate font-mono text-[13px] text-blue2">{tool.name}</span>
                        {tool.annotations?.readOnlyHint ? (
                          <span className="shrink-0 rounded-full border border-line px-2 py-0.5 text-[11.5px] text-muted">{t("mcp.readOnly")}</span>
                        ) : tool.annotations?.destructiveHint ? (
                          <span className="shrink-0 rounded-full bg-bad/15 px-2 py-0.5 text-[11.5px] text-bad">{t("mcp.destructive")}</span>
                        ) : null}
                      </div>
                      <p className="mt-0.5 text-[12.5px] leading-snug text-muted">{tool.description}</p>
                    </li>
                  ))}
                </ul>
              )}
            </>
          )}
    </Fold>
  );
}

export default function McpPanel({ enabled, authEnabled = false, port }: McpPanelProps) {
  const { t } = useI18n();
  const { origin, devPort } = backendOrigin(port);
  const endpoint = `${origin}/mcp`;
  const { state, copy } = useCopy();
  const [others, setOthers] = useState(false);
  const { data: tools } = useQuery(fetchMcpTools); // silent-read: the same read as the tool list above, which shows its failure

  if (!enabled) {
    return (
      <div className="space-y-3">
        <p className="text-[13px] leading-snug text-muted">{t("settingsPage.mcpNotMountedBody")}</p>
        <p className="text-[13px] text-muted">{t("mcp.turnOn")}</p>
        <CodeBlock label={t("settingsPage.envVarLabel")} code={"SPARK_PULSE_MCP_ENABLED=true spark-pulse start"} />
        <CodeBlock label="~/.config/spark-pulse/settings.json" code={'{\n  "mcp_enabled": true\n}'} />
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <div>
        <p className="text-[12.5px] text-muted">
          {devPort
            ? t("settingsPage.mcpDevServer", { devPort, endpoint })
            : authEnabled
              ? t("settingsForm.mcp.signedIn")
              : t("settingsForm.mcp.open")}
        </p>
        <div className="mt-2 flex items-center gap-2">
          <Code className="min-w-0 flex-1 truncate">{endpoint}</Code>
          <Button tip={null}
            size="sm"
            variant="ghost"
            icon={state === "copied" ? Check : Copy}
            onClick={() => void copy(endpoint)}
          >
            {state === "copied" ? t("common.copied") : state === "failed" ? t("common.copyFailed") : t("common.copy")}
          </Button>
        </div>
      </div>

      <CodeBlock label={t("settingsPage.addServerLabel")} code={`claude mcp add --transport http spark-pulse ${endpoint}`} />

      <Fold title={t("settingsForm.mcp.otherClients")} open={others} onToggle={() => setOthers((v) => !v)}>
        <div className="space-y-3">
        <p className="text-[13px] text-muted">{authEnabled ? t("mcp.remoteBodyOAuth") : t("mcp.remoteBodyOpen")}</p>
        <CodeBlock
          label="mcp.json"
          code={`{
  "mcpServers": {
    "spark-pulse": {
      "url": "${endpoint}"
    }
  }
}`}
        />
        <p className="text-[13px] text-muted">
          {t("mcp.stdioBody")} <Code>claude_desktop_config.json</Code>
          {authEnabled && <> {t("mcp.stdioSignIn")}</>}
        </p>
        <CodeBlock
          label="claude_desktop_config.json"
          code={`{
  "mcpServers": {
    "spark-pulse": {
      "command": "spark-pulse",
      "args": ["mcp"],
      "env": {
        "SPARK_PULSE_URL": "${origin}"
      }
    }
  }
}`}
        />
        </div>
      </Fold>

      {authEnabled && (
        <div>
          <p className="mb-2 text-[13.5px] font-medium">{t("mcp.clients")}</p>
          <ConnectedClients />
        </div>
      )}

      <ToolList endpoint={endpoint} count={tools ? tools.length : null} />
    </div>
  );
}
