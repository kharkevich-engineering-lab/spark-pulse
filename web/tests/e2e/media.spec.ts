/** Pictures, clips and embeddings: the kinds of run that are not chat.
 *
 * Every other spec deploys a chat model, so none of what a recipe's `serves`
 * changes was looked at in a browser: the deploy form that hides the
 * language-model knobs, the benchmark launcher that asks for a picture's size
 * rather than a prompt length, and a Summary with a table for each kind. The
 * simulation serves all four — `vllm-omni` claims image and video, `vllm`
 * claims embedding — but ships no recipe for them, so the suite writes its
 * own through the custom-recipe API and removes them again.
 *
 * One run at a time: a simulated node's memory is as finite as a real one's,
 * and a second run beside a picture model is refused by the pre-flight.
 */

import { expect, test, type APIRequestContext, type Locator, type Page } from "@playwright/test";
import { expectNoCrash, gotoPage, openRun, readConfig } from "./helpers";

interface Recipe {
  /** The file's id under `custom/`, and the recipe id the API then lists. */
  file: string;
  id: string;
  name: string;
  yaml: string;
}

const recipe = (slug: string, name: string, serves: string, engines: string[], extra = ""): Recipe => ({
  file: `custom/e2e-${slug}`,
  id: `custom-e2e-${slug}`,
  name,
  yaml: [
    'recipe_version: "2"',
    `name: ${name}`,
    `model: e2e/${slug}`,
    `description: A ${serves} model the browser suite deploys.`,
    `serves: ${serves}`,
    `engine: ${engines[0]}`,
    "constraints: {solo_only: true}",
    "params: {host: 0.0.0.0}",
    "engines:",
    ...engines.map((engine) => `  ${engine}:\n    image: ${engine}${extra}`),
    "",
  ].join("\n"),
});

// The picture recipe states its memory: an engine with no fraction flag has
// no other claim before its first run.
const PICTURE = recipe("picture", "E2E Picture", "image", ["vllm-omni"], "\n    memory_gib: 20");
const CLIP = recipe("clip", "E2E Clip", "video", ["vllm-omni"]);
const EMBEDDING = recipe("embedding", "E2E Embedding", "embedding", ["vllm"]);
const CHAT = recipe("chat", "E2E Chat", "chat", ["vllm", "sglang"]);
// A voice model on a server of two stages, and a recogniser on vLLM.
const SPEECH = recipe(
  "speech",
  "E2E Speech",
  "speech",
  ["vllm-omni"],
  "\n    stages:\n      - {gpu_memory_utilization: 0.08}\n      - {gpu_memory_utilization: 0.08}",
);
const TRANSCRIPTION = recipe("transcription", "E2E Transcription", "transcription", ["vllm"]);
// Music on two engines: vLLM-Omni's speech API, and ACE-Step's jobs.
const MUSIC = recipe("music", "E2E Music", "music", ["ace-step", "vllm-omni"]);
// A System 1 model on Laya's own server: typed questions in, probabilities out.
const DECISION = recipe("decision", "E2E Decision", "decision", ["laya"]);
const RECIPES = [PICTURE, CLIP, EMBEDDING, CHAT, SPEECH, TRANSCRIPTION, MUSIC, DECISION];

/** Benchmarks this spec started, removed when it ends. */
const measured: string[] = [];

async function purgeRuns(request: APIRequestContext): Promise<void> {
  const ours = new Set(RECIPES.map((r) => r.id));
  for (let attempt = 0; attempt < 4; attempt++) {
    const all = (await (await request.get("/api/deployments")).json()) as {
      id: string;
      recipe_id: string;
    }[];
    const mine = all.filter((d) => ours.has(d.recipe_id));
    if (mine.length === 0) return;
    for (const run of mine) await request.delete(`/api/deployments/${run.id}`);
  }
}

