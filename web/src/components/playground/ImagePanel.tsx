import { useKept } from "@/hooks/useKept";
import { usePlaygroundCalls, wasAborted } from "@/hooks/usePlaygroundCalls";
import { Download, X } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { imageDataUrl } from "@/lib/safeUrl";
import { Button, ErrorLine, Field, IconButton, Input, Select, Textarea, Tip } from "@/ui";
import { addToFeed } from "@/lib/playgroundStore";
import { blobOf, makeImage, saveBlob, type ImageAnswer, type PlaygroundRun, duration } from "@/lib/playground";

/** A picture with the prompt it was drawn from, for the row of earlier ones. */
type Shot = ImageAnswer & { prompt?: string };

export default function ImagePanel({ run }: { run: PlaygroundRun }) {
  const { t } = useI18n();
  const [prompt, setPrompt] = useKept(run.id, "prompt", "");
  const [size, setSize] = useKept(run.id, "size", "512x512");
  const [steps, setSteps] = useKept(run.id, "steps", "");
  const [seed, setSeed] = useKept(run.id, "seed", "");
  const [lora, setLora] = useKept(run.id, "lora", "");
  const loras = run.loras ?? [];
  const chosen = loras.find((l) => l.name === lora);
  // Its words are wanted once: offered until the prompt has them.
  const missing = chosen?.trigger && !prompt.toLowerCase().includes(chosen.trigger.toLowerCase());
  const [busy, setBusy] = useKept(run.id, "busy", false);
  const [error, setError] = useKept<string | null>(run.id, "error", null);
  const [answer, setAnswer] = useKept<Shot | null>(run.id, "answer", null);
  // The pictures before the one shown, newest first: this run's history.
  const [earlier, setEarlier] = useKept<Shot[]>(run.id, "earlier", []);
  // Showing another puts the one shown back among the earlier ones.
  const show = (shot: Shot | null) =>
    setAnswer((was) => {
      setEarlier((all) => {
        const rest = all.filter((s) => s !== shot);
        return was?.decodable ? addToFeed(rest, was) : rest;
      });
      return shot;
    });
  const { begin, done, stop } = usePlaygroundCalls(run.id);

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
        lora: lora || undefined,
      }, call.signal);
      show({ ...got, seed: used, prompt: prompt.trim() });
    } catch (e) {
      if (wasAborted(e)) return;
      setAnswer(null);
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      done(call);
      setBusy(false);
    }
  };

  const src = answer?.decodable ? imageDataUrl(answer.mime, answer.image_base64) : null;
  return (
    <div className="space-y-4" data-testid="image-panel">
      <Field tip={t("tips.imagePanel.imagePrompt")} label={t("playground.image.prompt")}>
        {(p) => <Textarea {...p} rows={3} value={prompt} onChange={(e) => setPrompt(e.target.value)} />}
      </Field>
      <div className="grid gap-3 min-[600px]:grid-cols-3">
        <Field label={t("playground.image.size")} hint={t("playground.image.sizeHint")}>
          {(p) => <Input {...p} value={size} onChange={(e) => setSize(e.target.value)} />}
        </Field>
        <Field tip={t("tips.imagePanel.imageSteps")} label={t("playground.image.steps")}>
          {(p) => <Input {...p} type="number" min={1} max={100} placeholder={t("playground.image.engineDefault")} value={steps} onChange={(e) => setSteps(e.target.value)} />}
        </Field>
        <Field tip={t("tips.imagePanel.imageSeed")} label={t("playground.image.seed")}>
          {(p) => <Input {...p} type="number" min={0} placeholder={t("playground.image.newEachTime")} value={seed} onChange={(e) => setSeed(e.target.value)} />}
        </Field>
      </div>
      {loras.length > 0 && (
        // One line, level with the picker: the field carries no hint, or the
        // button would sit level with the hint instead.
        <div className="flex flex-wrap items-end gap-3">
          <Field tip={t("tips.imagePanel.imageLora")} label={t("playground.image.lora")}>
            {(p) => (
              <Select {...p} value={lora} onChange={(e) => setLora(e.target.value)}>
                <option value="">{t("playground.image.noLora")}</option>
                {loras.map((l) => (
                  <option key={l.name} value={l.name}>
                    {l.trigger ? `${l.name}: ${l.trigger}` : l.name}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          {missing && (
            <Button tip={t("tips.imagePanel.addTrigger")} onClick={() => setPrompt((was) => `${chosen.trigger} ${was}`.trim())}>
              {t("playground.image.addTrigger", { value: chosen.trigger })}
            </Button>
          )}
          {chosen && <span className="pb-1.5 text-[12.5px] text-muted">{t("playground.image.loraScale", { value: chosen.scale })}</span>}
        </div>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <Button tip={t("tips.imagePanel.makePicture")} variant="primary" loading={busy} disabled={!prompt.trim()} onClick={() => void go()}>
          {t("playground.image.make")}
        </Button>
        {busy && <Button tip={t("playground.stopTip")} onClick={() => stop()}>{t("playground.stop")}</Button>}
      </div>
      {error && <ErrorLine>{error}</ErrorLine>}
      {answer && (
        <figure className="space-y-2" data-testid="image-answer">
          {src ? (
            <img src={src} alt={answer.prompt ?? prompt} className="max-h-[32rem] max-w-full rounded-md border border-line" />
          ) : (
            <ErrorLine>{t("playground.image.undecodable")}</ErrorLine>
          )}
          <figcaption className="flex flex-wrap items-center gap-3 text-[12.5px] text-muted">
            <span>{t("playground.image.took", { value: duration(answer.seconds), seed: answer.seed ?? "" })}</span>
            {answer.lora && <span>{t("playground.image.withLora", { value: answer.lora })}</span>}
            {src && (
              <Button tip={t("tips.imagePanel.savePicture")} size="sm" icon={Download} onClick={() => saveBlob(blobOf(answer.image_base64, answer.mime ?? "image/png"), `playground-${answer.seed}.${(answer.mime ?? "image/png").split("/")[1]}`)}>
                {t("playground.save")}
              </Button>
            )}
          </figcaption>
        </figure>
      )}
      {earlier.length > 0 && (
        <ul className="flex flex-wrap gap-2" aria-label={t("playground.image.earlier")} data-testid="image-earlier">
          {earlier.map((shot, i) => (
            <li key={`${shot.seed}-${i}`} className="relative">
              <Tip text={shot.prompt ? `${t("tips.imagePanel.earlierPicture")} "${shot.prompt}"` : t("tips.imagePanel.earlierPicture")}><button type="button" className="block rounded-md border border-line p-0 hover:border-blue" onClick={() => show(shot)}>
                <img src={imageDataUrl(shot.mime, shot.image_base64) ?? undefined} alt={shot.prompt ?? ""} className="h-20 w-20 rounded-md object-cover" loading="lazy" />
              </button></Tip>
              <IconButton size="sm" icon={X} label={t("playground.image.remove")} className="absolute -right-1.5 -top-1.5 bg-surface" onClick={() => setEarlier((all) => all.filter((s) => s !== shot))} />
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
