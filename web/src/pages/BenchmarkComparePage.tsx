/** Benchmarks side by side, against one of them.
 *
 * Addressed by URL (`/benchmarking/compare?ids=a,b&base=a`), so a comparison
 * can be sent to somebody. Each column is a benchmark named by its recipe and
 * its day; each row is a figure the server says at least two of them have,
 * grouped, with which way is better. Under every value but the base's is how
 * far it is from the base, green when that is better and red when worse
 * whatever the sign of the number (more seconds is worse, more tokens a second
 * is better), and not coloured at all for a figure that is neither (what the
 * GPU drew). Where the benchmarks asked for different things, the page says
 * which, because a figure is only like for like when they match. Benchmarks of
 * different kinds are refused in words.
 */

import { useCallback } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useI18n } from "@/lib/i18n";
import { ApiError, compareRuns } from "@/lib/api";
import { useQuery } from "@/hooks/useQuery";
import { DetailHeader, EmptyState, ErrorLine, Field, Section, Select, Skeleton, Table, Td, Th, Tr } from "@/ui";
import { benchmarkName, directionText, figureLabel, formatDay, formatFigure, formatNumber, formatWhen, verdictClass } from "@/lib/benchmarks";
import { Scale } from "lucide-react";
import type { BenchmarkComparison } from "@/lib/types";

/** The server's reason for a 409, as the line that says it. */
function refusedKey(reason: string): string {
  if (reason.includes("different kinds")) return "benchmarking.compare.kinds";
  if (reason.includes("still measuring")) return "benchmarking.compare.running";
  if (reason.includes("failed")) return "benchmarking.compare.failedRun";
  return "benchmarking.compare.empty";
}

type Answer = BenchmarkComparison | { refused: string };

/** What a setting differing between benchmarks is called, and how it reads. */
function settingText(value: unknown, yes: string): string {
  if (value === null || value === undefined) return "—";
  if (Array.isArray(value)) return value.map((v) => (typeof v === "number" ? formatNumber(v) : String(v))).join(", ");
  if (value === true) return yes;
  return String(value);
}

