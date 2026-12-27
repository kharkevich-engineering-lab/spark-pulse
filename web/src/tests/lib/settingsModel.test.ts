/** The settings table and the pure parts around it. */

import { describe, expect, it } from "vitest";
import en from "@/i18n/en.json";
import fr from "@/i18n/fr.json";
import {
  ROWS,
  changeCount,
  clampTo,
  defaultAt,
  differsFromDefault,
  durationUnit,
  fromUnit,
  getAt,
  inRange,
  resetRow,
  rowById,
  rowRefused,
  rowsOf,
  setAt,
  toUnit,
  valueOf,
  type NumberRow,
} from "@/lib/settingsModel";

const defaults = {
  job_retention_days: 7,
  docker: { memory_limit_gb: 110, memory_swap_limit_gb: null },
  default_port_range_start: 9000,
  default_port_range_end: 9100,
};

describe("the settings table", () => {
  it("has a name and a line of help, in both languages, for every row", () => {
    for (const lang of [en, fr]) {
      const rows = (lang as unknown as { settingsForm: { rows: Record<string, { name: string; help: string }> } }).settingsForm.rows;
      for (const row of ROWS) {
        expect(rows[row.id]?.name, row.id).toBeTruthy();
        expect(rows[row.id]?.help, row.id).toBeTruthy();
      }
    }
  });

  it("gives every row a unique id, and every editable path to one row only", () => {
    expect(new Set(ROWS.map((r) => r.id)).size).toBe(ROWS.length);
    const paths = ROWS.flatMap((r) => r.paths.map((p) => p.join(".")));
    expect(new Set(paths).size).toBe(paths.length);
  });

  it("keeps the container limits and the two timeouts that are tuned per model under Advanced", () => {
    expect(rowsOf("runs", true).map((r) => r.id)).toEqual([
      "privileged", "memory_limit", "swap_limit", "shm", "pids", "nofile", "cache_dirs", "pull_stall", "lazy_nccl",
    ]);
    expect(rowsOf("nodes", true).map((r) => r.id)).toEqual(["stall_event"]);
  });

  it("looks a row up, and refuses one that is not there", () => {
    expect(rowById("retention").section).toBe("runs");
    expect(() => rowById("nothing")).toThrow("no settings row nothing");
  });
});

describe("paths into the form", () => {
  it("reads a nested value and stops at a missing step", () => {
    expect(getAt({ a: { b: 1 } }, ["a", "b"])).toBe(1);
    expect(getAt({ a: null }, ["a", "b"])).toBeUndefined();
    expect(getAt(undefined, ["a"])).toBeUndefined();
  });

  it("writes without touching what it was given, and creates a missing block", () => {
    const form = { docker: { pids_limit: 1 }, other: 2 };
    const next = setAt(form, ["docker", "pids_limit"], 5);
    expect(next).toEqual({ docker: { pids_limit: 5 }, other: 2 });
    expect(form.docker.pids_limit).toBe(1);
    expect(setAt({}, ["memory", "launch_wait_seconds"], 3)).toEqual({ memory: { launch_wait_seconds: 3 } });
  });

  it("falls back to what a switch or a choice means when the server was silent", () => {
    expect(valueOf({}, rowById("memory_check"))).toBe(true);
    expect(valueOf({}, rowById("mod_policy"))).toBe("warn");
    expect(valueOf({}, rowById("retention"))).toBeUndefined();
  });
});

