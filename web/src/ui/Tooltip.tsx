/** What an element is for, a hover or a focus away.
 *
 * `useTip(text)` gives the handlers to put on the element and the bubble to
 * draw beside it. The bubble is drawn at the top of the page, not inside the
 * element's box, so a table that scrolls or a card that clips does not cut it,
 * and the element's own layout is untouched. Hover shows it after a moment,
 * focus at once; leaving, Escape and scrolling put it away. It is in the page
 * only while it shows, and the element is described by it then: a page of
 * three hundred hidden sentences would answer every search for a word.
 *
 * Not the browser's `title`: that does not show on a touch screen or on
 * keyboard focus.
 */

import { cloneElement, useCallback, useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";

/** Long enough that a pointer passing over a row of buttons shows nothing. */
export const TIP_DELAY_MS = 350;
const WIDTH = 280;
const GAP = 6;

export interface TipHandle {
  /** Spread on the element the tip explains. */
  props: {
    "aria-describedby"?: string;
    onMouseEnter?: (e: React.MouseEvent<HTMLElement>) => void;
    onMouseLeave?: (e: React.MouseEvent<HTMLElement>) => void;
    onFocus?: (e: React.FocusEvent<HTMLElement>) => void;
    onBlur?: (e: React.FocusEvent<HTMLElement>) => void;
  };
  /** Drawn anywhere inside the element's component: it places itself. */
  bubble: React.ReactNode;
}

type Handlers = Pick<React.HTMLAttributes<HTMLElement>, "onMouseEnter" | "onMouseLeave" | "onFocus" | "onBlur">;

/** `own` are the element's own handlers, which still run. No text is no tip. */
export function useTip(text: string | null | undefined, own: Handlers = {}, side: "below" | "right" = "below"): TipHandle {
  const id = useId();
  const [at, setAt] = useState<{ left: number; top: number } | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const hide = useCallback(() => {
    if (timer.current) clearTimeout(timer.current);
    timer.current = null;
    setAt(null);
  }, []);

  const show = useCallback((el: HTMLElement) => {
    const rect = el.getBoundingClientRect();
    if (side === "right") {
      // Beside it: under an entry of a menu it would cover the entries below.
      setAt({ left: rect.right + GAP, top: rect.top });
      return;
    }
    // Under the element, kept inside the window on the right.
    const left = Math.max(8, Math.min(rect.left, window.innerWidth - WIDTH - 8));
    setAt({ left, top: rect.bottom + GAP });
  }, [side]);

  useEffect(() => {
    if (!at) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && hide();
    document.addEventListener("keydown", onKey);
    // What it points at has moved: a tip left behind points at nothing.
    window.addEventListener("scroll", hide, true);
    return () => {
      document.removeEventListener("keydown", onKey);
      window.removeEventListener("scroll", hide, true);
    };
  }, [at, hide]);

  useEffect(() => hide, [hide]);

  if (!text) return { props: own, bubble: null };

  return {
    props: {
      "aria-describedby": at ? id : undefined,
      onMouseEnter: (e) => {
        own.onMouseEnter?.(e);
        const el = e.currentTarget;
        if (timer.current) clearTimeout(timer.current);
        timer.current = setTimeout(() => show(el), TIP_DELAY_MS);
      },
      onMouseLeave: (e) => {
        own.onMouseLeave?.(e);
        hide();
      },
      onFocus: (e) => {
        own.onFocus?.(e);
        show(e.currentTarget);
      },
      onBlur: (e) => {
        own.onBlur?.(e);
        hide();
      },
    },
    bubble: at
      ? createPortal(
          <span
            id={id}
            role="tooltip"
            style={{ left: at.left, top: at.top, maxWidth: WIDTH }}
            className="pointer-events-none fixed z-[70] w-max rounded-sm border border-line bg-bg2 px-2.5 py-1.5 text-[12.5px] font-normal normal-case leading-snug tracking-normal text-text shadow-lg"
          >
            {text}
          </span>,
          document.body,
        )
      : null,
  };
}

type Tipped = Handlers & { "aria-describedby"?: string };

/** A tip for an element that is not a kit control: a hand-written button, a
 *  link that acts, an input. It draws nothing of its own around the element,
 *  so the layout is the element's. `text={null}` says its words are all of it. */
export function Tip({ text, side, children }: { text: string | null | undefined; side?: "below" | "right"; children: React.ReactElement<Tipped> }) {
  const own = children.props;
  const tip = useTip(text, own, side);
  const described = [own["aria-describedby"], tip.props["aria-describedby"]].filter(Boolean).join(" ");
  return (
    <>
      {cloneElement(children, { ...tip.props, "aria-describedby": described || undefined })}
      {tip.bubble}
    </>
  );
}

