"""Extract filename fields from an employee-selected file without creating a stored upload."""

import http.client
import json
import logging
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
from urllib.parse import urlsplit
from uuid import UUID, uuid4
from zipfile import ZipFile

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from app.catalog import CatalogRoute, result
from app.file_gateway import original
from app.item_access import ItemAccess
from app.local_auth import lock_local_web_actor
from app.module_access import require_module
from app.naming_rules import (
    FieldRules, NamingValues, Revision, draft_rule, invalid, original_name, require_manager, validate_values,
)
from app.outbox import RetryableTaskError
from app.preview_worker import EXTENSIONS
from app.search_index import INDEXABLE_BLOBS, MAX_INDEX_BYTES, extract_file_sections
from app.upload_validation import OFFICE_ENTRIES, InvalidUpload, content_type_for_filename, matches_format
from app.uploads import require_store, storage_api
from app.web_auth import AuthError, auth_connection


LOGGER = logging.getLogger(__name__)
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_METADATA_BYTES = 512 * 1024
MAX_CONTENT_CHARS = 120_000
MAX_RESPONSE_BYTES = 128 * 1024
EXTRACTION_SLOTS = BoundedSemaphore(2)


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pattern: str
    defaults: NamingValues | None = None
    fieldRules: FieldRules | None = None


