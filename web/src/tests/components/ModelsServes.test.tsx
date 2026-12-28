/** What a model serves: a column in the catalogue, and a filter by kind. */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import ModelsPage from "@/pages/ModelsPage";
import type { ModelEntry } from "@/lib/types";

vi.mock("@/lib/api", () => ({
  fetchCache: vi.fn(() => Promise.resolve({ entries: [] })),
  cleanCache: vi.fn(),
  fetchImages: vi.fn(() => Promise.resolve([])),
  fetchOciRegistries: vi.fn(() => Promise.resolve([])),
  fetchModels: vi.fn(),
  fetchModelSources: vi.fn(() => Promise.resolve([])),
  fetchModelDownloads: vi.fn(() => Promise.resolve([])),
  startModelDownload: vi.fn(),
  cancelModelDownload: vi.fn(),
  cancelScheduledDeploy: vi.fn(),
  fetchScheduledDeploys: vi.fn(() => Promise.resolve([])),
  deleteModel: vi.fn(),
  fetchNodes: vi.fn(() => Promise.resolve([])),
  fetchModelPresence: vi.fn(() =>
    Promise.resolve({ local: true, local_state: "verified", local_filtered: false, nodes: [] }),
  ),
  syncModelToNodes: vi.fn(),
}));

import { fetchModels } from "@/lib/api";

const model = (id: string, serves?: string | null): ModelEntry =>
  ({
    id,
    source: "hf",
    source_type: "hf_cache",
    path: `/hub/${id}`,
    revision: "aaaabbbbccccdddd",
    revisions: [],
    size_bytes: 4 * 1024 ** 3,
    last_modified: null,
    config: null,
    referenced_by: [],
    serves,
  }) as ModelEntry;

const MODELS = [
  model("acme/chat-7b", "chat"),
  model("acme/chat-70b", "chat"),
  model("acme/embed-4b", "embedding"),
  model("acme/flux", "image"),
  model("acme/mystery", null),
];

function show() {
  return render(
    <MemoryRouter initialEntries={["/models"]}>
      <ModelsPage />
    </MemoryRouter>,
  );
}

const ids = () => screen.queryAllByTestId(/^model-/).map((row) => row.getAttribute("data-testid"));

describe("Models — what each one serves", () => {
  beforeEach(() => {
    vi.mocked(fetchModels).mockResolvedValue(MODELS);
  });

  it("has a Serves column that says chat too, and a dash where the kind is not known", async () => {
    show();
    const row = await screen.findByTestId("model-acme/chat-7b");
    expect(screen.getByRole("columnheader", { name: /Serves/ })).toBeInTheDocument();
    expect(within(row).getByTestId("serves-chip")).toHaveTextContent("Chat");
    expect(within(screen.getByTestId("model-acme/embed-4b")).getByTestId("serves-chip")).toHaveTextContent("Embeddings");
    const unknown = screen.getByTestId("model-acme/mystery");
    expect(within(unknown).queryByTestId("serves-chip")).toBeNull();
    expect(unknown).toHaveTextContent("—");
  });

  it("lists the kinds present, with counts, in the filter's order, and the unknown among them", async () => {
    show();
    await screen.findByTestId("model-acme/chat-7b");
    const filter = screen.getByLabelText("Kind");
    expect(within(filter).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "All kinds (5)",
      "Chat (2)",
      "Embeddings (1)",
      "Image (1)",
      "Unknown (1)",
    ]);
  });

  it("narrows the list to the chosen kind, and back to all", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByTestId("model-acme/chat-7b");
    const filter = screen.getByLabelText("Kind");

    await user.selectOptions(filter, "chat");
    expect(ids().sort()).toEqual(["model-acme/chat-70b", "model-acme/chat-7b"]);
    expect(screen.queryByTestId("model-acme/flux")).toBeNull();

    await user.selectOptions(filter, "unknown");
    expect(screen.getByTestId("model-acme/mystery")).toBeInTheDocument();
    expect(screen.queryByTestId("model-acme/chat-7b")).toBeNull();

    await user.selectOptions(filter, "all");
    expect(screen.getAllByTestId(/^model-/)).toHaveLength(5);
  });

  it("combines the kind with the search box", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByTestId("model-acme/chat-7b");

    await user.selectOptions(screen.getByLabelText("Kind"), "chat");
    await user.type(screen.getByRole("searchbox"), "70b");

    expect(screen.getByTestId("model-acme/chat-70b")).toBeInTheDocument();
    expect(screen.queryByTestId("model-acme/chat-7b")).toBeNull();
  });

  it("offers no filter when every model is of one kind", async () => {
    vi.mocked(fetchModels).mockResolvedValue([model("acme/a", "chat"), model("acme/b", "chat")]);
    show();
    await screen.findByTestId("model-acme/a");
    expect(screen.queryByLabelText("Kind")).toBeNull();
  });

  it("sorts by what a model serves from the column header", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByTestId("model-acme/chat-7b");

    await user.click(screen.getByRole("button", { name: /Serves/ }));
    expect(screen.getByRole("columnheader", { name: /Serves/ })).toHaveAttribute("aria-sort", "ascending");
    expect(ids().indexOf("model-acme/chat-7b")).toBeLessThan(ids().indexOf("model-acme/embed-4b"));
    expect(ids().indexOf("model-acme/embed-4b")).toBeLessThan(ids().indexOf("model-acme/flux"));

    await user.click(screen.getByRole("button", { name: /Serves/ }));
    expect(screen.getByRole("columnheader", { name: /Serves/ })).toHaveAttribute("aria-sort", "descending");
    expect(ids().indexOf("model-acme/flux")).toBeLessThan(ids().indexOf("model-acme/embed-4b"));
  });
});
