/**
 * Documents panel: drag-and-drop upload, the document list and delete.
 * Files upload one after another (each upload already uses the server's embedding
 * capacity), and each one shows sending progress, then an "indexing" state while the
 * server reads, chunks and embeds it (the upload returns only when it is searchable).
 */
import { useQueryClient } from "@tanstack/react-query";
import { CircleAlert, ShieldAlert, Trash2, Upload, X } from "lucide-react";
import { useCallback, useRef, useState } from "react";
import type { DragEvent } from "react";

import { ApiError, uploadDocument } from "../api/client";
import { queryKeys, useDeleteDocument, useDocuments } from "../api/hooks";
import type { DocumentOut } from "../api/types";
import {
  ACCEPTED_EXTENSIONS,
  MAX_UPLOAD_BYTES,
  formatBytes,
  formatDate,
  plural,
  unitCount,
} from "../lib/format";
import { FileTypeIcon } from "./FileTypeIcon";
import { useToast } from "./Toaster";
import { Badge, ConfirmDialog, IconButton, Skeleton } from "./ui";

interface UploadItem {
  key: string;
  name: string;
  size: number;
  progress: number; // 0..1 while sending
  phase: "sending" | "indexing" | "done";
  notes: string[]; // skipped units and warnings returned by the server
}

function extensionOf(name: string): string {
  const dot = name.lastIndexOf(".");
  return dot === -1 ? "" : name.slice(dot).toLowerCase();
}

