import { act, renderHook } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { useCopy } from "@/hooks/useCopy";
import { copyText } from "@/lib/clipboard";

vi.mock("@/lib/clipboard", () => ({ copyText: vi.fn() }));

it("says nothing and starts no timer once the control is gone", async () => {
  let settle: (ok: boolean) => void = () => {};
  vi.mocked(copyText).mockReturnValue(new Promise((resolve) => (settle = resolve)));
  const { result, unmount } = renderHook(() => useCopy());
  const copied = result.current.copy("x");
  unmount();
  const timers = vi.spyOn(globalThis, "setTimeout");
  await act(async () => settle(true));
  expect(await copied).toBe(true);
  expect(timers.mock.calls.filter(([, ms]) => ms === 1800)).toEqual([]);
  timers.mockRestore();
});