describe("defaults", () => {
  it("finds the default of a path, and says nothing when none is served", () => {
    expect(defaultAt(defaults, ["docker", "memory_limit_gb"])).toBe(110);
    expect(defaultAt(undefined, ["docker"])).toBeUndefined();
  });

  it("knows a row from its default, treating null and absent alike", () => {
    expect(differsFromDefault({ job_retention_days: 7 }, rowById("retention"), defaults)).toBe(false);
    expect(differsFromDefault({ job_retention_days: 30 }, rowById("retention"), defaults)).toBe(true);
    expect(differsFromDefault({ docker: { memory_swap_limit_gb: null } }, rowById("swap_limit"), defaults)).toBe(false);
    expect(differsFromDefault({ docker: { memory_swap_limit_gb: 8 } }, rowById("swap_limit"), defaults)).toBe(true);
  });

  it("never calls a row changed when it has nothing the server keeps, or no defaults came", () => {
    expect(differsFromDefault({}, rowById("theme"), defaults)).toBe(false);
    expect(differsFromDefault({ job_retention_days: 30 }, rowById("retention"), undefined)).toBe(false);
  });

  it("resets every path of a row, and leaves a path with no default alone", () => {
    const form = { default_port_range_start: 1, default_port_range_end: 2, keep: 3 };
    expect(resetRow(form, rowById("port_range"), defaults)).toEqual({ default_port_range_start: 9000, default_port_range_end: 9100, keep: 3 });
    expect(resetRow(form, rowById("retention"), {})).toEqual(form);
  });
});

describe("counting changes", () => {
  it("counts each differing setting once, nested blocks included", () => {
    const base = { a: 1, docker: { pids_limit: 1, shm_size_gb: 2 } };
    expect(changeCount(base, base)).toBe(0);
    expect(changeCount({ a: 2, docker: { pids_limit: 5, shm_size_gb: 2 } }, base)).toBe(2);
    expect(changeCount(base, null)).toBe(0);
  });

  it("counts the clean-ups by how many were switched", () => {
    const base = { memory: { node_tuning: ["desktop"] } };
    expect(changeCount({ memory: { node_tuning: ["desktop", "snapd", "swappiness"] } }, base)).toBe(2);
    expect(changeCount({ memory: { node_tuning: [] } }, base)).toBe(1);
  });

  it("counts a key that appears or disappears", () => {
    expect(changeCount({ a: 1, b: 2 }, { a: 1 })).toBe(1);
  });
});

describe("a refused field", () => {
  it("finds the row the server named by its dotted path", () => {
    expect(rowRefused("memory.launch_wait_seconds must be whole seconds")?.id).toBe("launch_wait");
    expect(rowRefused("doctor.sweep_interval_seconds must be 0 (off)")?.id).toBe("sweep");
    expect(rowRefused("image_registry.host names 'x'")?.id).toBe("registry_host");
  });

  it("does not take one field's name for another that contains it", () => {
    expect(rowRefused("memory.launch_wait_seconds_extra is odd")).toBeNull();
    expect(rowRefused("something else was wrong")).toBeNull();
  });

  it("prefers the longest path when two could match", () => {
    expect(rowRefused("docker.memory_swap_limit_gb is too small")?.id).toBe("swap_limit");
  });
});

describe("durations", () => {
  it("reads whole minutes in minutes and anything else in seconds", () => {
    expect(durationUnit(900)).toBe("minutes");
    expect(durationUnit(90)).toBe("seconds");
    expect(durationUnit(30)).toBe("seconds");
    expect(durationUnit(0)).toBe("seconds");
    expect(durationUnit(null)).toBe("seconds");
  });

  it("converts both ways, rounding to whole seconds", () => {
    expect(toUnit(900, "minutes")).toBe(15);
    expect(toUnit(90, "seconds")).toBe(90);
    expect(fromUnit(1.5, "minutes")).toBe(90);
    expect(fromUnit(10.4, "seconds")).toBe(10);
  });
});

describe("what a number may be", () => {
  const sweep = rowById("sweep") as NumberRow;
  const retention = rowById("retention") as NumberRow;

  it("accepts a value in range, and 0 where 0 means off", () => {
    expect(inRange(sweep, 0)).toBe(true);
    expect(inRange(sweep, 30)).toBe(false);
    expect(inRange(sweep, 60)).toBe(true);
    expect(inRange(retention, 0)).toBe(true);
    expect(inRange(retention, 366)).toBe(false);
    expect(inRange(retention, Number.NaN)).toBe(false);
  });

  it("brings what was typed into range when the field is left", () => {
    expect(clampTo(sweep, 30)).toBe(60);
    expect(clampTo(sweep, -5)).toBe(0);
    expect(clampTo(sweep, 999999)).toBe(86400);
    expect(clampTo(retention, 1000)).toBe(365);
  });
});
