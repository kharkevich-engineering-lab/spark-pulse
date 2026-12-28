import { describe, expect, it } from "vitest";
import { splitFences } from "@/lib/answerText";

describe("splitFences", () => {
  it("splits prose and fenced code, keeping the language", () => {
    expect(splitFences("Here:\n```py\nprint(1)\n```\nDone")).toEqual([
      { kind: "text", text: "Here:", language: "" },
      { kind: "code", text: "print(1)", language: "py" },
      { kind: "text", text: "Done", language: "" },
    ]);
  });

  it("treats a fence still open as code to the end, and plain text as one block", () => {
    expect(splitFences("```\nx = 1")).toEqual([{ kind: "code", text: "x = 1", language: "" }]);
    expect(splitFences("a\nb")).toEqual([{ kind: "text", text: "a\nb", language: "" }]);
    expect(splitFences("")).toEqual([]);
  });
});
