/** One run, as a row.
 *
 * The row it replaces fitted ten controls onto one line: a name, a recipe id,
 * an engine pill, a node count, a port, a status badge, a PID, a creation
 * timestamp and three unlabelled icon buttons. At 1280px it just fitted; below
 * that the timestamp squeezed the name to three characters and the buttons
 * slid off the right edge, and at no width did it answer the question an
 * operator actually arrives with — is this thing fast, and how long has it
 * been up.
 *
 * So: two lines and a right-hand column. Line one is the name and the *one*
 * status badge. Line two is what the run is — engine, model, where its ranks
 * landed, the port. The right-hand column is how it is doing: the numbers from
 * its latest benchmark, how long it has been serving, and the actions, which
 * are labelled buttons rather than icons because "square" and "flame" are not
 * words. Under 900px the column drops below the two lines and the actions
 * become full-width halves, which is the only shape that gives a thumb a
 * 44px target at 390. The name opens the run's own page, where the logs, the
 * ranks and the events are.
 */

import { Link } from "react-router-dom";
import { useT, type Translator } from "@/lib/i18n";
import { StatusBadge, Button, isSettling } from "@/ui";
import { benchmarkKind, formatDuration, formatSize, servesChat } from "@/lib/utils";
import { cn } from "@/lib/utils";
import ServesChip from "./ServesChip";
import { isLiveRun } from "@/hooks/useDeployments";
import { Check, Flame, Square, Terminal, Trash2, X } from "lucide-react";
import { useState } from "react";
import type { BenchmarkResult, Deployment } from "@/lib/types";
import type { PullProgress } from "@/lib/operations";

/** Seconds between two timestamps, floored at zero. */
export function secondsBetween(from: string, to: number | string): number {
  const start = new Date(from).getTime();
  const end = typeof to === "number" ? to : new Date(to).getTime();
  if (!Number.isFinite(start) || !Number.isFinite(end)) return 0;
  return Math.max(0, Math.floor((end - start) / 1000));
}

/** A number out of a benchmark's result bag, when it is one. */
export function metric(result: BenchmarkResult | undefined, ...keys: string[]): number | null {
  const results = result?.results as Record<string, unknown> | null | undefined;
  if (!results) return null;
  for (const key of keys) {
    const value = results[key];
    if (typeof value === "number" && Number.isFinite(value)) return value;
  }
  return null;
}

/** Seconds for one picture or clip, when that is what the benchmark measured.
 *
 * A picture or clip benchmark carries `seconds_per_item` and `kind` and no
 * token figures; said as what one costs, so it is never read as tokens. */
export function mediaFigure(
  benchmark: BenchmarkResult | undefined,
  t: ReturnType<typeof useT>,
): string | null {
  // An embedding benchmark: texts a second, which is not tokens either.
  const texts = metric(benchmark, "texts_per_second");
  if (texts != null) return t("runs.textsPerSecond", { texts: texts.toFixed(1) });
  // Speech and transcription: seconds of work for a second of audio.
  const audio = metric(benchmark, "compute_seconds_per_audio_second");
  if (audio != null) return t("runs.secondsPerAudioSecond", { seconds: audio.toFixed(2) });
  const seconds = metric(benchmark, "seconds_per_item");
  if (seconds == null) return null;
  const kind = (benchmark?.results as Record<string, unknown> | null | undefined)?.kind;
  return t(kind === "video" ? "runs.secondsPerClip" : "runs.secondsPerPicture", {
    seconds: seconds.toFixed(1),
  });
}

/** Where this run's ranks are, named rather than counted.
 *
 * `tp N · node-a + node-b` when the shape is worth stating, the node's own
 * name when it is one machine. A record that names no node is on the machine
 * the control plane runs on, which is still a node — it just has not told us
 * which one. */
export function placement(run: Deployment, thisNode: string): string {
  // The machines by name where the record knows them (each rank's host), so a
  // solo run says "ark-desktop" rather than "this node", which reads as
  // whichever machine the browser happens to be on.
  const hosts = (run.ranks ?? []).map((r) => r.host || r.node).filter(Boolean);
  const nodes = hosts.length ? hosts.join(" + ") : run.nodes?.length ? run.nodes.join(" + ") : thisNode;
  const tp = Number(run.params?.tensor_parallel);
  return Number.isFinite(tp) && tp > 1 ? `tp ${tp} · ${nodes}` : nodes;
}

