/** The LoRAs a recipe names (#691), as a request needs them.
 *
 * One row each: the path a request's `lora` field names, the phrase the
 * prompt has to carry, and the strength its authors made it for. The same
 * section on the recipe, before a run, and on the run, where the paths exist.
 * Nothing is drawn for a recipe or a run without any.
 */

import { useI18n } from "@/lib/i18n";
import type { RecipeLora } from "@/lib/types";
import { InfoTip, Section, Table, Td, Th, THead, Tr } from "@/ui";

export default function LoraList({ loras, "data-testid": testId }: { loras?: RecipeLora[]; "data-testid"?: string }) {
  const { t } = useI18n();
  if (!loras?.length) return null;
  // One engine for a whole run, so the first row speaks for the list.
  const call = loras[0].use?.call;
  // Only where a recipe keeps one from some engine; a run's list is already its engine's.
  const byEngine = loras.some((lora) => lora.engines?.length);
  return (
    <Section
      flush
      title={t("loras.title")}
      meta={
        <span className="inline-flex items-center gap-1">
          {loras.length}
          <InfoTip label={t("loras.about")}>{call ? t("loras.howCall", { path: call.path }) : t("loras.how")}</InfoTip>
        </span>
      }
      data-testid={testId}
    >
      <Table>
        <THead>
          <Th tip={t("tips.loraList.loraPath")}>{t("loras.path")}</Th>
          <Th tip={t("tips.loraList.loraTrigger")}>{t("loras.trigger")}</Th>
          <Th tip={t("tips.loraList.loraScale")} numeric>{t("loras.scale")}</Th>
          {byEngine && <Th tip={t("tips.loraList.loraEngines")}>{t("loras.engines")}</Th>}
        </THead>
        <tbody>
          {loras.map((lora) => (
            <Tr key={lora.name}>
              <Td mono className="whitespace-nowrap" title={`${lora.repo}: ${lora.file ?? Object.values(lora.files ?? {}).join(", ")}`}>
                {lora.files ? lora.path : String(lora.use?.call?.body.lora_path ?? lora.path)}
              </Td>
              <Td muted={!lora.trigger}>{lora.trigger || t("loras.noTrigger")}</Td>
              <Td numeric>{lora.scale}</Td>
              {byEngine && <Td muted={!lora.engines?.length}>{lora.engines?.join(", ") || t("loras.everyEngine")}</Td>}
            </Tr>
          ))}
        </tbody>
      </Table>
    </Section>
  );
}
