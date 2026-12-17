import base64
import binascii
import hmac
import json
import logging
from datetime import datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Path, Request
from pydantic import BaseModel, ConfigDict, Field

from app.catalog import CatalogRoute, ContentKind as SearchKind, page, result
from app.dingtalk import DingTalkClient
from app.item_access import ItemAccess
from app.item_tags import tag_matching_versions
from app.item_web_access import item_web_access
from app.module_access import effective_modules
from app.search_terms import terms
from app.space_access import list_accessible_spaces, personal_space
from app.upload_classification import tag_key
from app.web_auth import AuthError


LOGGER = logging.getLogger(__name__)
SearchPosition = tuple[int, datetime, UUID]


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    q: str = Field(min_length=1, max_length=128)
    spaces: list[UUID] = Field(default_factory=list, alias="spaceIds", max_length=100)
    include_personal: bool = Field(default=False, alias="includePersonal")
    kinds: list[SearchKind] = Field(default_factory=list, max_length=7)
    since: datetime | None = Field(default=None, alias="from")
    until: datetime | None = Field(default=None, alias="to")
    tag_ids: list[UUID] = Field(default_factory=list, alias="tagIds", max_length=50)
    tag_match: str = Field(default="ANY", alias="tagMatch")
    cursor: str | None = Field(default=None, max_length=250)
    limit: int = Field(default=20, ge=1, le=100)


def invalid_search(trace_id: str, reason: str) -> AuthError:
    return AuthError(400, "INVALID_ARGUMENT", reason, trace_id, public_message="检索词、筛选条件或游标无效。")


def cursor_context(spec: SearchRequest, query: str, access: ItemAccess, agent: bool, *, preview_enabled: bool = True) -> bytes:
    context = ["kb-search-v4", access.corp_id, str(access.user_id), agent, preview_enabled, query, tag_key(spec.q),
               sorted({str(key) for key in spec.spaces}), sorted(set(spec.kinds)),
               spec.since.isoformat() if spec.since else None, spec.until.isoformat() if spec.until else None,
               sorted({str(tag) for tag in spec.tag_ids}), spec.tag_match if spec.tag_ids else None]
    if spec.include_personal and not agent:
        context.append("include-personal")
    return json.dumps(context, ensure_ascii=True, separators=(",", ":")).encode()


def encode_cursor(position: SearchPosition, context: bytes, secret: str) -> str:
    rank, time, item = position
    payload = base64.urlsafe_b64encode(json.dumps([rank, time.isoformat(), str(item)], separators=(",", ":")).encode())
    signature = hmac.digest(secret.encode(), context + b"." + payload, "sha256").hex()
    return f"{payload.decode()}.{signature}"


def cursor_position(token: str, context: bytes, secret: str, trace: str) -> SearchPosition:
    payload, dot, signature = token.partition(".")
    expected = hmac.digest(secret.encode(), context + b"." + payload.encode(), "sha256").hex()
    if not dot or not signature.isascii() or not hmac.compare_digest(signature, expected):
        raise invalid_search(trace, "SEARCH_CURSOR_INVALID")
    try:
        rank, time, item = json.loads(base64.b64decode(payload, altchars=b"-_", validate=True))
        return int(rank), datetime.fromisoformat(time), UUID(item)
    except (TypeError, ValueError, binascii.Error):
        raise invalid_search(trace, "SEARCH_CURSOR_INVALID") from None


def matching_tag_versions(access: ItemAccess) -> str:
    if not access.local_source_identity:
        return "SELECT NULL::uuid WHERE false"
    return """SELECT vt.version_id FROM kb_tag t JOIN kb_version_tag vt ON vt.tag_id=t.id
              WHERE t.active AND t.space_id=ANY(%(spaces)s::uuid[]) AND strpos(t.name_key,%(tag)s)>0"""


