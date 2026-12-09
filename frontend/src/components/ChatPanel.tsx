/**
 * Chat panel: the conversation and the question box.
 * Enter sends, Shift+Enter adds a line. The box is disabled when empty or over the
 * 1,000-character limit (the server enforces the same rule with a 422).
 */
import { Filter, SendHorizontal, Square } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import type { FormEvent, KeyboardEvent } from "react";

import type { DocumentOut } from "../api/types";
import { MAX_QUESTION_CHARS } from "../lib/format";
import type { Turn } from "../state/useAsk";
import { AnswerView } from "./AnswerView";
import { Button } from "./ui";

export function ChatPanel({
  turns,
  busy,
  documents,
  documentsLoading,
  selectedTurnId,
  onAsk,
  onStop,
  onCite,
  onSelectTurn,
}: {
  turns: Turn[];
  busy: boolean;
  documents: DocumentOut[];
  documentsLoading: boolean;
  selectedTurnId: string | null;
  onAsk: (question: string, documentIds: string[] | null) => void;
  onStop: () => void;
  onCite: (turnId: string, chunkId: string) => void;
  onSelectTurn: (turnId: string) => void;
}) {
  const [question, setQuestion] = useState("");
  const [filter, setFilter] = useState<string[]>([]);
  const endRef = useRef<HTMLDivElement>(null);
  const ready = documents.filter((d) => d.status === "ready");
  const trimmed = question.trim();
  const tooLong = trimmed.length > MAX_QUESTION_CHARS;
  const canSend = trimmed.length > 0 && !tooLong;
  const lastText = turns.at(-1)?.text.length ?? 0;

  // Keep the newest answer in view while it streams.
  useEffect(() => {
    endRef.current?.scrollIntoView({ block: "end" });
  }, [turns.length, lastText]);

  // Drop filter entries for documents that were deleted.
  useEffect(() => {
    setFilter((ids) => ids.filter((id) => documents.some((d) => d.id === id && d.status === "ready")));
  }, [documents]);

  const submit = (event?: FormEvent) => {
    event?.preventDefault();
    if (!canSend) return;
    onAsk(trimmed, filter.length ? filter : null);
    setQuestion("");
  };

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      submit();
    }
  };

  return (
    <section aria-label="Questions and answers" className="flex min-h-0 flex-1 flex-col">
      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto max-w-[68ch] px-5 py-6">
          {turns.length === 0 ? (
            <EmptyState hasDocuments={ready.length > 0} loading={documentsLoading} />
          ) : (
            <div className="space-y-8">
              {turns.map((turn) => (
                <AnswerView
                  key={turn.id}
                  turn={turn}
                  selected={turn.id === selectedTurnId}
                  onCite={(chunkId) => onCite(turn.id, chunkId)}
                  onSelect={() => onSelectTurn(turn.id)}
                  onRetry={() => onAsk(turn.question, turn.documentIds)}
                />
              ))}
            </div>
          )}
          <div ref={endRef} />
        </div>
      </div>

      <form onSubmit={submit} className="border-t border-rule bg-surface px-4 py-3">
        <div className="mx-auto max-w-[68ch]">
          <label htmlFor="question" className="sr-only">
            Your question
          </label>
          <textarea
            id="question"
            dir="auto"
            rows={2}
            value={question}
            onChange={(event) => setQuestion(event.target.value)}
            onKeyDown={onKeyDown}
            placeholder={
              ready.length ? "Ask about your documents" : "Upload a document to start asking"
            }
            aria-describedby="question-count"
            aria-invalid={tooLong}
            className="block w-full resize-none rounded-md border border-rule bg-paper px-3 py-2 text-[15px] placeholder:text-muted focus:border-accent focus:outline-none"
          />
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <DocumentFilter documents={ready} selected={filter} onChange={setFilter} />
            <span
              id="question-count"
              className={`ml-auto text-xs tabular-nums ${tooLong ? "font-medium text-danger" : "text-muted"}`}
            >
              {trimmed.length} / {MAX_QUESTION_CHARS}
            </span>
            {busy ? (
              <Button onClick={onStop}>
                <Square aria-hidden className="size-3.5" /> Stop
              </Button>
            ) : (
              <Button type="submit" variant="primary" disabled={!canSend}>
                Ask <SendHorizontal aria-hidden className="size-4" />
              </Button>
            )}
          </div>
        </div>
      </form>
    </section>
  );
}

function EmptyState({ hasDocuments, loading }: { hasDocuments: boolean; loading: boolean }) {
  if (loading) return null;
  return (
    <div className="pt-[12vh]">
      <h2 className="font-serif text-2xl font-semibold leading-tight">
        {hasDocuments ? "Ask a question about your documents" : "Upload a document to start asking"}
      </h2>
      <p className="mt-3 max-w-[52ch] text-muted">
        {hasDocuments
          ? "Every answer cites the passages it comes from. Click a citation to see the passage and how closely it matches. If your documents don't contain the answer, you'll be told so."
          : "Add a PDF, Word, PowerPoint, Excel, CSV, HTML, text or Markdown file in the documents panel. Figures and scanned pages are read too."}
      </p>
    </div>
  );
}

function DocumentFilter({
  documents,
  selected,
  onChange,
}: {
  documents: DocumentOut[];
  selected: string[];
  onChange: (ids: string[]) => void;
}) {
  if (documents.length < 2) return null; // nothing to choose between
  const label = selected.length
    ? `Only ${selected.length} of ${documents.length} documents`
    : "All documents";
  const toggle = (id: string) =>
    onChange(selected.includes(id) ? selected.filter((s) => s !== id) : [...selected, id]);

  return (
    <details className="relative">
      <summary className="inline-flex cursor-pointer list-none items-center gap-1.5 rounded-md border border-rule px-2.5 py-1.5 text-xs font-medium text-muted hover:text-ink">
        <Filter aria-hidden className="size-3.5" />
        {label}
      </summary>
      <div className="absolute bottom-full left-0 z-20 mb-2 w-72 rounded-lg border border-rule bg-surface p-2 shadow-xl">
        <p className="px-2 pb-1 pt-1 text-xs text-muted">Search only these documents</p>
        <ul className="max-h-60 overflow-y-auto">
          {documents.map((doc) => (
            <li key={doc.id}>
              <label className="flex cursor-pointer items-center gap-2 rounded px-2 py-1.5 text-sm hover:bg-sunken">
                <input
                  type="checkbox"
                  checked={selected.includes(doc.id)}
                  onChange={() => toggle(doc.id)}
                  className="accent-[var(--accent)]"
                />
                <span className="truncate">{doc.file_name}</span>
              </label>
            </li>
          ))}
        </ul>
        {selected.length > 0 && (
          <button
            type="button"
            onClick={() => onChange([])}
            className="mt-1 w-full rounded px-2 py-1.5 text-left text-xs font-medium text-accent hover:bg-sunken"
          >
            Search all documents
          </button>
        )}
      </div>
    </details>
  );
}
