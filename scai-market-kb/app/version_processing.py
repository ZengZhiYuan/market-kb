"""批量汇总版本正文检索处理状态，供有预览权限的版本展示。"""

from __future__ import annotations

from uuid import UUID

from psycopg import Connection

from app.upload_validation import INDEXABLE_BLOBS, MAX_INDEX_BYTES

TITLE_EVENT_TYPES = frozenset({"ITEM_VERSION_STORED", "ITEM_VERSION_RELEASED"})
CONTENT_EVENT_TYPE = "INDEX_DOCUMENT_CONTENT"
IN_PROGRESS_STATES = frozenset({"QUEUED", "RUNNING"})
UNSUPPORTED_CODES = frozenset({"SEARCH_FILE_TOO_LARGE", "SEARCH_TEXT_TOO_LARGE"})
PUBLIC_FAILURE_REASONS = {
    "SEARCH_FILE_TOO_LARGE": "文件超过正文索引大小上限",
    "SEARCH_TEXT_TOO_LARGE": "正文超过索引长度上限",
    "SEARCH_TEXT_INVALID_ENCODING": "正文编码无法解析",
    "SEARCH_PDFTEXT_FAILED": "PDF 正文解析失败",
    "SEARCH_PDFTEXT_NOT_CONFIGURED": "PDF 解析器未配置",
    "SEARCH_PDFTEXT_NOT_FOUND": "PDF 解析器不可用",
    "SEARCH_PDFTEXT_TIMEOUT": "PDF 解析超时",
    "SEARCH_CONVERTED_PDF_INVALID": "Office 转换结果无效",
    "SEARCH_EXTRACT_OUTPUT_INVALID": "PDF 文本抽取结果无效",
    "PREVIEW_CONVERTER_NOT_CONFIGURED": "Office 转换器未配置",
    "PREVIEW_CONVERTER_NOT_FOUND": "Office 转换器不可用",
    "PREVIEW_CONVERSION_TIMEOUT": "Office 转换超时",
    "SEARCH_OSS_NOT_CONFIGURED": "对象存储未配置",
}
DEFAULT_FAILURE_REASON = "正文处理失败"


def _state(state: str, reason: str | None, trace_id: str | None, chunk_count: int) -> dict:
    return {"state": state, "reason": reason, "traceId": trace_id, "chunkCount": chunk_count}


def content_states(connection: Connection, version_ids: list[UUID]) -> dict[UUID, dict]:
    """以固定次数的集合查询返回每个版本可公开的正文检索状态。"""
    ids = list(dict.fromkeys(
        item if isinstance(item, UUID) else UUID(str(item)) for item in version_ids
    ))
    if not ids:
        return {}
    meta_rows = connection.execute(
        """SELECT v.id,
                  v.body_text IS NOT NULL,
                  EXISTS (SELECT 1 FROM kb_transcript_segment t WHERE t.version_id = v.id),
                  b.id IS NOT NULL,
                  b.size_bytes,
                  COALESCE(v.upload_content_type, b.content_type)
           FROM kb_version v LEFT JOIN kb_blob b ON b.id = v.blob_id
           WHERE v.id = ANY(%s::uuid[])""",
        (ids,),
    ).fetchall()
    meta = {row[0]: row[1:] for row in meta_rows}
    chunk_rows = connection.execute(
        """SELECT version_id, count(*) FROM kb_search_chunk
           WHERE version_id = ANY(%s::uuid[]) GROUP BY version_id""",
        (ids,),
    ).fetchall()
    chunks = {row[0]: int(row[1]) for row in chunk_rows}
    keys = []
    for version_id in ids:
        keys.extend((
            f"search-content:{version_id}", f"version:{version_id}", f"release-version:{version_id}",
        ))
    event_rows = connection.execute(
        """SELECT dedupe_key, event_type, state, error_code, trace_id
           FROM outbox_event WHERE dedupe_key = ANY(%s::text[])
           ORDER BY created_at, id""",
        (keys,),
    ).fetchall()
    events = {
        dedupe: {"eventType": event_type, "state": state, "errorCode": error_code, "traceId": trace_id}
        for dedupe, event_type, state, error_code, trace_id in event_rows
    }
    result = {}
    for version_id in ids:
        has_body, has_transcript, has_blob, blob_size, mime = meta.get(
            version_id, (False, False, False, None, None),
        )
        chunk_count = chunks.get(version_id, 0)
        content_event = events.get(f"search-content:{version_id}")
        if content_event is not None and content_event["eventType"] != CONTENT_EVENT_TYPE:
            content_event = None
        title_events = [
            events[key] for key in (f"version:{version_id}", f"release-version:{version_id}")
            if key in events and events[key]["eventType"] in TITLE_EVENT_TYPES
        ]
        content_state = content_event["state"] if content_event else None
        title_in_progress = [event for event in title_events if event["state"] in IN_PROGRESS_STATES]
        # 1. 正文任务等待/执行中，或正文任务尚未创建且标题任务执行中。
        if content_state in IN_PROGRESS_STATES or (content_event is None and title_in_progress):
            trace_id = content_event["traceId"] if content_event else title_in_progress[0]["traceId"]
            result[version_id] = _state("PENDING", "正文正在处理", trace_id, chunk_count)
            continue
        # 2. 明确不支持的格式、超过索引上限，或明确的超限/不支持错误。
        supported_mime = mime in INDEXABLE_BLOBS
        format_unsupported = has_blob and not has_body and not has_transcript and not supported_mime
        oversized = (
            has_blob and not has_body and not has_transcript
            and blob_size is not None and blob_size > MAX_INDEX_BYTES
        )
        unsupported_error = (
            content_state == "FAILED" and (content_event or {}).get("errorCode") in UNSUPPORTED_CODES
        )
        if (format_unsupported or oversized) and chunk_count == 0:
            trace_id = content_event["traceId"] if content_event else None
            result[version_id] = _state(
                "UNSUPPORTED", "此版本暂不支持正文检索", trace_id, chunk_count,
            )
            continue
        if unsupported_error:
            code = content_event.get("errorCode")
            reason = PUBLIC_FAILURE_REASONS.get(code, "此版本暂不支持正文检索")
            result[version_id] = _state(
                "UNSUPPORTED", reason, content_event.get("traceId"), chunk_count,
            )
            continue
        # 3. 正文事件失败，或无正文事件且标题事件失败。
        if content_state == "FAILED":
            event = content_event
        elif content_event is None and any(event["state"] == "FAILED" for event in title_events):
            event = next(event for event in title_events if event["state"] == "FAILED")
        else:
            event = None
        if event is not None:
            code = event.get("errorCode")
            reason = PUBLIC_FAILURE_REASONS.get(code, DEFAULT_FAILURE_REASON)
            result[version_id] = _state("FAILED", reason, event.get("traceId"), chunk_count)
            continue
        # 4. 处理完成并有文本块，或历史可核实确有文本块。
        if chunk_count > 0:
            result[version_id] = _state("READY", None, None, chunk_count)
            continue
        # 5. 正文事件完成且确认适用但零文本块。
        if content_state == "COMPLETED":
            result[version_id] = _state(
                "NO_TEXT", "未提取到可检索文字", content_event.get("traceId") if content_event else None,
                chunk_count,
            )
            continue
        # 6. 其余证据不足。
        result[version_id] = _state("UNKNOWN", "暂无处理记录", None, chunk_count)
    return result
