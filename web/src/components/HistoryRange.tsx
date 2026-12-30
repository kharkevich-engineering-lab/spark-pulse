import { RANGES } from "@/lib/metricHistory";
import { useI18n } from "@/lib/i18n";
import { Tabs } from "@/ui";

/** How far back a chart reaches. */
export default function HistoryRange({ value, onChange }: { value: number; onChange: (seconds: number) => void }) {
  const { t } = useI18n();
  return (
    <Tabs
      label={t("history.range")}
      tabs={RANGES.map((s) => ({ id: String(s), label: t(`history.ranges.${s}`), tip: t(`history.tips.${s}`) }))}
      value={String(value)}
      onChange={(id) => onChange(Number(id))}
    />
  );
}
