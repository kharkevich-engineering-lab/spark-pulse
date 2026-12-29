import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import AnswerText from "@/components/chat/AnswerText";

vi.mock("@/lib/clipboard", () => ({ copyText: vi.fn(() => Promise.resolve(true)) }));
import { copyText } from "@/lib/clipboard";

const show = (text: string) => render(<MemoryRouter><AnswerText text={text} /></MemoryRouter>);

describe("AnswerText", () => {
  it("draws headings, lists, tables and inline code", () => {
    show("# One\n## Two\n### Three\n#### Four\n\n- a\n- b\n\n3. c\n\n> said\n\n---\n\n| Node | Free |\n| --- | --- |\n| n1 | 5 GB |\n\nuse `x`");
    expect(screen.queryByRole("heading")).toBeNull(); // small, whatever their level
    expect(screen.getByText("Three")).toHaveClass("font-bold");
    expect(screen.getAllByRole("list")[1]).toHaveAttribute("start", "3");
    expect(screen.getByRole("columnheader", { name: "Free" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "5 GB" })).toBeInTheDocument();
    expect(screen.getByText("x").tagName).toBe("CODE");
  });

  it("copies a code block as it was written", async () => {
    show("```python\nprint(1)\nprint(2)\n```");
    expect(screen.getByTestId("answer-code")).toHaveTextContent("python");
    await userEvent.click(screen.getByRole("button", { name: "Copy" }));
    expect(copyText).toHaveBeenCalledWith("print(1)\nprint(2)");
    expect(await screen.findByRole("button", { name: "Copied" })).toBeInTheDocument();
  });

  it("keeps HTML as text, loads no picture, and runs no script link", () => {
    const { container } = show('<img src=x onerror=alert(1)>\n\n![a cat](https://example.com/c.png)\n\n[go](javascript:alert(1))');
    expect(container.querySelector("img")).toBeNull();
    expect(container).toHaveTextContent("<img src=x onerror=alert(1)>");
    expect(container).toHaveTextContent("[a cat]");
    expect(screen.getByText("go").getAttribute("href") ?? "").not.toContain("javascript");
  });

  it("links only to pages that exist", () => {
    show("[a](/models/Qwen/x) [b](/recipes/bundled/x) [c](/cluster/1?tab=storage) [d](/)");
    expect(screen.queryByRole("link", { name: "a" })).toBeNull();
    expect(screen.getByText("a")).toBeInTheDocument();
    for (const name of ["b", "c", "d"]) expect(screen.getByRole("link", { name })).not.toHaveAttribute("target");
  });

  it("moves within the app for its own pages, and opens a tab for the rest", () => {
    show("[run](/jobs/1) [out](https://example.com) [sly](//example.com) [slyer](/\\\\example.com)");
    expect(screen.getByRole("link", { name: "run" })).not.toHaveAttribute("target");
    for (const name of ["out", "sly", "slyer"]) {
      expect(screen.getByRole("link", { name })).toHaveAttribute("target", "_blank");
      expect(screen.getByRole("link", { name })).toHaveAttribute("rel", "noreferrer noopener");
    }
  });
});
