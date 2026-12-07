/** The MCP tab: where the endpoint is, and how to point a client at it.
 *
 * The page's own tests cover the tool list and the two origin branches. What
 * is here is the rest of the tab: the state where MCP is *off*, where every
 * snippet would be a lie because there is nothing to connect to, and the
 * setup guides — collapsed until asked for, and each carrying the endpoint the
 * tab just derived rather than a placeholder somebody has to replace.
 */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import SettingsMcp, { type McpTool } from "@/components/SettingsMcp";
import { fetchMcpGrants, revokeMcpGrant } from "@/lib/api";

vi.mock("@/lib/api", () => ({
  fetchMcpGrants: vi.fn(),
  revokeMcpGrant: vi.fn(),
}));

/** jsdom serves this suite from http://localhost:3000, and the backend says
 *  8100 — so these tests are looking at the dev server, which is the case an
 *  operator gets wrong by copying the browser's own origin. */
const ENDPOINT = "http://localhost:8100/mcp";

function stubTools(tools: McpTool[]) {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ jsonrpc: "2.0", id: 1, result: { tools } }),
    }),
  );
}

describe("SettingsMcp when the endpoint is mounted", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    stubTools([{ name: "get_memory", description: "Get GPU / CPU / disk memory stats" }]);
  });

  it("reports the server as active with its transport", async () => {
    render(<SettingsMcp enabled port={8100} />);

    expect(await screen.findByText("Active")).toBeInTheDocument();
    expect(screen.getByText("Streamable HTTP · MCP 2026-07-28 and 2025")).toBeInTheDocument();
    expect(screen.getByText(ENDPOINT)).toBeInTheDocument();
  });

  /** The page asks the way a 2026-07-28 client does — version and
   *  capabilities in `_meta`, mirrored into the headers the server checks —
   *  so a server that refuses modern requests would show up here first. */
  it("asks for the tools as a modern client", async () => {
    render(<SettingsMcp enabled port={8100} />);
    await screen.findByText("get_memory");

    const [url, init] = vi.mocked(fetch).mock.calls[0] as [string, RequestInit];
    expect(url).toBe(ENDPOINT);
    const headers = init.headers as Record<string, string>;
    expect(headers["MCP-Protocol-Version"]).toBe("2026-07-28");
    expect(headers["Mcp-Method"]).toBe("tools/list");
    const body = JSON.parse(init.body as string);
    expect(body.params._meta["io.modelcontextprotocol/protocolVersion"]).toBe("2026-07-28");
    expect(body.params._meta["io.modelcontextprotocol/clientCapabilities"]).toEqual({});
  });

  it("marks read-only and destructive tools", async () => {
    stubTools([
      { name: "list_recipes", annotations: { readOnlyHint: true } },
      { name: "stop_deployment", annotations: { readOnlyHint: false, destructiveHint: true } },
      { name: "create_deployment", annotations: { readOnlyHint: false, destructiveHint: false } },
    ]);
    render(<SettingsMcp enabled port={8100} />);
    await screen.findByText("list_recipes");

    expect(screen.getByText("read-only")).toBeInTheDocument();
    expect(screen.getByText("destructive")).toBeInTheDocument();
    expect(screen.getAllByText(/read-only|destructive/)).toHaveLength(2);
  });

  it("keeps the setup guides collapsed until one is asked for", async () => {
    const user = userEvent.setup();
    render(<SettingsMcp enabled port={8100} />);
    await screen.findByText("Active");

    expect(screen.queryByText("mcp.json", { selector: "span" })).toBeNull();

    await user.click(screen.getByRole("button", { name: /remote HTTP/ }));

    expect(screen.getByText("mcp.json", { selector: "span" })).toBeInTheDocument();
    // The snippet carries the endpoint the tab just derived, not a placeholder.
    expect(screen.getByText(new RegExp(`"${ENDPOINT}"`))).toBeInTheDocument();
  });

  it("closes a guide that was opened", async () => {
    const user = userEvent.setup();
    render(<SettingsMcp enabled port={8100} />);
    await screen.findByText("Active");

    const guide = screen.getByRole("button", { name: /remote HTTP/ });
    await user.click(guide);
    expect(guide).toHaveAttribute("aria-expanded", "true");

    await user.click(guide);
    expect(guide).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("mcp.json", { selector: "span" })).toBeNull();
  });

  /** Sign-in is off: MCP is as open as the rest of the API, so no snippet
   *  carries a credential and nothing asks for a token. */
  it("gives Claude Code the endpoint and nothing else while sign-in is off", async () => {
    const user = userEvent.setup();
    render(<SettingsMcp enabled port={8100} />);
    await screen.findByText("Active");

    expect(screen.getByText("Open while sign-in is off")).toBeInTheDocument();
    expect(screen.getByText("Not needed while sign-in is off")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^Claude Code/ }));

    const snippet = screen.getByText(
      new RegExp(`claude mcp add --transport http spark-pulse ${ENDPOINT}`),
    );
    expect(snippet.textContent).not.toMatch(/Authorization/);
    expect(screen.getByText(/nothing to send/)).toBeInTheDocument();
  });

  /** A config snippet that cannot be copied is a config snippet that gets
   *  mistyped. */
  it("copies a snippet to the clipboard and confirms it did", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    const user = userEvent.setup();
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });

    render(<SettingsMcp enabled port={8100} />);
    await screen.findByText("Active");
    await user.click(screen.getByRole("button", { name: /curl — quick test/ }));

    const block = screen.getByText("discover the server").closest("div")!.parentElement!;
    await user.click(within(block).getByRole("button", { name: /copy/i }));

    expect(writeText).toHaveBeenCalledWith(expect.stringContaining(ENDPOINT));
    expect(writeText).toHaveBeenCalledWith(expect.stringContaining("server/discover"));
    expect(await screen.findByText("Copied")).toBeInTheDocument();
  });

  /** The stdio bridge reaches the control plane over the network, so the
   *  snippet names the backend's origin rather than assuming the client runs
   *  on the control node — and, sign-in off, no token. */
  it("offers the stdio bridge pointed at this control plane", async () => {
    const user = userEvent.setup();
    render(<SettingsMcp enabled port={8100} />);
    await screen.findByText("Active");

    await user.click(screen.getByRole("button", { name: /stdio/ }));

    expect(screen.getByText(/"SPARK_PULSE_URL": "http:\/\/localhost:8100"/)).toBeInTheDocument();
    expect(screen.queryByText(/SPARK_PULSE_MCP_TOKEN/)).toBeNull();
    expect(fetchMcpGrants).not.toHaveBeenCalled();
  });
});

