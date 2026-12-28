/** The words and numbers a benchmark reads in. The server says which figure is
 *  the headline and which way is better; these only say it. */

import { describe, expect, it } from "vitest";
import {
  benchmarkName,
  changeText,
  directionText,
  figureHelp,
  figureLabel,
  formatDay,
  formatFigure,
  formatNumber,
  formatWhen,
  headlineText,
  latestMeasured,
  progressPercent,
  verdictClass,
} from "@/lib/benchmarks";
import {
  PRESETS,
  contextLimitOf,
  estimateSeconds,
  estimateText,
  listText,
  parseList,
  presetParams,
} from "@/lib/benchmarkPresets";
import { translatorFor } from "@/tests/translator";
import { MEASURED_VIEW, benchmark, measuring } from "@/tests/benchmarkFixtures";
import type { BenchmarkChange, BenchmarkHeadline } from "@/lib/types";

const en = translatorFor("en");
const fr = translatorFor("fr");

const change = (over: Partial<BenchmarkChange>): BenchmarkChange => ({
  previous_id: "p",
  previous_at: "2026-01-01T00:00:00+00:00",
  key: "single_user_tps",
  group: "speed",
  percent: 8,
  verdict: "better",
  ...over,
});

describe("formatNumber", () => {
  it.each([
    [212.34, "212"],
    [52.84, "52.8"],
    [50.0, "50"],
    [2.13, "2.13"],
    [2.1, "2.1"],
    [1, "1"],
    [0.4, "0.4"],
    [0.3141, "0.314"],
    [0, "0"],
    [-52.84, "-52.8"],
  ])("writes %s as %s", (value, text) => {
    expect(formatNumber(value)).toBe(text);
  });
});

describe("formatNumber with a unit and a locale", () => {
  it("keeps two significant digits for seconds, so 0.177 s is 0.18 s", () => {
    expect(formatNumber(0.177, "s")).toBe("0.18");
    expect(formatNumber(2.13, "s")).toBe("2.1");
    expect(formatNumber(13.4, "s")).toBe("13");
    expect(formatNumber(95, "s")).toBe("95");
    expect(formatNumber(0, "s")).toBe("0");
    expect(formatNumber(1234.5, "s")).toBe("1,235");
  });

  it("separates thousands, in the page's own language", () => {
    expect(formatNumber(3794.4)).toBe("3,794");
    document.documentElement.lang = "fr";
    try {
      expect(formatNumber(3794.4).replace(/\s/g, " ")).toBe("3 794");
      expect(formatNumber(0.5)).toBe("0,5");
    } finally {
      document.documentElement.lang = "";
    }
  });
});

describe("what an item of energy is", () => {
  it("names the whole benchmark for chat and a unit of work for the others", () => {
    expect(figureLabel("gpu_energy_wh_per_item", "chat", en.t)).toBe("Energy, whole benchmark");
    expect(figureLabel("gpu_energy_wh_per_item", "image", en.t)).toBe("Energy a picture");
    expect(figureLabel("gpu_energy_wh_per_item", "decision", fr.t)).toBe("Énergie par question");
    expect(figureHelp("gpu_energy_wh_per_item", "chat", en.t)).toContain("whole benchmark");
    expect(figureLabel("single_user_tps", "chat", en.t)).toBe("Speed for one user");
    expect(figureHelp("single_user_tps", "chat", en.t)).toMatch(/second/);
  });
});

describe("formatFigure", () => {
  it("puts the unit after the number, and a percent against it", () => {
    expect(formatFigure({ value: 45.2, unit: "tok/s" })).toBe("45.2 tok/s");
    expect(formatFigure({ value: 6.25, unit: "%" })).toBe("6.25%");
    expect(formatFigure({ value: 7, unit: "" })).toBe("7");
  });
});

