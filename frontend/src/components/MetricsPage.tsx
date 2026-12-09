/**
 * Metrics (Bonus C): latency percentiles, tokens, cost and refusals for the caller's
 * questions, from GET /metrics. p50 is the typical answer time; p95 is the slow tail
 * (19 of 20 answers are faster), which is what users notice.
 */
import { useState } from "react";

import { useMetrics } from "../api/hooks";
import type { RefusalReason } from "../api/types";
import { formatSeconds, formatUsd, refusalTitles } from "../lib/format";
import { Skeleton } from "./ui";

const RANGES = [1, 7, 30] as const;

export function MetricsPage() {
  const [days, setDays] = useState<number>(7);
  const metrics = useMetrics(days);
  const data = metrics.data;

  return (
    <main className="min-h-0 flex-1 overflow-y-auto">
      <div className="mx-auto max-w-5xl px-5 py-8">
        <div className="flex flex-wrap items-end justify-between gap-4">
          <div>
            <h1 className="font-serif text-2xl font-semibold">Usage and quality</h1>
            <p className="mt-1 text-sm text-muted">Your questions over the selected period.</p>
          </div>
          <div role="group" aria-label="Period" className="flex rounded-md border border-rule bg-surface p-0.5">
            {RANGES.map((range) => (
              <button
                key={range}
                type="button"
                aria-pressed={days === range}
                onClick={() => setDays(range)}
                className={`rounded px-3 py-1.5 text-sm ${
                  days === range ? "bg-accent text-accent-ink" : "text-muted hover:text-ink"
                }`}
              >
                {range === 1 ? "24 hours" : `${range} days`}
              </button>
            ))}
          </div>
        </div>

        {metrics.isPending ? (
          <div className="mt-8 grid grid-cols-2 gap-3 md:grid-cols-4">
            {Array.from({ length: 8 }, (_, i) => (
              <Skeleton key={i} className="h-24" />
            ))}
          </div>
        ) : metrics.isError ? (
          <p className="mt-8 text-sm text-danger">{metrics.error.message}</p>
        ) : data && data.questions === 0 ? (
          <p className="mt-8 text-muted">No questions in this period yet.</p>
        ) : data ? (
          <>
            <dl className="mt-8 grid grid-cols-2 gap-3 md:grid-cols-4">
              <Stat label="Questions" value={String(data.questions)} />
              <Stat label="Answered" value={String(data.answered)} />
              <Stat label="Refusal rate" value={`${Math.round(data.refusal_rate * 100)}%`} />
              <Stat label="Errors" value={String(data.errors)} />
              <Stat label="Typical answer time (p50)" value={formatSeconds(data.latency_ms.p50)} />
              <Stat label="Slowest 5% (p95)" value={formatSeconds(data.latency_ms.p95)} />
              <Stat
                label="Tokens in / out"
                value={`${data.tokens.input.toLocaleString()} / ${data.tokens.output.toLocaleString()}`}
              />
              <Stat
                label="Cost (per question)"
                value={`${formatUsd(data.cost_usd.total)} (${formatUsd(data.cost_usd.per_question)})`}
              />
            </dl>
            <RefusalBreakdown counts={data.refusals_by_reason} total={data.refused} />
          </>
        ) : null}
      </div>
    </main>
  );
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-lg border border-rule bg-surface px-4 py-3">
      <dt className="text-xs text-muted">{label}</dt>
      <dd className="mt-1 text-xl font-semibold tabular-nums">{value}</dd>
    </div>
  );
}

function RefusalBreakdown({
  counts,
  total,
}: {
  counts: Partial<Record<RefusalReason, number>>;
  total: number;
}) {
  const rows = (Object.keys(refusalTitles) as RefusalReason[])
    .map((reason) => ({ reason, count: counts[reason] ?? 0 }))
    .filter((row) => row.count > 0)
    .sort((a, b) => b.count - a.count);
  return (
    <section className="mt-10" aria-labelledby="refusals-heading">
      <h2 id="refusals-heading" className="text-base font-semibold">
        Why questions were refused
      </h2>
      {rows.length === 0 ? (
        <p className="mt-2 text-sm text-muted">No refusals in this period.</p>
      ) : (
        <ul className="mt-4 max-w-2xl space-y-3">
          {rows.map(({ reason, count }) => (
            <li key={reason}>
              <div className="flex justify-between text-sm">
                <span>{refusalTitles[reason]}</span>
                <span className="tabular-nums text-muted">{count}</span>
              </div>
              <div className="mt-1 h-2 rounded-sm bg-sunken">
                <div
                  className="h-full rounded-sm bg-warn-rule"
                  style={{ width: `${(count / Math.max(total, 1)) * 100}%` }}
                />
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