def candidate_versions(access: ItemAccess, spaces: list[UUID], kinds: list[str], query: str, tag: str, *, agent: bool, preview_enabled: bool,
                       allowed_versions: set[UUID] | None = None):
    ids, include_body = [], []
    withheld: dict[str, int] = {}
    with access.connection.cursor(name="kb_search_candidates") as cursor:
        cursor.itersize = 128
        cursor.execute(
            f"""
            WITH matched AS (
                SELECT id FROM kb_version WHERE search_title_terms @@ to_tsquery('simple', %(query)s)
                UNION
                SELECT version_id FROM kb_search_chunk WHERE %(preview_enabled)s AND terms @@ to_tsquery('simple', %(query)s)
                UNION
                {matching_tag_versions(access)}
            )
            SELECT DISTINCT i.id FROM matched JOIN kb_version v ON matched.id=v.id
            JOIN kb_item i ON i.id=v.item_id
            WHERE i.state='ACTIVE' AND i.kind <> 'FOLDER' AND i.space_id=ANY(%(spaces)s::uuid[])
              AND v.released_at <= %(now)s
              AND (cardinality(%(kinds)s::text[]) = 0 OR i.kind=ANY(%(kinds)s::text[]))
            """, {"query": query, "spaces": spaces, "now": access.now, "kinds": kinds, "preview_enabled": preview_enabled, "tag": tag},
        )
        for (item,) in cursor:
            try:
                decision = access.read(item, "AGENT_READ" if agent else "VIEW")
            except AuthError as error:
                if error.status not in {403, 404, 503}:
                    raise
                if error.status == 503:
                    withheld[error.reason] = withheld.get(error.reason, 0) + 1
                continue
            if allowed_versions is not None and decision.version_id not in allowed_versions:
                continue
            ids.append(decision.version_id)
            include_body.append(preview_enabled and "PREVIEW" in decision.actions)
    if withheld:
        LOGGER.warning("search_candidates_unavailable trace_id=%s reasons=%s", access.trace_id, withheld)
    return ids, include_body


def rank_versions(access: ItemAccess, versions, include_body, query: str, spaces: list[UUID], spec: SearchRequest, position: SearchPosition | None):
    return access.connection.execute(
        f"""
        WITH query AS (SELECT to_tsquery('simple', %(terms)s) AS value), permitted AS MATERIALIZED (
            SELECT permitted.id, permitted.preview FROM unnest(%(versions)s::uuid[], %(body)s::boolean[]) permitted(id, preview)
        ), relevant AS (
            SELECT i.id AS item, v.id AS version, i.title, i.kind, i.space_id,
                   coalesce(v.content_at, v.created_at) AS content_time, v.derived_from_version_id,
                   i.source_object_id, i.message_source_object_id, i.meeting_id,
                   (1000000 * (2 * ts_rank_cd(v.search_title_terms, query.value) + coalesce(chunk.score, 0)))::bigint AS rank,
                   chunk.ordinal, chunk.text, chunk.page_no, chunk.start_ms, chunk.end_ms
            FROM permitted JOIN kb_version v ON permitted.id=v.id JOIN kb_item i ON v.item_id=i.id
            CROSS JOIN query
            LEFT JOIN LATERAL (
                SELECT c.ordinal, c.text, c.page_no, c.start_ms, c.end_ms, ts_rank_cd(c.terms, query.value) AS score
                FROM kb_search_chunk c
                WHERE permitted.preview AND c.version_id=v.id AND c.terms @@ query.value
                ORDER BY score DESC, c.ordinal ASC LIMIT 1
            ) chunk ON true
            WHERE (v.search_title_terms @@ query.value OR chunk.ordinal IS NOT NULL OR v.id IN ({matching_tag_versions(access)}))
              AND (%(since)s::timestamptz IS NULL OR coalesce(v.content_at, v.created_at) >= %(since)s)
              AND (%(until)s::timestamptz IS NULL OR coalesce(v.content_at, v.created_at) < %(until)s)
        )
        SELECT item,version,title,kind,space_id,content_time,derived_from_version_id,source_object_id,
               message_source_object_id,meeting_id,rank,ordinal,text,page_no,start_ms,end_ms
        FROM relevant WHERE (%(rank)s::bigint IS NULL OR (rank,content_time,item) < (%(rank)s,%(time)s,%(anchor)s))
        ORDER BY rank DESC, content_time DESC, item DESC LIMIT %(limit)s
        """,
        {"terms": query, "versions": versions, "body": include_body, "tag": tag_key(spec.q), "spaces": spaces, "since": spec.since, "until": spec.until,
         "rank": position[0] if position else None, "time": position[1] if position else None,
         "anchor": position[2] if position else None, "limit": spec.limit + 1},
    ).fetchall()


