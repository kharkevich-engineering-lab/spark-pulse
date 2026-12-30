/** A recipe's editable fields as one YAML text, and that text read back.
 *
 * YAML 1.1, because that is what the control plane reads: under 1.2 a plain
 * `on` is a word, under 1.1 it is `true`, so the text has to be quoted for the
 * reader it will meet.
 */

import { parse, stringify } from "yaml";

export interface RecipeFields {
  model: string;
  container: string;
  command: string;
  defaults: Record<string, unknown>;
  env: Record<string, string>;
  build_args: string[];
  mods: string[];
}

export type ReadRecipe =
  | { ok: true; fields: Partial<RecipeFields> & Pick<RecipeFields, "env" | "build_args" | "mods"> }
  /** `field` is the one of the wrong shape; without it the text is not YAML. */
  | { ok: false; field?: string; reason?: string };

/** The fields a recipe has; an empty one is left out. */
export function recipeToYaml(name: string, fields: RecipeFields): string {
  const { model, container, command, defaults, env, build_args, mods } = fields;
  return stringify(
    {
      name,
      model,
      container,
      ...(command && { command }),
      ...(Object.keys(defaults).length > 0 && { defaults }),
      ...(Object.keys(env).length > 0 && { env }),
      ...(build_args.length > 0 && { build_args }),
      ...(mods.length > 0 && { mods }),
    },
    // No folding: a long command stays the line it is.
    { version: "1.1", lineWidth: 0 },
  );
}

const isMap = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

/** What the text says. `env`, `build_args` and `mods` are whole lists, so one
 *  that is not there is empty; any other field that is not there is left out. */
export function yamlToRecipe(text: string): ReadRecipe {
  let typed: unknown;
  let plain: unknown;
  try {
    typed = parse(text, { version: "1.1" });
    // The same text with every value as it is written: an environment variable
    // is text, and `1.10` read as a number would come back `1.1`.
    plain = parse(text, { schema: "failsafe" });
  } catch (e) {
    return { ok: false, reason: e instanceof Error ? e.message.split("\n")[0] : undefined };
  }
  if (!isMap(typed) || !isMap(plain)) return { ok: false };

  const fields: Partial<RecipeFields> = {};
  for (const key of ["model", "container", "command"] as const) {
    const value = typed[key];
    if (value === undefined) continue;
    if (value !== null && typeof value !== "string") return { ok: false, field: key };
    fields[key] = value ?? "";
  }
  if (typed.defaults !== undefined && typed.defaults !== null) {
    if (!isMap(typed.defaults)) return { ok: false, field: "defaults" };
    fields.defaults = typed.defaults;
  }
  const env: Record<string, string> = {};
  if (typed.env !== undefined && typed.env !== null) {
    if (!isMap(plain.env)) return { ok: false, field: "env" };
    for (const [key, value] of Object.entries(plain.env)) {
      if (value !== null && typeof value !== "string") return { ok: false, field: "env" };
      env[key] = value ?? "";
    }
  }
  const lists = { build_args: [] as string[], mods: [] as string[] };
  for (const key of ["build_args", "mods"] as const) {
    if (typed[key] === undefined || typed[key] === null) continue;
    const list = plain[key];
    if (!Array.isArray(list) || !list.every((item) => typeof item === "string")) return { ok: false, field: key };
    lists[key] = list as string[];
  }
  return { ok: true, fields: { ...fields, env, ...lists } };
}
