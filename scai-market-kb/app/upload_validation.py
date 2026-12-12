import codecs
import hashlib
import json
from pathlib import PurePosixPath
from collections.abc import Iterable
from typing import BinaryIO
from zipfile import BadZipFile, ZipFile


class InvalidUpload(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


OFFICE_ENTRIES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "word/document.xml",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xl/workbook.xml",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "ppt/presentation.xml",
}
TEXT_TYPES = {"text/plain", "text/markdown", "text/csv", "text/tab-separated-values", "application/json"}
INDEXABLE_BLOBS = TEXT_TYPES | OFFICE_ENTRIES.keys() | {"application/pdf"}
MAX_INDEX_BYTES = 64 * 1024 * 1024
MAX_JSON_BYTES = 16 * 1024 * 1024
FORMATS = TEXT_TYPES | OFFICE_ENTRIES.keys() | {
    "application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "audio/mpeg",
    "audio/wav", "audio/amr", "video/mp4", "audio/mp4", "video/webm", "audio/webm", "application/zip",
}
FILE_CONTENT_TYPES = {
    ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".amr": "audio/amr",
    ".m4a": "audio/mp4", ".mp4": "video/mp4", ".webm": "video/webm", ".zip": "application/zip",
    ".txt": "text/plain", ".log": "text/plain", ".md": "text/markdown", ".csv": "text/csv",
    ".tsv": "text/tab-separated-values", ".json": "application/json",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


def content_type_for_filename(filename: str) -> str | None:
    return FILE_CONTENT_TYPES.get(PurePosixPath(filename).suffix.lower())


def validate_bytes(source: Iterable[bytes], target: BinaryIO, size: int, expected_hash: str, content_type: str) -> None:
    sha256 = hashlib.sha256()
    length = 0
    for chunk in source:
        length += len(chunk)
        if length > size:
            raise InvalidUpload("UPLOAD_SIZE_MISMATCH")
        sha256.update(chunk)
        target.write(chunk)
    if length != size:
        raise InvalidUpload("UPLOAD_SIZE_MISMATCH")
    if sha256.hexdigest() != expected_hash:
        raise InvalidUpload("UPLOAD_SHA256_MISMATCH")
    target.seek(0)
    if not matches_format(target, content_type, size):
        raise InvalidUpload("UPLOAD_FORMAT_MISMATCH")
    target.seek(0)


def matches_format(file: BinaryIO, content_type: str, size: int) -> bool:
    if content_type in TEXT_TYPES:
        if content_type == "application/json":
            if size > 16 * 1024 * 1024:
                return False
            try:
                json.load(file)
            except (ValueError, RecursionError):
                return False
            return True
        decoder = codecs.getincrementaldecoder("utf-8")()
        try:
            while chunk := file.read(1024 * 1024):
                if b"\0" in chunk:
                    return False
                decoder.decode(chunk)
            decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            return False
        return True
    if content_type in OFFICE_ENTRIES or content_type == "application/zip":
        try:
            with ZipFile(file) as archive:
                return content_type == "application/zip" or (
                    "[Content_Types].xml" in archive.NameToInfo and OFFICE_ENTRIES[content_type] in archive.NameToInfo
                )
        except (BadZipFile, UnicodeDecodeError):
            return False
    head = file.read(16)
    return {
        "application/pdf": head.startswith(b"%PDF-"),
        "image/png": head.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/jpeg": head.startswith(b"\xff\xd8\xff"),
        "image/gif": head.startswith((b"GIF87a", b"GIF89a")),
        "image/webp": head[:4] == b"RIFF" and head[8:12] == b"WEBP",
        "image/bmp": (head.startswith(b"BM") and int.from_bytes(head[2:6], "little") == size
                      and 26 <= int.from_bytes(head[10:14], "little") < size),
        "audio/wav": head[:4] == b"RIFF" and head[8:12] == b"WAVE",
        "audio/amr": head.startswith((b"#!AMR\n", b"#!AMR-WB\n")),
        "audio/mpeg": head.startswith(b"ID3") or (len(head) > 1 and head[0] == 255 and head[1] & 224 == 224),
        "video/mp4": head[4:8] == b"ftyp",
        "audio/mp4": head[4:8] == b"ftyp",
        "video/webm": head.startswith(b"\x1a\x45\xdf\xa3"),
        "audio/webm": head.startswith(b"\x1a\x45\xdf\xa3"),
    }.get(content_type, False)
