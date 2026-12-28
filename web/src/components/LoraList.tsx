/** The LoRAs a recipe names (#691), as a request needs them.
 *
 * One row each: the path a request's `lora` field names, the phrase the
 * prompt has to carry, and the strength its authors made it for. The same
 * list on the recipe, before a run, and on the run, where the paths exist.
 */

import { useT } from "@/lib/i18n";
import type { RecipeLora } from "@/lib/types";

export function LoraList({ loras }: { loras: RecipeLora[] }) {
  const t = useT();
  return (
    <div data-testid="lora-list">
      <p className="px-4 pt-3 text-[12.5px] text-muted">{t("loras.how")}</p>
      <table className="mt-2 w-full text-left text-[12.5px]">
        <thead className="text-muted">
          <tr>
            <th className="px-4 py-1.5 font-medium">{t("loras.path")}</th>
            <th className="px-4 py-1.5 font-medium">{t("loras.trigger")}</th>
            <th className="px-4 py-1.5 font-medium">{t("loras.scale")}</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-line">
          {loras.map((lora) => (
            <tr key={lora.name}>
              <td className="px-4 py-1.5 font-mono break-all" title={`${lora.repo}/${lora.file}`}>
                {lora.path}
              </td>
              <td className="px-4 py-1.5">{lora.trigger || <span className="text-muted">{t("loras.noTrigger")}</span>}</td>
              <td className="px-4 py-1.5 font-mono tabular-nums">{lora.scale}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default LoraList;
