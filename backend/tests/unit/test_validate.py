"""Unit tests for upload validation (real type from bytes, zip safety, text detection)."""

from __future__ import annotations

import io
import zipfile

import pytest

from app.errors import EmptyFileError, UnreadableFileError, UnsupportedFileTypeError
from app.ingestion.types import FileType
from app.ingestion.validate import detect_file_type


def _zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("marker", "expected"),
    [
        ("word/document.xml", FileType.DOCX),
        ("ppt/presentation.xml", FileType.PPTX),
        ("xl/workbook.xml", FileType.XLSX),
    ],
)
def test_office_type_comes_from_zip_contents_not_the_name(marker: str, expected: FileType) -> None:
    data = _zip({"[Content_Types].xml": b"<x/>", marker: b"<x/>"})
    assert detect_file_type(data, "misleading-name.txt") == expected


def test_pdf_detected_by_magic_bytes() -> None:
    assert detect_file_type(b"%PDF-1.7 rest", "anything") == FileType.PDF


def test_macro_enabled_office_file_is_refused() -> None:
    data = _zip({"word/document.xml": b"<x/>", "word/vbaProject.bin": b"macro"})
    with pytest.raises(UnsupportedFileTypeError):
        detect_file_type(data, "letter.docm")


def test_zip_bomb_is_refused() -> None:
    data = _zip({"word/document.xml": b"0" * 5_000_000})  # compresses ~1000x
    with pytest.raises(UnreadableFileError):
        detect_file_type(data, "bomb.docx")


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("a.txt", FileType.TXT),
        ("a.md", FileType.MD),
        ("a.csv", FileType.CSV),
        ("a.HTML", FileType.HTML),
    ],
)
def test_text_formats_detected_by_extension(name: str, expected: FileType) -> None:
    assert detect_file_type("Plain text, also Arabic: مرحبا".encode(), name) == expected


def test_binary_content_with_text_extension_is_refused() -> None:
    with pytest.raises(UnsupportedFileTypeError):
        detect_file_type(b"abc\x00\x01\x02", "fake.txt")


def test_empty_file_is_refused() -> None:
    with pytest.raises(EmptyFileError):
        detect_file_type(b"", "empty.pdf")
