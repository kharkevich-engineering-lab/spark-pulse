import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { nextSort, sortRows, useSort, Table, THead, Th } from "@/ui";

describe("sortRows", () => {
  it("compares numbers as numbers and keeps the missing at the bottom both ways", () => {
    const rows = [{ v: 10 }, { v: null }, { v: 9 }, { v: 100 }, { v: undefined }];
    expect(sortRows(rows, (r) => r.v, "asc").map((r) => r.v)).toEqual([9, 10, 100, null, undefined]);
    expect(sortRows(rows, (r) => r.v, "desc").map((r) => r.v)).toEqual([100, 10, 9, null, undefined]);
  });

  it("orders text with numeric collation and treats a dash as missing", () => {
    const rows = ["item 10", "—", "Item 9", "", "item 2"];
    expect(sortRows(rows, (r) => r, "asc")).toEqual(["item 2", "Item 9", "item 10", "—", ""]);
  });

  it("compares dates as dates and keeps equal rows in their order", () => {
    const rows = [
      { id: "b", at: new Date("2026-12-10") },
      { id: "a", at: new Date("2026-01-02") },
      { id: "c", at: new Date("2026-12-10") },
    ];
    expect(sortRows(rows, (r) => r.at, "asc").map((r) => r.id)).toEqual(["a", "b", "c"]);
  });
});

describe("nextSort", () => {
  it("goes up, down, then back to the page's order", () => {
    const up = nextSort(null, "size");
    expect(up).toEqual({ key: "size", dir: "asc" });
    const down = nextSort(up, "size");
    expect(down).toEqual({ key: "size", dir: "desc" });
    expect(nextSort(down, "size")).toBeNull();
    expect(nextSort(down, "name")).toEqual({ key: "name", dir: "asc" });
  });
});

function Demo({ rows }: { rows: { name: string; size: number | null }[] }) {
  const { sorted, sortable } = useSort(rows, { name: (r) => r.name, size: (r) => r.size });
  return (
    <Table>
      <THead>
        <Th {...sortable("name")}>Name</Th>
        <Th numeric {...sortable("size")}>Size</Th>
      </THead>
      <tbody>
        {sorted.map((r) => (
          <tr key={r.name} data-testid="row">
            <td>{r.name}</td>
          </tr>
        ))}
      </tbody>
    </Table>
  );
}

describe("a sortable header", () => {
  it("sorts on a click, reverses on the next and restores on the third, with aria-sort", () => {
    render(<Demo rows={[{ name: "b", size: 2 }, { name: "a", size: null }, { name: "c", size: 30 }]} />);
    const names = () => screen.getAllByTestId("row").map((r) => r.textContent);
    const size = screen.getByRole("button", { name: /size/i });
    const th = size.closest("th")!;
    expect(th).toHaveAttribute("aria-sort", "none");
    fireEvent.click(size);
    expect(names()).toEqual(["b", "c", "a"]);
    expect(th).toHaveAttribute("aria-sort", "ascending");
    fireEvent.click(size);
    expect(names()).toEqual(["c", "b", "a"]);
    expect(th).toHaveAttribute("aria-sort", "descending");
    fireEvent.click(size);
    expect(names()).toEqual(["b", "a", "c"]);
  });
});
