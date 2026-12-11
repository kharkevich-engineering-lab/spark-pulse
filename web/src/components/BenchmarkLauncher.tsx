/** The one way to start a benchmark: from the run it will measure.
 *
 * There were two. The Runs page had a confirm — "benchmark this?" — that ran a
 * fixed throughput-and-latency pass with no options at all. The Benchmarking
 * page had a form with the options, and its first field was a free-text box
 * asking the operator to type a deployment id, followed by a second asking for
 * a recipe id, neither validated against anything. Typing an id that does not
 * exist is not a choice a page should offer; the run is right there on the
 * list, so the launcher opens from it and the target is settled before the
 * dialog appears.
 *
 * What survives from the form is what was actually a choice: which metrics to
 * measure, what context length to measure them at, and which earlier run to
 * diff against.
 *
 * A run that serves pictures or clips is timed over its own API instead, so
 * for those the form asks what one request should ask for: how many, at what
 * size and step count, and for a clip how long. Empty means the default: three
 * pictures at 1024x1024 after a warm-up, or one three-second clip.
 *
 * A speech run is asked to speak; the form takes the voice, the language and
 * a phrase, and empty is eight phrases in English and Russian in the server's
 * first voice. A transcription run is handed one of the two recordings the
 * control plane carries; the form takes which (by language) and which API.
 * A decision run is asked the packaged typed questions, in English, Russian or
 * both, and then batches of questions about one state, as big as asked.
 * A music run is asked for songs: how many, how long, in what style, and
 * with lyrics or without.
 */

import { Link } from "react-router-dom";
import { useState } from "react";
import { useI18n } from "@/lib/i18n";
import { runBenchmark } from "@/lib/api";
import { Button, ErrorLine, Field, Input, Modal, Select } from "@/ui";
import { Flame } from "lucide-react";
import { benchmarkKind } from "@/lib/utils";
import type { Deployment } from "@/lib/types";

/** Every metric the backend knows how to measure. */
export const BENCHMARK_TYPES = [
  "throughput",
  "latency",
  "gpu_memory",
  "gpu_utilization",
  "prefill_speed",
] as const;

const DEFAULT_TYPES = ["throughput", "latency"];
const DEFAULT_CONTEXT = 4096;

export interface BenchmarkLauncherProps {
  run: Deployment;
  onClose: () => void;
  /** Fired once the backend has accepted the run. */
  onStarted: () => void;
  /** Whether benchmarking is on (Settings → Features). Off, the dialog says
   *  so and where to turn it on, and does not start what the API refuses. */
  enabled?: boolean;
  /** Whether the benchmark tool is installed; missing, the dialog says what
   *  to install, at the click. Absent is treated as installed. */
  tool?: { available: boolean; reason: string; install: string };
}