/** The run's OpenAI-compatible endpoint, as something a client can be pointed at.
 *
 *  The head rank serves the API on the host network, so the address is its
 *  node's — empty for the control node, which is the machine the browser
 *  reached this page on, so that hostname is the one that works from here. */
export function endpointUrl(run: Deployment, pageHost: string): string | null {
  if (!run.port) return null;
  const head = (run.ranks ?? []).find((r) => r.is_head) ?? run.ranks?.[0];
  const host = head?.node || run.nodes?.[0] || pageHost;
  const bracketed = host.includes(":") && !host.startsWith("[") ? `[${host}]` : host;
  return `http://${bracketed}:${run.port}/v1`;
}

/** What the curl example asks about: one topic drawn at random, so a copied
 *  command is a small surprise rather than "hello" again. Ids only — the
 *  topic and the question around it are in the dictionaries
 *  (`runs.funFact.*`), so a French page copies a French question. */
export const FUN_FACT_TOPICS = [
  "octopuses",
  "moon",
  "honey",
  "volcanoes",
  "tardigrades",
  "deepSea",
  "bananas",
  "lightning",
  "crows",
  "saturnRings",
  "brain",
  "coffee",
  "glaciers",
  "sharks",
  "lightSpeed",
  "ancientRome",
] as const;

/** The kinds of run the copy button has a request for. A kind outside this
 *  list (one this build has never heard of) gets no button rather than a chat
 *  completion its endpoint would answer 404 to. `song-job` is music on
 *  ACE-Step, whose API is a job of its own rather than OpenAI's speech. */
export type CurlKind =
  | "chat"
  | "embedding"
  | "image"
  | "video"
  | "speech"
  | "transcription"
  | "music"
  | "song-job"
  | "decision";

const SERVED: readonly string[] = ["embedding", "image", "video", "speech", "transcription", "music", "decision"];

/** Which example a run's `serves` gets; absent is chat, as everywhere. Music
 *  on ACE-Step is asked as a job; on vLLM-Omni through the speech API. */
export function curlKind(serves?: string | null, engine?: string | null): CurlKind | null {
  if (servesChat(serves)) return "chat";
  if (serves === "music" && engine === "ace-step") return "song-job";
  return SERVED.includes(serves as string) ? (serves as CurlKind) : null;
}

/** A copy-and-run request against the endpoint, asked in the page's language:
 *  a chat completion, an embedding of the same question, one picture written
 *  to `image.png`, or one clip written to `video.mp4`. Pure but for the topic,
 *  which `pick` chooses (random by default).
 *
 *  A clip is not one request. Both engines that serve video speak OpenAI's
 *  asynchronous shape: a multipart form creates a job, the job is polled until
 *  it is `completed`, and its content is the mp4. So the video example is
 *  those three steps on one line, and it takes minutes to finish. The form
 *  carries only fields both engines read the same way; 832x480 is the smaller
 *  of the two sizes the models here were run at.
 *
 *  Speech is written to `speech.wav`, in the first voice the server lists
 *  when it lists any (a voice model of named speakers refuses a request that
 *  names none). Transcription sends `speech.wav` back, so the two examples
 *  make a round trip. Music on vLLM-Omni is the speech API with lyrics as the
 *  input and the style as instructions; on ACE-Step it is a job, released,
 *  polled and fetched, like a clip. A decision run is asked two typed
 *  questions about one support message, a choice and a statement, and its
 *  answer is probabilities. */
