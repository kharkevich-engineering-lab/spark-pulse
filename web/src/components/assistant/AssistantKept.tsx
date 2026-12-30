/** What the assistant keeps: earlier conversations, and what it was told to
 *  keep in mind. Both can be read and deleted here. */

import { useState } from "react";
import { Trash2 } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { useQuery } from "@/hooks/useQuery";
import { deleteConversation, deleteMemory, fetchConversations, fetchMemory } from "@/lib/assistant";
import ReadError from "@/components/ReadError";
import { Button, ConfirmModal, ErrorLine, IconButton, Spinner, Tabs, Tip, tabTips } from "@/ui";

type Shelf = "conversations" | "memory";

export default function AssistantKept({ current, onOpen, onGone }: { current: string | null; onOpen: (id: string) => void; onGone: () => void }) {
  const { t, language } = useI18n();
  const [shelf, setShelf] = useState<Shelf>("conversations");
  const [clearing, setClearing] = useState(false);
  const [failed, setFailed] = useState("");
  const talks = useQuery(fetchConversations); // silent-read: shown below, for the open shelf
  const memory = useQuery(fetchMemory); // silent-read: shown below, for the open shelf
  const query = shelf === "memory" ? memory : talks;
  const when = (seconds: number) =>
    new Date(seconds * 1000).toLocaleString(language, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });

  /** Delete one, or everything on this shelf. */
  const remove = async (id?: string) => {
    setClearing(false);
    setFailed("");
    try {
      await (shelf === "memory" ? deleteMemory(id) : deleteConversation(id));
      if (shelf === "conversations" && (!id || id === current)) onGone();
    } catch (e) {
      setFailed(e instanceof Error ? e.message : String(e));
    }
    void query.refetch();
  };

  const rows =
    shelf === "memory"
      ? (memory.data?.memories ?? []).map((m) => ({ id: m.id, text: m.text, at: m.created_at }))
      : (talks.data?.conversations ?? []).map((c) => ({ id: c.id, text: c.title, at: c.updated_at }));

  return (
    <div className="space-y-3" data-testid="assistant-kept">
      <Tabs
        label={t("assistant.kept")}
        value={shelf}
        onChange={(id) => {
          setShelf(id as Shelf);
          setFailed("");
        }}
        tabs={tabTips([
          { id: "conversations", label: t("assistant.conversations") },
          { id: "memory", label: t("assistant.memory") },
        ], { conversations: t("tips.assistantKept.shelfConversations"), memory: t("tips.assistantKept.shelfMemory") })}
      />
      {query.loading && !query.data && <Spinner size="sm" label={t("common.loading")} />}
      <ReadError what={t(shelf === "memory" ? "readErrors.assistantMemory" : "readErrors.assistantConversations")} error={query.error} onRetry={query.refetch} />
      {failed && <ErrorLine>{failed}</ErrorLine>}
      {shelf === "memory" && memory.data?.on === false && <p className="text-[12.5px] text-warn">{t("assistant.memoryOff")}</p>}
      {query.data && rows.length === 0 && (
        <p className="text-[13.5px] text-muted">{t(shelf === "memory" ? "assistant.noMemory" : "assistant.noConversations")}</p>
      )}
      {rows.length > 0 && (
        <>
          <ul className="divide-y divide-line rounded-md border border-line bg-surface">
            {rows.map((row) => (
              <li key={row.id} className="flex items-center gap-1 pr-1.5">
                {shelf === "conversations" ? (
                  <Tip text={t("tips.assistantKept.openConversation")}><button
                    type="button"
                    aria-current={row.id === current || undefined}
                    onClick={() => onOpen(row.id)}
                    className="min-w-0 flex-1 px-3 py-2 text-left transition-colors hover:bg-bg2"
                  >
                    <span className={cn("block truncate text-[13.5px]", row.id === current && "font-semibold")}>{row.text}</span>
                    <span className="block text-[12px] text-muted">{when(row.at)}</span>
                  </button></Tip>
                ) : (
                  <p className="min-w-0 flex-1 break-words px-3 py-2 text-[13.5px]">{row.text}</p>
                )}
                <IconButton
                  size="sm"
                  icon={Trash2}
                  className="border-transparent"
                  label={t(shelf === "memory" ? "assistant.forget" : "assistant.remove", { what: row.text })}
                  onClick={() => void remove(row.id)}
                />
              </li>
            ))}
          </ul>
          <div className="flex items-center justify-between gap-3">
            <p className="text-[12px] text-muted">
              {shelf === "conversations" && talks.data ? t("assistant.keptFor", { days: talks.data.days }) : t("assistant.memoryUse")}
            </p>
            <Button tip={t("tips.assistantKept.clearShelf")} size="sm" className="shrink-0" onClick={() => setClearing(true)}>
              {t(shelf === "memory" ? "assistant.forgetAll" : "assistant.removeAll")}
            </Button>
          </div>
        </>
      )}
      <ConfirmModal
        open={clearing}
        onClose={() => setClearing(false)}
        onConfirm={() => void remove()}
        title={t(shelf === "memory" ? "assistant.forgetAll" : "assistant.removeAll")}
        message={t(shelf === "memory" ? "assistant.forgetAllAsk" : "assistant.removeAllAsk", { count: rows.length })}
        confirmLabel={t("common.delete")}
        confirmVariant="danger"
      />
    </div>
  );
}