/** Sign-in on: an HTTP client signs in through OAuth and shows up under
 *  *Connected clients*; only the stdio bridge and curl carry the token. */
describe("SettingsMcp while sign-in is on", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    stubTools([]);
    vi.mocked(fetchMcpGrants).mockResolvedValue({
      enabled: true,
      grants: [
        {
          client_id: "sp-abc",
          client_name: "Claude Code",
          user: "op@example.test",
          last_used: 1_700_000_000,
          scope: "mcp",
        },
      ],
    });
    vi.mocked(revokeMcpGrant).mockResolvedValue(undefined);
  });

  it("says clients sign in with OAuth, and Claude Code needs only the URL", async () => {
    const user = userEvent.setup();
    render(<SettingsMcp enabled authEnabled port={8100} />);
    await screen.findByText("Active");

    expect(screen.getByText("Sign in with OAuth")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^Claude Code/ }));
    expect(screen.getByText(/opens your browser to sign in/)).toBeInTheDocument();
    const snippet = screen.getByText(
      new RegExp(`claude mcp add --transport http spark-pulse ${ENDPOINT}`),
    );
    expect(snippet.textContent).not.toMatch(/Authorization/);
  });

  it("gives the stdio bridge and curl the token, since neither can sign in", async () => {
    const user = userEvent.setup();
    render(<SettingsMcp enabled authEnabled port={8100} />);
    await screen.findByText("Active");

    await user.click(screen.getByRole("button", { name: /stdio/ }));
    expect(screen.getByText(/"SPARK_PULSE_MCP_TOKEN": "YOUR_TOKEN"/)).toBeInTheDocument();
    expect(screen.getByText(/cannot sign in through a browser/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /curl — quick test/ }));
    expect(screen.getAllByText(/Authorization: Bearer YOUR_TOKEN/).length).toBe(2);
  });

  it("lists the connected clients and disconnects one", async () => {
    const user = userEvent.setup();
    render(<SettingsMcp enabled authEnabled port={8100} />);

    expect(await screen.findByText("Claude Code", { selector: "p" })).toBeInTheDocument();
    expect(screen.getByText(/op@example.test · last signed in/)).toBeInTheDocument();

    vi.mocked(fetchMcpGrants).mockResolvedValue({ enabled: true, grants: [] });
    await user.click(screen.getByRole("button", { name: "Disconnect" }));

    expect(revokeMcpGrant).toHaveBeenCalledWith("sp-abc");
    expect(await screen.findByText("No client has connected yet.")).toBeInTheDocument();
  });

  it("says so when a disconnect fails", async () => {
    vi.mocked(revokeMcpGrant).mockRejectedValue(new Error("500"));
    const user = userEvent.setup();
    render(<SettingsMcp enabled authEnabled port={8100} />);

    await user.click(await screen.findByRole("button", { name: "Disconnect" }));
    expect(await screen.findByText("Could not disconnect the client.")).toBeInTheDocument();
  });

  it("names a client by its id when it gave no name", async () => {
    vi.mocked(fetchMcpGrants).mockResolvedValue({
      enabled: true,
      grants: [{ client_id: "sp-x", client_name: "", user: "op", last_used: 0, scope: "mcp" }],
    });
    render(<SettingsMcp enabled authEnabled port={8100} />);
    expect(await screen.findByText("sp-x")).toBeInTheDocument();
  });

  it("says so when the clients cannot be read", async () => {
    vi.mocked(fetchMcpGrants).mockRejectedValue(new Error("401"));
    render(<SettingsMcp enabled authEnabled port={8100} />);
    expect(await screen.findByText("Could not read the connected clients.")).toBeInTheDocument();
  });
});

