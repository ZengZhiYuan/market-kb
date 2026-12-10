import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple
from uuid import UUID

from psycopg import Connection

from app.audit import append_audit
from app.file_gateway import Blob, original
from app.object_storage import OSSStorage, ObjectStore, StorageError
from app.outbox import OutboxTask, PermanentTaskError, RetryableTaskError, enqueue
from app.preview_worker import EXTENSIONS, convert
from app.search_terms import terms
from app.upload_validation import InvalidUpload, OFFICE_ENTRIES, TEXT_TYPES, validate_bytes


INDEX_CONTENT = "INDEX_DOCUMENT_CONTENT"
INDEXABLE_BLOBS = TEXT_TYPES | OFFICE_ENTRIES.keys() | {"application/pdf"}
MAX_INDEX_BYTES = 64 * 1024 * 1024
MAX_TEXT_CHARS = 2_000_000
CHUNK_LENGTH = 300
CHUNK_STEP = 240


class Section(NamedTuple):
    text: str
    page: int | None = None
    start: int | None = None
    end: int | None = None


def load_version(connection: Connection, task: OutboxTask):
    version = UUID(task.payload["versionId"])
    row = connection.execute(
        """SELECT i.title, i.space_id, i.state, v.body_text
           FROM kb_version v JOIN kb_item i ON i.id=v.item_id
           WHERE v.id=%s AND i.id=%s""", (version, task.aggregate_id),
    ).fetchone()
    if row is None:
        raise ValueError("Search index task refers to a different or missing version")
    return version, row


def index_title(connection: Connection, task: OutboxTask) -> None:
    version, (_, _, state, _) = load_version(connection, task)
    if state in {"PURGING", "PURGED"}:
        return
    # Serialize with purge and re-read the current title after taking the item lock.
    if not lock_for_index(connection, task.aggregate_id):
        return
    _, (title, _, _, _) = load_version(connection, task)
    update_title_terms(connection, task.aggregate_id, title)
    if task.event_type == "ITEM_VERSION_STORED":
        enqueue(connection, event_type=INDEX_CONTENT, aggregate_id=task.aggregate_id, dedupe_key=f"search-content:{version}",
                payload={"versionId": str(version)}, trace_id=task.trace_id)


def update_title_terms(connection: Connection, item: UUID, title: str) -> None:
    connection.execute(
        """UPDATE kb_version SET search_title_terms=to_tsvector('simple',%(terms)s) WHERE item_id=%(item)s
           AND search_title_terms IS DISTINCT FROM to_tsvector('simple',%(terms)s)""",
        {"terms": " ".join(terms(title)), "item": item},
    )


def lock_for_index(connection: Connection, item: UUID) -> bool:
    row = connection.execute("SELECT state FROM kb_item WHERE id=%s FOR NO KEY UPDATE", (item,)).fetchone()
    return row is not None and row[0] not in {"PURGING", "PURGED"}


def extract_pdf_pages(source: Path, directory: Path) -> Iterator[Section]:
    extractor = os.environ.get("SEARCH_PDFTEXT_COMMAND", "").strip()
    if not extractor:
        raise RetryableTaskError("SEARCH_PDFTEXT_NOT_CONFIGURED")
    text = directory / "extracted.txt"
    try:
        subprocess.run([extractor, "-enc", "UTF-8", "-layout", str(source), str(text)], cwd=directory,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=120)
    except FileNotFoundError:
        raise RetryableTaskError("SEARCH_PDFTEXT_NOT_FOUND") from None
    except subprocess.TimeoutExpired:
        raise RetryableTaskError("SEARCH_PDFTEXT_TIMEOUT") from None
    except subprocess.CalledProcessError:
        raise InvalidUpload("SEARCH_PDFTEXT_FAILED") from None
    if not text.is_file() or text.stat().st_size > MAX_INDEX_BYTES:
        raise InvalidUpload("SEARCH_EXTRACT_OUTPUT_INVALID")
    for index, page in enumerate(text.read_text(encoding="utf-8").split("\f"), 1):
        yield Section(page, page=index)