export function curlExample(
  url: string,
  model: string,
  t: Translator["t"],
  pick: (n: number) => number = (n) => Math.floor(Math.random() * n),
  kind: CurlKind = "chat",
): string {
  const id = FUN_FACT_TOPICS[pick(FUN_FACT_TOPICS.length)];
  const topic = t(`runs.funFact.topics.${id}`);
  const question = t("runs.funFact.prompt", { topic });
  const post = (path: string, body: unknown) =>
    `curl -s ${url}/${path} -H 'Content-Type: application/json' -d ${shellQuote(JSON.stringify(body))}`;
  if (kind === "embedding") return post("embeddings", { model, input: question });
  if (kind === "speech") {
    const text = t("runs.speechText", { topic });
    // The voice is chosen on the machine that runs it: jq builds the body so
    // a server with no voice list is sent none.
    const voices = `jq -r '(.voices // .data // .)[0] | if type == "object" then (.id // .name) else . end // empty'`;
    const body = `jq -n --arg m ${shellQuote(model)} --arg t ${shellQuote(text)} --arg v "$V" '{model: $m, input: $t, response_format: "wav"} + (if $v == "" then {} else {voice: $v} end)'`;
    return [
      `V=$(curl -s ${url}/audio/voices | ${voices})`,
      `curl -s ${url}/audio/speech -H 'Content-Type: application/json' -d "$(${body})" -o speech.wav`,
    ].join("; ");
  }
  if (kind === "transcription") {
    return `curl -s ${url}/audio/transcriptions --form-string ${shellQuote(`model=${model}`)} -F file=@speech.wav | jq -r .text`;
  }
  if (kind === "music") {
    const body = {
      model,
      input: t("runs.songLyrics", { topic }),
      instructions: t("runs.songStyle"),
      response_format: "wav",
    };
    return `${post("audio/speech", body)} -o song.wav`;
  }
  if (kind === "song-job") {
    // ACE-Step's routes are at the server's root, not under /v1.
    const body = {
      prompt: t("runs.songStyle"),
      lyrics: t("runs.songLyrics", { topic }),
      audio_duration: 30,
      inference_steps: 8,
      audio_format: "wav",
      thinking: true,
    };
    const poll = `jq -c '.data[0]'`;
    return [
      `B=${url.replace(/\/v1$/, "")}`,
      `ID=$(curl -s "$B/release_task" -H 'Content-Type: application/json' -d ${shellQuote(JSON.stringify(body))} | jq -r .data.task_id)`,
      `while R=$(curl -s "$B/query_result" -H 'Content-Type: application/json' -d "{\"task_id_list\": [\"$ID\"]}" | ${poll}); [ "$(echo "$R" | jq .status)" = 0 ]; do sleep 5; done`,
      `F=$(echo "$R" | jq -r '.result | fromjson | .[0].file')`,
      `[ -n "$F" ] && [ "$F" != null ] && curl -s "$B$F" -o song.wav`,
      `echo "$R" | jq .status`,
    ].join("; ");
  }
  if (kind === "decision") {
    // A System 1 model answers typed questions about a state with
    // probabilities, over a Jev-shaped body; nothing is generated.
    const body = {
      model,
      state: t("runs.decisionState"),
      questions: {
        team: {
          type: "choice",
          instructions: t("runs.decisionQuestion"),
          criteria: {
            billing: t("runs.decisionBilling"),
            tech: t("runs.decisionTech"),
            delivery: t("runs.decisionDelivery"),
          },
        },
        refund: { type: "noul", instructions: t("runs.decisionClaim") },
      },
    };
    return `${post("systemone", body)} | jq .answers`;
  }
  if (kind === "image") {
    const body = {
      model,
      prompt: t("runs.imagePrompt", { topic }),
      size: "1024x1024",
      response_format: "b64_json",
    };
    // The answer is the picture as base64 inside JSON, which is no use on a
    // terminal, so the example ends by writing the file.
    return `${post("images/generations", body)} | jq -r '.data[0].b64_json' | base64 -d > image.png`;
  }
  if (kind === "video") {
    // --form-string, not -F: a prompt that begins with @ or < is a prompt.
    const form = [`model=${model}`, `prompt=${t("runs.videoPrompt", { topic })}`]
      .map((field) => `--form-string ${shellQuote(field)}`)
      .join(" ");
    return [
      `U=${url}/videos`,
      `ID=$(curl -s "$U" ${form} -F size=832x480 -F seconds=3 | jq -r .id)`,
      `while S=$(curl -s "$U/$ID" | jq -r .status); [ "$S" = queued ] || [ "$S" = in_progress ]; do sleep 10; done`,
      `[ "$S" = completed ] && curl -s "$U/$ID/content" -o video.mp4`,
      `echo "$S"`,
    ].join("; ");
  }
  return post("chat/completions", {
    model,
    messages: [{ role: "user", content: question }],
    max_tokens: 200,
  });
}