export default function BenchmarkComparePage() {
  const { t, language } = useI18n();
  const [params, setParams] = useSearchParams();
  const ids = (params.get("ids") ?? "").split(",").filter(Boolean);
  const base = params.get("base") ?? undefined;
  const key = ids.join(",");

  const read = useCallback(
    async (signal?: AbortSignal): Promise<Answer | null> => {
      if (ids.length < 2) return null;
      try {
        return await compareRuns(ids, base, signal);
      } catch (e) {
        // A refusal is an answer: it says which comparison cannot be made.
        if (e instanceof ApiError && e.status === 409) return { refused: e.message };
        throw e;
      }
    },
    // `ids` is rebuilt every render; its text is what identifies the question.
    // eslint-disable-next-line react-hooks/exhaustive-deps -- keyed by the ids' text
    [key, base],
  );
  const { data, loading, error } = useQuery(read);

  const header = (
    <DetailHeader backTo="/benchmarking" backLabel={t("benchmarking.back")} title={t("benchmarking.compare.title")} />
  );

  if (ids.length < 2) {
    return (
      <div>
        {header}
        <EmptyState icon={Scale}>{t("benchmarking.compare.need")}</EmptyState>
      </div>
    );
  }
  if (loading && !data) return <Skeleton variant="table" label={t("common.loading")} />;
  if (error) {
    return (
      <div>
        {header}
        <ErrorLine>{t("benchmarking.compare.failed", { error })}</ErrorLine>
      </div>
    );
  }
  if (!data) return <div>{header}</div>;
  if ("refused" in data) {
    return (
      <div>
        {header}
        <ErrorLine>{t(refusedKey(data.refused))}</ErrorLine>
      </div>
    );
  }

  // A column is its recipe and its day. Two of one recipe on one day are told
  // apart by the engine they ran on, and then by the time.
  const plain = (id: string) => `${benchmarkName(data.runs[id])} · ${formatDay(data.runs[id].started_at, language)}`;
  const crowded = (label: (id: string) => string, id: string) =>
    data.run_ids.filter((other) => label(other) === label(id)).length > 1;
  const withEngine = (id: string) => (data.runs[id].view.engine ? `${plain(id)} · ${data.runs[id].view.engine}` : plain(id));
  const named = (id: string) => {
    if (!crowded(plain, id)) return plain(id);
    if (!crowded(withEngine, id)) return withEngine(id);
    return `${withEngine(id)} · ${formatWhen(data.runs[id].started_at, language)}`;
  };
  // What differed, in column order: "sglang and vllm" for two, and the columns
  // named only when there are more than two.
  const differing = (values: Record<string, unknown>): string => {
    const said = data.run_ids.map((id) => settingText(values[id], t("benchmarking.yes")));
    if (said.length === 2) return t("benchmarking.compare.and", { first: said[0], second: said[1] });
    return data.run_ids.map((id, i) => `${named(id)}: ${said[i]}`).join("; ");
  };
  const rows = data.groups.flatMap((g) => [{ group: g.group }, ...g.figures.map((f) => ({ figure: f }))]);

  return (
    <div className="space-y-4" data-testid="benchmark-compare">
      {header}

      <Field tip={t("tips.benchmarkComparePage.base")} label={t("benchmarking.compare.base")}>
        {(control) => (
          <Select
            {...control}
            className="py-0! min-[600px]:w-[360px]!"
            value={data.base}
            onChange={(e) => {
              const next = new URLSearchParams(params);
              next.set("base", e.target.value);
              setParams(next);
            }}
          >
            {data.run_ids.map((id) => (
              <option key={id} value={id}>
                {named(id)}
              </option>
            ))}
          </Select>
        )}
      </Field>

      {data.settings_diff.length > 0 && (
        <div
          data-testid="compare-differs"
          className="space-y-1 rounded-sm border border-warning/30 bg-warning/10 p-3 text-[13px] text-warning"
        >
          <p>{t("benchmarking.compare.differ")}</p>
          <ul className="list-disc pl-5">
            {data.settings_diff.map((d) => (
              <li key={d.key}>
                <span className="font-medium">{t(`benchmarking.setting.${d.key}`)}</span>
                {": "}
                {differing(d.values)}
              </li>
            ))}
          </ul>
        </div>
      )}

      {rows.length === 0 ? (
        <EmptyState icon={Scale}>{t("benchmarking.compare.noFigures")}</EmptyState>
      ) : (
        <Section flush>
          <Table data-testid="compare-table">
            <thead>
              <tr className="border-b border-line">
                <Th tip={t("tips.benchmarkComparePage.figure")}>{t("benchmarking.compare.figure")}</Th>
                {data.run_ids.map((id) => (
                  <Th tip={t("tips.benchmarkComparePage.benchmark")} key={id} numeric>
                    <Link to={`/benchmarking/${encodeURIComponent(id)}`} className="text-[12.5px] normal-case tracking-normal text-text">
                      {named(id)}
                    </Link>
                    {id === data.base && <span className="ml-1 text-muted">({t("benchmarking.compare.baseTag")})</span>}
                  </Th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row) =>
                "group" in row ? (
                  <tr key={`g-${row.group}`} className="bg-bg2">
                    <td colSpan={data.run_ids.length + 1} className="px-4 py-1.5 text-[11px] font-semibold uppercase tracking-[0.08em] text-muted">
                      {t(`benchmarking.group.${row.group}`)}
                    </td>
                  </tr>
                ) : (
                  <Tr key={row.figure.key} data-testid={`compare-row-${row.figure.key}`}>
                    <Td>
                      <span className="block">{figureLabel(row.figure.key, data.kind, t)}</span>
                      <span className="block text-[12px] text-muted">{directionText(row.figure.direction, t)}</span>
                    </Td>
                    {data.run_ids.map((id) => {
                      const cell = row.figure.values[id];
                      return (
                        <Td key={id} numeric mono>
                          {cell?.value === null || cell === undefined ? (
                            "—"
                          ) : (
                            <>
                              <span className="block">{formatFigure({ value: cell.value, unit: row.figure.unit })}</span>
                              {cell.percent !== null && (
                                <span
                                  data-testid={`delta-${row.figure.key}-${id}`}
                                  data-verdict={cell.verdict ?? ""}
                                  className={`block text-[12px] ${verdictClass(cell.verdict)}`}
                                >
                                  {cell.percent > 0 ? "+" : ""}
                                  {formatNumber(cell.percent)}%
                                  {(cell.verdict === "better" || cell.verdict === "worse") && (
                                    <span className="sr-only"> {t(`benchmarking.change.${cell.verdict}`)}</span>
                                  )}
                                </span>
                              )}
                            </>
                          )}
                        </Td>
                      );
                    })}
                  </Tr>
                ),
              )}
            </tbody>
          </Table>
        </Section>
      )}
    </div>
  );
}
