import { useCallback, useEffect, useRef, useState } from "react";
import { copyText } from "@/lib/clipboard";

/** How long a control says what happened, in ms. */
const SAID_FOR_MS = 1800;

export type CopyState = "idle" | "copied" | "failed";

/** Copy, and say on the control what happened for a moment. */
export function useCopy() {
  const [state, setState] = useState<CopyState>("idle");
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(timer.current), []);
  const copy = useCallback(async (text: string) => {
    const done = await copyText(text);
    clearTimeout(timer.current);
    setState(done ? "copied" : "failed");
    timer.current = setTimeout(() => setState("idle"), SAID_FOR_MS);
    return done;
  }, []);
  return { state, copy };
}