def extract_file_sections(path: Path, mime: str, directory: Path) -> Iterator[Section]:
    """Extract from a format-validated local file in its own temporary directory."""
    if mime in TEXT_TYPES:
        yield Section(path.read_text(encoding="utf-8-sig"))
        return
    pdf = path
    if mime != "application/pdf":
        pdf = directory / "source.pdf"
        try:
            convert(path, pdf, directory, "application/pdf")
        except InvalidUpload as error:
            if error.code in {"PREVIEW_CONVERTER_NOT_CONFIGURED", "PREVIEW_CONVERTER_NOT_FOUND", "PREVIEW_CONVERSION_TIMEOUT"}:
                raise RetryableTaskError(error.code) from None
            raise
        if not pdf.is_file() or not 0 < pdf.stat().st_size <= MAX_INDEX_BYTES:
            raise InvalidUpload("SEARCH_CONVERTED_PDF_INVALID")
    yield from extract_pdf_pages(pdf, directory)


def extract_blob(blob: Blob, storage: ObjectStore | None) -> Iterator[Section]:
    if storage is None:
        raise RetryableTaskError("SEARCH_OSS_NOT_CONFIGURED")
    if blob.size > MAX_INDEX_BYTES:
        raise InvalidUpload("SEARCH_FILE_TOO_LARGE")
    with TemporaryDirectory(prefix="kb-index-") as temporary:
        directory = Path(temporary).resolve()
        path = directory / f"source{EXTENSIONS.get(blob.mime, '.txt')}"
        with storage.open(blob.bucket, blob.key) as stream, path.open("w+b") as output:
            validate_bytes(stream, output, blob.size, blob.sha256, blob.mime)
        yield from extract_file_sections(path, blob.mime, directory)


def chunks(sections: Iterator[Section]) -> Iterator[tuple[str, str, int | None, int | None, int | None]]:
    total = 0
    for section in sections:
        text = " ".join(section.text.replace("\0", " ").split())
        total += len(text)
        if total > MAX_TEXT_CHARS:
            raise InvalidUpload("SEARCH_TEXT_TOO_LARGE")
        for start in range(0, len(text), CHUNK_STEP):
            part = text[start:start + CHUNK_LENGTH]
            lexemes = terms(part)
            if lexemes:
                yield part, " ".join(lexemes), section.page, section.start, section.end
            if start + CHUNK_LENGTH >= len(text):
                break


def sections_for_version(connection: Connection, version: UUID, body: str | None, storage: ObjectStore | None) -> Iterator[Section]:
    transcript = connection.execute("""SELECT body_text, start_ms, end_ms FROM kb_transcript_segment
                                      WHERE version_id=%s ORDER BY segment_no""", (version,)).fetchall()
    if transcript:
        for text, start, end in transcript:
            yield Section(text, start=start, end=end)
    elif body is not None:
        yield Section(body)
    else:
        blob = original(connection, version)
        if blob is not None and blob.mime in INDEXABLE_BLOBS:
            yield from extract_blob(blob, storage)


def index_content(connection: Connection, task: OutboxTask, storage: ObjectStore | None) -> None:
    version, (_, space, state, body) = load_version(connection, task)
    if state in {"PURGING", "PURGED"}:
        return
    try:
        entries = list(chunks(sections_for_version(connection, version, body, storage)))
    except StorageError as error:
        error_type = RetryableTaskError if error.retryable else PermanentTaskError
        raise error_type(error.code) from None
    except InvalidUpload as error:
        raise PermanentTaskError(error.code) from None
    except UnicodeError:
        raise PermanentTaskError("SEARCH_TEXT_INVALID_ENCODING") from None
    if not lock_for_index(connection, task.aggregate_id):
        return
    connection.execute("DELETE FROM kb_search_chunk WHERE version_id=%s", (version,))
    with connection.cursor() as cursor:
        cursor.executemany("""INSERT INTO kb_search_chunk (version_id,ordinal,text,terms,page_no,start_ms,end_ms)
                              VALUES (%s,%s,%s,to_tsvector('simple',%s),%s,%s,%s)""",
                           [(version, index, *entry) for index, entry in enumerate(entries)])
    append_audit(connection, actor_kind="SYSTEM", action="SEARCH_CONTENT_INDEX", result="SUCCESS", space_id=space,
                 resource_id=task.aggregate_id, version_id=version, trace_id=task.trace_id, details={"chunkCount": len(entries)})


def handle_index_content(connection: Connection, task: OutboxTask) -> None:
    index_content(connection, task, OSSStorage.from_env())
