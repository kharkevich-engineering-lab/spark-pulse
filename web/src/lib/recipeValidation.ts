/** Asking the control plane whether a recipe's YAML can be deployed. */

export interface ValidationIssue {
  field: string;
  message: string;
}

/** Unpack whatever the server said into per-field issues.
 *
 * It answers `{message, errors: [{path, message}]}` — the point of validating
 * before saving is to be told *where* to look, not to be handed one sentence.
 * A plain-string detail is still handled: not every failure on this path comes
 * from the schema.
 */
export function readValidationErrors(payload: unknown, fallback: string): ValidationIssue[] {
  const detail = (payload as { detail?: unknown })?.detail;
  if (typeof detail === "string") return [{ field: "yaml", message: detail }];
  if (detail && typeof detail === "object") {
    const errors = (detail as { errors?: unknown }).errors;
    if (Array.isArray(errors) && errors.length) {
      return errors.map((e) => {
        const { path, message } = e as { path?: string; message?: string };
        return {
          field: path || "yaml",
          message: path ? `${path}: ${message ?? ""}` : (message ?? "invalid"),
        };
      });
    }
    const message = (detail as { message?: string }).message;
    if (message) return [{ field: "yaml", message }];
  }
  return [{ field: "yaml", message: fallback }];
}

/** Checks the YAML with the parser a deploy uses and saves nothing. No issues
 *  means it is valid; `name` is then the recipe's own. Throws when the control
 *  plane could not be reached. */
export async function validateRecipeYaml(
  content: string,
  fallback: string,
): Promise<{ issues: ValidationIssue[]; name?: string }> {
  const response = await fetch("/api/custom-files/recipes/validate", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content }),
    credentials: "include",
  });
  const answer: unknown = await response.json().catch(() => ({}));
  if (!response.ok) return { issues: readValidationErrors(answer, fallback) };
  const name = (answer as { name?: unknown } | null)?.name;
  return { issues: [], name: name ? String(name) : undefined };
}
