// The JSON schemas in spark_pulse/schemas/ carry `$id`s under the site's
// address. Publish them there from the package, so the identifier answers.
// There is no second copy in git: the build copies them.
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { REPO_ROOT } from "./published.mjs";

export const SCHEMAS_DIR = path.join(REPO_ROOT, "spark_pulse", "schemas");

export function schemas() {
  return {
    name: "spark-pulse-schemas",
    hooks: {
      "astro:build:done": ({ dir, logger }) => {
        const out = path.join(fileURLToPath(dir), "schemas");
        fs.mkdirSync(out, { recursive: true });
        const files = fs.readdirSync(SCHEMAS_DIR).filter((name) => name.endsWith(".json"));
        for (const name of files) fs.copyFileSync(path.join(SCHEMAS_DIR, name), path.join(out, name));
        logger.info(`copied ${files.length} schema(s) to /schemas/`);
      },
    },
  };
}