def source_location(access: ItemAccess, version: UUID, source: UUID | None, message: UUID | None, meeting: UUID | None):
    if source is None and message is None and meeting is None:
        return None, None
    row = access.connection.execute(
        """
        SELECT c.provider, m.source_object_id FROM kb_version v
        LEFT JOIN source_object s ON s.id=coalesce(%(source)s::uuid,%(message)s::uuid)
        LEFT JOIN kb_message m ON m.source_object_id=coalesce(%(message)s::uuid,%(source)s::uuid)
        LEFT JOIN kb_meeting k ON k.id=%(meeting)s::uuid
        LEFT JOIN source_connection c ON c.id=coalesce(s.connection_id,k.connection_id)
        WHERE v.id=%(version)s
        """, {"source": source, "message": message, "meeting": meeting, "version": version},
    ).fetchone()
    return row


def lineage_source(access: ItemAccess, derived: UUID):
    return access.connection.execute(
        """
        WITH RECURSIVE lineage AS (
            SELECT v.id,v.item_id,v.derived_from_version_id,0 AS depth FROM kb_version v WHERE v.id=%s
            UNION ALL
            SELECT v.id,v.item_id,v.derived_from_version_id,l.depth+1 FROM kb_version v
            JOIN lineage l ON v.id=l.derived_from_version_id WHERE l.depth < 64
        )
        SELECT l.id,i.source_object_id,i.message_source_object_id,i.meeting_id FROM lineage l JOIN kb_item i ON l.item_id=i.id
        WHERE i.source_object_id IS NOT NULL OR i.message_source_object_id IS NOT NULL OR i.meeting_id IS NOT NULL
        ORDER BY depth LIMIT 1
        """, (derived,),
    ).fetchone()


def citation_path(item: UUID, version: UUID, *, ordinal: int | None = None, page_no: int | None = None, start_ms: int | None = None) -> str:
    path = f"/kb/items/{item}?versionId={version}"
    if ordinal is not None:
        path += f"&ordinal={ordinal}"
    if page_no is not None:
        path += f"&page={page_no}"
    if start_ms is not None:
        path += f"&startMs={start_ms}"
    return path


def render_match(access: ItemAccess, row) -> dict:
    item, version, title, kind, space, time, derived, source, message, meeting, _, ordinal, text, page_no, start, end = row
    source_reference = lineage_source(access, derived) if derived is not None else None
    provider, message_id = source_location(access, *(source_reference or (version, source, message, meeting)))
    citation = {"path": citation_path(item, version, ordinal=ordinal, page_no=page_no, start_ms=start)}
    if text is not None:
        if ordinal is not None:
            citation["ordinal"] = ordinal
        for key, value in (("page", page_no), ("startMs", start), ("endMs", end)):
            if value is not None:
                citation[key] = value
        if message_id is not None:
            citation["messageId"] = str(message_id)
    return {"itemId": str(item), "versionId": str(version), "spaceId": str(space), "title": title,
            "kind": kind, "provider": provider, "contentAt": time.isoformat(), "snippet": text, "citation": citation}


