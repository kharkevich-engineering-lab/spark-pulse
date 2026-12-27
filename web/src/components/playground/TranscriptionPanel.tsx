import { useRef, useState } from "react";
import { Copy, Mic, Square } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { duration } from "@/lib/playground";
import { Button, ErrorLine, Field, Input } from "@/ui";
import { microphoneBlocker, transcribe, type PlaygroundRun, type TranscriptionAnswer } from "@/lib/playground";

export default function TranscriptionPanel({ run }: { run: PlaygroundRun }) {
  const { t } = useI18n();
  const [file, setFile] = useState<File | null>(null);
  const [language, setLanguage] = useState("");
  const [recording, setRecording] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [answer, setAnswer] = useState<TranscriptionAnswer | null>(null);
  const [copied, setCopied] = useState(false);
  const recorder = useRef<MediaRecorder | null>(null);
  const blocker = microphoneBlocker();

  const send = async (blob: Blob, name: string) => {
    setBusy(true);
    setError(null);
    try {
      setAnswer(await transcribe(run.id, blob, name, language.trim() || undefined));
    } catch (e) {
      setAnswer(null);
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const record = async () => {
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const chunks: Blob[] = [];
      const rec = new MediaRecorder(stream);
      rec.ondataavailable = (e) => chunks.push(e.data);
      rec.onstop = () => {
        stream.getTracks().forEach((track) => track.stop());
        setRecording(false);
        void send(new Blob(chunks, { type: rec.mimeType || "audio/webm" }), "recording.webm");
      };
      recorder.current = rec;
      rec.start();
      setRecording(true);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <div className="space-y-4" data-testid="transcription-panel">
      <div className="grid gap-3 min-[600px]:grid-cols-2">
        <Field label={t("playground.transcription.file")}>
          {(p) => <Input {...p} type="file" accept="audio/*,video/*" onChange={(e) => setFile(e.target.files?.[0] ?? null)} />}
        </Field>
        <Field label={t("playground.transcription.language")} hint={t("playground.transcription.languageHint")}>
          {(p) => <Input {...p} maxLength={12} value={language} onChange={(e) => setLanguage(e.target.value)} />}
        </Field>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="primary" loading={busy} disabled={!file} onClick={() => file && void send(file, file.name)}>
          {t("playground.transcription.transcribe")}
        </Button>
        {recording ? (
          <Button icon={Square} onClick={() => recorder.current?.stop()}>
            {t("playground.transcription.stopRecording")}
          </Button>
        ) : (
          <Button icon={Mic} disabled={blocker !== null || busy} onClick={() => void record()}>
            {t("playground.transcription.record")}
          </Button>
        )}
      </div>
      {blocker && (
        <p className="text-[13px] text-muted" data-testid="mic-blocker">
          {t(blocker === "insecure" ? "playground.transcription.micInsecure" : "playground.transcription.micUnsupported")}
        </p>
      )}
      {error && <ErrorLine>{error}</ErrorLine>}
      {answer && (
        <div className="space-y-2" data-testid="transcription-answer">
          <p className="whitespace-pre-wrap break-words rounded-md border border-line bg-bg2 p-3 text-[14px]">
            {answer.text || t("playground.transcription.nothingHeard")}
          </p>
          <p className="flex flex-wrap items-center gap-3 text-[12.5px] text-muted">
            <span>{t("playground.transcription.took", { value: duration(answer.seconds) })}</span>
            <Button
              size="sm"
              icon={Copy}
              onClick={() =>
                void navigator.clipboard.writeText(answer.text).then(() => {
                  setCopied(true);
                  setTimeout(() => setCopied(false), 1500);
                })
              }
            >
              {copied ? t("playground.copied") : t("playground.copy")}
            </Button>
          </p>
        </div>
      )}
    </div>
  );
}