class Metadata(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fileName: str = Field(min_length=1, max_length=255)
    draftRule: Draft | None = None
    revision: Revision | None = None


class AgentResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    values: NamingValues


class LibrarySample(BaseModel):
    model_config = ConfigDict(extra="forbid")
    itemId: UUID
    versionId: UUID
    pattern: str = Field(max_length=160)
    revision: Revision


def failure(status, code, trace, message, **details):
    return AuthError(status, code, code, trace, public_message=message, **details)


def decimal_header(request, name, trace):
    raw = request.headers.getlist(name)
    if len(raw) != 1 or not raw[0].isascii() or not raw[0].isdecimal() or len(raw[0]) > 12:
        raise invalid("NAMING_EXTRACTION_LENGTH_INVALID", trace, "命名提取请求的长度标记无效。")
    return int(raw[0])


async def read_file_request(request, trace):
    if request.headers.get("Content-Type") != "application/octet-stream":
        raise failure(415, "NAMING_EXTRACTION_CONTENT_TYPE", trace, "请使用二进制文件流提交命名提取请求。")
    prefix = decimal_header(request, "X-Naming-Metadata-Length", trace)
    if not 0 < prefix <= MAX_METADATA_BYTES:
        raise invalid("NAMING_EXTRACTION_METADATA_SIZE", trace, "命名规则参数过长或为空。")
    limit = prefix + MAX_FILE_BYTES
    total = decimal_header(request, "Content-Length", trace) if "Content-Length" in request.headers else None
    if total is not None and total > limit:
        raise failure(413, "NAMING_EXTRACTION_FILE_TOO_LARGE", trace, "命名提取最多支持 16 MiB 的文件。")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise failure(413, "NAMING_EXTRACTION_FILE_TOO_LARGE", trace, "命名提取最多支持 16 MiB 的文件。")
        body.extend(chunk)
    if len(body) <= prefix or (total is not None and total != len(body)):
        raise invalid("NAMING_EXTRACTION_BODY_INCOMPLETE", trace, "文件为空或请求内容不完整。")
    try:
        metadata = Metadata.model_validate_json(bytes(body[:prefix]))
    except ValidationError:
        raise invalid("NAMING_EXTRACTION_METADATA_INVALID", trace, "文件名或命名规则参数无效。") from None
    return metadata, memoryview(body)[prefix:]


def document_text(file_name, data, trace, mime=None):
    mime = mime or content_type_for_filename(original_name(file_name, trace))
    if mime not in INDEXABLE_BLOBS:
        raise failure(415, "NAMING_EXTRACTION_FORMAT_UNSUPPORTED", trace, "请选择 PDF、Office Open XML 或 UTF-8 文本文件。")
    with TemporaryDirectory(prefix="kb-naming-") as temp:
        directory = Path(temp).resolve()
        path = directory / ("source" + EXTENSIONS.get(mime, ".txt"))
        path.write_bytes(data)
        with path.open("rb") as file:
            if not matches_format(file, mime, len(data)):
                raise invalid("NAMING_EXTRACTION_FORMAT_INVALID", trace, "文件内容与扩展名不符或编码不受支持。")
            if mime in OFFICE_ENTRIES:
                with ZipFile(file) as archive:
                    if sum(entry.file_size for entry in archive.infolist()) > MAX_INDEX_BYTES:
                        raise failure(413, "NAMING_EXTRACTION_ARCHIVE_TOO_LARGE", trace, "Office 文件解压后超过 64 MiB。")
        parts = []
        length = 0
        try:
            for section in extract_file_sections(path, mime, directory):
                length += len(section.text) + bool(parts)
                if length > MAX_CONTENT_CHARS:
                    raise failure(413, "NAMING_EXTRACTION_TEXT_TOO_LONG", trace, "提取的正文超过 12 万字符，请选择较短的文档。")
                parts.append(section.text)
        except RetryableTaskError as exc:
            raise failure(503, exc.code, trace, "文档解析器不可用或超时，请联系管理员。") from None
        except (InvalidUpload, UnicodeError) as exc:
            code = exc.code if isinstance(exc, InvalidUpload) else "NAMING_EXTRACTION_TEXT_ENCODING"
            raise failure(422, code, trace, "无法解析文档正文，请检查文件内容和编码。") from None
    text = "\n".join(parts).strip()
    if not text:
        raise failure(422, "NAMING_EXTRACTION_TEXT_EMPTY", trace, "未读取到正文，请选择包含可提取文字的文件。")
    return text


def request_agent(text, fields, trace):
    address = os.environ.get("KB_NAMING_AGENT_URL", "").strip()
    if not address:
        raise failure(503, "NAMING_AGENT_NOT_CONFIGURED", trace, "尚未配置命名提取 Agent，请联系管理员。")
    try:
        url = urlsplit(address)
        if url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None or url.fragment:
            raise ValueError
        client = http.client.HTTPSConnection(url.hostname, url.port, timeout=45)
    except ValueError:
        raise failure(503, "NAMING_AGENT_CONFIG_INVALID", trace, "命名提取 Agent 配置无效，请联系管理员。") from None
    headers = {"Content-Type": "application/json", "X-Trace-Id": trace}
    if token := os.environ.get("KB_NAMING_AGENT_TOKEN"):
        headers["Authorization"] = "Bearer " + token
    payload = {"text": text, "fields": [{"name": name, "description": spec["description"], "required": spec["required"]}
                                        for name, spec in fields.items()]}
    try:
        client.request("POST", (url.path or "/") + ("?" + url.query if url.query else ""),
                       body=json.dumps(payload, ensure_ascii=False).encode(), headers=headers)
        response = client.getresponse()
        if response.status != 200:
            raise failure(502, "NAMING_AGENT_REQUEST_REJECTED", trace, "命名提取 Agent 未能处理本次请求。",
                          upstream_status=response.status)
        data = response.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            raise failure(502, "NAMING_AGENT_RESPONSE_TOO_LARGE", trace, "命名提取 Agent 返回的数据超过上限。")
    except (ValueError, http.client.InvalidURL):
        raise failure(503, "NAMING_AGENT_CONFIG_INVALID", trace, "命名提取 Agent 配置无效，请联系管理员。") from None
    except (http.client.HTTPException, OSError):
        raise failure(502, "NAMING_AGENT_CONNECTION_FAILED", trace, "无法连接命名提取 Agent，请稍后重试。") from None
    finally:
        client.close()
    try:
        values = AgentResult.model_validate_json(data).values
        validate_values(values, fields, trace)
    except (ValidationError, AuthError):
        raise failure(502, "NAMING_AGENT_RESPONSE_INVALID", trace, "命名提取 Agent 返回了无效的字段或字段值。") from None
    return {"values": values, "missing": [name for name in fields if name not in values]}


def sample_content(db, storage, version, trace):
    blob = original(db, version)
    if blob is None:
        data, mime = db.execute(
            """SELECT substring(convert_to(coalesce(body_text, source_payload::text), 'UTF8') FROM 1 FOR %s),
                      CASE WHEN body_text IS NOT NULL THEN 'text/plain' ELSE 'application/json' END
               FROM kb_version WHERE id=%s""", (MAX_FILE_BYTES + 1, version),
        ).fetchone()
        if data is None:
            raise failure(404, "FILE_CONTENT_MISSING", trace, "此版本没有可读取的文件内容。")
        size = len(data)
    else:
        size, mime = blob.size, blob.mime
    if size > MAX_FILE_BYTES:
        raise failure(413, "NAMING_EXTRACTION_FILE_TOO_LARGE", trace, "命名提取最多支持 16 MiB 的文件。")
    if blob is not None:
        data = bytearray()
        with storage_api(trace), require_store(storage, trace).open(blob.bucket, blob.key) as chunks:
            for chunk in chunks:
                if len(data) + len(chunk) > size:
                    raise failure(503, "FILE_STREAM_LENGTH_MISMATCH", trace, "原文件长度异常。")
                data.extend(chunk)
        if len(data) != size:
            raise failure(503, "FILE_STREAM_LENGTH_MISMATCH", trace, "原文件长度异常。")
    return data, mime


def sample_rule(access, space, sample):
    rule = draft_rule(access, space, pattern=sample.pattern, revision=sample.revision)
    require_module(access.connection, access.user_id, "browse", access.trace_id)
    require_module(access.connection, access.user_id, "preview", access.trace_id)
    item = access.item(sample.itemId)
    if item.space_id != space or item.kind != "DOCUMENT":
        raise access.denied("NAMING_SAMPLE_NOT_FOUND")
    access.read(item.id, "AGENT_READ", sample.versionId)
    return rule


def register_naming_extraction(app, database_url, storage):
    router = APIRouter(route_class=CatalogRoute)

    @contextmanager
    def authorized(request, trace):
        with auth_connection(database_url, trace, failure_reason="NAMING_EXTRACTION_DATABASE_ERROR") as db, db.transaction():
            actor = lock_local_web_actor(db, request, trace)
            yield ItemAccess(db, None, actor.user_id, trace)

    def check_manager(request, space, trace):
        with authorized(request, trace) as access:
            require_manager(access, space)

    def extract(rule, space, file_name, data, trace, mime=None):
        fields = {key: spec for key, spec in rule["fieldRules"].items() if spec["mode"] == "agent"}
        if not fields:
            raise invalid("NAMING_EXTRACTION_NO_FIELDS", trace, "此规则未配置由 Agent 提取的字段。")
        LOGGER.info("naming_extract_parsing trace_id=%s space_id=%s size=%d fields=%d", trace, space, len(data), len(fields))
        content = document_text(file_name, data, trace, mime)
        LOGGER.info("naming_extract_request trace_id=%s space_id=%s chars=%d", trace, space, len(content))
        extracted = request_agent(content, fields, trace)
        LOGGER.info("naming_extract_complete trace_id=%s space_id=%s found=%d missing=%d",
                    trace, space, len(extracted["values"]), len(extracted["missing"]))
        return result(trace, extracted)

    def extract_uploaded(request, space, metadata, data, trace):
        draft = metadata.draftRule
        with authorized(request, trace) as access:
            rule = draft_rule(access, space, pattern=draft.pattern if draft else None, defaults=draft.defaults if draft else None,
                              field_rules=draft.fieldRules if draft else None, revision=metadata.revision)
        return extract(rule, space, metadata.fileName, data, trace)

    @router.post("/api/v1/spaces/{space_id}/naming-rule/extract-sample")
    def extract_library_sample(space_id: UUID, sample: LibrarySample, request: Request):
        trace = uuid4().hex
        if not EXTRACTION_SLOTS.acquire(blocking=False):
            raise failure(429, "NAMING_EXTRACTION_BUSY", trace, "命名提取正在处理其他文档，请稍后重试。")
        try:
            with authorized(request, trace) as access:
                rule = sample_rule(access, space_id, sample)
                db = access.connection
                LOGGER.info("naming_sample_read trace_id=%s space_id=%s item_id=%s version_id=%s",
                            trace, space_id, sample.itemId, sample.versionId)
                data, mime = sample_content(db, storage, sample.versionId, trace)
            return extract(rule, space_id, None, data, trace, mime.split(";")[0].strip())
        finally:
            EXTRACTION_SLOTS.release()

    @router.post("/api/v1/spaces/{space_id}/naming-rule/extract")
    async def extract_fields(space_id: UUID, request: Request):
        trace = uuid4().hex
        await run_in_threadpool(check_manager, request, space_id, trace)
        if not EXTRACTION_SLOTS.acquire(blocking=False):
            raise failure(429, "NAMING_EXTRACTION_BUSY", trace, "命名提取正在处理其他文档，请稍后重试。")
        try:
            metadata, data = await read_file_request(request, trace)
            return await run_in_threadpool(extract_uploaded, request, space_id, metadata, data, trace)
        finally:
            EXTRACTION_SLOTS.release()

    app.include_router(router)
