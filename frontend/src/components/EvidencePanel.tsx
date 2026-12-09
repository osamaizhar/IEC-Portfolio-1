/**
 * Evidence panel: every chunk sent to the model for the selected answer, best first,
 * with its cosine similarity and whether the answer cites it. This is how a reader
 * checks an answer: each [n] chip in the answer points at card n here.
 */
import { ChevronDown, ChevronUp } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import type { SourceChunk } from "../api/types";
import { citedNumbers } from "../lib/answerText";
import type { Turn } from "../state/useAsk";
import { ChunkImage } from "./ChunkImage";
import { FileTypeIcon } from "./FileTypeIcon";
import { Badge, Skeleton } from "./ui";

export function EvidencePanel({
  turn,
  activeChunkId,
}: {
  turn: Turn | null;
  activeChunkId: string | null;
}) {
  const cards = useRef(new Map<string, HTMLLIElement>());

  useEffect(() => {
    if (!activeChunkId) return;
    const card = cards.current.get(activeChunkId);
    if (!card) return;
    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    card.scrollIntoView({ block: "nearest", behavior: reduce ? "auto" : "smooth" });
    card.classList.remove("flash");
    void card.offsetWidth; // restart the animation if the same card is chosen again
    card.classList.add("flash");
    card.focus({ preventScroll: true });
  }, [activeChunkId]);

  const refusedEarly = turn?.status === "refused" && turn.chunks.length === 0;

  // Which source numbers the answer cites: the checked list once it arrives,
  // the markers in the text while it is still streaming.
  const citedBy = new Map<string, number[]>();
  if (turn && turn.status !== "refused") {
    const numbers = turn.citations ? turn.citations.map((c) => c.n) : citedNumbers(turn.text);
    for (const n of numbers) {
      const chunk = turn.chunks[n - 1];
      if (chunk) citedBy.set(chunk.chunk_id, [...(citedBy.get(chunk.chunk_id) ?? []), n]);
    }
  }

  return (
    <section aria-labelledby="evidence-heading" className="flex min-h-0 flex-1 flex-col">
      <div className="px-4 pb-3 pt-4">
        <h2 id="evidence-heading" className="text-sm font-semibold">
          {turn && turn.chunks.length > 0
            ? `${turn.chunks.length} ${turn.chunks.length === 1 ? "chunk" : "chunks"} retrieved`
            : "Evidence"}
        </h2>
        {turn && turn.chunks.length > 0 && (
          <p className="text-xs text-muted">Ranked by similarity to the question</p>
        )}
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto px-4 pb-4">
        {!turn ? (
          <p className="text-sm text-muted">
            The passages each answer is based on appear here, with how closely they match
            the question.
          </p>
        ) : turn.status === "retrieving" ? (
          <div className="space-y-3">
            {[0, 1, 2].map((i) => (
              <Skeleton key={i} className="h-24 w-full" />
            ))}
          </div>
        ) : refusedEarly || turn.chunks.length === 0 ? (
          <p className="text-sm text-muted">No passages were used for this question.</p>
        ) : (
          <ol className="space-y-3">
            {turn.chunks.map((chunk, i) => (
              <EvidenceCard
                key={chunk.chunk_id}
                n={i + 1}
                chunk={chunk}
                cited={citedBy.get(chunk.chunk_id) ?? []}
                active={chunk.chunk_id === activeChunkId}
                cardRef={(el) => {
                  if (el) cards.current.set(chunk.chunk_id, el);
                  else cards.current.delete(chunk.chunk_id);
                }}
              />
            ))}
          </ol>
        )}
      </div>
    </section>
  );
}

const PREVIEW_CHARS = 280;

function EvidenceCard({
  n,
  chunk,
  cited,
  active,
  cardRef,
}: {
  n: number;
  chunk: SourceChunk;
  cited: number[];
  active: boolean;
  cardRef: (el: HTMLLIElement | null) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const long = chunk.text.length > PREVIEW_CHARS;
  const text = expanded || !long ? chunk.text : `${chunk.text.slice(0, PREVIEW_CHARS).trimEnd()}…`;
  const score = Math.max(0, Math.min(1, chunk.similarity));
  const isImage = chunk.modality === "image";

  return (
    <li
      ref={cardRef}
      tabIndex={-1}
      aria-label={`Source ${n}`}
      className={`rounded-lg border bg-surface px-3.5 py-3 outline-none ${
        active ? "border-mark-strong" : "border-rule"
      }`}
    >
      <div className="flex items-start gap-2">
        <span
          className={`mt-0.5 inline-flex min-w-[1.5em] justify-center rounded-sm px-1 text-xs font-semibold ${
            cited.length ? "bg-mark text-mark-ink" : "bg-sunken text-muted"
          }`}
          aria-hidden
        >
          {n}
        </span>
        <div className="min-w-0 flex-1">
          <p className="flex items-center gap-1.5 text-sm font-medium">
            <FileTypeIcon type={chunk.file_type} className="size-3.5 shrink-0 text-muted" />
            <span className="truncate" title={chunk.file_name}>
              {chunk.file_name}
            </span>
          </p>
          <p className="text-xs text-muted">
            {chunk.location_label}
            {chunk.section && chunk.section !== chunk.location_label && (
              <span className="block truncate" title={chunk.section}>
                {chunk.section}
              </span>
            )}
          </p>
        </div>
        {cited.length > 0 && <Badge tone="mark">Cited</Badge>}
      </div>

      <div className="mt-2.5 flex items-center gap-2" title="Cosine similarity to the question">
        <div className="h-2 flex-1 rounded-sm bg-sunken">
          <div className="marker-stroke h-full" style={{ width: `${score * 100}%` }} />
        </div>
        <span className="w-10 text-right text-xs tabular-nums text-muted">
          {chunk.similarity.toFixed(2)}
        </span>
      </div>

      {isImage && chunk.image_url && (
        <div className="mt-3">
          <ChunkImage imageUrl={chunk.image_url} label={`${chunk.file_name}, ${chunk.location_label}`} />
          <p className="mt-2 text-xs text-muted">AI description of the image</p>
        </div>
      )}

      <p dir="auto" className="mt-2 whitespace-pre-line font-serif text-[14px] leading-relaxed">
        {text}
      </p>
      {long && (
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          aria-expanded={expanded}
          className="mt-1 inline-flex items-center gap-1 text-xs font-medium text-accent hover:underline"
        >
          {expanded ? (
            <>
              Show less <ChevronUp aria-hidden className="size-3" />
            </>
          ) : (
            <>
              Show the whole passage <ChevronDown aria-hidden className="size-3" />
            </>
          )}
        </button>
      )}
    </li>
  );
}