/** Start `recipe` alone on the node and wait until it serves. */
async function deploy(request: APIRequestContext, r: Recipe, engine?: string): Promise<string> {
  await purgeRuns(request);
  const created = await request.post("/api/deployments", {
    data: { recipe_id: r.id, name: r.name, params: {}, allow_missing_model: true, engine },
  });
  expect(created.ok(), `deploying ${r.id}: ${await created.text()}`).toBeTruthy();
  const { id } = (await created.json()) as { id: string };
  await expect
    .poll(async () => ((await (await request.get(`/api/deployments/${id}`)).json()) as { phase: string }).phase)
    .toBe("running");
  return id;
}

/** Benchmark a serving run over the API and wait for the figures. */
async function measure(
  request: APIRequestContext,
  r: Recipe,
  deploymentId: string,
  params: Record<string, unknown> = {},
): Promise<Record<string, unknown>> {
  const started = await request.post("/api/benchmarks", {
    data: { deployment_id: deploymentId, recipe_id: r.id, recipe_name: r.name, params },
  });
  expect(started.ok(), `benchmarking ${r.id}: ${await started.text()}`).toBeTruthy();
  const { benchmark_id: id } = (await started.json()) as { benchmark_id: string };
  measured.push(id);
  let record = { status: "running", results: {} as Record<string, unknown> };
  await expect
    .poll(async () => {
      record = await (await request.get(`/api/benchmarks/${id}`)).json();
      return record.status;
    })
    .toBe("completed");
  return record.results;
}

/** One summary row, whichever shape the width draws: a table row at 900px
 *  and over, a card under it. */
function summaryRow(page: Page, key: string): Locator {
  return page.locator(
    `[data-testid="summary-row-${key}"]:visible, [data-testid="summary-card-${key}"]:visible`,
  );
}

async function openSummary(page: Page): Promise<void> {
  await gotoPage(page, "/benchmarking");
  await page.getByRole("tab", { name: /^Summary/ }).click();
}

test.describe.configure({ mode: "serial" });

test.beforeAll(async ({ request }) => {
  for (const r of RECIPES) {
    const saved = await request.put(`/api/custom-files/recipes/${r.file}`, {
      data: { content: r.yaml },
    });
    expect(saved.ok(), `saving ${r.file}: ${await saved.text()}`).toBeTruthy();
  }
});

test.afterAll(async ({ request }) => {
  await purgeRuns(request);
  for (const id of measured) await request.delete(`/api/benchmarks/${id}`);
  for (const r of RECIPES) await request.delete(`/api/custom-files/recipes/${r.file}`);
});

test("lists what each recipe serves, and says nothing for chat", async ({ page, request }) => {
  const listed = (await (await request.get("/api/recipes")).json()) as {
    id: string;
    serves: string;
    memory_gib?: number;
  }[];
  const byId = new Map(listed.map((r) => [r.id, r]));
  expect(byId.get(PICTURE.id)?.serves).toBe("image");
  expect(byId.get(CLIP.id)?.serves).toBe("video");
  expect(byId.get(EMBEDDING.id)?.serves).toBe("embedding");
  expect(byId.get(CHAT.id)?.serves).toBe("chat");
  // What a run takes, stated by the recipe, reaches the list — and only for
  // the recipe that states it.
  expect(byId.get(PICTURE.id)?.memory_gib).toBe(20);
  expect(byId.get(CLIP.id)).not.toHaveProperty("memory_gib");

  await gotoPage(page, "/recipes");
  // A table row at desktop widths; under them a card, which is itself the
  // button that opens the recipe. The kind is on both.
  const entry = (r: Recipe) =>
    page
      .getByTestId(`recipe-row-${r.id}`)
      .or(page.getByRole("button", { name: new RegExp(`^${r.name}\\b`) }))
      .filter({ visible: true })
      .first();
  await expect(entry(PICTURE)).toContainText("Image");
  await expect(entry(CLIP)).toContainText("Video");
  await expect(entry(EMBEDDING)).toContainText("Embeddings");
  // Chat is what a recipe serves unless it says otherwise, and is not named.
  for (const kind of ["Image", "Video", "Embeddings"]) {
    await expect(entry(CHAT)).not.toContainText(kind);
  }
  await expectNoCrash(page);
});