/** `app.py` mounts `/mcp` only when `config.mcp_enabled`, so a tab that
 *  hardcoded "Active" handed the operator an endpoint that answers 404 and no
 *  way to find out why. */
describe("SettingsMcp when the endpoint is not mounted", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    stubTools([]);
  });

  it("says MCP is off, and how to turn it on, instead of offering an endpoint", async () => {
    render(<SettingsMcp enabled={false} port={8100} />);

    expect(await screen.findByText("Disabled")).toBeInTheDocument();
    expect(screen.getByText("The MCP endpoint is not mounted.")).toBeInTheDocument();
    expect(screen.getByText(/a client pointed there would be refused/)).toBeInTheDocument();

    // Both ways to enable it, and the restart that makes it take effect.
    expect(screen.getByText(/SPARK_PULSE_MCP_ENABLED=true spark-pulse start/)).toBeInTheDocument();
    expect(screen.getByText(/"mcp_enabled": true/)).toBeInTheDocument();
    expect(screen.getByText(/then restart Spark Pulse/)).toBeInTheDocument();

    // And nothing that looks like something a client could connect to.
    expect(screen.queryByText(ENDPOINT)).toBeNull();
    expect(screen.queryByText(/Streamable HTTP/)).toBeNull();
    expect(screen.queryByRole("button", { name: /Claude Code/ })).toBeNull();
  });

  /** The tools are still worth documenting — they are what turning it on would
   *  expose — but the page has to say none of them can be called. */
  it("still documents the tools while saying none of them can be called", async () => {
    stubTools([{ name: "list_recipes", description: "List all deployment recipes" }]);
    render(<SettingsMcp enabled={false} port={8100} />);

    expect(await screen.findByRole("heading", { name: "Tools (1)" })).toBeInTheDocument();
    // The first sentence is the line; the rest is one hover away.
    expect(screen.getByText(/These are what MCP would expose\./)).toBeInTheDocument();
    fireEvent.mouseEnter(screen.getByRole("button", { name: "More about this" }).parentElement!);
    expect(screen.getByRole("tooltip")).toHaveTextContent(
      "These are what MCP would expose. None of them can be called while it is disabled.",
    );
  });
});

describe("SettingsMcp tool list", () => {
  beforeEach(() => vi.clearAllMocks());

  /** A JSON-RPC error is a 200 with an `error` member, so "the response was
   *  OK" is not the same as "the call worked". */
  it("treats a JSON-RPC error as a failure rather than an empty list", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ jsonrpc: "2.0", id: 1, error: { code: -32001, message: "Unauthorized" } }),
      }),
    );
    render(<SettingsMcp enabled port={8100} />);

    expect(await screen.findByText(`Could not read the tool list from ${ENDPOINT}.`)).toBeInTheDocument();
  });

  it("reports an empty list as empty rather than as a failure", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: true, json: async () => ({ jsonrpc: "2.0", id: 1, result: {} }) }),
    );
    render(<SettingsMcp enabled port={8100} />);

    expect(await screen.findByRole("heading", { name: "Tools (0)" })).toBeInTheDocument();
    expect(screen.queryByText(/Could not read the tool list/)).toBeNull();
  });
});