def search(access: ItemAccess, spec: SearchRequest, signing_secret: str, *, agent: bool = False) -> dict:
    query = " & ".join(dict.fromkeys(terms(spec.q, query=True)))
    if (not query and not access.local_source_identity) or any(date is not None and date.utcoffset() is None for date in (spec.since, spec.until)):
        raise invalid_search(access.trace_id, "SEARCH_FILTER_INVALID")
    if spec.since is not None and spec.until is not None and spec.since >= spec.until:
        raise invalid_search(access.trace_id, "SEARCH_DATE_RANGE_INVALID")
    if spec.tag_match not in {"ANY", "ALL"}:
        raise invalid_search(access.trace_id, "SEARCH_TAG_MATCH_INVALID")
    modules = set(effective_modules(access.connection, access.user_id)) if access.local_source_identity else set()
    preview_enabled = not access.local_source_identity or "preview" in modules
    context = cursor_context(spec, query, access, agent, preview_enabled=preview_enabled)
    position = cursor_position(spec.cursor, context, signing_secret, access.trace_id) if spec.cursor else None
    accessible = {UUID(space["id"]) for space in list_accessible_spaces(access.connection, access.corp_id, access.user_id)}
    if not agent and "personal" in modules and (spec.spaces or spec.include_personal):
        owned = personal_space(access.connection, access.user_id)
        if owned is not None:
            accessible.add(UUID(owned["id"]))
    if spec.spaces:
        accessible.intersection_update(spec.spaces)
    if not accessible:
        return page([])
    spaces = list(accessible)
    allowed_versions = (
        tag_matching_versions(access.connection, spaces, spec.tag_ids, spec.tag_match) if spec.tag_ids else None
    )
    if allowed_versions is not None and not allowed_versions:
        return page([])
    versions, include_body = candidate_versions(
        access, spaces, spec.kinds, query, tag_key(spec.q), agent=agent, preview_enabled=preview_enabled,
        allowed_versions=allowed_versions,
    )
    if not versions:
        return page([])
    rows = rank_versions(access, versions, include_body, query, spaces, spec, position)
    selected = rows[:spec.limit]
    cursor = None
    if len(rows) > spec.limit:
        tail = selected[-1]
        cursor = encode_cursor((tail[10], tail[5], tail[0]), context, signing_secret)
    return page([render_match(access, row) for row in selected], cursor)


def excerpt(access: ItemAccess, item: UUID, version: UUID, ordinal: int, *, agent: bool = False) -> dict:
    access.read(item, "AGENT_READ" if agent else "PREVIEW", version)
    row = access.connection.execute("""SELECT text,page_no,start_ms,end_ms FROM kb_search_chunk
                                      WHERE version_id=%s AND ordinal=%s""", (version, ordinal)).fetchone()
    if row is None:
        raise access.denied("SEARCH_EXCERPT_UNAVAILABLE")
    text, page_no, start, end = row
    return {"itemId": str(item), "versionId": str(version), "text": text, "ordinal": ordinal, "page": page_no,
            "startMs": start, "endMs": end, "path": citation_path(item, version, ordinal=ordinal, page_no=page_no, start_ms=start)}


def register_search(app: FastAPI, database_url: str, oauth: DingTalkClient | None) -> None:
    router = APIRouter(route_class=CatalogRoute)

    @router.post("/api/v1/search")
    def web_search(request: Request, spec: SearchRequest):
        trace_id = uuid4().hex
        with item_web_access(request, database_url, oauth, trace_id, failure_reason="SEARCH_DATABASE_ERROR", module="search") as (access, cursor_key):
            payload = search(access, spec, cursor_key)
        prefix = request.app.state.public_prefix
        for match in payload["items"]:
            match["citation"]["path"] = prefix + match["citation"]["path"]
        return result(trace_id, payload)

    @router.get("/api/v1/items/{item}/versions/{version}/excerpts/{ordinal}")
    def web_excerpt(request: Request, item: UUID, version: UUID, ordinal: int = Path(ge=0, le=2**31 - 1)):
        trace_id = uuid4().hex
        with item_web_access(request, database_url, oauth, trace_id, failure_reason="SEARCH_EXCERPT_DATABASE_ERROR", module="preview") as (access, _):
            payload = excerpt(access, item, version, ordinal)
        payload["path"] = request.app.state.public_prefix + payload["path"]
        return result(trace_id, payload)

    app.include_router(router)
