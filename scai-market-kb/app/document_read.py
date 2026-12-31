"""Agent 固定版本连续阅读：复用受限解析流程，按字符分页并签署游标。

完整性约定：
- COMPLETE：直接存储的正文或逐字稿，读取到的文本就是该版本保存的可读内容。
- PARTIAL：来自 PDF/Office 转换与解析的文本，不能证明整份原件（含扫描页、图片或版式）都已提取。
- NO_TEXT：解析成功但没有可读文字（例如无文字扫描件或空正文）。
- UNKNOWN：没有可解析内容、解析器不可用/失败或格式暂不支持，不能判断是否有其它可读部分。
"""

import base64
import binascii
import hmac
import json
from collections.abc import Callable, Iterable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple
from uuid import UUID

from app.module_access import require_module
from app.object_storage import ObjectStore, StorageError
from app.outbox import RetryableTaskError
from app.preview_worker import EXTENSIONS
from app.search import citation_path
from app.search_index import MAX_INDEX_BYTES, Section, extract_file_sections
from app.upload_validation import OFFICE_ENTRIES, TEXT_TYPES, InvalidUpload, validate_bytes
from app.web_auth import AuthError


DOCUMENT_READ_TOOL = "read_knowledge_document"
DOCUMENT_READ_MAX_LIMIT = 8000
DOCUMENT_READ_DEFAULT_LIMIT = 4000
DOCUMENT_READ_RULE = "document-read-v1"
COMPLETE = "COMPLETE"
PARTIAL = "PARTIAL"
NO_TEXT = "NO_TEXT"
UNKNOWN = "UNKNOWN"


class Block(NamedTuple):
    text: str
    page: int | None
    start_ms: int | None
    end_ms: int | None


def invalid_document_read(trace: str, reason: str) -> AuthError:
    return AuthError(400, "INVALID_ARGUMENT", reason, trace, public_message="文档读取参数或分页标记无效。")


def read_cursor_context(
    *, corp_id: str | None, user_id: UUID, client_id: str, client_module: str, client_path: str,
    item_id: UUID, version_id: UUID, parse_rule: str,
) -> bytes:
    """绑定员工、客户端、资料、固定版本和解析规则，不把令牌或正文写入游标。"""
    return json.dumps(
        [DOCUMENT_READ_RULE, corp_id, str(user_id), client_id, client_module, client_path,
         str(item_id), str(version_id), parse_rule],
        ensure_ascii=True, separators=(",", ":"),
    ).encode()


def encode_read_cursor(offset: int, context: bytes, secret: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"o": offset}, separators=(",", ":")).encode()).decode()
    signature = hmac.digest(secret.encode(), context + b"." + payload.encode(), "sha256").hex()
    return f"{payload}.{signature}"


def decode_read_cursor(token: str, context: bytes, secret: str, trace: str) -> int:
    if not isinstance(token, str) or not token or len(token) > 512:
        raise invalid_document_read(trace, "DOCUMENT_READ_CURSOR_INVALID")
    payload, dot, signature = token.partition(".")
    if (not dot or not payload or len(signature) != 64 or not signature.isascii()
            or any(character not in "0123456789abcdef" for character in signature)):
        raise invalid_document_read(trace, "DOCUMENT_READ_CURSOR_INVALID")
    expected = hmac.digest(secret.encode(), context + b"." + payload.encode(), "sha256").hex()
    if not hmac.compare_digest(signature, expected):
        raise invalid_document_read(trace, "DOCUMENT_READ_CURSOR_INVALID")
    try:
        data = json.loads(base64.b64decode(payload, altchars=b"-_", validate=True))
    except (ValueError, UnicodeError, binascii.Error):
        raise invalid_document_read(trace, "DOCUMENT_READ_CURSOR_INVALID") from None
    if (not isinstance(data, dict) or set(data) != {"o"} or isinstance(data["o"], bool)
            or not isinstance(data["o"], int) or data["o"] < 0):
        raise invalid_document_read(trace, "DOCUMENT_READ_CURSOR_INVALID")
    return data["o"]