export default function BenchmarkLauncher({ run, onClose, onStarted, enabled = true, tool }: BenchmarkLauncherProps) {
  const [copied, setCopied] = useState(false);
  const { t } = useI18n();
  const [types, setTypes] = useState<string[]>(DEFAULT_TYPES);
  const [contextLength, setContextLength] = useState(DEFAULT_CONTEXT);
  const [baseline, setBaseline] = useState("");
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
  const timed = media || embedding || speech || transcription || music || decision;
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

  const start = async () => {
    setRunning(true);
    setError(null);
    try {
      await runBenchmark({
        deployment_id: run.id,
        baseline_id: baseline || undefined,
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
                    : { benchmarks: types, context_length: contextLength },
      });
      onStarted();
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
          <Button size="sm" onClick={onClose} disabled={running}>
            {t("common.cancel")}
          </Button>
          <Button
            size="sm"
            variant="primary"
            loading={running}
            disabled={(chat && types.length === 0) || kind === null || !enabled || Boolean(missing)}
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
            <button
              type="button"
              onClick={() => {
                void navigator.clipboard?.writeText(missing.install).then(() => {
                  setCopied(true);
                  setTimeout(() => setCopied(false), 1800);
                });
              }}
              aria-label={t("benchmarking.copyInstall", { command: missing.install })}
              className="block w-full rounded-sm border border-line bg-bg px-3 py-2 text-left font-mono text-[13px] text-text hover:border-blue2"
            >
              {copied ? t("benchmarking.installCopied") : missing.install}
            </button>
            <p className="text-[13px] text-muted">{t("benchmarking.toolMissingHint")}</p>
          </div>
        )}
        {!enabled && (
          <p
            data-testid="benchmarking-off"
            className="rounded-sm border border-warning/30 bg-warning/10 p-3 text-[14px] text-warning"
          >
            {t("benchmarking.offNotice")}{" "}
            <Link to="/settings#features" className="font-medium underline" onClick={onClose}>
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
              <Field label={t(kind === "video" ? "benchmarking.clips" : "benchmarking.pictures")}>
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
              <Field label={t("benchmarking.size")}>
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
              <Field label={t("benchmarking.steps")}>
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
                <Field label={t("benchmarking.clipSeconds")}>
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
                <Field key={label} label={t(label)}>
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
              <Field label={t("benchmarking.phrases")}>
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
              <Field label={t("benchmarking.voice")}>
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
              <Field label={t("benchmarking.language")}>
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
            <Field label={t("benchmarking.phrase")}>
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
              <Field label={t("benchmarking.transcriptions")}>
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
              <Field label={t("benchmarking.recording")}>
                {(control) => (
                  <Select {...control} value={language} onChange={(e) => setLanguage(e.target.value)}>
                    <option value="">{t("benchmarking.recordingEn")}</option>
                    <option value="ru">{t("benchmarking.recordingRu")}</option>
                  </Select>
                )}
              </Field>
              <Field label={t("benchmarking.api")}>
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
              <Field label={t("benchmarking.questionSet")}>
                {(control) => (
                  <Select {...control} value={language} onChange={(e) => setLanguage(e.target.value)}>
                    <option value="">{t("benchmarking.questionSetAll")}</option>
                    <option value="en">{t("benchmarking.questionSetEn")}</option>
                    <option value="ru">{t("benchmarking.questionSetRu")}</option>
                  </Select>
                )}
              </Field>
              <Field label={t("benchmarking.questionBatch")}>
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
              <Field label={t("benchmarking.songs")}>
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
              <Field label={t("benchmarking.songSeconds")}>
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
            <Field label={t("benchmarking.songStyle")}>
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
              <input
                type="checkbox"
                className="accent-[var(--blue)]"
                checked={instrumental}
                onChange={(e) => setInstrumental(e.target.checked)}
              />
              <span className="text-muted">{t("benchmarking.instrumental")}</span>
            </label>
          </div>
        )}

        {!timed && (
        <div>
          <p className="mb-1.5 text-[13px] font-medium">{t("benchmarking.types")}</p>
          <div className="flex flex-wrap gap-x-4 gap-y-2">
            {BENCHMARK_TYPES.map((type) => (
              <label key={type} className="flex cursor-pointer items-center gap-1.5 text-[14px]">
                <input
                  type="checkbox"
                  className="accent-[var(--blue)]"
                  checked={types.includes(type)}
                  onChange={(e) =>
                    setTypes((prev) =>
                      e.target.checked ? [...prev, type] : prev.filter((x) => x !== type),
                    )
                  }
                />
                <span className="text-muted">{type.replace(/_/g, " ")}</span>
              </label>
            ))}
          </div>
        </div>

        )}

        {!timed && (
        <Field label={t("benchmarking.contextLength")}>
          {(control) => (
            <Input
              {...control}
              mono
              type="number"
              className="w-32"
              value={contextLength}
              onChange={(e) => setContextLength(parseInt(e.target.value) || DEFAULT_CONTEXT)}
            />
          )}
        </Field>
        )}

        <Field label={t("benchmarking.baseline")}>
          {(control) => (
            <Input
              {...control}
              mono
              type="text"
              value={baseline}
              onChange={(e) => setBaseline(e.target.value)}
              placeholder={t("benchmarking.baselinePlaceholder")}
            />
          )}
        </Field>

        <ErrorLine>{error}</ErrorLine>
      </div>
    </Modal>
  );
}
