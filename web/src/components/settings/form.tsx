/** The Settings form, shared by the five sections.
 *
 * One context holds the form, what the server last said and the message each
 * refused row carries, so a section is only a list of rows and never has to
 * know how a change is kept, reset or saved. `SettingRowView` draws a row from
 * its definition in `lib/settingsModel`: its name, one line of what it changes,
 * where the environment fixes it, the default when it is not the value held,
 * when a change applies, and a reset.
 */

import { createContext, useContext, useState } from "react";
import { ChevronDown, Lock, Undo2 } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import {
  differsFromDefault,
  dotted,
  durationUnit,
  getAt,
  type NumberRow,
  type RowDef,
  type SectionId,
  rowsOf,
  SECTION_APPLIES,
} from "@/lib/settingsModel";
import { NODE_TUNING_IDS, type ClusterNode, type Settings } from "@/lib/types";
import { IconButton, matchesQuery } from "@/ui";
import { SettingRow } from "@/components/SettingsSection";
import { cn } from "@/lib/utils";

export interface SettingsFormValue {
  form: Record<string, unknown>;
  settings: Settings;
  nodes: ClusterNode[] | null | undefined;
  /** Change the value at a path. */
  set: (path: readonly string[], value: unknown) => void;
  /** Put a row back to the packaged default. */
  reset: (row: RowDef) => void;
  /** What the server refused, by row id. */
  errors: Record<string, string>;
  /** The search box, already trimmed. Empty when nothing is searched. */
  query: string;
  /** Counts up whenever the form is put back (a reset, a discard, a clash), so
   *  an input holding half-typed text lets go of it. */
  epoch: number;
  /** The Hugging Face token as typed and not yet saved. It lives here, not in
   *  its row, so it survives a trip to another section. */
  token: { value: string; set: (next: string) => void; savedCount: number };
}

export const SettingsFormContext = createContext<SettingsFormValue | null>(null);

export function useSettingsForm(): SettingsFormValue {
  const value = useContext(SettingsFormContext);
  if (!value) throw new Error("useSettingsForm outside the settings form");
  return value;
}

/** The environment variable fixing a row, or empty. */
export function envVarOf(settings: Settings, row: RowDef): string {
  const fixed = settings.env_fixed ?? {};
  for (const path of row.paths) {
    const found = fixed[dotted(path)];
    if (found) return found;
  }
  return "";
}

/** A value as a person reads it, in its unit. */
export function useFormatValue() {
  const { t } = useI18n();
  return (row: RowDef, value: unknown): string => {
    if (value === null || value === undefined || value === "") {
      return row.kind === "number" && row.nullable ? t("settingsForm.noLimit") : t("common.none");
    }
    switch (row.kind) {
      case "toggle":
        return value ? t("common.on") : t("common.off");
      case "choice":
        return t(`settingsForm.options.${row.id}.${String(value)}`);
      case "lines":
        return Array.isArray(value) ? value.join(", ") : String(value);
      case "number":
        return formatNumber(row, Number(value), t);
      default:
        return String(value);
    }
  };
}

function formatNumber(row: NumberRow, n: number, t: (key: string, vars?: Record<string, string | number>) => string): string {
  if (row.allowZero && n === 0) return t("common.off");
  if (row.duration) {
    const unit = durationUnit(n);
    return `${unit === "minutes" ? n / 60 : n} ${t(`settingsForm.units.${unit}`)}`;
  }
  return row.unit === "count" ? String(n) : `${n} ${t(`settingsForm.units.${row.unit}`)}`;
}

/** The registry row is the one with a choice that has no plain default text:
 *  it says where it resolves for this install. */
function defaultText(row: RowDef, settings: Settings, format: (row: RowDef, value: unknown) => string, t: (k: string, v?: Record<string, string>) => string): string | null {
  if (row.id === "port_range") {
    const d = settings.defaults;
    return d ? `${d.default_port_range_start}–${d.default_port_range_end}` : null;
  }
  if (row.id === "registry_host") {
    return t("settingsForm.registryDefault", { host: settings.environment?.image_registry?.host_default ?? "control" });
  }
  if (row.id === "node_cleanup") return t("common.none");
  if (row.paths.length === 0) return null;
  return format(row, getAt(settings.defaults, row.paths[0]));
}

export interface SettingRowViewProps {
  row: RowDef;
  /** The control. A function receives the wiring to spread, as `SettingRow` does. */
  children: React.ReactNode | ((props: { id: string; "aria-describedby"?: string; "aria-invalid"?: true; disabled?: boolean }) => React.ReactNode);
  /** The switch sits at the row's right edge. */
  end?: boolean;
  /** Extra line under the help, for what only this row has to say. */
  note?: React.ReactNode;
}

