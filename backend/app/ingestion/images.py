"""Prepare extracted images for the vision model, the embedder and storage.

Steps for each image, in document order:
    1. Drop repeats: the same picture on many pages (a logo) is kept once (SHA-256).
    2. Cap the count at MAX_IMAGES_PER_DOCUMENT to bound cost and upload time.
    3. Convert to WebP, at most MAX_STORED_IMAGE_SIDE_PX on the long side. The same
       compact copy is sent to the vision model, the embedder and the database, so all
       three see exactly the same pixels.
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass

from PIL import Image, UnidentifiedImageError

from app.config import (
    MAX_IMAGES_PER_DOCUMENT,
    MAX_STORED_IMAGE_SIDE_PX,
    STORED_IMAGE_WEBP_QUALITY,
)
from app.ingestion.types import ExtractionResult


@dataclass(frozen=True)
class PreparedImage:
    """A de-duplicated, resized WebP image plus where it came from.

    Attributes:
        unit_index: Index of the TextUnit (page / slide / file) it belongs to.
        is_page_render: True for a rendered scanned page (the vision model transcribes it).
    """

    webp: bytes
    width: int
    height: int
    sha256: str
    unit_index: int
    is_page_render: bool


def _to_webp(data: bytes) -> tuple[bytes, int, int]:
    """Shrink to the max side and encode as WebP. Returns (bytes, width, height)."""
    with Image.open(io.BytesIO(data)) as source:
        img = source.convert("RGB")  # WebP has no CMYK/palette quirks after this
    img.thumbnail((MAX_STORED_IMAGE_SIDE_PX, MAX_STORED_IMAGE_SIDE_PX))
    out = io.BytesIO()
    img.save(out, format="WEBP", quality=STORED_IMAGE_WEBP_QUALITY)
    return out.getvalue(), img.width, img.height


def prepare_images(result: ExtractionResult) -> tuple[list[PreparedImage], list[str]]:
    """Return the images to process and any warnings to show the user."""
    prepared: list[PreparedImage] = []
    warnings: list[str] = []
    seen: set[str] = set()
    capped = False

    for unit_index, unit in enumerate(result.text_units):
        for image in unit.images:
            digest = hashlib.sha256(image.data).hexdigest()
            if digest in seen:
                continue  # the same picture again (logo, header graphic)
            if len(prepared) >= MAX_IMAGES_PER_DOCUMENT:
                capped = True
                break
            try:
                webp, width, height = _to_webp(image.data)
            except (UnidentifiedImageError, OSError):
                warnings.append(f"{unit.location_label or 'An image'}: an image could not be read")
                continue
            seen.add(digest)
            prepared.append(
                PreparedImage(webp, width, height, digest, unit_index, image.is_page_render)
            )

    if capped:
        warnings.append(
            f"Only the first {MAX_IMAGES_PER_DOCUMENT} images were processed (limit per document)."
        )
    return prepared, warnings
