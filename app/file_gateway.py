import re
import logging
from contextlib import ExitStack, contextmanager
from typing import NamedTuple
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.concurrency import iterate_in_threadpool

from app.catalog import CatalogRoute, result
from app.dingtalk import DingTalkClient
from app.item_access import ItemAccess
from app.object_storage import ObjectStore, StorageError
from app.outbox import enqueue
from app.upload_validation import OFFICE_ENTRIES
from app.uploads import require_store, storage_api
from app.web_auth import PRIVATE_HEADERS, SESSION_COOKIE, auth_connection, read_web_session, require_oauth

LOGGER = logging.getLogger(__name__)
INLINE = {"application/pdf", "text/plain", "text/markdown", "text/csv", "application/json", "image/png", "image/jpeg", "image/gif", "image/webp",
          "audio/wav", "audio/mpeg", "video/webm", "audio/webm"}
CONVERSIONS = {**{mime: "application/pdf" for mime in OFFICE_ENTRIES}, "video/mp4": "video/mp4",
               "audio/mp4": "audio/mpeg", "audio/amr": "audio/mpeg"}
PREVIEW_CONVERT = "PREVIEW_CONVERT"
RANGE = re.compile(r"bytes=([0-9]{0,18})-([0-9]{0,18})")


class Blob(NamedTuple):
    bucket: str
    key: str
    size: int
    mime: str
    sha256: str


def byte_interval(header: str, size: int) -> tuple[int, int] | None:
    match = RANGE.fullmatch(header)
    if match is None or size == 0 or not any(match.groups()):
        return None
    left, right = match.groups()
    if not left:
        count = int(right)
        return (max(0, size - count), size - 1) if count > 0 else None
    start = int(left)
    end = min(size - 1, int(right)) if right else size - 1
    return (start, end) if start <= end else None


def original(connection, version: UUID) -> Blob | None:
    row = connection.execute(
        """SELECT b.bucket,b.object_key,b.size_bytes,b.content_type,b.sha256 FROM public.kb_version v
           JOIN public.kb_blob b ON b.id=v.blob_id WHERE v.id=%s""", (version,),
    ).fetchone()
    return Blob(*row) if row else None


def text_export(connection, version: UUID) -> tuple[bytes, str] | None:
    body, payload = connection.execute(
        "SELECT body_text,source_payload::text FROM public.kb_version WHERE id=%s", (version,),
    ).fetchone()
    if body is not None:
        return body.encode(), "text/plain; charset=utf-8"
    if payload is not None:
        return payload.encode(), "application/json"
    transcript, = connection.execute(
        """SELECT jsonb_agg(jsonb_build_object('startMs',start_ms,'endMs',end_ms,'text',body_text)
           ORDER BY segment_no)::text FROM public.kb_transcript_segment WHERE version_id=%s""", (version,),
    ).fetchone()
    return (transcript.encode(), "application/json") if transcript is not None else None