export function SettingRowView({ row, children, end, note }: SettingRowViewProps) {
  const { t } = useI18n();
  const { form, settings, errors, reset, query } = useSettingsForm();
  const format = useFormatValue();
  const envVar = envVarOf(settings, row);
  const changed = !envVar && differsFromDefault(form, row, settings.defaults);
  const name = t(`settingsForm.rows.${row.id}.name`);
  const defaultLabel = changed ? defaultText(row, settings, format, t) : null;

  const meta = [
    defaultLabel !== null ? t("settingsForm.default", { value: defaultLabel }) : null,
    // A section that says it once in its heading does not repeat it on every
    // row, unless the row is shown out of its section by a search.
    row.applies && !envVar && (query || row.applies !== SECTION_APPLIES[row.section])
      ? t(`settingsForm.applies.${row.applies}`)
      : null,
  ].filter(Boolean);

  const hint = (
    <>
      {t(`settingsForm.rows.${row.id}.help`)}
      {note && <span className="mt-1 block">{note}</span>}
      {envVar && (
        <span className="mt-1 flex items-start gap-1.5 text-warn">
          <Lock size={12} aria-hidden="true" className="mt-[3px] shrink-0" />
          <span>{t("settingsForm.fixedBy", { variable: envVar })}</span>
        </span>
      )}
      {meta.length > 0 && <span className="mt-1 block text-[12px]">{meta.join(" · ")}</span>}
    </>
  );

  return (
    <div data-row={row.id}>
      <SettingRow
        label={name}
        hint={hint}
        error={errors[row.id]}
        end={end}
      >
        {(control) => (
          <div className={cn("flex items-start gap-2", end && "min-[760px]:justify-end")}>
            <div className="min-w-0 flex-1">
              {typeof children === "function" ? children({ ...control, disabled: Boolean(envVar) }) : children}
            </div>
            {changed && (
              <IconButton
                size="sm"
                icon={Undo2}
                label={t("settingsForm.resetRow", { name })}
                onClick={() => reset(row)}
                className="mt-0.5 shrink-0"
              />
            )}
          </div>
        )}
      </SettingRow>
    </div>
  );
}

/** Whether a row shows for the search: its name, its help or its keywords. */
export function rowMatches(row: RowDef, query: string, t: (key: string) => string): boolean {
  if (!query) return true;
  // The clean-ups are found by their own names, which are not the group's.
  const items = row.id === "node_cleanup" ? NODE_TUNING_IDS.map((id) => `${t(`nodeCleanup.items.${id}.name`)} ${t(`nodeCleanup.items.${id}.help`)}`).join(" ") : "";
  return matchesQuery(query, t(`settingsForm.rows.${row.id}.name`), t(`settingsForm.rows.${row.id}.help`), row.keywords, items);
}

/** The rows of a section's fold that the search keeps. */
export function useVisibleRows(section: SectionId, advanced: boolean): RowDef[] {
  const { t } = useI18n();
  const { query } = useSettingsForm();
  return rowsOf(section, advanced).filter((r) => rowMatches(r, query, t));
}

/** The fold under a section: the settings most installs never touch. It opens
 *  by itself while the search has found something inside, and says how many of
 *  its rows are not at their defaults so a closed fold hides nothing. */
export function AdvancedFold({ section, children }: { section: SectionId; children: React.ReactNode }) {
  const { t, plural } = useI18n();
  const { form, settings, query, errors } = useSettingsForm();
  const [open, setOpen] = useState(false);
  const rows = useVisibleRows(section, true);
  if (rows.length === 0) return null;
  const searching = query.length > 0;
  // A refused value inside the fold opens it: the message belongs at the field.
  const refused = rows.some((r) => r.id in errors);
  const shown = open || searching || refused;
  const changed = rowsOf(section, true).filter((r) => differsFromDefault(form, r, settings.defaults)).length;
  return (
    <div>
      <button
        type="button"
        aria-expanded={shown}
        aria-controls={`advanced-${section}`}
        onClick={() => setOpen((v) => !v)}
        disabled={searching || refused}
        className="flex w-full items-center justify-between gap-3 text-left text-[13.5px] font-medium text-muted transition-colors hover:text-text disabled:cursor-default disabled:hover:text-muted"
      >
        <span>
          {t("settingsForm.advanced")}
          {changed > 0 && (
            <span className="ml-2 rounded-full bg-blue/15 px-2 py-0.5 text-[12px] font-normal text-text">
              {plural("settingsForm.advancedChanged", changed)}
            </span>
          )}
        </span>
        <ChevronDown size={15} aria-hidden="true" className={cn("shrink-0 transition-transform", shown && "rotate-180")} />
      </button>
      {shown && (
        <div id={`advanced-${section}`} className="mt-3 space-y-0 [&>*]:py-3.5 [&>*+*]:border-t [&>*+*]:border-line [&>*:first-child]:border-t [&>*:first-child]:border-line">
          {children}
        </div>
      )}
    </div>
  );
}

/** A reading about how this process is configured: a row with the value where
 *  a control would be, and the variable when the environment is what decides it. */
export function FactView({
  id,
  help,
  decides,
  children,
}: {
  id: string;
  /** Replaces the row's own line of help, for a fact whose meaning depends on its value. */
  help?: React.ReactNode;
  /** The key of `environment.environment_decides` that fixes this reading. */
  decides?: string;
  children: React.ReactNode;
}) {
  const { t } = useI18n();
  const { settings } = useSettingsForm();
  const variable = decides ? settings.environment?.environment_decides?.[decides] : undefined;
  return (
    <div
      data-row={id}
      className="grid grid-cols-1 gap-x-8 gap-y-1.5 min-[760px]:grid-cols-[minmax(0,45fr)_minmax(0,55fr)] min-[760px]:items-start"
    >
      <div className="min-w-0">
        <p className="text-[13.5px] font-medium">{t(`settingsForm.rows.${id}.name`)}</p>
        <p className="mt-0.5 text-[12.5px] leading-snug text-muted">{help ?? t(`settingsForm.rows.${id}.help`)}</p>
        {variable && (
          <p className="mt-1 flex items-start gap-1.5 text-[12.5px] text-warn">
            <Lock size={12} aria-hidden="true" className="mt-[3px] shrink-0" />
            <span>{t("settingsForm.fixedBy", { variable })}</span>
          </p>
        )}
      </div>
      <div className="flex min-w-0 flex-wrap items-center gap-2 break-all min-[760px]:justify-end min-[760px]:text-right">
        {children}
      </div>
    </div>
  );
}
