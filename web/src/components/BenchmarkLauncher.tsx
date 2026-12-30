/** The one way to start a benchmark: from the run it will measure.
 *
 * For a chat run the form is the question the operator has, not the tool's
 * flags: a preset says what it answers and, when an earlier benchmark of the
 * recipe allows it, roughly how long it takes; each preset is a set of the
 * tool's real parameters, which "Advanced" shows and lets be changed. A
 * benchmark loads the run it measures, so the dialog says that first.
 *
 * A run that serves pictures or clips is timed over its own API instead, so
 * for those the form asks what one request should ask for: how many, at what
 * size and step count, and for a clip how long. Empty means the default.
 * A speech run is asked to speak, a transcription run is handed one of the two
 * recordings the control plane carries, a decision run is asked the packaged
 * typed questions, a music run is asked for songs: each form takes what that
 * driver takes, and empty is the default.
 */

import { Link } from "react-router-dom";
import { useState } from "react";
import { useCopy } from "@/hooks/useCopy";
import { useI18n } from "@/lib/i18n";
import { runBenchmark } from "@/lib/api";
import { Button, ErrorLine, Field, Input, Modal, Select, Tip } from "@/ui";
import { Flame } from "lucide-react";
import { benchmarkKind } from "@/lib/utils";
import {
  PRESETS,
  contextLimitOf,
  estimateSeconds,
  estimateText,
  listText,
  parseList,
  presetParams,
  type ChatParams,
  type PresetId,
} from "@/lib/benchmarkPresets";
import type { BenchmarkResult, Deployment } from "@/lib/types";

export interface BenchmarkLauncherProps {
  run: Deployment;
  onClose: () => void;
  /** Fired once the backend has accepted the run. */
  onStarted: (started: BenchmarkResult) => void;
  /** Whether benchmarking is on (Settings → General). Off, the dialog says
   *  so and where to turn it on, and does not start what the API refuses. */
  enabled?: boolean;
  /** Whether the benchmark tool is installed; missing, the dialog says what
   *  to install, at the click. Absent is treated as installed. */
  tool?: { available: boolean; reason: string; install: string };
  /** The newest earlier benchmark of this recipe, to judge the time by. */
  previous?: BenchmarkResult;
}

