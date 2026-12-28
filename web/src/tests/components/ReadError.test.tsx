import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import ReadError from "@/components/ReadError";

describe("ReadError", () => {
  it("renders nothing without an error", () => {
    const { container } = render(<ReadError what="the nodes" error={null} onRetry={() => {}} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("names what could not be read and asks again on Retry", () => {
    const retry = vi.fn();
    render(<ReadError what="the nodes" error="API 500: down" onRetry={retry} />);
    expect(screen.getByRole("alert")).toHaveTextContent("Could not read the nodes: API 500: down");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(retry).toHaveBeenCalledOnce();
  });

  it("has no Retry when it cannot ask again", () => {
    render(<ReadError what="the nodes" error="down" />);
    expect(screen.queryByRole("button")).toBeNull();
  });
});
