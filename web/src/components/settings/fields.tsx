/** The inputs a row is made of.
 *
 * `NumberField` is the one place a typed number becomes a setting. It keeps the
 * text as typed while the field has focus and gives the form only a value the
 * row accepts, because a number is written one digit at a time and "5" on the
 * way to "500" is not a stall threshold of 5. Leaving the field puts what was
 * typed into range, or back to what it was when it is not a number at all.
 * A duration reads in minutes where it is whole and keeps seconds underneath,
 * with the unit one click away, so "15 minutes" is shown and 90 seconds can
 * still be said.
 */

import { useState } from "react";
import { useI18n } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { useSettingsForm } from "./form";
import {
  clampTo,
  durationUnit,
  fromUnit,
  inRange,
  toUnit,
  type DurationUnit,
  type NumberRow,
} from "@/lib/settingsModel";
import { Input, Select, Textarea } from "@/ui";

export interface FieldWiring {
  id: string;
  "aria-describedby"?: string;
  "aria-invalid"?: true;
  disabled?: boolean;
}

export function NumberField({
  row,
  value,
  onChange,
  wiring,
  name,
}: {
  row: NumberRow;
  value: number | null | undefined;
  onChange: (next: number | null) => void;
  wiring: FieldWiring;
  /** Names the input when the unit select is its neighbour. */
  name: string;
}) {
  const { t } = useI18n();
  const [text, setText] = useState<string | null>(null);
  const [unit, setUnit] = useState<DurationUnit>(() => durationUnit(value));
  // The form was put back: drop what was half-typed and read the unit afresh.
  const { epoch } = useSettingsForm();
  const [seen, setSeen] = useState(epoch);
  if (seen !== epoch) {
    setSeen(epoch);
    setText(null);
    setUnit(durationUnit(value));
  }
  const inUnit: DurationUnit = row.duration ? unit : "seconds";
  const scale = (n: number) => (row.duration ? fromUnit(n, inUnit) : n);
  const shown = value === null || value === undefined ? "" : String(row.duration ? toUnit(value, inUnit) : value);

  const suffix = !row.duration && row.unit !== "count" ? t(`settingsForm.units.${row.unit}`) : null;

  const parse = (raw: string): number | null | undefined => {
    const trimmed = raw.trim();
    if (trimmed === "") return row.nullable ? null : undefined;
    const n = Number(trimmed);
    return Number.isFinite(n) ? scale(n) : undefined;
  };

  return (
    <div className="flex min-w-0 flex-1 items-center gap-2">
      <div className="relative min-w-0 flex-1">
        <Input
          {...wiring}
          mono
          className={cn("no-spin", suffix && "!pr-20")}
          type="number"
          aria-label={name}
          min={row.duration ? undefined : row.min}
          max={row.duration ? undefined : row.max}
          step={row.step ?? (row.duration && inUnit === "minutes" ? 0.5 : 1)}
          value={text ?? shown}
          placeholder={row.nullable ? t("settingsForm.noLimit") : undefined}
          onChange={(e) => {
            setText(e.target.value);
            const parsed = parse(e.target.value);
            // Only a complete value the row accepts reaches the form.
            if (parsed === null) onChange(null);
            else if (parsed !== undefined && inRange(row, parsed)) onChange(parsed);
          }}
          onBlur={() => {
            if (text !== null) {
              const parsed = parse(text);
              if (parsed === null) onChange(null);
              else if (parsed !== undefined) onChange(clampTo(row, parsed));
            }
            setText(null);
          }}
        />
        {suffix && (
          <span className="pointer-events-none absolute inset-y-0 right-3 flex items-center text-[13px] text-muted">{suffix}</span>
        )}
      </div>
      {row.duration && (
        <Select
          aria-label={t("settingsForm.unitOf", { name })}
          value={inUnit}
          disabled={wiring.disabled}
          onChange={(e) => {
            setText(null);
            setUnit(e.target.value as DurationUnit);
          }}
          className="!w-32 shrink-0"
        >
          <option value="seconds">{t("settingsForm.units.seconds")}</option>
          <option value="minutes">{t("settingsForm.units.minutes")}</option>
        </Select>
      )}
    </div>
  );
}

/** One entry per line. The text is kept as typed while the field has focus: a
 *  list rebuilt from the form on every keystroke drops the blank line a person
 *  has just made to start the next entry. */
export function LinesField({
  value,
  onChange,
  wiring,
  name,
}: {
  value: string[];
  onChange: (next: string[]) => void;
  wiring: FieldWiring;
  name: string;
}) {
  const [text, setText] = useState<string | null>(null);
  const { epoch } = useSettingsForm();
  const [seen, setSeen] = useState(epoch);
  if (seen !== epoch) {
    setSeen(epoch);
    setText(null);
  }
  return (
    <Textarea
      {...wiring}
      aria-label={name}
      mono
      rows={4}
      value={text ?? value.join("\n")}
      onChange={(e) => {
        setText(e.target.value);
        onChange(
          e.target.value
            .split("\n")
            .map((l) => l.trim())
            .filter(Boolean),
        );
      }}
      onBlur={() => setText(null)}
    />
  );
}
