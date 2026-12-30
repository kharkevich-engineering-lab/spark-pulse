/** Where a message is written: one box that grows with the text, its buttons
 *  inside it. Enter sends, Shift+Enter starts a new line. */

import { forwardRef, useImperativeHandle, useLayoutEffect, useRef } from "react";
import { ArrowUp, Square } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { IconButton, Tip } from "@/ui";

export interface ComposerProps {
  value: string;
  onChange: (next: string) => void;
  onSend: () => void;
  onStop: () => void;
  busy: boolean;
  /** Something other than text is ready to send: a picture. */
  ready?: boolean;
  disabled?: boolean;
  label: string;
  placeholder: string;
  /** At the left, under the text. */
  children?: React.ReactNode;
  className?: string;
}

export const Composer = forwardRef<HTMLTextAreaElement, ComposerProps>(function Composer(
  { value, onChange, onSend, onStop, busy, ready = false, disabled, label, placeholder, children, className },
  ref,
) {
  const { t } = useI18n();
  const box = useRef<HTMLTextAreaElement>(null);
  useImperativeHandle(ref, () => box.current as HTMLTextAreaElement);

  useLayoutEffect(() => {
    const el = box.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 200)}px`;
  }, [value]);

  return (
    <div
      className={cn(
        "rounded-md border border-line bg-bg2 transition-colors focus-within:border-blue",
        className,
      )}
    >
      <Tip text={t("tips.composer.messageBox")}><textarea
        ref={box}
        rows={1}
        value={value}
        disabled={disabled}
        aria-label={label}
        placeholder={placeholder}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
            e.preventDefault();
            onSend();
          }
        }}
        className="block max-h-[200px] w-full resize-none bg-transparent px-3 pb-1 pt-2.5 text-[14px] leading-relaxed text-text outline-none placeholder:text-muted disabled:opacity-60"
      /></Tip>
      <div className="flex min-h-10 items-center gap-1 px-1.5 pb-1.5">
        {children}
        <span className="ml-auto" />
        {busy ? (
          <IconButton size="sm" icon={Square} label={t("playground.chat.stop")} onClick={onStop} />
        ) : (
          <IconButton
            size="sm"
            variant="primary"
            icon={ArrowUp}
            label={t("playground.chat.send")}
            onClick={onSend}
            disabled={disabled || (!value.trim() && !ready)}
          />
        )}
      </div>
    </div>
  );
});

export default Composer;