/** `text` as one single-quoted shell word. A `'` inside closes the quote, so
 *  it is written as `'\''` — close, an escaped quote, reopen — the one form
 *  every POSIX shell reads back as the same text. */
export function shellQuote(text: string): string {
  return `'${text.replace(/'/g, "'\\''")}'`;
}

/** Copy `text`, and say on the control what happened for a moment. */
function useCopy() {
  const [state, setState] = useState<"idle" | "copied" | "failed">("idle");
  const copy = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setState("copied");
    } catch {
      setState("failed");
    }
    setTimeout(() => setState("idle"), 1800);
  };
  return { state, copy };
}

/** Label and tooltip of the copy button, per kind of run. */
const CURL_LABELS: Record<CurlKind, [label: string, title: string]> = {
  chat: ["runs.copyCurl", "runs.copyCurlTitle"],
  embedding: ["runs.copyCurlEmbedding", "runs.copyCurlEmbeddingTitle"],
  image: ["runs.copyCurlImage", "runs.copyCurlImageTitle"],
  video: ["runs.copyCurlVideo", "runs.copyCurlVideoTitle"],
  speech: ["runs.copyCurlSpeech", "runs.copyCurlSpeechTitle"],
  transcription: ["runs.copyCurlTranscription", "runs.copyCurlTranscriptionTitle"],
  music: ["runs.copyCurlMusic", "runs.copyCurlMusicTitle"],
  "song-job": ["runs.copyCurlMusic", "runs.copyCurlSongJobTitle"],
  decision: ["runs.copyCurlDecision", "runs.copyCurlDecisionTitle"],
};

/** A curl that asks the run for what it serves, copied in one click. */
export function CurlExample({
  url,
  model,
  serves,
  engine,
}: {
  url: string;
  model: string;
  serves?: string | null;
  engine?: string | null;
}) {
  const t = useT();
  const { state, copy } = useCopy();
  const kind = curlKind(serves, engine);
  if (!kind) return null;
  const [label, title] = CURL_LABELS[kind];
  return (
    <button
      type="button"
      onClick={() => void copy(curlExample(url, model, t, undefined, kind))}
      aria-label={t(label)}
      title={t(title)}
      data-testid="run-curl"
      className={cn(
        "inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[13px] transition-colors",
        state === "copied"
          ? "border-success/60 bg-success/10 text-success"
          : state === "failed"
            ? "border-bad/60 bg-bad/10 text-bad"
            : "border-line text-muted hover:border-blue2 hover:text-blue2",
      )}
    >
      {state === "copied" ? <Check size={13} aria-hidden="true" /> : <Terminal size={13} aria-hidden="true" />}
      <span className="font-mono">
        {state === "copied" ? t("runs.curlCopied") : state === "failed" ? t("runs.endpointCopyFailed") : "curl"}
      </span>
      <span role="status" aria-live="polite" className="sr-only">
        {state === "copied" ? t("runs.curlCopied") : state === "failed" ? t("runs.endpointCopyFailed") : ""}
      </span>
    </button>
  );
}

/** The endpoint, as one chip that copies itself when clicked.
 *
 *  The whole chip is the button — a separate copy icon beside it was a second
 *  target for one action — and the answer is on the chip itself for a moment:
 *  it turns green and says "Copied to clipboard", where the operator is
 *  already looking. A clipboard that refuses (a non-secure origin) says so
 *  the same way, and the address stays selectable. */
