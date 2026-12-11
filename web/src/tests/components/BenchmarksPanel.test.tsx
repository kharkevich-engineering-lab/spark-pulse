/** The benchmarks tab: runs, the summary, and comparing two of them.
 *
 * A benchmark number is only worth anything next to another one, so the
 * behaviour that matters is the comparison path — selecting runs, asking the
 * backend to diff them, and rendering which way each metric moved — plus the
 * empty states, because a panel that shows nothing and says nothing reads as
 * broken. Starting a run is not here any more: the launcher opens from the run
 * it measures, and its tests are on the Runs page.
 */

import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import BenchmarksPanel, { cellNumber } from "@/components/BenchmarksPanel";
import { useQuery } from "@/hooks/useQuery";
import type { BenchmarkResult } from "@/lib/types";

vi.mock("@/lib/api", () => ({
  fetchBenchmarks: vi.fn(),
  fetchLatestByRecipe: vi.fn(),
  compareRuns: vi.fn(),
  deleteBenchmark: vi.fn(),
}));

import { compareRuns, deleteBenchmark, fetchBenchmarks, fetchLatestByRecipe } from "@/lib/api";

/** The panel is fed by its page. This is that wiring, so the tests can still
 *  assert that a delete re-reads the history rather than editing it in place. */
function Harness() {
  const { data, loading, error, refetch } = useQuery(fetchBenchmarks);
  return <BenchmarksPanel benchmarks={data} loading={loading} error={error} refetch={refetch} />;
}

const run = (over: Partial<BenchmarkResult> = {}): BenchmarkResult => ({
  benchmark_id: "bench-0001",
  deployment_id: "dep-1",
  recipe_id: "bundled/qwen3-8b",
  recipe_name: "Qwen3 8B",
  baseline_id: null,
  status: "completed",
  started_at: "2026-01-01T10:00:00Z",
  completed_at: "2026-01-01T10:05:00Z",
  params: {},
  results: { throughput: 1234.5, latency_ms: 42.25 },
  ...over,
});

const RUNS = [
  run(),
  run({
    benchmark_id: "bench-0002",
    recipe_name: "Qwen3 32B",
    baseline_id: "bench-0001",
  }),
];

const COMPARISON = {
  run_ids: ["bench-0001", "bench-0002"],
  runs: { "bench-0001": RUNS[0], "bench-0002": RUNS[1] },
  comparison: {
    throughput: {
      values: {
        "bench-0001": { value: 1234.5 },
        "bench-0002": { value: 1500 },
      },
      differences: {
        "bench-0002_vs_bench-0001": { difference_pct: 21.5 },
      },
    },
    latency_ms: {
      values: { "bench-0001": { value: 42.25 } },
      differences: { "bench-0001_vs_bench-0002": { difference_pct: -8 } },
    },
  },
};

