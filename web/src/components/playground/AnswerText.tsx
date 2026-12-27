/** A model's words, drawn as text: line breaks kept, fenced code in a monospace
 * block with Copy. Nothing is parsed as markup. */

import { useState } from "react";
import { Copy } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { Button } from "@/ui";
import { splitFences } from "@/lib/answerText";

function CodeBlock({ text, language }: { text: string; language: string }) {
  const { t } = useI18n();
  const [copied, setCopied] = useState(false);
  return (
    <div className="my-2 overflow-hidden rounded-md border border-line bg-bg2" data-testid="answer-code">
      <div className="flex items-center justify-between gap-2 border-b border-line px-2 py-1 text-[12px] text-muted">
        <span>{language}</span>
        <Button
          size="sm"
          icon={Copy}
          onClick={() =>
            void navigator.clipboard.writeText(text).then(() => {
              setCopied(true);
              setTimeout(() => setCopied(false), 1500);
            })
          }
        >
          {copied ? t("playground.copied") : t("playground.copy")}
        </Button>
      </div>
      <pre className="overflow-x-auto p-2 font-mono text-[12.5px]">
        <code>{text}</code>
      </pre>
    </div>
  );
}

export default function AnswerText({ text }: { text: string }) {
  return (
    <div className="break-words">
      {splitFences(text).map((s, i) =>
        s.kind === "code" ? (
          <CodeBlock key={i} text={s.text} language={s.language} />
        ) : (
          <p key={i} className="whitespace-pre-wrap">
            {s.text}
          </p>
        ),
      )}
    </div>
  );
}
