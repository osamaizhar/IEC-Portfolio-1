/**
 * The image behind an image chunk. The endpoint needs the bearer token, which an
 * <img src> cannot send, so the bytes are fetched and shown through an object URL
 * that is revoked when the component goes away (no leaked memory).
 */
import { ImageOff } from "lucide-react";
import { useEffect, useState } from "react";

import { fetchImageBlob } from "../api/client";
import { Dialog, Skeleton } from "./ui";

export function ChunkImage({ imageUrl, label }: { imageUrl: string; label: string }) {
  const [src, setSrc] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  const [open, setOpen] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    let objectUrl: string | null = null;
    setSrc(null);
    setFailed(false);
    fetchImageBlob(imageUrl, controller.signal)
      .then((blob) => {
        objectUrl = URL.createObjectURL(blob);
        setSrc(objectUrl);
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailed(true);
      });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [imageUrl]);

  if (failed) {
    return (
      <p className="flex items-center gap-2 text-xs text-muted">
        <ImageOff aria-hidden className="size-4" /> The image could not be loaded.
      </p>
    );
  }
  if (!src) return <Skeleton className="h-28 w-full" />;

  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        className="block w-full overflow-hidden rounded-md border border-rule bg-sunken"
        aria-label={`Open image full size: ${label}`}
      >
        <img src={src} alt={label} className="mx-auto max-h-40 object-contain" />
      </button>
      <Dialog open={open} onClose={() => setOpen(false)} title={label} wide>
        <img src={src} alt={label} className="mx-auto max-h-[75vh] object-contain" />
      </Dialog>
    </>
  );
}