export function Endpoint({ url }: { url: string }) {
  const t = useT();
  const { state, copy } = useCopy();
  return (
    <button
      type="button"
      onClick={() => void copy(url)}
      aria-label={t("runs.copyEndpoint", { url })}
      title={t("runs.endpointTitle")}
      className={cn(
        "inline-flex max-w-full items-center gap-1.5 rounded-full border px-2 py-0.5 text-[13px] transition-colors",
        state === "copied"
          ? "border-success/60 bg-success/10 text-success"
          : state === "failed"
            ? "border-bad/60 bg-bad/10 text-bad"
            : "border-line text-text hover:border-blue2 hover:text-blue2",
      )}
    >
      {state === "copied" && <Check size={13} className="shrink-0" aria-hidden="true" />}
      <span role="status" aria-live="polite" className="sr-only">
        {state === "copied" ? t("runs.endpointCopied") : state === "failed" ? t("runs.endpointCopyFailed") : ""}
      </span>
      <code className="truncate font-mono select-all" data-testid="run-endpoint">
        {state === "copied" ? t("runs.endpointCopied") : state === "failed" ? t("runs.endpointCopyFailed") : url}
      </code>
    </button>
  );
}

export interface RunRowProps {
  run: Deployment;
  /** The most recent benchmark for this run, if one was ever taken. */
  benchmark?: BenchmarkResult;
  /** Stop, cancel or remove — the row decides which word, the page confirms. */
  onTeardown: () => void;
  onBenchmark: () => void;
  /** The image pull's progress while the run is pulling, from its frames. */
  pull?: PullProgress;
}

/** Grid columns for the phone layout, one per action. Static classes, because
 *  Tailwind reads them out of the source rather than out of a template. */
const ACTION_COLUMNS: Record<number, string> = {
  1: "grid-cols-1",
  2: "grid-cols-2",
};

export function Chip({ children, title }: { children: React.ReactNode; title?: string }) {
  return (
    <span
      title={title}
      className="inline-flex max-w-full items-center gap-1 truncate rounded-full border border-line px-2 py-0.5 text-[13px] text-muted"
    >
      {children}
    </span>
  );
}

function Figure({ label, value, tone }: { label: string; value: string; tone?: "busy" }) {
  return (
    <div className="min-[900px]:text-right">
      <p className="text-[11px] font-semibold uppercase tracking-[0.14em] text-muted">{label}</p>
      <p
        className={cn(
          "font-mono text-[14px] tabular-nums",
          tone === "busy" ? "text-blue2 animate-pulse" : "text-text",
        )}
      >
        {value}
      </p>
    </div>
  );
}