describe("headlineText", () => {
  const head = (over: Partial<BenchmarkHeadline>): BenchmarkHeadline => ({ ...MEASURED_VIEW.headline!, ...over });

  it("says the speed for one user, with the first word beside it", () => {
    expect(headlineText(MEASURED_VIEW, en.t)).toBe("45.2 tok/s for one user · first word in 0.4 s");
  });

  it("names the user count when the condition is not one user", () => {
    const view = { ...MEASURED_VIEW, headline: head({ condition: { users: 4 } }) };
    expect(headlineText(view, en.t)).toContain("4 users");
  });

  it("says a picture's size when it has one, and none when it has not", () => {
    const sized = { ...MEASURED_VIEW, kind: "image", headline: head({ key: "seconds_per_item", beside: [], condition: { size: "1024x1024" } }) };
    const plain = { ...MEASURED_VIEW, kind: "image", headline: head({ key: "seconds_per_item", beside: [], condition: {} }) };
    expect(headlineText(sized, en.t)).toContain("1024x1024");
    expect(headlineText(plain, en.t)).not.toContain("1024");
  });

  it("has a sentence for every other kind, in both languages", () => {
    for (const kind of ["embedding", "video", "speech", "transcription", "music", "decision"]) {
      const view = { ...MEASURED_VIEW, kind, headline: head({ beside: [] }) };
      for (const { t } of [en, fr]) {
        expect(headlineText(view, t)).not.toMatch(/^benchmarking\./);
      }
    }
  });

  it("leaves out a figure beside the headline that has no words", () => {
    const view = { ...MEASURED_VIEW, headline: head({ beside: [{ key: "prefill_tps", value: 9, unit: "tok/s", direction: "higher", group: "speed" }] }) };
    expect(headlineText(view, en.t)).toBe("45.2 tok/s for one user");
  });

  it("says nothing for a benchmark without a headline", () => {
    expect(headlineText({ ...MEASURED_VIEW, headline: null }, en.t)).toBeNull();
  });
});

describe("changeText", () => {
  it("says faster for a speed that rose and slower for one that fell", () => {
    expect(changeText({ ...MEASURED_VIEW, change: change({ verdict: "better" }) }, en.t)).toBe("8% faster");
    expect(changeText({ ...MEASURED_VIEW, change: change({ verdict: "worse", percent: -8 }) }, en.t)).toBe("8% slower");
  });

  it("says faster for a wait that shortened: a negative percent that is better", () => {
    const view = { ...MEASURED_VIEW, change: change({ group: "wait", percent: -20, verdict: "better" }) };
    expect(changeText(view, en.t)).toBe("20% faster");
  });

  it("says better and worse for what is not a time", () => {
    expect(changeText({ ...MEASURED_VIEW, change: change({ group: "quality", verdict: "better" }) }, en.t)).toBe("8% better");
    expect(changeText({ ...MEASURED_VIEW, change: change({ group: "quality", verdict: "worse" }) }, en.t)).toBe("8% worse");
  });

  it("calls a move inside the noise the same, and has nothing without a previous one", () => {
    expect(changeText({ ...MEASURED_VIEW, change: change({ verdict: "same", percent: 1 }) }, en.t)).toBe("about the same");
    expect(changeText(MEASURED_VIEW, en.t)).toBeNull();
  });
});

describe("what is drawn in colour", () => {
  it("is green for better and red for worse, whichever way the number went, and never for the rest", () => {
    expect(verdictClass("better")).toBe("text-good");
    expect(verdictClass("worse")).toBe("text-bad");
    for (const none of ["same", "neutral", null, undefined]) expect(verdictClass(none)).toBe("text-muted");
  });

  it("says which way is better, as the server declared it", () => {
    expect(directionText("higher", en.t)).toBe("Higher is better");
    expect(directionText("lower", en.t)).toBe("Lower is better");
    expect(directionText("neutral", en.t)).not.toMatch(/^benchmarking\./);
  });
});

