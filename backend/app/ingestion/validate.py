"""Upload validation: decide a file's real type from its bytes, and reject bad files early.

Why "real type from bytes":
    A file name can lie (malware.exe renamed to report.pdf). Binary formats are checked by
    their magic bytes and, for Office files, by what is inside the zip archive. Text
    formats (TXT, MD, CSV, HTML) have no magic bytes, so they need a known extension, a
    successful text decode and no NUL bytes (binary files almost always contain NULs).

Order of checks: empty → too big → binary signature → zip contents → text formats.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import PurePath

from app.config import MAX_UPLOAD_BYTES, ZIP_MAX_COMPRESSION_RATIO, ZIP_MAX_UNCOMPRESSED_BYTES
from app.errors import (
    EmptyFileError,
    FileTooLargeError,
    UnreadableFileError,
    UnsupportedFileTypeError,
)
from app.ingestion.extract import decode_text
from app.ingestion.types import ExtractionError, FileType

_PDF_MAGIC = b"%PDF-"
_ZIP_MAGIC = b"PK\x03\x04"
# Old binary Office files (.doc, .ppt, .xls) all start with the OLE2 signature.
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

# Text formats are recognised by extension (they have no signature).
_TEXT_EXTENSIONS: dict[str, FileType] = {
    ".txt": FileType.TXT,
    ".md": FileType.MD,
    ".markdown": FileType.MD,
    ".csv": FileType.CSV,
    ".html": FileType.HTML,
    ".htm": FileType.HTML,
}

# The part that identifies each Office format inside its zip archive.
_OFFICE_MARKERS: list[tuple[str, FileType]] = [
    ("word/document.xml", FileType.DOCX),
    ("ppt/presentation.xml", FileType.PPTX),
    ("xl/workbook.xml", FileType.XLSX),
]

SUPPORTED_HINT = "Supported types: PDF, DOCX, PPTX, XLSX, CSV, HTML, TXT and MD."


def _check_zip(data: bytes) -> FileType:
    """Identify an Office file from its zip contents and refuse zip bombs and macros."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        infos = archive.infolist()
    except zipfile.BadZipFile as exc:
        raise UnreadableFileError("The file looks like an Office document but is damaged.") from exc

    total_uncompressed = sum(info.file_size for info in infos)
    total_compressed = sum(info.compress_size for info in infos) or 1
    if (
        total_uncompressed > ZIP_MAX_UNCOMPRESSED_BYTES
        or total_uncompressed / total_compressed > ZIP_MAX_COMPRESSION_RATIO
    ):
        raise UnreadableFileError("The file expands to an unsafe size and was rejected.")

    names = {info.filename for info in infos}
    # Macro-enabled files carry a VBA project; we never accept executable content.
    if any(name.endswith("vbaProject.bin") for name in names):
        raise UnsupportedFileTypeError(
            "Macro-enabled Office files are not accepted. Save it as .docx, .pptx or .xlsx."
        )
    for marker, file_type in _OFFICE_MARKERS:
        if marker in names:
            return file_type
    raise UnsupportedFileTypeError(f"This archive is not a supported document. {SUPPORTED_HINT}")


def detect_file_type(data: bytes, file_name: str) -> FileType:
    """Return the file's real type, or raise the matching API error.

    Raises:
        EmptyFileError (400), FileTooLargeError (413), UnsupportedFileTypeError (415),
        UnreadableFileError (400).
    """
    if not data:
        raise EmptyFileError("The file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise FileTooLargeError(
            f"The file is larger than the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit."
        )

    if data.startswith(_PDF_MAGIC):
        return FileType.PDF
    if data.startswith(_ZIP_MAGIC):
        return _check_zip(data)
    if data.startswith(_OLE2_MAGIC):
        raise UnsupportedFileTypeError(
            "Old Office formats (.doc, .ppt, .xls) are not supported. "
            "Save it as .docx, .pptx or .xlsx."
        )

    file_type = _TEXT_EXTENSIONS.get(PurePath(file_name).suffix.lower())
    if file_type is None or b"\x00" in data:
        raise UnsupportedFileTypeError(f"This file type is not supported. {SUPPORTED_HINT}")
    try:
        decode_text(data)  # proves it is really text in some encoding
    except ExtractionError as exc:
        raise UnreadableFileError("The text file's encoding could not be read.") from exc
    return file_type
