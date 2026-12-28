import { useState } from "react";
import { usePlaygroundCalls, wasAborted } from "@/hooks/usePlaygroundCalls";
import { Download } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { imageDataUrl } from "@/lib/safeUrl";
import { Button, ErrorLine, Field, Input, Textarea } from "@/ui";
import { blobOf, makeImage, saveBlob, type ImageAnswer, type PlaygroundRun, duration } from "@/lib/playground";

export default function ImagePanel({ run }: { run: PlaygroundRun }) {
  const { t } = useI18n();
  const [prompt, setPrompt] = useState("");
  const [size, setSize] = useState("512x512");
  const [steps, setSteps] = useState("");
  const [seed, setSeed] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [answer, setAnswer] = useState<ImageAnswer | null>(null);
  const begin = usePlaygroundCalls();

  const go = async () => {
    if (busy) return;
    const call = begin();
    setBusy(true);
    setError(null);
    // The engines repeat the same picture when no seed is sent: a new one each time.
    const used = seed.trim() ? Number(seed) : Math.floor(Math.random() * 2 ** 31);
    try {
      const got = await makeImage(run.id, {
        prompt: prompt.trim(),
        size: size.trim() || undefined,
        steps: steps.trim() ? Number(steps) : undefined,
        seed: used,
      }, call.signal);
      setAnswer({ ...got, seed: used });
    } catch (e) {
      if (wasAborted(e)) return;
      setAnswer(null);
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (!call.signal.aborted) setBusy(false);
    }
  };

  const src = answer?.decodable ? imageDataUrl(answer.mime, answer.image_base64) : null;
  return (
    <div className="space-y-4" data-testid="image-panel">
      <Field label={t("playground.image.prompt")}>
        {(p) => <Textarea {...p} rows={3} value={prompt} onChange={(e) => setPrompt(e.target.value)} />}
      </Field>
      <div className="grid gap-3 min-[600px]:grid-cols-3">
        <Field label={t("playground.image.size")} hint={t("playground.image.sizeHint")}>
          {(p) => <Input {...p} value={size} onChange={(e) => setSize(e.target.value)} />}
        </Field>
        <Field label={t("playground.image.steps")}>
          {(p) => <Input {...p} type="number" min={1} max={100} placeholder={t("playground.image.engineDefault")} value={steps} onChange={(e) => setSteps(e.target.value)} />}
        </Field>
        <Field label={t("playground.image.seed")}>
          {(p) => <Input {...p} type="number" min={0} placeholder={t("playground.image.newEachTime")} value={seed} onChange={(e) => setSeed(e.target.value)} />}
        </Field>
      </div>
      <Button variant="primary" loading={busy} disabled={!prompt.trim()} onClick={() => void go()}>
        {t("playground.image.make")}
      </Button>
      {error && <ErrorLine>{error}</ErrorLine>}
      {answer && (
        <figure className="space-y-2" data-testid="image-answer">
          {src ? (
            <img src={src} alt={prompt} className="max-h-[32rem] max-w-full rounded-md border border-line" />
          ) : (
            <ErrorLine>{t("playground.image.undecodable")}</ErrorLine>
          )}
          <figcaption className="flex flex-wrap items-center gap-3 text-[12.5px] text-muted">
            <span>{t("playground.image.took", { value: duration(answer.seconds), seed: answer.seed ?? "" })}</span>
            {src && (
              <Button size="sm" icon={Download} onClick={() => saveBlob(blobOf(answer.image_base64, answer.mime ?? "image/png"), `playground-${answer.seed}.${(answer.mime ?? "image/png").split("/")[1]}`)}>
                {t("playground.save")}
              </Button>
            )}
          </figcaption>
        </figure>
      )}
    </div>
  );
}