export default function RunRow({
  run,
  benchmark,
  onTeardown,
  onBenchmark,
  pull,
}: RunRowProps) {
  const t = useT();
  const live = isLiveRun(run);
  const settling = isSettling(run.sync, run.phase);

  // While the latest benchmark runs, the row says so. Why one failed is the
  // launcher's to say, when the operator clicks Benchmark — not the row's.
  const measuring = benchmark?.status === "running";
  const throughput = metric(benchmark, "throughput");
  // A picture or clip run was timed, not counted in tokens: seconds for one.
  const media = mediaFigure(benchmark, t);
  // No engine publishes a time-to-first-token of its own, so the first-token
  // figure is the benchmark's own latency — named for what it measures rather
  // than for what would look better in the column.
  const latency = metric(benchmark, "ttft_ms", "latency_ms");

  // Live: how long it has been serving. Finished: when it stopped, and how
  // long it lasted — a run that ran for four seconds and one that ran for four
  // hours are different events, and a bare timestamp says neither.
  const started = run.started_at || run.created_at;
  const timing = live
    ? t("runs.uptime", { duration: formatDuration(secondsBetween(started, Date.now())) })
    : run.stopped_at
      ? `${new Date(run.stopped_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })} · ${formatDuration(secondsBetween(started, run.stopped_at))}`
      : "—";

  const teardownLabel = !live
    ? t("runs.remove")
    : run.status === "pending"
      ? t("runs.cancel")
      : t("runs.stop");

  // A chat run is driven by llama-benchy and a picture or clip run is timed
  // over its own API; against an embeddings endpoint the button would only
  // start a run the backend refuses.
  // Shown whether or not the feature is on: off, the launcher says so and
  // where to turn it on, rather than the button vanishing without a word.
  const benchmarkable = live && benchmarkKind(run.serves) !== null;
  const actionCount = benchmarkable ? 2 : 1;

  return (
    <div
      data-testid={`deployment-${run.id}`}
      className="overflow-hidden rounded-md border border-line bg-surface"
    >
      <div className="flex flex-col gap-4 p-4 min-[900px]:flex-row min-[900px]:items-center min-[900px]:gap-6">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
            <Link
              to={`/jobs/${encodeURIComponent(run.id)}`}
              className="max-w-full truncate text-[17px] font-semibold tracking-[-0.02em] text-text hover:text-blue2"
            >
              {run.name}
            </Link>
            <StatusBadge status={run.status} sync={run.sync} syncReason={run.sync_reason} syncIntent={run.sync_intent} phase={run.phase} phaseVerified={run.phase_verified} phaseReason={run.phase_reason} progress={pull?.percent} />
          </div>
          <div className="mt-2 flex flex-wrap items-center gap-1.5">
            {run.engine && (
              <Chip title={run.image_ref || undefined}>
                {run.engine}
                {run.variant ? `/${run.variant}` : ""}
              </Chip>
            )}
            {run.model && <Chip title={run.model}>{run.model}</Chip>}
            <ServesChip serves={run.serves} />

            <Chip>{placement(run, t("runs.thisNode"))}</Chip>
          </div>
          {/* Its own line, not one more chip: "Copied to clipboard" is shorter
              than the address, so in the wrapping chip row the chip jumped up
              a line on click and back down after. */}
          {(() => {
            const url = endpointUrl(run, window.location.hostname);
            return url && live ? (
              <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                <Endpoint url={url} />
                <CurlExample
                  url={url}
                  model={run.served_model || run.model || ""}
                  serves={run.serves}
                  engine={run.engine}
                />
              </div>
            ) : null;
          })()}
          {pull && (
            <div className="mt-2" data-testid={`pull-${run.id}`}>
              <p className="text-[13px] text-muted">
                {t("runs.pullingImage", {
                  percent: Math.floor(pull.percent),
                  done: formatSize(pull.bytesDone),
                  total: pull.bytesTotal ? formatSize(pull.bytesTotal) : "?",
                })}
              </p>
              <div className="mt-1 h-1.5 max-w-[420px] overflow-hidden rounded-full bg-bg2">
                <div
                  role="progressbar"
                  aria-label={t("runs.pullProgressLabel", { name: run.name })}
                  aria-valuenow={Math.floor(pull.percent)}
                  className="h-full bg-blue-cta transition-all"
                  style={{ width: `${pull.percent}%` }}
                />
              </div>
            </div>
          )}
        </div>

        <div className="flex shrink-0 flex-col gap-3 min-[900px]:items-end">
          {/* Three figures across 318px of phone is tight and the ended stamp
              is the widest of them, so the row wraps rather than overflowing. */}
          <div className="flex flex-wrap items-start gap-x-5 gap-y-2 min-[900px]:flex-nowrap min-[900px]:gap-x-6">
            <Figure
              label={t("runs.throughput")}
              tone={measuring ? "busy" : undefined}
              value={
                measuring
                  ? t("runs.benchmarkMeasuring")
                  : (media ??
                    (throughput != null ? `${throughput.toFixed(1)} tok/s` : "—"))
              }
            />
            <Figure
              label={t("runs.firstToken")}
              value={latency != null ? `${latency.toFixed(1)} ms` : "—"}
            />
            <Figure label={live ? t("runs.serving") : t("runs.ended")} value={timing} />
          </div>
          <div className={cn("grid gap-2 min-[900px]:flex", ACTION_COLUMNS[actionCount])}>
            {benchmarkable && (
              <Button size="sm" icon={Flame} onClick={onBenchmark} disabled={run.status !== "running" || measuring} loading={measuring}>
                {t("runs.benchmark")}
              </Button>
            )}
            <Button
              size="sm"
              variant="danger"
              icon={!live ? Trash2 : run.status === "pending" ? X : Square}
              disabled={settling}
              title={settling ? t("runs.settling") : teardownLabel}
              onClick={onTeardown}
            >
              {teardownLabel}
            </Button>
          </div>
        </div>
      </div>
    </div>
  );
}
