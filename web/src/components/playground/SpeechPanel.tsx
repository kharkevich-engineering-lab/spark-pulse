import { useEffect, useMemo, useState } from "react";
import { Download } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { duration } from "@/lib/playground";
import { Button, ErrorLine, Field, Select, Textarea } from "@/ui";
import { blobOf, fetchVoices, saveBlob, speak, type PlaygroundRun, type SpeechAnswer } from "@/lib/playground";

export default function SpeechPanel({ run }: { run: PlaygroundRun }) {
  const { t } = useI18n();
  const [text, setText] = useState("");
  const [voices, setVoices] = useState<string[]>([]);
  const [voice, setVoice] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [answer, setAnswer] = useState<SpeechAnswer | null>(null);

  useEffect(() => {
    let live = true;
    fetchVoices(run.id)
      .then((v) => live && setVoices(v))
      .catch(() => live && setVoices([]));
    return () => {
      live = false;
    };
  }, [run.id]);

  const blob = useMemo(() => (answer?.decodable ? blobOf(answer.audio_base64, "audio/wav") : null), [answer]);
  const url = useMemo(() => (blob ? URL.createObjectURL(blob) : null), [blob]);
  useEffect(() => () => { if (url) URL.revokeObjectURL(url); }, [url]);

  const go = async () => {
    setBusy(true);
    setError(null);
    try {
      setAnswer(await speak(run.id, text.trim(), voice));
    } catch (e) {
      setAnswer(null);
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-4" data-testid="speech-panel">
      <Field label={t("playground.speech.text")}>
        {(p) => <Textarea {...p} rows={3} value={text} onChange={(e) => setText(e.target.value)} />}
      </Field>
      {voices.length > 0 && (
        <Field label={t("playground.speech.voice")}>
          {(p) => (
            <Select {...p} className="py-0!" value={voice} onChange={(e) => setVoice(e.target.value)}>
              <option value="">{t("playground.speech.engineDefault")}</option>
              {voices.map((v) => (
                <option key={v} value={v}>
                  {v}
                </option>
              ))}
            </Select>
          )}
        </Field>
      )}
      <Button variant="primary" loading={busy} disabled={!text.trim()} onClick={() => void go()}>
        {t("playground.speech.speak")}
      </Button>
      {error && <ErrorLine>{error}</ErrorLine>}
      {answer && (
        <div className="space-y-2" data-testid="speech-answer">
          {url ? <audio controls src={url} className="w-full max-w-[32rem]"><track kind="captions" /></audio> : <ErrorLine>{t("playground.speech.undecodable")}</ErrorLine>}
          {answer.silent && <ErrorLine>{t("playground.speech.silent")}</ErrorLine>}
          <p className="flex flex-wrap items-center gap-3 text-[12.5px] text-muted">
            <span>
              {t("playground.speech.took", {
                value: duration(answer.seconds),
                length: answer.audio_seconds === null ? "?" : duration(answer.audio_seconds),
              })}
            </span>
            {blob && (
              <Button size="sm" icon={Download} onClick={() => saveBlob(blob, "playground-speech.wav")}>
                {t("playground.save")}
              </Button>
            )}
          </p>
        </div>
      )}
    </div>
  );
}
