/** The form controls, and the label/hint/error frame around them.
 *
 * `inputCls` was declared twice (Settings and Engines) and written out by hand
 * a dozen more times, in two radii and two type sizes, half of them
 * monospaced because one of the two originals was. The frame is the part that
 * was never shared at all: a hint was a `<p className="text-xs">` wherever
 * somebody remembered one, and an error was usually a banner at the top of the
 * page rather than a line under the control that failed.
 *
 * `Field` wires the three together — the label points at the control, the hint
 * and the error are named by `aria-describedby`, and an error sets
 * `aria-invalid` — so a screen reader reads the failure with the field rather
 * than announcing it somewhere else on the page.
 */

import { useId } from "react";
import { useTip } from "./Tooltip";
import type { LucideIcon } from "lucide-react";
import { cn } from "@/lib/utils";
import { ErrorLine } from "./ErrorLine";

/** Shared by input, select and textarea: `10px 12px`, 14px, on `--bg` so the
 *  control is darker than the surface it sits on. */
const CONTROL =
  "w-full text-[14px] rounded-sm bg-bg border border-line text-text " +
  "placeholder:text-muted transition-colors duration-200 " +
  "focus:border-blue focus:outline-none " +
  "aria-[invalid]:border-bad disabled:opacity-[0.55] disabled:cursor-not-allowed";

export type InputProps = React.InputHTMLAttributes<HTMLInputElement> & {
  /** Paths, ports and image references read better in the mono face. */
  mono?: boolean;
};

/** One height for a single-line control, and the same as a `md` Button, so a
 * form row of fields and a button lines up whatever the controls are. Left to
 * their content, a native `<select>` came out 3px shorter than an input beside
 * it, and a button 2px taller — the row's labels and bottoms visibly stepped. */
const SINGLE_LINE = "h-9";
const PADDED = "px-3 py-2.5";

export function Input({ className, mono, ...rest }: InputProps) {
  return <input className={cn(CONTROL, PADDED, SINGLE_LINE, mono && "font-mono text-[13px]", className)} {...rest} />;
}

export type SelectProps = React.SelectHTMLAttributes<HTMLSelectElement>;

/** The browser's own arrow is drawn differently by each one and sits against the
 *  edge, so `chevron` (index.css) draws it: one arrow, in the theme's colour. */
export function Select({ className, children, ...rest }: SelectProps) {
  return (
    <select className={cn(CONTROL, SINGLE_LINE, "chevron truncate py-0 pl-3 pr-9", className)} {...rest}>
      {children}
    </select>
  );
}

export interface SegmentedProps<T extends string> {
  options: readonly { id: T; label: string; icon?: LucideIcon }[];
  value: T;
  onChange: (next: T) => void;
  /** Names the group. */
  label: string;
  disabled?: boolean;
  "aria-describedby"?: string;
  /** What the choice decides, shown on hover and focus of the group. */
  tip?: string | null;
}

/** One of two to four short choices, all in sight. More of them, or longer
 *  ones, are a `Select`. Real radio buttons, so the arrow keys work. */
export function Segmented<T extends string>({ options, value, onChange, label, disabled, tip, ...rest }: SegmentedProps<T>) {
  const name = useId();
  const explained = useTip(tip);
  const described = [rest["aria-describedby"], explained.props["aria-describedby"]].filter(Boolean).join(" ");
  return (
    <div
      role="radiogroup"
      aria-label={label}
      className={cn("flex h-9 w-full items-stretch gap-0.5 rounded-sm border border-line bg-bg2 p-[3px]", disabled && "opacity-[0.55]")}
      {...rest}
      {...explained.props}
      aria-describedby={described || undefined}
    >
      {explained.bubble}
      {options.map(({ id, label: text, icon: Icon }) => (
        <label
          key={id}
          className={cn(
            "relative flex min-w-0 flex-1 items-center justify-center gap-1.5 rounded-[4px] px-2 text-[13px] font-medium transition-colors duration-150",
            "has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-blue",
            disabled ? "cursor-not-allowed" : "cursor-pointer",
            value === id ? "bg-blue/10 text-text shadow-[0_0_0_1px_var(--line-strong)]" : "text-muted hover:text-text",
          )}
        >
          <input
            type="radio"
            name={name}
            checked={value === id}
            disabled={disabled}
            onChange={() => onChange(id)}
            className="absolute inset-0 cursor-[inherit] opacity-0"
          />
          {Icon && <Icon size={14} aria-hidden="true" className="shrink-0" />}
          <span className="truncate">{text}</span>
        </label>
      ))}
    </div>
  );
}

export type TextareaProps = React.TextareaHTMLAttributes<HTMLTextAreaElement> & {
  mono?: boolean;
};

export function Textarea({ className, mono, ...rest }: TextareaProps) {
  return (
    <textarea
      className={cn(CONTROL, PADDED, "resize-y", mono && "font-mono text-[13px]", className)}
      {...rest}
    />
  );
}

export interface FieldProps {
  label: string;
  /** One line under the control saying what the value means. */
  hint?: React.ReactNode;
  /** What the value is for, shown on hover of the label and while the control
   *  has focus: for a form too dense for a hint under every control. */
  tip?: string | null;
  /** One red line under the control. Absent or empty renders nothing. */
  error?: React.ReactNode;
  /** The control. A function receives the id and aria wiring to spread. */
  children: React.ReactNode | ((props: FieldControlProps) => React.ReactNode);
  className?: string;
}

export interface FieldControlProps {
  id: string;
  "aria-describedby"?: string;
  "aria-invalid"?: true;
}

export function Field({ label, hint, tip, error, children, className }: FieldProps) {
  const id = useId();
  const explained = useTip(tip);
  const hintId = `${id}-hint`;
  const errorId = `${id}-error`;
  const describedBy = [hint ? hintId : null, error ? errorId : null, explained.props["aria-describedby"] ?? null].filter(Boolean).join(" ");

  const control: FieldControlProps = {
    id,
    "aria-describedby": describedBy || undefined,
    "aria-invalid": error ? true : undefined,
  };

  return (
    // Focus and blur come up from the control, so its tip shows while it is typed in.
    <div className={cn("space-y-1.5", className)} onFocus={explained.props.onFocus} onBlur={explained.props.onBlur}>
      <label htmlFor={id} className="block w-fit text-[13px] font-medium text-text" onMouseEnter={explained.props.onMouseEnter} onMouseLeave={explained.props.onMouseLeave}>
        {label}
      </label>
      {explained.bubble}
      {typeof children === "function" ? children(control) : children}
      {hint && (
        <p id={hintId} className="text-[13px] leading-snug text-muted">
          {hint}
        </p>
      )}
      <ErrorLine id={errorId} className="mt-1">
        {error}
      </ErrorLine>
    </div>
  );
}

export default Field;
