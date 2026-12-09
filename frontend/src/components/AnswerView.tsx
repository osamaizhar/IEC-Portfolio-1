/**
 * One answered turn: the question, then the answer, refusal or error.
 * Answer text is parsed into blocks and chips (see lib/answerText.ts), never injected
 * as HTML. Each [n] chip names source n, i.e. the n-th retrieved chunk.
 */
import { RotateCcw, ShieldAlert, TriangleAlert } from "lucide-react";
import { Fragment } from "react";

import type { SourceChunk } from "../api/types";
import { parseAnswer } from "../lib/answerText";
import type { Inline } from "../lib/answerText";
import { formatSeconds, formatUsd, plural, refusalTitles } from "../lib/format";
import type { Turn } from "../state/useAsk";
import { Button, Skeleton } from "./ui";

export function AnswerView({
  turn,
  selected,
  onCite,
  onSelect,
  onRetry,
}: {
  turn: Turn;
  selected: boolean;
  onCite: (chunkId: string) => void;
  onSelect: () => void;
  onRetry: () => void;
}) {
  return (
    <article
      className={`border-l-2 pl-4 transition-colors ${selected ? "border-accent" : "border-transparent"}`}
      aria-busy={turn.status === "retrieving" || turn.status === "streaming"}
    >
      <h3 dir="auto" className="text-[15px] font-semibold leading-snug">
        {turn.question}
      </h3>
      {turn.documentIds && (
        <p className="mt-0.5 text-xs text-muted">
          Searched {plural(turn.documentIds.length, "selected document")}
        </p>
      )}
      <div className="mt-2">
        <Body turn={turn} onCite={onCite} onRetry={onRetry} />
      </div>
      {turn.chunks.length > 0 && !selected && (
        <button
          type="button"
          onClick={onSelect}
          className="mt-2 text-xs font-medium text-accent hover:underline"
        >
          Show the {plural(turn.chunks.length, "retrieved passage")}
        </button>
      )}
    </article>
  );
}

function Body({
  turn,
  onCite,
  onRetry,
}: {
  turn: Turn;
  onCite: (chunkId: string) => void;
  onRetry: () => void;
}) {
  if (turn.status === "retrieving") {
    return (
      <div className="space-y-2" aria-label="Searching your documents">
        <p className="text-sm text-muted">Searching your documents</p>
        <Skeleton className="h-3.5 w-11/12" />
        <Skeleton className="h-3.5 w-4/5" />
        <Skeleton className="h-3.5 w-2/3" />
      </div>
    );
  }

  if (turn.status === "refused" && turn.refusal) {
    const blocked =
      turn.refusal.reason === "prompt_injection" || turn.refusal.reason === "output_blocked";
    return (
      <div
        role="status"
        className="rounded-lg border border-warn-rule bg-warn-bg px-4 py-3 text-warn-ink"
      >
        <p className="flex items-center gap-2 text-sm font-semibold">
          {blocked ? (
            <ShieldAlert aria-hidden className="size-4" />
          ) : (
            <TriangleAlert aria-hidden className="size-4" />
          )}
          {refusalTitles[turn.refusal.reason]}
        </p>
        <p className="mt-1 text-sm">{turn.refusal.message}</p>
      </div>
    );
  }

  return (
    <>
      {turn.text && (
        <AnswerText
          text={turn.text}
          chunks={turn.chunks}
          streaming={turn.status === "streaming"}
          onCite={onCite}
        />
      )}
      {turn.status === "error" && turn.error && (
        <div
          role="alert"
          className="mt-3 rounded-lg border border-danger/40 bg-danger-bg px-4 py-3 text-sm"
        >
          <p className="font-semibold text-danger">
            {turn.text ? "The answer is incomplete" : "No answer"}
          </p>
          <p className="mt-1 text-ink">{turn.error.message}</p>
          {turn.error.request_id && (
            <p className="mt-1 text-xs text-muted">Request id {turn.error.request_id}</p>
          )}
          <Button className="mt-3" onClick={onRetry}>
            <RotateCcw aria-hidden className="size-4" />
            Ask again
          </Button>
        </div>
      )}
      {turn.status === "stopped" && <p className="mt-2 text-xs text-muted">Stopped.</p>}
      {turn.status === "done" && turn.done && (
        <p className="mt-3 text-xs text-muted">
          Answered in {formatSeconds(turn.done.latency_ms)}
          {turn.citations && `, ${plural(turn.citations.length, "source")} cited`}
          {turn.done.output_tokens != null &&
            `, ${turn.done.input_tokens ?? 0} in / ${turn.done.output_tokens} out tokens`}
          {turn.done.cost_usd != null && `, ${formatUsd(turn.done.cost_usd)}`}
        </p>
      )}
    </>
  );
}

function AnswerText({
  text,
  chunks,
  streaming,
  onCite,
}: {
  text: string;
  chunks: SourceChunk[];
  streaming: boolean;
  onCite: (chunkId: string) => void;
}) {
  const blocks = parseAnswer(text);
  return (
    <div
      dir="auto"
      className={`space-y-3 font-serif text-[17px] leading-[1.65] ${streaming ? "typing-caret" : ""}`}
    >
      {blocks.map((block, i) =>
        block.kind === "list" ? (
          <ul key={i} className="list-disc space-y-1 ps-5">
            {block.items.map((item, j) => (
              <li key={j}>
                <Inlines inlines={item} chunks={chunks} onCite={onCite} />
              </li>
            ))}
          </ul>
        ) : (
          <p key={i} className="whitespace-pre-line">
            <Inlines inlines={block.inlines} chunks={chunks} onCite={onCite} />
          </p>
        ),
      )}
    </div>
  );
}

function Inlines({
  inlines,
  chunks,
  onCite,
}: {
  inlines: Inline[];
  chunks: SourceChunk[];
  onCite: (chunkId: string) => void;
}) {
  return (
    <>
      {inlines.map((piece, i) => {
        if (piece.kind === "text") return <Fragment key={i}>{piece.text}</Fragment>;
        if (piece.kind === "bold") return <strong key={i}>{piece.text}</strong>;
        const chunk = chunks[piece.n - 1];
        if (!chunk) return null; // the server already removes unknown numbers
        return (
          <button
            key={i}
            type="button"
            onClick={() => onCite(chunk.chunk_id)}
            title={`${chunk.file_name}, ${chunk.location_label}`}
            aria-label={`Source ${piece.n}: ${chunk.file_name}, ${chunk.location_label}`}
            className="mx-0.5 inline-flex min-w-[1.4em] -translate-y-px items-center justify-center rounded-sm bg-mark px-1 font-sans text-[12px] font-semibold leading-[1.45] text-mark-ink hover:bg-mark-strong hover:text-ink"
          >
            {piece.n}
          </button>
        );
      })}
    </>
  );
}