def file_response(request: Request, trace: str, title: str, *, blob: Blob | None = None,
                  export: tuple[bytes, str] | None = None, storage: ObjectStore | None = None, inline: bool = False):
    size, mime = (blob.size, blob.mime) if blob else (len(export[0]), export[1])
    disposition = "inline" if inline else "attachment"
    headers = {**PRIVATE_HEADERS, "Accept-Ranges": "bytes", "X-Content-Type-Options": "nosniff", "X-Trace-Id": trace,
               "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(title, safe='')}"}
    if inline:
        headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
    requested = request.headers.get("range")
    etag = f'"{blob.sha256}"' if blob else None
    if etag:
        headers["ETag"] = etag
    if request.headers.get("if-range") is not None and request.headers["if-range"] != etag:
        requested = None
    interval = byte_interval(requested, size) if requested is not None else None
    if requested is not None and interval is None:
        return JSONResponse(
            {"error": {"code": "FILE_RANGE_INVALID", "message": "请求的字节范围不可用。"}, "traceId": trace},
            status_code=416, headers={**PRIVATE_HEADERS, "Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
        )
    status = 206 if interval else 200
    start, end = interval or (0, size - 1)
    length = end - start + 1
    headers["Content-Length"] = str(length)
    if interval:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    if request.method == "HEAD":
        return Response(status_code=status, headers=headers, media_type=mime)
    if blob is None:
        return Response(export[0][start:end + 1], status_code=status, headers=headers, media_type=mime)
    store = require_store(storage, trace)
    stack = ExitStack()
    with storage_api(trace):
        chunks = stack.enter_context(store.open(blob.bucket, blob.key, byte_range=f"bytes={start}-{end}" if interval else None))

    async def stream():
        sent = 0
        try:
            async for chunk in iterate_in_threadpool(chunks):
                sent += len(chunk)
                if sent > length:
                    raise StorageError("FILE_STREAM_LENGTH_MISMATCH")
                yield chunk
            if sent != length:
                raise StorageError("FILE_STREAM_LENGTH_MISMATCH")
        except StorageError as error:
            LOGGER.error("file_stream_failed trace_id=%s reason=%s", trace, error.code)
            raise
        finally:
            stack.close()

    return StreamingResponse(stream(), status_code=status, headers=headers, media_type=mime, background=BackgroundTask(stack.close))


def register_file_gateway(app: FastAPI, database_url: str, oauth: DingTalkClient | None, storage: ObjectStore | None):
    router = APIRouter(route_class=CatalogRoute)
    base = "/api/v1/items/{item_id}/versions/{version_id}"

    @contextmanager
    def authorized(request, trace, item_id, version_id, action, *, write=False):
        config = require_oauth(oauth, trace).config
        with auth_connection(database_url, trace, failure_reason="FILE_GATEWAY_DATABASE_ERROR") as connection:
            with connection.transaction():
                if not write:
                    connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                actor = read_web_session(connection, config, request.cookies.get(SESSION_COOKIE), trace)
                access = ItemAccess(connection, config.corp_id, actor.user_id, trace)
                access.read(item_id, action, version_id)
                yield access

    @router.api_route(base + "/download", methods=["GET", "HEAD"])
    def download(request: Request, item_id: UUID, version_id: UUID):
        trace = uuid4().hex
        with authorized(request, trace, item_id, version_id, "DOWNLOAD") as access:
            blob = original(access.connection, version_id)
            export = None if blob else text_export(access.connection, version_id)
            if blob is None and export is None:
                raise access.denied("FILE_CONTENT_MISSING")
            title, = access.connection.execute("SELECT title FROM public.kb_item WHERE id=%s", (item_id,)).fetchone()
        return file_response(request, trace, title, blob=blob, export=export, storage=storage)

    @router.get(base + "/preview")
    def preview(request: Request, item_id: UUID, version_id: UUID):
        trace = uuid4().hex
        with authorized(request, trace, item_id, version_id, "PREVIEW", write=True) as access:
            connection = access.connection
            blob = original(connection, version_id)
            if blob is None:
                export = text_export(connection, version_id)
                if export is None:
                    return result(trace, {"state": "UNSUPPORTED", "errorCode": "PREVIEW_CONTENT_UNSUPPORTED"})
                preview_id, state, code, mime = version_id, "READY", None, export[1]
            elif blob.mime in INLINE:
                preview_id, state, code, mime = version_id, "READY", None, blob.mime
            elif blob.mime in CONVERSIONS:
                mime = CONVERSIONS[blob.mime]
                connection.execute("INSERT INTO public.kb_preview (version_id,format,part_no) VALUES (%s,%s,0) ON CONFLICT DO NOTHING",
                                   (version_id, mime))
                preview_id, state, code = connection.execute(
                    "SELECT id,state,error_code FROM public.kb_preview WHERE version_id=%s AND format=%s AND part_no=0",
                    (version_id, mime),
                ).fetchone()
                if state == "PENDING":
                    event = enqueue(connection, event_type=PREVIEW_CONVERT, aggregate_id=preview_id,
                                    dedupe_key=f"preview:{preview_id}", trace_id=trace, payload={"versionId": str(version_id)})
                    failure = connection.execute("SELECT error_code FROM public.outbox_event WHERE id=%s AND state='FAILED'", (event,)).fetchone()
                    if failure is not None:
                        state, code = "FAILED", failure[0]
            else:
                return result(trace, {"state": "UNSUPPORTED", "errorCode": "PREVIEW_FORMAT_UNSUPPORTED"})
            data = {"state": state, "contentType": mime, "errorCode": code}
            if state == "READY":
                data["path"] = f"/api/v1/items/{item_id}/versions/{version_id}/preview-assets/{preview_id}"
            return result(trace, data, status_code=202 if state == "PENDING" else 200)

    @router.api_route(base + "/preview-assets/{preview_id}", methods=["GET", "HEAD"])
    def preview_asset(request: Request, item_id: UUID, version_id: UUID, preview_id: UUID):
        trace = uuid4().hex
        with authorized(request, trace, item_id, version_id, "PREVIEW") as access:
            connection = access.connection
            export = None
            if preview_id == version_id:
                blob = original(connection, version_id)
                if blob is None:
                    export = text_export(connection, version_id)
                elif blob.mime not in INLINE:
                    raise access.denied("PREVIEW_ASSET_NOT_FOUND")
            else:
                row = connection.execute(
                    """SELECT b.bucket,b.object_key,b.size_bytes,b.content_type,b.sha256 FROM public.kb_preview p
                       JOIN public.kb_blob b ON b.id=p.blob_id WHERE p.id=%s AND p.version_id=%s AND p.state='READY'""",
                    (preview_id, version_id),
                ).fetchone()
                blob = Blob(*row) if row else None
                if blob is not None and blob.mime not in INLINE | {"video/mp4"}:
                    raise access.denied("PREVIEW_ASSET_NOT_FOUND")
            if blob is None and export is None:
                raise access.denied("PREVIEW_ASSET_NOT_FOUND")
        return file_response(request, trace, "preview", blob=blob, export=export, storage=storage, inline=True)

    app.include_router(router)
