/** What a recipe sets, to read. Only what it does set: a recipe with no mods
 *  has no line about mods. Changing any of it is Customize. */

import { useI18n } from "@/lib/i18n";
import type { RecipeDetail } from "@/lib/types";

function Pairs({ values }: { values: [string, unknown][] }) {
  return (
    <span className="block space-y-0.5">
      {values.map(([key, value]) => (
        <span key={key} className="block break-words">
          <span className="text-muted">{key}</span> {typeof value === "object" ? JSON.stringify(value) : String(value)}
        </span>
      ))}
    </span>
  );
}

export default function RecipeFacts({ recipe }: { recipe: RecipeDetail }) {
  const { t } = useI18n();
  const defaults = Object.entries(recipe.defaults ?? {});
  const env = Object.entries(recipe.env ?? {});
  const rows: [string, React.ReactNode][] = [];
  if (recipe.model) rows.push([t("recipeForm.model"), recipe.model]);
  if (recipe.container) rows.push([t("recipeForm.container"), recipe.container]);
  if (defaults.length > 0) rows.push([t("recipeForm.defaults"), <Pairs key="d" values={defaults} />]);
  if (env.length > 0) rows.push([t("recipeForm.env"), <Pairs key="e" values={env} />]);
  if (recipe.build_args?.length) rows.push([t("recipeForm.buildArgs"), recipe.build_args.join(" ")]);
  if (recipe.mods?.length) rows.push([t("recipeForm.mods"), recipe.mods.join(", ")]);
  if (recipe.command) {
    rows.push([
      t("recipeForm.command"),
      <pre key="c" className="overflow-x-auto whitespace-pre-wrap break-words">{recipe.command.trim()}</pre>,
    ]);
  }
  return (
    <dl className="grid grid-cols-1 gap-x-4 gap-y-1 text-[13px] sm:grid-cols-[150px_minmax(0,1fr)] sm:gap-y-2.5" data-testid="recipe-facts">
      {rows.map(([label, value]) => (
        <div key={label} className="contents">
          <dt className="text-muted">{label}</dt>
          <dd className="mb-2 min-w-0 break-words font-mono text-[12.5px] sm:mb-0">{value}</dd>
        </div>
      ))}
    </dl>
  );
}