def prepare_body_text(body_text: str) -> tuple[list[Block], str]:
    if not body_text.strip():
        return [], NO_TEXT
    return [Block(body_text, None, None, None)], COMPLETE


def prepare_transcript(rows: Iterable[tuple[str, int, int]]) -> tuple[list[Block], str]:
    blocks = []
    for text, start_ms, end_ms in rows:
        if not text or not text.strip():
            continue
        blocks.append(Block(text, None, int(start_ms), int(end_ms)))
    if not blocks:
        return [], NO_TEXT
    return blocks, COMPLETE


def prepare_file_sections(mime: str, sections: Iterable[Section]) -> tuple[list[Block], str]:
    blocks = []
    textual = mime in TEXT_TYPES
    for section in sections:
        text = section.text
        if not text or not text.strip():
            continue
        # PDF/Office 每页来自转换解析，去掉页面首尾换行；纯文本保留原始空白。
        block_text = text if textual else text.strip("\r\n")
        if not block_text.strip():
            continue
        blocks.append(Block(block_text, section.page, section.start, section.end))
    if not blocks:
        return [], NO_TEXT
    return blocks, COMPLETE if textual else PARTIAL


def assemble_blocks(blocks: list[Block]) -> tuple[str, list[tuple[int, int, Block]]]:
    if not blocks:
        return "", []
    spans = []
    position = 0
    for index, block in enumerate(blocks):
        if index:
            position += 1
        start = position
        position += len(block.text)
        spans.append((start, position, block))
    return "\n".join(block.text for block in blocks), spans


def _block_for_index(spans: list[tuple[int, int, Block]], index: int, *, prefer_next: bool) -> Block:
    for position, (start, end, block) in enumerate(spans):
        if start <= index < end:
            return block
        if index < start:
            if prefer_next:
                return block
            return spans[max(0, position - 1)][2]
    return spans[-1][2]


def build_locator(
    offset: int, end: int, spans: list[tuple[int, int, Block]], *,
    item_id: UUID, version_id: UUID, mount_path: str = "",
) -> dict:
    if not spans:
        path = mount_path + citation_path(item_id, version_id)
        return {"offset": 0, "length": 0, "endOffset": 0, "page": None, "endPage": None,
                "startMs": None, "endMs": None, "path": path}
    start_block = _block_for_index(spans, offset, prefer_next=True)
    end_block = _block_for_index(spans, max(offset, end - 1), prefer_next=False)
    page = start_block.page
    start_ms = start_block.start_ms
    path = mount_path + citation_path(item_id, version_id, page_no=page, start_ms=start_ms)
    return {
        "offset": offset,
        "length": end - offset,
        "endOffset": end,
        "page": page,
        "endPage": end_block.page,
        "startMs": start_ms,
        "endMs": end_block.end_ms,
        "path": path,
    }


def load_blob_sections(
    storage: ObjectStore | None, *, bucket: str | None, key: str | None, size: int | None,
    sha256: str | None, mime: str | None,
) -> tuple[list[Section] | None, bool]:
    if storage is None or mime is None or bucket is None or key is None or size is None or sha256 is None:
        return None, True
    if size > MAX_INDEX_BYTES:
        return None, True
    try:
        with TemporaryDirectory(prefix="kb-document-read-") as temporary:
            directory = Path(temporary).resolve()
            path = directory / ("source" + EXTENSIONS.get(mime, ".txt"))
            with storage.open(bucket, key) as stream, path.open("w+b") as output:
                validate_bytes(stream, output, size, sha256, mime)
            return list(extract_file_sections(path, mime, directory)), False
    except (StorageError, InvalidUpload, RetryableTaskError, UnicodeError, OSError, ValueError):
        return None, True


