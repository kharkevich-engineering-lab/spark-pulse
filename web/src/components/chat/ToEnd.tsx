/** Over a log the reader has scrolled up in: back to the newest words. */

import { Tip } from "@/ui";
import { ArrowDown } from "lucide-react";
import { useI18n } from "@/lib/i18n";

export default function ToEnd({ show, onClick }: { show: boolean; onClick: () => void }) {
  const { t } = useI18n();
  if (!show) return null;
  return (
    <Tip text={t("tips.toEnd.backToLatest")}><button
      type="button"
      onClick={onClick}
      className="absolute bottom-3 left-1/2 inline-flex h-8 -translate-x-1/2 items-center gap-1.5 rounded-full border border-line bg-surface px-3 text-[12.5px] font-medium shadow-lg transition-colors hover:border-line-strong"
    >
      <ArrowDown size={14} aria-hidden="true" />
      {t("chat.toEnd")}
    </button></Tip>
  );
}