describe("BenchmarksPanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(fetchBenchmarks).mockResolvedValue(RUNS);
    vi.mocked(fetchLatestByRecipe).mockResolvedValue({});
    vi.mocked(compareRuns).mockResolvedValue(COMPARISON as never);
    vi.mocked(deleteBenchmark).mockResolvedValue(undefined);
  });

  it("lists every run with its recipe and status, counting them on the tab", async () => {
    render(<Harness />);

    expect(await screen.findByText("Qwen3 8B")).toBeInTheDocument();
    expect(screen.getByText("Qwen3 32B")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /History/ })).toHaveTextContent("(2)");
    expect(screen.getAllByText("Completed").length).toBeGreaterThan(0);
  });

  /** An empty destination whose emptiness meant "you have not done something
   *  elsewhere yet" is not a tab. The comparison renders where the selection
   *  is made, so there are two pills rather than three. */
  it("offers two sub-views, not an empty comparison tab", async () => {
    render(<Harness />);
    await screen.findByText("Qwen3 8B");

    expect(screen.getAllByRole("tab")).toHaveLength(2);
    expect(screen.queryByRole("tab", { name: "Comparison" })).toBeNull();
  });

  /** A run measured against a baseline is a different claim from a run
   *  measured on its own, and the list is where that distinction survives. */
  it("marks the run that was measured against a baseline", async () => {
    render(<Harness />);
    expect(await screen.findByText("vs baseline")).toBeInTheDocument();
  });

  it("says the panel is empty rather than showing an empty list", async () => {
    vi.mocked(fetchBenchmarks).mockResolvedValue([]);
    render(<Harness />);

    expect(await screen.findByText("No benchmarks run yet.")).toBeInTheDocument();
  });

  it("surfaces a history the backend could not produce", async () => {
    vi.mocked(fetchBenchmarks).mockRejectedValue(new Error("benchmark store unreadable"));
    render(<Harness />);

    expect(await screen.findByText("benchmark store unreadable")).toBeInTheDocument();
  });

  /** A benchmark result is a record somebody made, and a bad run is worth
   *  less than nothing next to the good ones — so removing one has to be
   *  possible, deliberate, and honest about being refused. */
  describe("deleting a run", () => {
    const deleteButtons = () => screen.getAllByRole("button", { name: "Delete this run" });

    it("asks before removing anything, naming the run", async () => {
      render(<Harness />);
      await screen.findByText("Qwen3 8B");

      await userEvent.click(deleteButtons()[0]);

      expect(screen.getByText("Delete benchmark run?")).toBeInTheDocument();
      expect(
        screen.getByText(/"Qwen3 8B" and its measurements are removed for good/),
      ).toBeInTheDocument();
      expect(deleteBenchmark).not.toHaveBeenCalled();
    });

    it("deletes the run it was pointed at and refetches the list", async () => {
      render(<Harness />);
      await screen.findByText("Qwen3 32B");
      expect(fetchBenchmarks).toHaveBeenCalledTimes(1);

      await userEvent.click(deleteButtons()[1]);
      await userEvent.click(screen.getByRole("button", { name: "Delete" }));

      await waitFor(() => expect(deleteBenchmark).toHaveBeenCalledWith("bench-0002"));
      // The list is re-read rather than edited in place: retention and other
      // operators both touch this store.
      await waitFor(() => expect(fetchBenchmarks).toHaveBeenCalledTimes(2));
      expect(screen.queryByText("Delete benchmark run?")).not.toBeInTheDocument();
    });

    it("leaves the run alone when the operator backs out", async () => {
      render(<Harness />);
      await screen.findByText("Qwen3 8B");

      await userEvent.click(deleteButtons()[0]);
      await userEvent.click(screen.getByRole("button", { name: "Cancel" }));

      expect(screen.queryByText("Delete benchmark run?")).not.toBeInTheDocument();
      expect(deleteBenchmark).not.toHaveBeenCalled();
    });

    /** The 409 the backend raises for a run still in progress is the one
     *  reason an operator most needs to read, so it has to reach the page. */
    it("says why a delete was refused", async () => {
      vi.mocked(deleteBenchmark).mockRejectedValue(
        new Error("API 409: benchmark bench-0001 is still running"),
      );
      render(<Harness />);
      await screen.findByText("Qwen3 8B");

      await userEvent.click(deleteButtons()[0]);
      await userEvent.click(screen.getByRole("button", { name: "Delete" }));

      expect(
        await screen.findByText("API 409: benchmark bench-0001 is still running"),
      ).toBeInTheDocument();
      expect(fetchBenchmarks).toHaveBeenCalledTimes(1);
    });

    it("says so when the run had already gone", async () => {
      vi.mocked(deleteBenchmark).mockRejectedValue(new Error("API 404: Benchmark not found"));
      render(<Harness />);
      await screen.findByText("Qwen3 8B");

      await userEvent.click(deleteButtons()[0]);
      await userEvent.click(screen.getByRole("button", { name: "Delete" }));

      expect(await screen.findByText("API 404: Benchmark not found")).toBeInTheDocument();
    });

    /** A deleted run left in the selection would send the compare call an id
     *  the backend no longer has, and it answers 404 for the whole set. */
    it("drops the deleted run from a pending comparison selection", async () => {
      render(<Harness />);
      await screen.findByText("Qwen3 8B");

      await userEvent.click(screen.getAllByRole("checkbox")[0]);
      await userEvent.click(screen.getAllByRole("checkbox")[1]);
      expect(screen.getByText("2 runs selected")).toBeInTheDocument();

      await userEvent.click(deleteButtons()[0]);
      await userEvent.click(screen.getByRole("button", { name: "Delete" }));

      await waitFor(() => expect(deleteBenchmark).toHaveBeenCalledWith("bench-0001"));
      await waitFor(() =>
        expect(screen.queryByText("2 runs selected")).not.toBeInTheDocument(),
      );
    });
  });

  describe("comparison", () => {
    /** One run selected is not a comparison, so the affordance stays hidden
     *  until there is something to compare it against. */
    it("offers nothing to compare until a second run is selected", async () => {
      render(<Harness />);
      await screen.findByText("Qwen3 8B");

      await userEvent.click(screen.getAllByRole("checkbox")[0]);
      expect(screen.queryByRole("button", { name: /Compare selected/ })).not.toBeInTheDocument();

      await userEvent.click(screen.getAllByRole("checkbox")[1]);
      expect(screen.getByRole("button", { name: /Compare selected/ })).toBeInTheDocument();
      expect(screen.getByText("2 runs selected")).toBeInTheDocument();
    });

    it("shows each metric side by side, and which way it moved", async () => {
      render(<Harness />);
      await screen.findByText("Qwen3 8B");

      await userEvent.click(screen.getAllByRole("checkbox")[0]);
      await userEvent.click(screen.getAllByRole("checkbox")[1]);
      await userEvent.click(screen.getByRole("button", { name: /Compare selected/ }));

      await waitFor(() =>
        expect(compareRuns).toHaveBeenCalledWith(["bench-0001", "bench-0002"]),
      );
      const panel = within(screen.getByTestId("comparison"));
      expect(screen.getByRole("heading", { name: /Comparison/ })).toBeInTheDocument();
      expect(panel.getByText("throughput")).toBeInTheDocument();
      // The metric name loses its underscores; the numbers keep two decimals.
      expect(panel.getByText("latency ms")).toBeInTheDocument();
      expect(panel.getByText("1234.50")).toBeInTheDocument();
      expect(panel.getByText("21.5%")).toBeInTheDocument();
      expect(panel.getByText("8.0%")).toBeInTheDocument();
    });

    it("says so when the backend cannot diff the runs", async () => {
      vi.mocked(compareRuns).mockRejectedValue(new Error("nope"));
      render(<Harness />);
      await screen.findByText("Qwen3 8B");

      await userEvent.click(screen.getAllByRole("checkbox")[0]);
      await userEvent.click(screen.getAllByRole("checkbox")[1]);
      await userEvent.click(screen.getByRole("button", { name: /Compare selected/ }));

      expect(await screen.findByText("Failed to compare benchmarks")).toBeInTheDocument();
    });

    it("clears the selection when the operator asks", async () => {
      render(<Harness />);
      await screen.findByText("Qwen3 8B");

      await userEvent.click(screen.getAllByRole("checkbox")[0]);
      await userEvent.click(screen.getAllByRole("checkbox")[1]);
      await userEvent.click(screen.getByRole("button", { name: "Clear" }));

      expect(screen.queryByText("2 runs selected")).not.toBeInTheDocument();
      expect(screen.getAllByRole("checkbox")[0]).not.toBeChecked();
    });

    it("deselects a run the operator ticked by mistake", async () => {
      render(<Harness />);
      await screen.findByText("Qwen3 8B");

      await userEvent.click(screen.getAllByRole("checkbox")[0]);
      await userEvent.click(screen.getAllByRole("checkbox")[0]);

      expect(screen.getAllByRole("checkbox")[0]).not.toBeChecked();
    });

    /** Seconds for a picture beside tokens a second is not a comparison. */
    it("refuses to compare runs of different kinds, and says why", async () => {
      vi.mocked(fetchBenchmarks).mockResolvedValue([
        RUNS[0],
        run({
          benchmark_id: "bench-0002",
          recipe_name: "FLUX.2 klein",
          results: { kind: "image", seconds_per_item: 2.1 },
        }),
      ]);
      render(<Harness />);
      await screen.findByText("Qwen3 8B");

      await userEvent.click(screen.getAllByRole("checkbox")[0]);
      await userEvent.click(screen.getAllByRole("checkbox")[1]);
      await userEvent.click(screen.getByRole("button", { name: /Compare selected/ }));

      expect(await screen.findByText(/measured different kinds of work/)).toBeInTheDocument();
      expect(compareRuns).not.toHaveBeenCalled();
      expect(screen.queryByTestId("comparison")).not.toBeInTheDocument();
    });

    it("names a picture, clip or embedding figure in words", async () => {
      vi.mocked(compareRuns).mockResolvedValue({
        ...COMPARISON,
        comparison: {
          seconds_per_item: { values: { "bench-0001": { value: 2.1 } }, differences: {} },
          texts_per_second: { values: { "bench-0001": { value: 212 } }, differences: {} },
        },
      } as never);
      render(<Harness />);
      await screen.findByText("Qwen3 8B");

      await userEvent.click(screen.getAllByRole("checkbox")[0]);
      await userEvent.click(screen.getAllByRole("checkbox")[1]);
      await userEvent.click(screen.getByRole("button", { name: /Compare selected/ }));

      const panel = within(await screen.findByTestId("comparison"));
      expect(panel.getByText("Seconds for one")).toBeInTheDocument();
      expect(panel.getByText("Texts a second")).toBeInTheDocument();
      expect(panel.queryByText("seconds per item")).toBeNull();
    });

    it("puts the comparison away again from its own close", async () => {
      render(<Harness />);
      await screen.findByText("Qwen3 8B");

      await userEvent.click(screen.getAllByRole("checkbox")[0]);
      await userEvent.click(screen.getAllByRole("checkbox")[1]);
      await userEvent.click(screen.getByRole("button", { name: /Compare selected/ }));
      await screen.findByTestId("comparison");

      await userEvent.click(within(screen.getByTestId("comparison")).getByTitle("Close"));

      expect(screen.queryByTestId("comparison")).not.toBeInTheDocument();
      // The history is still there underneath.
      expect(screen.getByText("Qwen3 8B")).toBeInTheDocument();
    });
  });

  describe("summary", () => {
    const HOST = {
      node_memory_peak_gb: 60.2,
      gpu_memory_peak_gb: 20.4,
      gpu_utilization_mean: 88.6,
      gpu_power_mean_w: 61.4,
      gpu_energy_wh_per_item: 2.04,
      ready_seconds: 95.5,
    };
    const LATEST = {
      "bundled/qwen3-8b": run({
        results: {
          throughput: 1234.5,
          latency_ms: 42.25,
          decode_latency_ms: 12.5,
          prefill_speed: 900.1,
          ...HOST,
        },
      }),
    };
    const MIXED = {
      ...LATEST,
      "custom-flux": run({
        recipe_name: "FLUX.2 klein",
        results: {
          kind: "image",
          seconds_per_item: 2.13,
          seconds_min: 2.0,
          seconds_max: 2.31,
          items_per_minute: 28.2,
          megapixels_per_second: 0.492,
          seconds_per_step: 0.533,
          settings: { size: "1024x1024", steps: 4 },
          ...HOST,
          gpu_energy_wh_per_item: 0.036,
        },
      }),
      "oci-ltx": run({
        recipe_name: "LTX-2.5",
        results: {
          kind: "video",
          seconds_per_item: 68.04,
          clip_seconds: 3,
          clip_frames: 72,
          compute_seconds_per_clip_second: 22.68,
          frames_per_second: 1.058,
          settings: { seconds: 3 },
          ...HOST,
          gpu_energy_wh_per_item: 12.4,
        },
      }),
      "oci-embed": run({
        recipe_name: "Qwen3 Embedding",
        results: {
          kind: "embedding",
          requests_per_second: 13.27,
          texts_per_second: 212.34,
          tokens_per_second: 35312.4,
          seconds_per_request: 0.0754,
          dimensions: 2560,
          settings: { batch_size: 16, words: 128 },
          ...HOST,
          gpu_energy_wh_per_item: 0.00128,
        },
      }),
    };

    it("lays a chat recipe's latest numbers out in the chat table", async () => {
      vi.mocked(fetchLatestByRecipe).mockResolvedValue(LATEST);
      render(<Harness />);

      await userEvent.click(await screen.findByRole("tab", { name: /Summary/ }));

      const table = within(screen.getByTestId("summary-chat"));
      expect(table.getByRole("columnheader", { name: "Throughput" })).toBeInTheDocument();
      expect(table.getByText("1234.5")).toBeInTheDocument();
      expect(table.getByText("42.3")).toBeInTheDocument();
      // What the node did meanwhile, which every kind's table ends with.
      expect(table.getByText("60.2 GB")).toBeInTheDocument();
      expect(table.getByRole("columnheader", { name: "Peak GPU memory" })).toBeInTheDocument();
      expect(table.getByText("20.4 GB")).toBeInTheDocument();
      expect(table.getByText("89%")).toBeInTheDocument();
      expect(table.getByText("61 W")).toBeInTheDocument();
      expect(table.getByText("2.04 Wh")).toBeInTheDocument();
      expect(table.getByText("96 s")).toBeInTheDocument();
      expect(table.getByRole("columnheader", { name: "GPU energy / run" })).toBeInTheDocument();
    });

    /** One wide table of every kind's columns was a row of dashes for every
     *  run but chat. Each kind has its own table with its own figures, and a
     *  kind nobody measured has none. */
    it("gives each kind its own table, with its own columns", async () => {
      vi.mocked(fetchLatestByRecipe).mockResolvedValue(MIXED);
      render(<Harness />);

      await userEvent.click(await screen.findByRole("tab", { name: /Summary/ }));

      const pictures = within(screen.getByTestId("summary-image"));
      expect(pictures.getByText("FLUX.2 klein")).toBeInTheDocument();
      expect(pictures.getByText("2.1 s")).toBeInTheDocument();
      expect(pictures.getByText("2.0–2.3 s")).toBeInTheDocument();
      expect(pictures.getByText("1024x1024")).toBeInTheDocument();
      expect(pictures.getByText("0.49")).toBeInTheDocument();
      expect(pictures.getByText("0.036 Wh")).toBeInTheDocument();
      expect(pictures.queryByText("Throughput")).toBeNull();
      expect(pictures.queryByText("—")).toBeNull();

      const video = within(screen.getByTestId("summary-video"));
      expect(video.getByText("68.0 s")).toBeInTheDocument();
      expect(video.getByText("3.0 s · 72 f")).toBeInTheDocument();
      expect(video.getByText("22.7 s")).toBeInTheDocument();
      expect(video.getByText("1.06")).toBeInTheDocument();
      expect(video.getByText("12 Wh")).toBeInTheDocument();
      // Steps were left to the server, so there is no count to show.
      expect(video.getAllByText("—").length).toBe(2);

      const embedding = within(screen.getByTestId("summary-embedding"));
      expect(embedding.getByText("212.3")).toBeInTheDocument();
      expect(embedding.getByText("35312")).toBeInTheDocument();
      expect(embedding.getByText("0.075 s")).toBeInTheDocument();
      expect(embedding.getByText("0.0013 Wh")).toBeInTheDocument();
      expect(embedding.getByRole("columnheader", { name: "GPU energy / request" })).toBeInTheDocument();
      expect(embedding.getByRole("columnheader", { name: "Vector size" })).toBeInTheDocument();
      expect(embedding.getByText("2560")).toBeInTheDocument();

      const chat = within(screen.getByTestId("summary-chat"));
      expect(chat.getByText("Qwen3 8B")).toBeInTheDocument();
      expect(chat.queryByText("FLUX.2 klein")).toBeNull();
    });

    it("gives speech and transcription their own tables", async () => {
      vi.mocked(fetchLatestByRecipe).mockResolvedValue({
        "oci-tts": run({
          recipe_name: "Qwen3-TTS",
          results: {
            kind: "speech",
            seconds_per_item: 1.72,
            audio_seconds: 4.2,
            compute_seconds_per_audio_second: 0.41,
            first_audio_seconds: 0.058,
            items_per_minute: 34.9,
            settings: { voice: "vivian", response_format: "wav", stream: true },
            ...HOST,
            gpu_energy_wh_per_item: 0.029,
          },
        }),
        "oci-tts-base": run({
          recipe_name: "Qwen3-TTS Base",
          results: {
            kind: "speech",
            seconds_per_item: 4.4,
            audio_seconds: 10.8,
            compute_seconds_per_audio_second: 0.38,
            settings: { task_type: "Base", ref_audio: "packaged en.wav", stream: true },
            ...HOST,
          },
        }),
        "oci-asr": run({
          recipe_name: "Whisper turbo",
          results: {
            kind: "transcription",
            seconds_per_item: 0.32,
            audio_seconds: 10.8,
            compute_seconds_per_audio_second: 0.0296,
            word_error_rate: 0.0625,
            settings: { language: "en", api: "transcriptions" },
            ...HOST,
            host_samples: 2,
          },
        }),
      });
      render(<Harness />);

      await userEvent.click(await screen.findByRole("tab", { name: /Summary/ }));

      const speech = within(screen.getByTestId("summary-speech"));
      expect(speech.getByText("Qwen3-TTS")).toBeInTheDocument();
      expect(speech.getByText("0.41 s")).toBeInTheDocument();
      expect(speech.getByText("58 ms")).toBeInTheDocument();
      expect(speech.getByText("vivian")).toBeInTheDocument();
      // A model that only copies a voice was sent a recording, not a name.
      expect(speech.getByText("cloned")).toBeInTheDocument();
      expect(speech.getByRole("columnheader", { name: "First sound" })).toBeInTheDocument();

      const heard = within(screen.getByTestId("summary-transcription"));
      expect(heard.getByText("6.3%")).toBeInTheDocument();
      expect(heard.getByText("10.8 s")).toBeInTheDocument();
      expect(heard.getByText("0.030 s")).toBeInTheDocument();
      expect(heard.getByText("transcriptions")).toBeInTheDocument();
      // Two readings of the node say nothing of how busy its GPU was.
      expect(heard.queryByText("Qwen3-TTS")).toBeNull();
      expect(heard.getByRole("columnheader", { name: "Word error rate" })).toBeInTheDocument();
      expect(heard.queryByText("89%")).toBeNull();
    });

    it("gives music its own table, the length being what came back", async () => {
      vi.mocked(fetchLatestByRecipe).mockResolvedValue({
        "oci-ace": run({
          recipe_name: "ACE-Step 1.5",
          results: {
            kind: "music",
            seconds_per_item: 9.4,
            audio_seconds: 29.6,
            compute_seconds_per_audio_second: 0.318,
            api: "task",
            settings: { seconds: 30, instrumental: false, api: "task" },
            ...HOST,
          },
        }),
      });
      render(<Harness />);

      await userEvent.click(await screen.findByRole("tab", { name: /Summary/ }));

      const music = within(screen.getByTestId("summary-music"));
      expect(music.getByText("ACE-Step 1.5")).toBeInTheDocument();
      expect(music.getByText("9.4 s")).toBeInTheDocument();
      expect(music.getByText("29.6 s")).toBeInTheDocument();
      expect(music.getByText("0.32 s")).toBeInTheDocument();
      expect(music.getByText("task")).toBeInTheDocument();
      expect(music.getByRole("columnheader", { name: "GPU energy / track" })).toBeInTheDocument();
    });

    it("gives decisions their own table, with calibration raw and fitted", async () => {
      vi.mocked(fetchLatestByRecipe).mockResolvedValue({
        "oci-clef-flash": run({
          recipe_name: "Clef-Flash",
          results: {
            kind: "decision",
            api: "systemone",
            accuracy: 0.8917,
            accuracy_choice: 0.95,
            accuracy_noul: 0.925,
            accuracy_score: 0.8,
            brier: 0.146,
            brier_calibrated: 0.142,
            ece: 0.037,
            ece_calibrated: 0.024,
            question_seconds_p50: 0.093,
            question_seconds_p95: 0.121,
            batch_seconds_p50: 0.189,
            items_per_minute: 612.4,
            ...HOST,
          },
        }),
      });
      render(<Harness />);

      await userEvent.click(await screen.findByRole("tab", { name: /Summary/ }));

      const decided = within(screen.getByTestId("summary-decision"));
      expect(decided.getByText("Clef-Flash")).toBeInTheDocument();
      expect(decided.getByText("89.2%")).toBeInTheDocument();
      expect(decided.getByText("92.5%")).toBeInTheDocument();
      expect(decided.getByText("0.146 → 0.142")).toBeInTheDocument();
      expect(decided.getByText("0.037 → 0.024")).toBeInTheDocument();
      expect(decided.getByText("93 ms")).toBeInTheDocument();
      expect(decided.getByText("189 ms")).toBeInTheDocument();
      expect(decided.getByText("612")).toBeInTheDocument();
      expect(decided.getByRole("columnheader", { name: "GPU energy / question" })).toBeInTheDocument();
    });

    it("draws no table for a kind with no rows", async () => {
      vi.mocked(fetchLatestByRecipe).mockResolvedValue(LATEST);
      render(<Harness />);

      await userEvent.click(await screen.findByRole("tab", { name: /Summary/ }));

      expect(screen.getByTestId("summary-chat")).toBeInTheDocument();
      for (const kind of ["image", "video", "embedding"]) {
        expect(screen.queryByTestId(`summary-${kind}`)).toBeNull();
      }
    });

    /** A dozen columns do not survive 390px however they are scrolled: the
     *  model name goes off screen with the numbers, so the reader is swiping a
     *  table with no row labels. Under 900 each recipe is a card, with the
     *  same numbers named. */
    it("repeats the same numbers as cards for a narrow screen", async () => {
      vi.mocked(fetchLatestByRecipe).mockResolvedValue(MIXED);
      render(<Harness />);

      await userEvent.click(await screen.findByRole("tab", { name: /Summary/ }));

      const cards = within(screen.getByTestId("summary-cards"));
      expect(cards.getByText("Qwen3 8B")).toBeInTheDocument();
      expect(cards.getByText("Throughput")).toBeInTheDocument();
      expect(cards.getByText("1234.5")).toBeInTheDocument();
      expect(cards.getByText("Per picture")).toBeInTheDocument();
      expect(cards.getByText("2.1 s")).toBeInTheDocument();
      expect(cards.getByText("Pictures")).toBeInTheDocument();
    });

    /** A recipe benchmarked before a metric existed has no value for it, and
     *  an em dash is the honest rendering of that — not a zero. A result from
     *  before a benchmark named its kind is chat. */
    it("writes an em dash for a metric a run never measured", async () => {
      vi.mocked(fetchLatestByRecipe).mockResolvedValue({
        "bundled/qwen3-8b": run({ results: null, recipe_name: "" }),
      });
      render(<Harness />);

      await userEvent.click(await screen.findByRole("tab", { name: /Summary/ }));

      const table = within(screen.getByTestId("summary-chat"));
      expect(table.getByText("bundled/qwen3-8b")).toBeInTheDocument();
      expect(table.getAllByText("—").length).toBe(10);
    });

    /** FLUX.2 klein 9B was measured on SGLang and then on vLLM-Omni, and the
     *  summary showed only the later. The server answers a row for each
     *  engine; the engine is named where a recipe has more than one row, and
     *  nowhere else. */
    it("gives a recipe measured on two engines a row for each, named by engine", async () => {
      const klein = (engine: string, seconds: number) =>
        run({
          recipe_id: "oci-flux.2-klein-9b",
          recipe_name: "FLUX.2 klein 9B",
          results: { kind: "image", engine, seconds_per_item: seconds, ...HOST },
        });
      vi.mocked(fetchLatestByRecipe).mockResolvedValue({
        "oci-flux.2-klein-9b": klein("vllm-omni", 4.86),
        "oci-flux.2-klein-9b@sglang-diffusion": klein("sglang-diffusion", 4.3),
        "oci-z-image": run({
          recipe_id: "oci-z-image",
          recipe_name: "Z-Image Turbo",
          results: { kind: "image", engine: "sglang-diffusion", seconds_per_item: 6.9, ...HOST },
        }),
      });
      render(<Harness />);

      await userEvent.click(await screen.findByRole("tab", { name: /Summary/ }));

      const pictures = within(screen.getByTestId("summary-image"));
      expect(pictures.getAllByText("FLUX.2 klein 9B")).toHaveLength(2);
      const omni = within(pictures.getByTestId("summary-row-oci-flux.2-klein-9b"));
      expect(omni.getByText("vllm-omni")).toBeInTheDocument();
      expect(omni.getByText("4.9 s")).toBeInTheDocument();
      const sglang = within(
        pictures.getByTestId("summary-row-oci-flux.2-klein-9b@sglang-diffusion"),
      );
      expect(sglang.getByText("sglang-diffusion")).toBeInTheDocument();
      expect(sglang.getByText("4.3 s")).toBeInTheDocument();
      // One row, one engine: the name alone says which run it is.
      const single = within(pictures.getByTestId("summary-row-oci-z-image"));
      expect(single.queryByText("sglang-diffusion")).toBeNull();
    });

    /** A clip asked for in seconds names no frame size; the size the clip
     *  came back with is shown, and the size asked for wins where there is one. */
    it("shows the frame size a clip came back with when none was asked for", async () => {
      const clip = (results: Record<string, unknown>) =>
        run({ recipe_name: "clip", results: { kind: "video", ...results } });
      vi.mocked(fetchLatestByRecipe).mockResolvedValue({
        made: clip({ clip_size: "832x480", settings: { seconds: 3 } }),
        asked: clip({ clip_size: "832x480", settings: { seconds: 3, size: "1280x704" } }),
      });
      render(<Harness />);

      await userEvent.click(await screen.findByRole("tab", { name: /Summary/ }));

      expect(
        within(screen.getByTestId("summary-row-made")).getByText("832x480"),
      ).toBeInTheDocument();
      const asked = within(screen.getByTestId("summary-row-asked"));
      expect(asked.getByText("1280x704")).toBeInTheDocument();
      expect(asked.queryByText("832x480")).toBeNull();
    });

    /** bge-m3 answered twenty requests in a second: the node was read once,
     *  and the row said 0% busy and 12 W. One or two readings are no figure;
     *  memory is a level and still stands. */
    it("writes a dash for the GPU's work when the node was barely read", async () => {
      vi.mocked(fetchLatestByRecipe).mockResolvedValue({
        "custom-bge-m3": run({
          recipe_name: "bge-m3",
          results: {
            kind: "embedding",
            texts_per_second: 321.9,
            node_memory_peak_gb: 13.8,
            gpu_memory_peak_gb: 1.6,
            gpu_utilization_mean: 0,
            gpu_power_mean_w: 12.1,
            gpu_energy_wh_per_item: 0.00017,
            host_samples: 1,
          },
        }),
      });
      render(<Harness />);

      await userEvent.click(await screen.findByRole("tab", { name: /Summary/ }));

      const row = within(screen.getByTestId("summary-row-custom-bge-m3"));
      expect(row.getByText("13.8 GB")).toBeInTheDocument();
      expect(row.getByText("1.6 GB")).toBeInTheDocument();
      expect(row.queryByText("0%")).toBeNull();
      expect(row.queryByText("12 W")).toBeNull();
      expect(row.queryByText("0.00017 Wh")).toBeNull();
    });

    it("says the summary is empty rather than showing an empty table", async () => {
      render(<Harness />);
      await userEvent.click(await screen.findByRole("tab", { name: /Summary/ }));

      expect(screen.getByText("No benchmark data yet.")).toBeInTheDocument();
    });
  });
});

describe("cellNumber", () => {
  it("reads the first figure of a summary cell, and a dash as nothing", () => {
    expect(cellNumber("4.8–4.9 s")).toBe(4.8);
    expect(cellNumber("1024x1024")).toBe(1024);
    expect(cellNumber("48,567")).toBe(48567);
    expect(cellNumber("—")).toBeNull();
  });
});