test("narrows the recipes to one kind and back", async ({ page }) => {
  await gotoPage(page, "/recipes");
  const entry = (r: Recipe) =>
    page
      .getByTestId(`recipe-row-${r.id}`)
      .or(page.getByRole("button", { name: new RegExp(`^${r.name}\\b`) }))
      .filter({ visible: true });
  // A row holds its name as a button too, so "shown" is the first match.
  const kind = page.getByRole("combobox", { name: "Kind" });
  await expect(kind.locator("option", { hasText: /^Image \(\d+\)$/ })).toHaveCount(1);

  await kind.selectOption("image");
  await expect(entry(PICTURE).first()).toBeVisible();
  await expect(entry(CHAT)).toHaveCount(0);
  await expect(entry(CLIP)).toHaveCount(0);

  await kind.selectOption("chat");
  await expect(entry(CHAT).first()).toBeVisible();
  await expect(entry(PICTURE)).toHaveCount(0);

  await kind.selectOption("all");
  await expect(entry(PICTURE).first()).toBeVisible();
  await expect(entry(CHAT).first()).toBeVisible();
  await expectNoCrash(page);
});

test("shows a picture recipe's deploy form without the language-model knobs", async ({ page }) => {
  const openOptions = async (name: string) => {
    await gotoPage(page, "/recipes");
    await page.getByRole("button", { name: new RegExp(name) }).first().click();
    await expect(page.getByRole("heading", { name, exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Deploy options" }).click();
    await expect(page.getByText("Extra args", { exact: true })).toBeVisible();
  };

  // An image engine reads neither parallelism nor a memory fraction: a field
  // for one would be a control wired to nothing.
  await openOptions(PICTURE.name);
  await expect(page.getByText("API port", { exact: true })).toBeVisible();
  await expect(page.getByText("Tensor parallel", { exact: true })).toHaveCount(0);
  await expect(page.getByText("Pipeline parallel", { exact: true })).toHaveCount(0);
  await expect(page.getByLabel(/GPU memory/)).toHaveCount(0);

  // The same form for a chat recipe still has them.
  await openOptions(CHAT.name);
  await expect(page.getByText("Tensor parallel", { exact: true })).toBeVisible();
  await expect(page.getByText("Pipeline parallel", { exact: true })).toBeVisible();
  await expect(page.getByLabel(/GPU memory/)).toBeVisible();
  await expectNoCrash(page);
});

test("benchmarks a picture run from the run, asking for what a picture has", async ({
  page,
  request,
}) => {
  const config = await readConfig(request);
  test.skip(!config.benchmarking_enabled, "benchmarking is off on this backend");
  const id = await deploy(request, PICTURE);

  await gotoPage(page, "/jobs");
  await (await openRun(page, id)).getByRole("button", { name: "Benchmark" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("heading", { name: "Benchmark this run" })).toBeVisible();
  const fields = dialog.getByTestId("benchmark-media-fields");
  await expect(fields.getByLabel("Pictures")).toHaveAttribute("placeholder", "3");
  await expect(fields.getByLabel("Size")).toHaveAttribute("placeholder", "1024x1024");
  // Steps are the model's to choose unless the operator names them.
  await expect(fields.getByLabel("Steps")).toHaveAttribute("placeholder", "server's");
  // A clip's length and llama-benchy's prompt sizes are not a picture's.
  await expect(dialog.getByLabel("Clip length, seconds")).toHaveCount(0);
  await expect(dialog.getByText("Context length")).toHaveCount(0);

  await fields.getByLabel("Steps").fill("4");
  const posted = page.waitForRequest(
    (r) => r.method() === "POST" && new URL(r.url()).pathname === "/api/benchmarks",
  );
  await dialog.getByRole("button", { name: "Run" }).click();
  const body = (await posted).postDataJSON() as { deployment_id: string; params: object };
  // Only what was typed is sent: an empty field is the default, not a value.
  expect(body.deployment_id).toBe(id);
  expect(body.params).toEqual({ steps: 4 });
  await expect(dialog).toHaveCount(0);

  // The run then says what it measured in a picture's own terms: seconds for
  // one, where a chat run has tokens a second.
  let benchmarks: { benchmark_id: string; status: string }[] = [];
  await expect
    .poll(async () => {
      benchmarks = await (await request.get(`/api/benchmarks/recipe/${PICTURE.id}`)).json();
      return benchmarks.some((b) => b.status === "completed");
    })
    .toBe(true);
  measured.push(...benchmarks.map((b) => b.benchmark_id));
  await page.reload();
  const detail = page.getByTestId(`run-detail-${id}`);
  await expect(detail.getByText(/^\d+\.\d s \/ picture$/)).toBeVisible();
  await expect(detail.getByText(/tok\/s/)).toHaveCount(0);
  await expectNoCrash(page);
});

test("shows a picture run the requests it finished, and no language-model gauges", async ({
  page,
  request,
}) => {
  const id = await deploy(request, PICTURE);
  await gotoPage(page, `/jobs/${id}`);
  const detail = page.getByTestId(`run-detail-${id}`);
  await expect(detail).toBeVisible();

  // An image engine counts requests. The sampler sweeps every five seconds,
  // so the first reading is a moment away.
  await expect(detail.getByText("Finished", { exact: true })).toBeVisible({ timeout: 30_000 });
  await expect(detail.getByText("Running", { exact: true }).last()).toBeVisible();
  await expect(detail.getByText("Queued", { exact: true })).toBeVisible();
  // It has no KV cache and nothing to preempt: cells that could only ever
  // read a dash are not drawn for it.
  await expect(detail.getByText("KV cache", { exact: true })).toHaveCount(0);
  await expect(detail.getByText("Preemptions", { exact: true })).toHaveCount(0);
  // Its "running" may include what waits its turn, and the cell says so.
  await expect(detail.getByTitle(/may count the ones waiting their turn/)).toBeVisible();
  await expectNoCrash(page);
});

test("asks a clip run for its length and an embedding run for its batches", async ({
  page,
  request,
}) => {
  const config = await readConfig(request);
  test.skip(!config.benchmarking_enabled, "benchmarking is off on this backend");

  const launcher = async (r: Recipe) => {
    const id = await deploy(request, r);
    await gotoPage(page, "/jobs");
    await (await openRun(page, id)).getByRole("button", { name: "Benchmark" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByRole("heading", { name: "Benchmark this run" })).toBeVisible();
    return dialog;
  };

  const clip = await launcher(CLIP);
  await expect(clip.getByLabel("Clips")).toHaveAttribute("placeholder", "1");
  await expect(clip.getByLabel("Clip length, seconds")).toBeVisible();
  await expect(clip.getByLabel("Pictures")).toHaveCount(0);
  await expect(clip.getByTestId("benchmark-embedding-fields")).toHaveCount(0);
  await clip.getByRole("button", { name: "Cancel" }).click();

  const embedding = await launcher(EMBEDDING);
  const fields = embedding.getByTestId("benchmark-embedding-fields");
  await expect(fields.getByLabel("Requests")).toHaveAttribute("placeholder", "20");
  await expect(fields.getByLabel("Texts per request")).toHaveAttribute("placeholder", "16");
  await expect(fields.getByLabel("Words per text")).toHaveAttribute("placeholder", "128");
  await expect(embedding.getByTestId("benchmark-media-fields")).toHaveCount(0);
  await expect(embedding.getByText("Context length")).toHaveCount(0);
  await embedding.getByRole("button", { name: "Cancel" }).click();
  await expectNoCrash(page);
});

test("gives each kind its own summary table, and a recipe a row per engine", async ({
  page,
  request,
}) => {
  const config = await readConfig(request);
  test.skip(!config.benchmarking_enabled, "benchmarking is off on this backend");
  test.setTimeout(120_000);

  await measure(request, PICTURE, await deploy(request, PICTURE), { steps: 4 });
  const clip = await measure(request, CLIP, await deploy(request, CLIP));
  const embedding = await measure(request, EMBEDDING, await deploy(request, EMBEDDING));
  const onVllm = await measure(request, CHAT, await deploy(request, CHAT, "vllm"));
  const onSglang = await measure(request, CHAT, await deploy(request, CHAT, "sglang"));
  await purgeRuns(request);
  expect(onVllm.engine).toBe("vllm");
  expect(onSglang.engine).toBe("sglang");

  // The newest result of a recipe keeps the recipe's id as its key; another
  // engine's newest is keyed by recipe and engine.
  const latest = (await (await request.get("/api/benchmarks/latest-by-recipe")).json()) as Record<
    string,
    { results: { engine?: string } }
  >;
  expect(latest[CHAT.id].results.engine).toBe("sglang");
  expect(latest[`${CHAT.id}@vllm`].results.engine).toBe("vllm");

  await openSummary(page);
  const desktop = await page.getByTestId("summary-table").isVisible();

  // One table per kind, each with the columns of that kind and no other's.
  if (desktop) {
    const headers = (kind: string) =>
      page.getByTestId(`summary-${kind}`).getByRole("columnheader").allInnerTexts();
    const upper = (labels: string[]) => labels.map((l) => l.toUpperCase());
    const host = ["PEAK NODE MEMORY", "PEAK GPU MEMORY", "GPU BUSY", "GPU POWER"];
    expect(upper(await headers("chat"))).toEqual(
      expect.arrayContaining(["THROUGHPUT", "PRE-FILL SPEED", "GPU ENERGY / RUN", ...host]),
    );
    expect(upper(await headers("image"))).toEqual(
      expect.arrayContaining(["PER PICTURE", "SIZE", "STEPS", "MEGAPIXELS / S", "PER STEP", ...host]),
    );
    expect(upper(await headers("video"))).toEqual(
      expect.arrayContaining(["PER CLIP", "CLIP LENGTH", "SIZE", "FRAMES / S", ...host]),
    );
    expect(upper(await headers("embedding"))).toEqual(
      expect.arrayContaining(["TEXTS / S", "TOKENS / S", "VECTOR SIZE", "GPU ENERGY / REQUEST", ...host]),
    );
    expect(upper(await headers("image"))).not.toContain("THROUGHPUT");
    expect(upper(await headers("chat"))).not.toContain("PER PICTURE");
  } else {
    // Under 900px a row is a card that names each of its own figures.
    await expect(summaryRow(page, EMBEDDING.id)).toContainText("Vector size");
    await expect(summaryRow(page, EMBEDDING.id)).toContainText("Peak GPU memory");
    await expect(summaryRow(page, PICTURE.id)).toContainText("Megapixels / s");
    await expect(summaryRow(page, PICTURE.id)).not.toContainText("Throughput");
  }

  // A picture: what was asked for, and the speeds that follow from it.
  const picture = summaryRow(page, PICTURE.id);
  await expect(picture).toContainText(PICTURE.name);
  await expect(picture).toContainText("1024x1024");
  await expect(picture).toContainText(/\d\.\d s/);

  // A clip asked for in seconds names no frame size: the row shows the size
  // and the frames the clip itself came back with, and no step count.
  const clipRow = summaryRow(page, CLIP.id);
  expect(clip.settings).toEqual({ seconds: 3 });
  await expect(clipRow).toContainText(String(clip.clip_size));
  await expect(clipRow).toContainText(`${clip.clip_frames} f`);
  await expect(clipRow).toContainText("—");

  // An embedding: texts a second and the width of the vector.
  const embeddingRow = summaryRow(page, EMBEDDING.id);
  await expect(embeddingRow).toContainText(String(embedding.dimensions));

  // The chat recipe ran on two engines: two rows, each named by its engine.
  const newest = summaryRow(page, CHAT.id);
  const other = summaryRow(page, `${CHAT.id}@vllm`);
  await expect(newest).toContainText(CHAT.name);
  await expect(newest).toContainText("sglang");
  await expect(other).toContainText(CHAT.name);
  await expect(other).toContainText("vllm");
  // A recipe with one row is not labelled with its engine.
  await expect(picture).not.toContainText("vllm-omni");
  await expectNoCrash(page);
});

test("benchmarks speech and transcription, each in its own table", async ({ page, request }) => {
  const config = await readConfig(request);
  test.skip(!config.benchmarking_enabled, "benchmarking is off on this backend");
  test.setTimeout(120_000);

  // A voice server built of stages is started with them on its command line.
  const voiceRun = await deploy(request, SPEECH);
  const record = (await (await request.get(`/api/deployments/${voiceRun}`)).json()) as {
    launch_command?: string;
    command?: string;
  };
  expect(JSON.stringify(record)).toContain("--stage-overrides");

  // The launcher asks a speech run for a voice and a phrase, not for tokens.
  await gotoPage(page, "/jobs");
  await (await openRun(page, voiceRun)).getByRole("button", { name: "Benchmark" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByTestId("benchmark-speech-fields")).toBeVisible();
  await expect(dialog.getByLabel("Phrases")).toHaveAttribute("placeholder", "8");
  await expect(dialog.getByText("Context length")).toHaveCount(0);
  await dialog.getByRole("button", { name: "Cancel" }).click();

  const spoken = await measure(request, SPEECH, voiceRun);
  expect(spoken.kind).toBe("speech");
  expect(spoken.first_audio_seconds).not.toBeNull();
  const heard = await measure(request, TRANSCRIPTION, await deploy(request, TRANSCRIPTION), {
    language: "ru",
  });
  expect(heard.kind).toBe("transcription");
  expect((heard.settings as { language: string }).language).toBe("ru");
  await purgeRuns(request);

  await openSummary(page);
  const speechRow = summaryRow(page, SPEECH.id);
  await expect(speechRow).toContainText(SPEECH.name);
  await expect(speechRow).toContainText(/\d+ ms/);
  const heardRow = summaryRow(page, TRANSCRIPTION.id);
  await expect(heardRow).toContainText(TRANSCRIPTION.name);
  await expect(heardRow).toContainText(/\d+\.\d%/);
  if (await page.getByTestId("summary-table").isVisible()) {
    const headers = (kind: string) =>
      page.getByTestId(`summary-${kind}`).getByRole("columnheader").allInnerTexts();
    const upper = (labels: string[]) => labels.map((l) => l.toUpperCase());
    expect(upper(await headers("speech"))).toEqual(
      expect.arrayContaining(["WORK PER AUDIO SECOND", "FIRST SOUND", "PEAK NODE MEMORY"]),
    );
    expect(upper(await headers("transcription"))).toEqual(
      expect.arrayContaining(["WORK PER AUDIO SECOND", "WORD ERROR RATE", "API"]),
    );
  }
  await expectNoCrash(page);
});

test("benchmarks music on either engine into one table, a row each", async ({ page, request }) => {
  const config = await readConfig(request);
  test.skip(!config.benchmarking_enabled, "benchmarking is off on this backend");
  test.setTimeout(120_000);

  const songRun = await deploy(request, MUSIC, "ace-step");
  await gotoPage(page, "/jobs");
  await (await openRun(page, songRun)).getByRole("button", { name: "Benchmark" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByTestId("benchmark-music-fields")).toBeVisible();
  await expect(dialog.getByLabel("Song length, seconds")).toHaveAttribute("placeholder", "30");
  await dialog.getByRole("button", { name: "Cancel" }).click();

  const onAce = await measure(request, MUSIC, songRun, { seconds: 20 });
  const onOmni = await measure(request, MUSIC, await deploy(request, MUSIC, "vllm-omni"));
  await purgeRuns(request);
  expect(onAce.engine).toBe("ace-step");
  expect(onOmni.engine).toBe("vllm-omni");
  expect(onAce.audio_seconds).toBe(20);

  await openSummary(page);
  await expect(summaryRow(page, MUSIC.id)).toContainText("vllm-omni");
  await expect(summaryRow(page, `${MUSIC.id}@ace-step`)).toContainText("ace-step");
  await expect(summaryRow(page, `${MUSIC.id}@ace-step`)).toContainText("20.0 s");
  await expectNoCrash(page);
});

test("benchmarks a decision run into a table of accuracy and calibration", async ({ page, request }) => {
  const config = await readConfig(request);
  test.skip(!config.benchmarking_enabled, "benchmarking is off on this backend");
  test.setTimeout(120_000);

  const decisionRun = await deploy(request, DECISION, "laya");
  await gotoPage(page, "/jobs");
  const row = await openRun(page, decisionRun);
  // The copy button asks it typed questions, not for a chat completion.
  await expect(row.getByRole("button", { name: "Copy a curl that asks this run two questions about a message" })).toBeVisible();
  await row.getByRole("button", { name: "Benchmark" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByTestId("benchmark-decision-fields")).toBeVisible();
  await expect(dialog.getByLabel("Questions per batch")).toHaveAttribute("placeholder", "10");
  await dialog.getByRole("button", { name: "Cancel" }).click();

  const results = await measure(request, DECISION, decisionRun, { language: "ru", batch_size: 4 });
  await purgeRuns(request);
  expect(results.engine).toBe("laya");
  expect(results.api).toBe("systemone");
  expect(results.questions_scored).toBeGreaterThan(0);

  await openSummary(page);
  const decided = summaryRow(page, DECISION.id);
  await expect(decided).toContainText("89.2%");
  await expect(decided).toContainText("0.146 → 0.142");
  // The narrow screen draws rows as cards, with no column headers.
  if (await page.getByTestId("summary-table").isVisible()) {
    const heads = await page.getByTestId("summary-decision").getByRole("columnheader").allInnerTexts();
    expect(heads.map((h) => h.toUpperCase())).toEqual(
      expect.arrayContaining(["ACCURACY", "ECE (RAW → FITTED)", "BATCH, P50", "GPU ENERGY / QUESTION"]),
    );
  }
  await expectNoCrash(page);
});

test("refuses to compare a picture's seconds with an embedding's texts", async ({
  page,
  request,
}) => {
  const config = await readConfig(request);
  test.skip(!config.benchmarking_enabled, "benchmarking is off on this backend");

  const ofRecipe = async (r: Recipe) =>
    (
      (await (await request.get(`/api/benchmarks/recipe/${r.id}`)).json()) as {
        benchmark_id: string;
        status: string;
      }[]
    ).filter((b) => b.status === "completed")[0].benchmark_id;
  const refused = await request.post("/api/benchmarks/compare", {
    data: { run_ids: [await ofRecipe(PICTURE), await ofRecipe(EMBEDDING)] },
  });
  expect(refused.status()).toBe(409);
  expect(((await refused.json()) as { detail: string }).detail).toContain("different kinds");

  await gotoPage(page, "/benchmarking");
  await expect(page.getByRole("tab", { name: /^History/ })).toBeVisible();
  await page.getByRole("checkbox", { name: PICTURE.name }).first().check();
  await page.getByRole("checkbox", { name: EMBEDDING.name }).first().check();
  await page.getByRole("button", { name: "Compare selected" }).click();
  await expect(page.getByText(/measured different kinds of work/)).toBeVisible();
  await expect(page.getByTestId("comparison")).toHaveCount(0);
  await expectNoCrash(page);
});
