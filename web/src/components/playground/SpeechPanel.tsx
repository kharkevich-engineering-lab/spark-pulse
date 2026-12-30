import { useEffect, useMemo, useState } from "react";
import { Download } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { useKept } from "@/hooks/useKept";
import { usePlaygroundCalls, wasAborted } from "@/hooks/usePlaygroundCalls";
import { Button, ErrorLine, Field, Input, Select, Textarea } from "@/ui";
import {
  asksForAVoiceToCopy,
  blobOf,
  duration,
  fetchVoices,
  readDataUrl,
  saveBlob,
  speak,
  type PlaygroundRun,
  type SpeechAnswer,
  type VoiceToCopy,
} from "@/lib/playground";

export default function SpeechPanel({ run }: { run: PlaygroundRun }) {
  const { t } = useI18n();
  const [text, setText] = useKept(run.id, "text", "");
  const [voices, setVoices] = useState<string[]>([]);
  const [voice, setVoice] = useKept(run.id, "voice", "");
  const [busy, setBusy] = useKept(run.id, "busy", false);
  const [error, setError] = useKept<string | null>(run.id, "error", null);
  const [answer, setAnswer] = useKept<SpeechAnswer | null>(run.id, "answer", null);
  const [needsVoice, setNeedsVoice] = useKept(run.id, "needsVoice", false);
  const [recording, setRecording] = useKept<File | null>(run.id, "recording", null);
  const [said, setSaid] = useKept(run.id, "said", "");
  const { begin, done, stop } = usePlaygroundCalls(run.id);

  useEffect(() => {
    const call = begin();
    fetchVoices(run.id, call.signal)
      .then((v) => setVoices(v))
      .catch(() => undefined)
      .finally(() => done(call));
    // This one is the panel's own: nobody waits for a list of voices.
    return () => call.abort();
  }, [run.id, begin, done]);

  const blob = useMemo(() => (answer?.decodable ? blobOf(answer.audio_base64, "audio/wav") : null), [answer]);
  const [url, setUrl] = useState<string | null>(null);
  // Created and revoked in one effect, so a StrictMode double run revokes only
  // what it made and the player always holds a live address.
  useEffect(() => {
    if (!blob) {
      setUrl(null);
      return;
    }
    const made = URL.createObjectURL(blob);
    setUrl(made);
    return () => URL.revokeObjectURL(made);
  }, [blob]);

  const go = async (copy?: VoiceToCopy) => {
    if (busy) return;
    const call = begin();
    setBusy(true);
    setError(null);
    try {
      setAnswer(await speak(run.id, text.trim(), voice, copy, call.signal));
    } catch (e) {
      if (wasAborted(e)) return;
      setAnswer(null);
      const message = e instanceof Error ? e.message : String(e);
      setNeedsVoice(asksForAVoiceToCopy(message));
      setError(message);
    } finally {
      done(call);
      setBusy(false);
    }
  };

  const withRecording = async () => {
    if (!recording) return;
    try {
      await go({ ref_audio: await readDataUrl(recording), ref_text: said.trim() });
    } catch {
      setError(t("playground.fileUnreadable"));
    }
  };

  return (
    <div className="space-y-4" data-testid="speech-panel">
      <Field tip={t("tips.speechPanel.speechText")} label={t("playground.speech.text")}>
        {(p) => <Textarea {...p} rows={3} value={text} onChange={(e) => setText(e.target.value)} />}
      </Field>
      {voices.length > 0 && (
        <Field tip={t("tips.speechPanel.speechVoice")} label={t("playground.speech.voice")}>
          {(p) => (
            <Select {...p} value={voice} onChange={(e) => setVoice(e.target.value)}>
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
      <div className="flex flex-wrap items-center gap-2">
        <Button tip={t("tips.speechPanel.speak")} variant="primary" loading={busy} disabled={!text.trim()} onClick={() => void go()}>
          {t("playground.speech.speak")}
        </Button>
        {busy && <Button tip={t("playground.stopTip")} onClick={() => stop()}>{t("playground.stop")}</Button>}
      </div>
      {error && <ErrorLine>{error}</ErrorLine>}
      {needsVoice && (
        <div className="space-y-3 rounded-md border border-line bg-bg2 p-3" data-testid="speech-clone">
          <p className="text-[14px] font-semibold">{t("playground.speech.cloneTitle")}</p>
          <p className="text-[13px] text-muted">{t("playground.speech.cloneExplain")}</p>
          <div className="grid gap-3 min-[600px]:grid-cols-2">
            <Field tip={t("tips.speechPanel.cloneRecording")} label={t("playground.speech.cloneFile")}>
              {(p) => <Input {...p} type="file" accept="audio/*" onChange={(e) => setRecording(e.target.files?.[0] ?? null)} />}
            </Field>
            <Field tip={t("tips.speechPanel.cloneTranscript")} label={t("playground.speech.cloneText")}>
              {(p) => <Input {...p} maxLength={1000} value={said} onChange={(e) => setSaid(e.target.value)} />}
            </Field>
          </div>
          <div className="flex flex-wrap gap-2">
            <Button tip={t("tips.speechPanel.speakWithRecording")} variant="primary" disabled={busy || !text.trim() || !recording || !said.trim()} onClick={() => void withRecording()}>
              {t("playground.speech.speak")}
            </Button>
            <Button tip={t("tips.speechPanel.speakWithSample")} disabled={busy || !text.trim()} onClick={() => void go({ sample: true })}>
              {t("playground.speech.cloneSample")}
            </Button>
          </div>
        </div>
      )}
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
              <Button tip={t("tips.speechPanel.saveSpeech")} size="sm" icon={Download} onClick={() => saveBlob(blob, "playground-speech.wav")}>
                {t("playground.save")}
              </Button>
            )}
          </p>
        </div>
      )}
    </div>
  );
}