describe("names and times", () => {
  it("names a benchmark by its recipe, else the model, else the recipe id, else its own id", () => {
    expect(benchmarkName(benchmark())).toBe("Qwen3 8B");
    expect(benchmarkName(benchmark({ recipe_name: "" }))).toBe("Qwen/Qwen3-8B");
    expect(benchmarkName(benchmark({ recipe_name: "", view: { model: null } }))).toBe("qwen3-8b");
    expect(benchmarkName(benchmark({ recipe_name: "", recipe_id: "", benchmark_id: "abcdef123456", view: { model: null } }))).toBe("abcdef12");
  });

  it("writes a day and a time, and nothing for a date it cannot read", () => {
    expect(formatWhen("2026-01-02T10:05:00+00:00", "en")).toMatch(/Jan/);
    expect(formatDay("2026-01-02T10:05:00+00:00", "en")).toMatch(/Jan/);
    expect(formatWhen("not a date", "en")).toBe("");
    expect(formatDay("not a date", "en")).toBe("");
  });

  it("gives how far a running benchmark is, only when it knows the total", () => {
    expect(progressPercent(measuring().view)).toBe(33);
    expect(progressPercent({ ...MEASURED_VIEW, progress: { done: 3, total: 0 } })).toBeNull();
    expect(progressPercent({ ...MEASURED_VIEW, progress: { done: 30, total: 12 } })).toBe(100);
    expect(progressPercent(MEASURED_VIEW)).toBeNull();
  });

  it("finds the newest measured benchmark of a recipe, and none when there is none", () => {
    const old = benchmark({ benchmark_id: "old", started_at: "2026-01-01T00:00:00+00:00" });
    const fresh = benchmark({ benchmark_id: "new", started_at: "2026-01-03T00:00:00+00:00" });
    const other = benchmark({ benchmark_id: "x", recipe_id: "other", started_at: "2026-01-09T00:00:00+00:00" });
    expect(latestMeasured([old, fresh, other], "qwen3-8b")?.benchmark_id).toBe("new");
    expect(latestMeasured([fresh, old], "qwen3-8b")?.benchmark_id).toBe("new");
    expect(latestMeasured([measuring()], "qwen3-8b")).toBeUndefined();
    expect(latestMeasured(null, "qwen3-8b")).toBeUndefined();
  });
});

describe("presets", () => {
  it("states what each one sends, as the tool's own parameters", () => {
    expect(presetParams("quick", null)).toEqual({ pp: [512], tg: [128], depth: [0], concurrency: [1], runs: 2 });
    expect(presetParams("users", null)?.concurrency).toEqual([1, 2, 4, 8]);
    expect([...PRESETS]).toEqual(["quick", "users", "context"]);
  });

  it("cuts the long-context preset at the run's own limit, and refuses it where the limit is unknown or too small", () => {
    expect(presetParams("context", 200000)?.depth).toEqual([0, 4096, 16384, 65536]);
    expect(presetParams("context", 20000)?.depth).toEqual([0, 4096, 16384]);
    expect(presetParams("context", null)).toBeNull();
    // Only one size fits, so there is no curve to draw.
    expect(presetParams("context", 1000)).toBeNull();
  });

  it("reads the limit from the recipe's max_model_len", () => {
    expect(contextLimitOf({ params: { max_model_len: 32768 } })).toBe(32768);
    expect(contextLimitOf({ params: { max_model_len: "x" } })).toBeNull();
    expect(contextLimitOf({ params: {} })).toBeNull();
    expect(contextLimitOf({ params: { max_model_len: 0 } })).toBeNull();
  });

  it("reads a list of whole numbers and refuses anything else", () => {
    expect(parseList("1, 4,8")).toEqual([1, 4, 8]);
    expect(parseList("")).toBeNull();
    expect(parseList("1, x")).toBeNull();
    expect(parseList("0")).toBeNull();
    expect(parseList("1.5")).toBeNull();
    expect(listText([1, 4, 8])).toBe("1, 4, 8");
  });

  it("says an estimate in seconds, then in whole minutes rounded up", () => {
    expect(estimateText(10)).toBe("10 s");
    expect(estimateText(60)).toBe("1 min");
    expect(estimateText(100)).toBe("2 min");
  });

  it("estimates a ceiling from the last chat benchmark, and nothing without one", () => {
    const params = presetParams("quick", null)!;
    expect(estimateSeconds(params, benchmark())).toBe(10);
    expect(estimateSeconds(presetParams("users", null)!, benchmark())).toBeGreaterThan(10);
    expect(estimateSeconds(params, undefined)).toBeNull();
    expect(estimateSeconds(params, measuring())).toBeNull();
    expect(estimateSeconds(params, benchmark({ view: { kind: "image" } }))).toBeNull();
    // A previous benchmark measured at four users says nothing of one.
    expect(
      estimateSeconds(params, benchmark({ view: { headline: { ...MEASURED_VIEW.headline!, condition: { users: 4 } } } })),
    ).toBeNull();
  });
});