export function DocumentsPanel() {
  const toast = useToast();
  const queryClient = useQueryClient();
  const documents = useDocuments();
  const remove = useDeleteDocument();
  const inputRef = useRef<HTMLInputElement>(null);
  const [uploads, setUploads] = useState<UploadItem[]>([]);
  const [dragging, setDragging] = useState(false);
  const [pendingDelete, setPendingDelete] = useState<DocumentOut | null>(null);
  const queue = useRef<Promise<void>>(Promise.resolve());

  const patch = (key: string, change: Partial<UploadItem>) =>
    setUploads((all) => all.map((u) => (u.key === key ? { ...u, ...change } : u)));

  const uploadOne = useCallback(
    async (file: File) => {
      // Instant checks that mirror the server's, so obvious mistakes fail without waiting.
      if (!ACCEPTED_EXTENSIONS.includes(extensionOf(file.name))) {
        toast.error(new Error(`${file.name}: this file type is not supported.`));
        return;
      }
      if (file.size > MAX_UPLOAD_BYTES) {
        toast.error(new Error(`${file.name} is larger than the 20 MB limit.`));
        return;
      }
      const key = `${file.name}-${file.size}-${Date.now()}`;
      setUploads((all) => [
        { key, name: file.name, size: file.size, progress: 0, phase: "sending", notes: [] },
        ...all,
      ]);
      try {
        const result = await uploadDocument(file, (fraction) =>
          patch(key, fraction >= 1 ? { progress: 1, phase: "indexing" } : { progress: fraction }),
        );
        const notes = [...result.skipped_units, ...result.warnings];
        patch(key, { phase: "done", notes });
        if (!notes.length) setUploads((all) => all.filter((u) => u.key !== key));
        toast.success(`Uploaded ${result.document.file_name}`);
        await queryClient.invalidateQueries({ queryKey: queryKeys.documents });
      } catch (error) {
        setUploads((all) => all.filter((u) => u.key !== key));
        toast.error(error instanceof ApiError ? error : new Error(`${file.name}: upload failed.`));
      }
    },
    [queryClient, toast],
  );

  const enqueue = (files: FileList | File[]) => {
    for (const file of Array.from(files)) {
      queue.current = queue.current.then(() => uploadOne(file));
    }
  };

  const onDrop = (event: DragEvent) => {
    event.preventDefault();
    setDragging(false);
    if (event.dataTransfer.files.length) enqueue(event.dataTransfer.files);
  };

  const confirmDelete = () => {
    if (!pendingDelete) return;
    const doc = pendingDelete;
    remove.mutate(doc.id, {
      onSuccess: () => toast.success(`Deleted ${doc.file_name}`),
      onError: (error) => toast.error(error),
      onSettled: () => setPendingDelete(null),
    });
  };

  const list = documents.data?.documents ?? [];

  return (
    <section aria-labelledby="documents-heading" className="flex min-h-0 flex-1 flex-col">
      <div className="px-4 pb-3 pt-4">
        <h2 id="documents-heading" className="text-sm font-semibold">
          Documents
          {documents.data && (
            <span className="ml-2 font-normal text-muted">{documents.data.count}</span>
          )}
        </h2>
      </div>

      <div className="px-4">
        <label
          onDragOver={(event) => {
            event.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={onDrop}
          className={`flex cursor-pointer flex-col items-center gap-1 rounded-lg border border-dashed px-4 py-5 text-center transition-colors focus-within:outline focus-within:outline-2 focus-within:outline-accent ${
            dragging ? "border-accent bg-accent/5" : "border-rule bg-surface hover:bg-sunken"
          }`}
        >
          <Upload aria-hidden className="size-5 text-accent" />
          <span className="text-sm font-medium">Drop files or browse</span>
          <span className="text-xs text-muted">PDF, Word, PowerPoint, Excel, CSV, HTML, text, Markdown. Up to 20 MB.</span>
          <input
            ref={inputRef}
            type="file"
            multiple
            accept={ACCEPTED_EXTENSIONS.join(",")}
            className="sr-only"
            onChange={(event) => {
              if (event.target.files?.length) enqueue(event.target.files);
              event.target.value = ""; // allow choosing the same file again
            }}
          />
        </label>
      </div>

      {uploads.length > 0 && (
        <ul className="mt-3 space-y-2 px-4" aria-label="Uploads">
          {uploads.map((item) => (
            <li key={item.key} className="rounded-lg border border-rule bg-surface px-3 py-2">
              <div className="flex items-center justify-between gap-2 text-sm">
                <span className="truncate" title={item.name}>
                  {item.name}
                </span>
                {item.phase === "done" ? (
                  <IconButton
                    label="Dismiss notes"
                    onClick={() => setUploads((all) => all.filter((u) => u.key !== item.key))}
                  >
                    <X aria-hidden className="size-4" />
                  </IconButton>
                ) : (
                  <span className="shrink-0 text-xs text-muted">
                    {item.phase === "sending"
                      ? `Sending ${Math.round(item.progress * 100)}%`
                      : "Reading and indexing"}
                  </span>
                )}
              </div>
              {item.phase !== "done" && (
                <div
                  role="progressbar"
                  aria-label={`Uploading ${item.name}`}
                  aria-valuemin={0}
                  aria-valuemax={100}
                  aria-valuenow={item.phase === "sending" ? Math.round(item.progress * 100) : undefined}
                  className={`mt-2 h-1 rounded-full bg-sunken ${item.phase === "indexing" ? "progress-indeterminate" : ""}`}
                >
                  {item.phase === "sending" && (
                    <div className="h-full rounded-full bg-accent" style={{ width: `${item.progress * 100}%` }} />
                  )}
                </div>
              )}
              {item.notes.length > 0 && (
                <ul className="mt-2 space-y-1 text-xs text-warn-ink">
                  {item.notes.map((note) => (
                    <li key={note} className="flex gap-1.5">
                      <CircleAlert aria-hidden className="mt-0.5 size-3 shrink-0" />
                      {note}
                    </li>
                  ))}
                </ul>
              )}
            </li>
          ))}
        </ul>
      )}

      <div className="mt-3 min-h-0 flex-1 overflow-y-auto px-2 pb-4">
        {documents.isPending ? (
          <div className="space-y-3 px-2 pt-1">
            {[0, 1, 2].map((i) => (
              <div key={i} className="space-y-1.5">
                <Skeleton className="h-4 w-3/4" />
                <Skeleton className="h-3 w-1/2" />
              </div>
            ))}
          </div>
        ) : documents.isError ? (
          <p className="px-2 text-sm text-danger">
            {documents.error.message}{" "}
            <button type="button" className="underline" onClick={() => documents.refetch()}>
              Try again
            </button>
          </p>
        ) : list.length === 0 ? (
          <p className="px-2 pt-2 text-sm text-muted">
            No documents yet. Upload one to start asking questions about it.
          </p>
        ) : (
          <ul aria-label="Your documents">
            {list.map((doc) => (
              <DocumentRow key={doc.id} doc={doc} onDelete={() => setPendingDelete(doc)} />
            ))}
          </ul>
        )}
      </div>

      <ConfirmDialog
        open={pendingDelete !== null}
        title="Delete document"
        body={
          <>
            <strong className="text-ink">{pendingDelete?.file_name}</strong> and all its passages
            will be removed. Answers will no longer use it. This cannot be undone.
          </>
        }
        confirmLabel="Delete document"
        busy={remove.isPending}
        onConfirm={confirmDelete}
        onCancel={() => setPendingDelete(null)}
      />
    </section>
  );
}

function DocumentRow({ doc, onDelete }: { doc: DocumentOut; onDelete: () => void }) {
  const meta = [
    unitCount(doc.file_type, doc.page_count),
    plural(doc.chunk_count, "passage"),
    doc.image_count ? plural(doc.image_count, "image") : null,
    formatBytes(doc.size_bytes),
  ].filter(Boolean);
  const flagged = doc.flagged_chunk_count ?? 0;

  return (
    <li className="group flex items-start gap-3 rounded-lg px-2 py-2 hover:bg-sunken">
      <span className="mt-0.5 text-muted">
        <FileTypeIcon type={doc.file_type} />
      </span>
      <div className="min-w-0 flex-1">
        <p className="truncate text-sm font-medium" title={doc.file_name}>
          {doc.file_name}
        </p>
        <p className="text-xs text-muted">
          {meta.join(", ")}
          <span className="ml-1.5">{formatDate(doc.created_at)}</span>
        </p>
        {(doc.status !== "ready" || flagged > 0) && (
          <div className="mt-1 flex flex-wrap gap-1">
            {doc.status !== "ready" && (
              <Badge tone={doc.status === "failed" ? "danger" : "warn"}>
                {doc.status === "processing"
                  ? "Indexing"
                  : doc.status === "deleting"
                    ? "Deleting"
                    : "Failed"}
              </Badge>
            )}
            {flagged > 0 && (
              <Badge
                tone="warn"
                title="These passages read like instructions to an AI, so they are never used in answers."
              >
                <ShieldAlert aria-hidden className="size-3" />
                {plural(flagged, "passage")} ignored
              </Badge>
            )}
          </div>
        )}
      </div>
      <IconButton
        label={`Delete ${doc.file_name}`}
        onClick={onDelete}
        disabled={doc.status === "deleting"}
        className="opacity-100 sm:opacity-0 sm:focus-visible:opacity-100 sm:group-hover:opacity-100"
      >
        <Trash2 aria-hidden className="size-4" />
      </IconButton>
    </li>
  );
}