export default function BenchmarkLauncher({ run, onClose, onStarted, enabled = true, tool, previous }: BenchmarkLauncherProps) {
  const { state: copyState, copy } = useCopy();
  const { t } = useI18n();
  const limit = contextLimitOf(run);
  const [preset, setPreset] = useState<PresetId>("quick");
  const [advanced, setAdvanced] = useState<Record<keyof ChatParams, string> | null>(null);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The row does not offer this for a run nothing measures (music), but the launcher is a component somebody else can open; saying
  // why here beats a 409 after the click.
  const kind = benchmarkKind(run.serves);
  const chat = kind === "chat";
  const media = kind === "image" || kind === "video";
  const embedding = kind === "embedding";
  const speech = kind === "speech";
  const transcription = kind === "transcription";
  const music = kind === "music";
  const decision = kind === "decision";
  // Kept as text: an empty field is "the default", which a number cannot say.
  const [requests, setRequests] = useState("");
  const [size, setSize] = useState("");
  const [steps, setSteps] = useState("");
  const [seconds, setSeconds] = useState("");
  const [batchSize, setBatchSize] = useState("");
  const [words, setWords] = useState("");
  const [voice, setVoice] = useState("");
  const [language, setLanguage] = useState("");
  const [phrase, setPhrase] = useState("");
  const [api, setApi] = useState("auto");
  const [style, setStyle] = useState("");
  const [instrumental, setInstrumental] = useState(false);
  // llama-benchy is what a chat benchmark needs; every other kind is timed by
  // the control plane itself.
  const missing = chat && tool && !tool.available ? tool : null;

  const whole = (text: string) => {
    const value = parseInt(text, 10);
    return Number.isFinite(value) && value > 0 ? value : undefined;
  };
  const embeddingParams = () => {
    const params: Record<string, unknown> = {};
    if (whole(requests)) params.requests = whole(requests);
    if (whole(batchSize)) params.batch_size = whole(batchSize);
    if (whole(words)) params.words = whole(words);
    return params;
  };
  const speechParams = () => {
    const params: Record<string, unknown> = {};
    if (whole(requests)) params.requests = whole(requests);
    if (voice.trim()) params.voice = voice.trim();
    if (language.trim()) params.language = language.trim();
    if (phrase.trim()) params.text = phrase.trim();
    return params;
  };
  const transcriptionParams = () => {
    const params: Record<string, unknown> = {};
    if (whole(requests)) params.requests = whole(requests);
    if (language) params.language = language;
    if (api !== "auto") params.api = api;
    return params;
  };
  const musicParams = () => {
    const params: Record<string, unknown> = {};
    if (whole(requests)) params.requests = whole(requests);
    if (whole(seconds)) params.seconds = whole(seconds);
    if (style.trim()) params.prompt = style.trim();
    if (instrumental) params.lyrics = "";
    return params;
  };
  const decisionParams = () => {
    const params: Record<string, unknown> = {};
    if (language) params.language = language;
    if (whole(batchSize)) params.batch_size = whole(batchSize);
    return params;
  };
  const mediaParams = () => {
    const params: Record<string, unknown> = {};
    if (whole(requests)) params.requests = whole(requests);
    if (size.trim()) params.size = size.trim();
    if (whole(steps)) params.steps = whole(steps);
    if (kind === "video" && whole(seconds)) params.seconds = whole(seconds);
    return params;
  };

  /** What the preset asks, or the Advanced fields when they were opened. */
  const chosen = presetParams(preset, limit);
  const fields = advanced ?? (chosen && Object.fromEntries(
    (["pp", "tg", "depth", "concurrency"] as const).map((k) => [k, listText(chosen[k])]).concat([["runs", String(chosen.runs)]]),
  ) as Record<keyof ChatParams, string>);
  const parsed: ChatParams | null = (() => {
    if (!fields) return null;
    const lists = (["pp", "tg", "depth", "concurrency"] as const).map((k) => parseList(fields[k]));
    const runs = /^\d+$/.test(fields.runs) ? Number(fields.runs) : 0;
    // A first context of zero is a real choice here, so depth may be zero.
    const depth = fields.depth.split(",").map((x) => x.trim());
    const depthOk = depth.every((x) => /^\d+$/.test(x));
    if (lists[0] === null || lists[1] === null || lists[3] === null || !depthOk || runs < 1) return null;
    return { pp: lists[0], tg: lists[1], depth: depth.map(Number), concurrency: lists[3], runs };
  })();
  const chatParams = (): Record<string, unknown> => ({ ...parsed });
  const estimate = parsed ? estimateSeconds(parsed, previous) : null;
  const openAdvanced = () => {
    if (fields) setAdvanced(fields);
  };

  const start = async () => {
    setRunning(true);
    setError(null);
    try {
      const started = await runBenchmark({
        deployment_id: run.id,
        recipe_id: run.recipe_id,
        recipe_name: run.name,
        params: media
          ? mediaParams()
          : embedding
            ? embeddingParams()
            : speech
              ? speechParams()
              : transcription
                ? transcriptionParams()
                : music
                  ? musicParams()
                  : decision
                    ? decisionParams()
                    : chatParams(),
      });
      onStarted(started);
    } catch (e) {
      // The dialog stays up: the operator's metric choices are still in it,
      // and a refused run is usually one field away from an accepted one.
      setError(e instanceof Error ? e.message : t("benchmarking.runFailed"));
    } finally {
      setRunning(false);
    }
  };

  return (
    <Modal
      open
      onClose={() => !running && onClose()}
      title={t("runs.benchmarkTitle")}
      icon={<Flame size={20} className="text-blue2" />}
      actions={
        <>
          <Button tip={null} size="sm" onClick={onClose} disabled={running}>
            {t("common.cancel")}
          </Button>
          <Button tip={t("tips.benchmarkLauncher.start")}
            size="sm"
            variant="primary"
            loading={running}
            disabled={(chat && !parsed) || kind === null || !enabled || Boolean(missing)}
            onClick={start}
          >
            {running ? t("common.working") : t("runs.benchmarkRun")}
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        <p className="text-[14px] text-muted">{t("runs.benchmarkOn", { name: run.name })}</p>
        {missing && (
          <div
            data-testid="benchmarking-missing"
            className="space-y-2 rounded-sm border border-warning/30 bg-warning/10 p-3 text-[14px] text-warning"
          >
            <p>{t("benchmarking.toolMissing")}</p>
            <Tip text={t("tips.benchmarkLauncher.copyInstallCommand")}><button
              type="button"
              onClick={() => void copy(missing.install)}
              aria-label={t("benchmarking.copyInstall", { command: missing.install })}
              className="block w-full rounded-sm border border-line bg-bg px-3 py-2 text-left font-mono text-[13px] text-text hover:border-blue2"
            >
              {copyState === "copied" ? t("benchmarking.installCopied") : missing.install}
            </button></Tip>
            <p className="text-[13px] text-muted">{copyState === "failed" ? t("common.copyFailed") : t("benchmarking.toolMissingHint")}</p>
          </div>
        )}
        {!enabled && (
          <p
            data-testid="benchmarking-off"
            className="rounded-sm border border-warning/30 bg-warning/10 p-3 text-[14px] text-warning"
          >
            {t("benchmarking.offNotice")}{" "}
            <Link to="/settings#general" className="font-medium underline" onClick={onClose}>
              {t("benchmarking.turnOn")}
            </Link>
          </p>
        )}
        {kind === null && <ErrorLine>{t("serves.benchmarkChatOnly")}</ErrorLine>}

        {media && (
          <div className="space-y-3" data-testid="benchmark-media-fields">
            <p className="text-[13px] text-muted">
              {t(kind === "video" ? "benchmarking.videoHint" : "benchmarking.imageHint")}
            </p>
            <div className="flex flex-wrap gap-3">
              <Field tip={t("tips.benchmarkLauncher.mediaRequests")} label={t(kind === "video" ? "benchmarking.clips" : "benchmarking.pictures")}>
                {(control) => (
                  <Input
                    {...control}
                    mono
                    type="number"
                    min={1}
                    max={20}
                    className="w-24"
                    value={requests}
                    placeholder={kind === "video" ? "1" : "3"}
                    onChange={(e) => setRequests(e.target.value)}
                  />
                )}
              </Field>
              <Field tip={t("tips.benchmarkLauncher.mediaSize")} label={t("benchmarking.size")}>
                {(control) => (
                  <Input
                    {...control}
                    mono
                    type="text"
                    className="w-32"
                    value={size}
                    placeholder={kind === "video" ? t("benchmarking.serverDefault") : "1024x1024"}
                    onChange={(e) => setSize(e.target.value)}
                  />
                )}
              </Field>
              <Field tip={t("tips.benchmarkLauncher.mediaSteps")} label={t("benchmarking.steps")}>
                {(control) => (
                  <Input
                    {...control}
                    mono
                    type="number"
                    min={1}
                    className="w-24"
                    value={steps}
                    placeholder={t("benchmarking.serverDefault")}
                    onChange={(e) => setSteps(e.target.value)}
                  />
                )}
              </Field>
              {kind === "video" && (
                <Field tip={t("tips.benchmarkLauncher.clipSeconds")} label={t("benchmarking.clipSeconds")}>
                  {(control) => (
                    <Input
                      {...control}
                      mono
                      type="number"
                      min={1}
                      className="w-24"
                      value={seconds}
                      placeholder="3"
                      onChange={(e) => setSeconds(e.target.value)}
                    />
                  )}
                </Field>
              )}
            </div>
          </div>
        )}

        {embedding && (
          <div className="space-y-3" data-testid="benchmark-embedding-fields">
            <p className="text-[13px] text-muted">{t("benchmarking.embeddingHint")}</p>
            <div className="flex flex-wrap gap-3">
              {(
                [
                  ["benchmarking.embeddingRequests", requests, setRequests, "20"],
                  ["benchmarking.batchSize", batchSize, setBatchSize, "16"],
                  ["benchmarking.textWords", words, setWords, "128"],
                ] as const
              ).map(([label, value, set, placeholder]) => (
                <Field tip={t("tips.benchmarkLauncher.embeddingSetting")} key={label} label={t(label)}>
                  {(control) => (
                    <Input
                      {...control}
                      mono
                      type="number"
                      min={1}
                      className="w-28"
                      value={value}
                      placeholder={placeholder}
                      onChange={(e) => set(e.target.value)}
                    />
                  )}
                </Field>
              ))}
            </div>
          </div>
        )}

        {speech && (
          <div className="space-y-3" data-testid="benchmark-speech-fields">
            <p className="text-[13px] text-muted">{t("benchmarking.speechHint")}</p>
            <div className="flex flex-wrap gap-3">
              <Field tip={t("tips.benchmarkLauncher.speechRequests")} label={t("benchmarking.phrases")}>
                {(control) => (
                  <Input
                    {...control}
                    mono
                    type="number"
                    min={1}
                    max={50}
                    className="w-24"
                    value={requests}
                    placeholder="8"
                    onChange={(e) => setRequests(e.target.value)}
                  />
                )}
              </Field>
              <Field tip={t("tips.benchmarkLauncher.speechVoice")} label={t("benchmarking.voice")}>
                {(control) => (
                  <Input
                    {...control}
                    mono
                    type="text"
                    className="w-32"
                    value={voice}
                    placeholder={t("benchmarking.serverDefault")}
                    onChange={(e) => setVoice(e.target.value)}
                  />
                )}
              </Field>
              <Field tip={t("tips.benchmarkLauncher.speechLanguage")} label={t("benchmarking.language")}>
                {(control) => (
                  <Input
                    {...control}
                    mono
                    type="text"
                    className="w-32"
                    value={language}
                    placeholder={t("benchmarking.serverDefault")}
                    onChange={(e) => setLanguage(e.target.value)}
                  />
                )}
              </Field>
            </div>
            <Field tip={t("tips.benchmarkLauncher.speechText")} label={t("benchmarking.phrase")}>
              {(control) => (
                <Input
                  {...control}
                  type="text"
                  value={phrase}
                  placeholder={t("benchmarking.phrasePlaceholder")}
                  onChange={(e) => setPhrase(e.target.value)}
                />
              )}
            </Field>
          </div>
        )}

        {transcription && (
          <div className="space-y-3" data-testid="benchmark-transcription-fields">
            <p className="text-[13px] text-muted">{t("benchmarking.transcriptionHint")}</p>
            <div className="flex flex-wrap gap-3">
              <Field tip={t("tips.benchmarkLauncher.transcriptionRequests")} label={t("benchmarking.transcriptions")}>
                {(control) => (
                  <Input
                    {...control}
                    mono
                    type="number"
                    min={1}
                    max={100}
                    className="w-24"
                    value={requests}
                    placeholder="10"
                    onChange={(e) => setRequests(e.target.value)}
                  />
                )}
              </Field>
              <Field tip={t("tips.benchmarkLauncher.transcriptionRecording")} label={t("benchmarking.recording")}>
                {(control) => (
                  <Select {...control} value={language} onChange={(e) => setLanguage(e.target.value)}>
                    <option value="">{t("benchmarking.recordingEn")}</option>
                    <option value="ru">{t("benchmarking.recordingRu")}</option>
                  </Select>
                )}
              </Field>
              <Field tip={t("tips.benchmarkLauncher.transcriptionApi")} label={t("benchmarking.api")}>
                {(control) => (
                  <Select {...control} value={api} onChange={(e) => setApi(e.target.value)}>
                    <option value="auto">{t("benchmarking.apiAuto")}</option>
                    <option value="transcriptions">/v1/audio/transcriptions</option>
                    <option value="chat">/v1/chat/completions</option>
                  </Select>
                )}
              </Field>
            </div>
          </div>
        )}

        {decision && (
          <div className="space-y-3" data-testid="benchmark-decision-fields">
            <p className="text-[13px] text-muted">{t("benchmarking.decisionHint")}</p>
            <div className="flex flex-wrap gap-3">
              <Field tip={t("tips.benchmarkLauncher.decisionQuestions")} label={t("benchmarking.questionSet")}>
                {(control) => (
                  <Select {...control} value={language} onChange={(e) => setLanguage(e.target.value)}>
                    <option value="">{t("benchmarking.questionSetAll")}</option>
                    <option value="en">{t("benchmarking.questionSetEn")}</option>
                    <option value="ru">{t("benchmarking.questionSetRu")}</option>
                  </Select>
                )}
              </Field>
              <Field tip={t("tips.benchmarkLauncher.decisionBatch")} label={t("benchmarking.questionBatch")}>
                {(control) => (
                  <Input
                    {...control}
                    mono
                    type="number"
                    min={1}
                    max={32}
                    className="w-24"
                    value={batchSize}
                    placeholder="10"
                    onChange={(e) => setBatchSize(e.target.value)}
                  />
                )}
              </Field>
            </div>
          </div>
        )}

        {music && (
          <div className="space-y-3" data-testid="benchmark-music-fields">
            <p className="text-[13px] text-muted">{t("benchmarking.musicHint")}</p>
            <div className="flex flex-wrap gap-3">
              <Field tip={t("tips.benchmarkLauncher.musicRequests")} label={t("benchmarking.songs")}>
                {(control) => (
                  <Input
                    {...control}
                    mono
                    type="number"
                    min={1}
                    max={10}
                    className="w-24"
                    value={requests}
                    placeholder="1"
                    onChange={(e) => setRequests(e.target.value)}
                  />
                )}
              </Field>
              <Field tip={t("tips.benchmarkLauncher.musicSeconds")} label={t("benchmarking.songSeconds")}>
                {(control) => (
                  <Input
                    {...control}
                    mono
                    type="number"
                    min={5}
                    max={600}
                    className="w-24"
                    value={seconds}
                    placeholder="30"
                    onChange={(e) => setSeconds(e.target.value)}
                  />
                )}
              </Field>
            </div>
            <Field tip={t("tips.benchmarkLauncher.musicStyle")} label={t("benchmarking.songStyle")}>
              {(control) => (
                <Input
                  {...control}
                  type="text"
                  value={style}
                  placeholder={t("benchmarking.songStylePlaceholder")}
                  onChange={(e) => setStyle(e.target.value)}
                />
              )}
            </Field>
            <label className="flex cursor-pointer items-center gap-1.5 text-[14px]">
              <Tip text={t("tips.benchmarkLauncher.musicInstrumental")}><input
                type="checkbox"
                className="accent-[var(--blue)]"
                checked={instrumental}
                onChange={(e) => setInstrumental(e.target.checked)}
              /></Tip>
              <span className="text-muted">{t("benchmarking.instrumental")}</span>
            </label>
          </div>
        )}

        {chat && (
          <div className="space-y-3" data-testid="benchmark-chat-fields">
            <p className="text-[13px] font-medium">{t("benchmarking.preset.heading")}</p>
            <div role="radiogroup" aria-label={t("benchmarking.preset.heading")} className="grid gap-2 min-[560px]:grid-cols-3">
              {PRESETS.map((id) => {
                const params = presetParams(id, limit);
                const seconds = params ? estimateSeconds(params, previous) : null;
                const on = preset === id && advanced === null;
                return (
                  <Tip key={id} text={t("tips.benchmarkLauncher.chatPreset")}><button
                    type="button"
                    role="radio"
                    aria-checked={on}
                    disabled={!params}
                    data-testid={`preset-${id}`}
                    onClick={() => {
                      setPreset(id);
                      setAdvanced(null);
                    }}
                    className={`flex flex-col items-start justify-start rounded-md border p-3 text-left disabled:opacity-50 ${on ? "border-blue2 bg-bg2" : "border-line hover:border-blue2"}`}
                  >
                    <span className="block text-[14px] font-medium">{t(`benchmarking.preset.${id}.title`)}</span>
                    <span className="mt-0.5 block text-[12.5px] text-muted">{t(`benchmarking.preset.${id}.says`)}</span>
                    {(!params || seconds) && (
                      <span className="mt-1 block text-[12px] text-muted">
                        {!params ? t("benchmarking.contextUnknown") : t("benchmarking.takes", { time: estimateText(seconds ?? 0) })}
                      </span>
                    )}
                  </button></Tip>
                );
              })}
            </div>
            <p className="text-[12.5px] text-muted" data-testid="benchmark-estimate-basis">
              {previous && estimateSeconds(presetParams("quick", null)!, previous) !== null
                ? t("benchmarking.takesBasis")
                : t("benchmarking.takesUnknown")}
              {advanced !== null && estimate !== null && ` ${t("benchmarking.takes", { time: estimateText(estimate) })}.`}
            </p>
            <details open={advanced !== null} onToggle={(e) => (e.currentTarget.open ? openAdvanced() : setAdvanced(null))}>
              <summary className="cursor-pointer text-[13px] font-medium">{t("benchmarking.advanced")}</summary>
              {advanced !== null && (
                <div className="mt-2 space-y-2" data-testid="benchmark-advanced">
                  <p className="text-[12.5px] text-muted">{t("benchmarking.advancedHint")}</p>
                  <div className="flex flex-wrap gap-3">
                    {(
                      [
                        ["pp", "benchmarking.advPrompt"],
                        ["tg", "benchmarking.advReply"],
                        ["depth", "benchmarking.advDepth"],
                        ["concurrency", "benchmarking.advUsers"],
                        ["runs", "benchmarking.advRuns"],
                      ] as const
                    ).map(([key, label]) => (
                      <Field tip={t("tips.benchmarkLauncher.chatSetting")} key={key} label={t(label)}>
                        {(control) => (
                          <Input
                            {...control}
                            mono
                            className="w-36"
                            value={advanced[key]}
                            onChange={(e) => setAdvanced({ ...advanced, [key]: e.target.value })}
                          />
                        )}
                      </Field>
                    ))}
                  </div>
                  {!parsed && <ErrorLine>{t("benchmarking.advInvalid")}</ErrorLine>}
                </div>
              )}
            </details>
          </div>
        )}

        {kind !== null && (
          <p data-testid="benchmark-shared-warning" className="rounded-sm border border-warning/30 bg-warning/10 p-3 text-[13px] text-warning">
            {t("benchmarking.warnShared")}
          </p>
        )}

        <ErrorLine>{error}</ErrorLine>
      </div>
    </Modal>
  );
}