def read_document(
    access, item_id: UUID, version_id: UUID, *, cursor: str | None = None,
    limit: int = DOCUMENT_READ_DEFAULT_LIMIT, signing_secret: str,
    client_id: str, client_module: str, client_path: str,
    mount_path: str = "", storage: ObjectStore | None = None,
    recheck: Callable[[], None] | None = None,
) -> dict:
    trace = access.trace_id
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= DOCUMENT_READ_MAX_LIMIT:
        raise invalid_document_read(trace, "DOCUMENT_READ_LIMIT_INVALID")
    if access.local_source_identity:
        require_module(access.connection, access.user_id, "preview", trace)
    decision = access.read(item_id, "AGENT_READ", version_id)
    if decision.version_id != version_id:
        raise access.denied("DOCUMENT_READ_VERSION_UNAVAILABLE")
    row = access.connection.execute(
        """SELECT v.body_text,v.blob_id,b.bucket,b.object_key,b.size_bytes,
                  coalesce(to_jsonb(v)->>'upload_content_type',b.content_type),b.sha256
           FROM kb_version v LEFT JOIN kb_blob b ON b.id=v.blob_id
           WHERE v.id=%s AND v.item_id=%s""", (version_id, item_id),
    ).fetchone()
    if row is None:
        raise access.denied("DOCUMENT_READ_VERSION_UNAVAILABLE")
    body_text, blob_id, bucket, object_key, size_bytes, content_type, sha256 = row
    transcript_rows = access.connection.execute(
        """SELECT body_text,start_ms,end_ms FROM kb_transcript_segment
           WHERE version_id=%s ORDER BY segment_no""", (version_id,),
    ).fetchall()
    if transcript_rows:
        rule = "transcript-v1"
    elif body_text is not None:
        rule = "body-text-v1"
    elif blob_id is not None:
        if content_type in TEXT_TYPES:
            rule = "text-file-v1"
        elif content_type == "application/pdf":
            rule = "pdf-text-v1"
        elif content_type in OFFICE_ENTRIES:
            rule = "office-pdf-text-v1"
        else:
            rule = "unsupported-v1"
    else:
        rule = "empty-v1"
    context = read_cursor_context(
        corp_id=access.corp_id, user_id=access.user_id, client_id=client_id,
        client_module=client_module, client_path=client_path, item_id=item_id,
        version_id=version_id, parse_rule=rule,
    )
    offset = 0 if cursor is None else decode_read_cursor(cursor, context, signing_secret, trace)

    blocks: list[Block] = []
    completeness = UNKNOWN
    if transcript_rows:
        blocks, completeness = prepare_transcript(transcript_rows)
    elif body_text is not None:
        blocks, completeness = prepare_body_text(body_text)
    elif blob_id is not None and rule in {"text-file-v1", "pdf-text-v1", "office-pdf-text-v1"}:
        sections, failed = load_blob_sections(
            storage, bucket=bucket, key=object_key, size=size_bytes, sha256=sha256, mime=content_type,
        )
        if failed:
            blocks, completeness = [], UNKNOWN
        else:
            blocks, completeness = prepare_file_sections(content_type, sections)
    elif blob_id is not None:
        blocks, completeness = [], UNKNOWN
    else:
        blocks, completeness = [], UNKNOWN

    text, spans = assemble_blocks(blocks)
    if offset > len(text):
        raise invalid_document_read(trace, "DOCUMENT_READ_CURSOR_INVALID")
    if offset < len(text):
        chunk = text[offset:offset + limit]
        end = offset + len(chunk)
        next_cursor = encode_read_cursor(end, context, signing_secret) if end < len(text) else None
        locator = build_locator(offset, end, spans, item_id=item_id, version_id=version_id, mount_path=mount_path)
    else:
        chunk = ""
        end = offset
        next_cursor = None
        locator = build_locator(0, 0, [], item_id=item_id, version_id=version_id, mount_path=mount_path)
    if recheck is not None:
        recheck()
    return {
        "text": chunk,
        "locator": locator,
        "nextCursor": next_cursor,
        "endOfReadableText": next_cursor is None,
        "completeness": completeness,
    }
