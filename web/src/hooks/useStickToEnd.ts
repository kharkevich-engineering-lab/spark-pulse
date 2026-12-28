/** A scrolling log that follows its end while the reader is at it.
 *
 * Scrolling up to read stops the following, so new words never pull the text
 * away; `away` says there is more below, and `toEnd` goes back to it.
 */

import { useCallback, useLayoutEffect, useRef, useState } from "react";

const NEAR = 40;

export function useStickToEnd<T extends HTMLElement>(content: unknown) {
  const ref = useRef<T>(null);
  const following = useRef(true);
  const [away, setAway] = useState(false);

  const onScroll = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    following.current = el.scrollHeight - el.scrollTop - el.clientHeight < NEAR;
    setAway(!following.current);
  }, []);

  const toEnd = useCallback(() => {
    following.current = true;
    setAway(false);
    const el = ref.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, []);

  useLayoutEffect(() => {
    const el = ref.current;
    if (el && following.current) el.scrollTop = el.scrollHeight;
  }, [content]);

  return { ref, away, onScroll, toEnd };
}
