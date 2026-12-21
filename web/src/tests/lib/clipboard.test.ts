/** A control plane on a LAN is opened over plain HTTP, where the browser offers
 *  no `navigator.clipboard`: every copy button on it did nothing. */

import { afterEach, describe, expect, it, vi } from "vitest";
import { copyText } from "@/lib/clipboard";

const clipboard = (value: unknown) => Object.defineProperty(navigator, "clipboard", { value, configurable: true });
const execCommand = (fn: () => boolean) => {
  const spy = vi.fn(fn);
  Object.defineProperty(document, "execCommand", { value: spy, configurable: true });
  return spy;
};

afterEach(() => {
  document.body.innerHTML = "";
});

describe("copyText", () => {
  it("uses the clipboard where the browser offers one", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    clipboard({ writeText });
    const exec = execCommand(() => true);

    expect(await copyText("hello")).toBe(true);
    expect(writeText).toHaveBeenCalledWith("hello");
    expect(exec).not.toHaveBeenCalled();
  });

  it("copies a selection on plain HTTP, and puts the focus back", async () => {
    clipboard(undefined);
    const button = document.body.appendChild(document.createElement("button"));
    button.focus();
    let selected = "";
    execCommand(() => {
      selected = (document.activeElement as HTMLTextAreaElement).value;
      return true;
    });

    expect(await copyText("http://spark:9000/v1")).toBe(true);
    expect(selected).toBe("http://spark:9000/v1");
    expect(document.querySelector("textarea")).toBeNull();
    expect(document.activeElement).toBe(button);
  });

  it("selects inside an open dialog, whose focus trap would take the focus back", async () => {
    clipboard({ writeText: vi.fn().mockRejectedValue(new Error("denied")) });
    document.body.innerHTML = '<div role="dialog"><button></button></div>';
    document.querySelector("button")!.focus();
    let inside = false;
    execCommand(() => {
      inside = document.activeElement!.closest('[role="dialog"]') !== null;
      return true;
    });

    expect(await copyText("x")).toBe(true);
    expect(inside).toBe(true);
  });

  it("says it failed when the browser refuses both ways", async () => {
    clipboard(undefined);
    execCommand(() => {
      throw new Error("no");
    });
    expect(await copyText("x")).toBe(false);
  });
});
