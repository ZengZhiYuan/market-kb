import hmac
import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal
from unicodedata import normalize
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.audit import append_audit
from app.dingtalk import DingTalkClient
from app.idempotency import complete_request, request_key_digest, reserve_request
from app.item_access import ItemAccess, ItemRead
from app.item_tags import active_tag_details, tag_matching_versions
from app.item_web_access import item_web_access, lock_item_web_actor, read_item_web_actor
from app.module_access import effective_modules
from app.space_access import list_accessible_spaces, personal_space
from app.web_auth import (
    PRIVATE_HEADERS, SESSION_COOKIE, AuthError, auth_connection, digest_token,
)

LOGGER = logging.getLogger(__name__)
CURSOR_PATTERN = re.compile(r"([0-9a-f]{32})\.([0-9a-f]{64})")
FOLDER_CREATED = 201
ContentKind = Literal[
    "DOCUMENT", "CHAT_MESSAGE", "CHAT_ATTACHMENT", "MEETING_RECORDING", "MEETING_TRANSCRIPT",
    "MEETING_MINUTES", "MEETING_ATTACHMENT",
]
CatalogKind = Literal["FOLDER", ContentKind]


def folders_first(kinds: list[CatalogKind]) -> bool:
    return not kinds or ("FOLDER" in kinds and len(kinds) > 1)


class FolderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parent_id: UUID | None = Field(default=None, alias="parentId")
    title: Annotated[str, StringConstraints(strict=True, max_length=255)]


def invalid_request(reason: str, trace_id: str) -> AuthError:
    return AuthError(400, "INVALID_ARGUMENT", reason, trace_id, public_message="目录请求参数无效。")


def result(trace_id: str, data: dict, *, status_code: int = 200) -> JSONResponse:
    return JSONResponse({"traceId": trace_id, "data": data}, status_code=status_code, headers=PRIVATE_HEADERS)


def page(items: list[dict], next_cursor: str | None = None) -> dict[str, object]:
    return {"items": items, "nextCursor": next_cursor}


def folder_in_space(access: ItemAccess, space_id: UUID, parent_id: UUID) -> None:
    parent = access.item(parent_id)
    if parent.space_id != space_id or parent.kind != "FOLDER":
        raise access.denied("CATALOG_PARENT_NOT_FOUND")


def folder_title(raw: str, trace_id: str) -> tuple[str, str]:
    title = normalize("NFC", raw.strip())
    if not title or not title.isprintable():
        raise invalid_request("FOLDER_TITLE_INVALID", trace_id)
    return title, normalize("NFC", title.casefold())


def signed_cursor(
    secret: str, user_id: UUID, space_id: UUID | None, parent_id: UUID | None, anchor: tuple[str, UUID], kinds: list[CatalogKind],
    tag_scope: tuple[list[str], str] | None = None, *, root_only: bool = False,
) -> str:
    name_key, item_id = anchor
    position_data = ["catalog-directory-v2", str(user_id), str(space_id), str(parent_id), item_id.hex, name_key, kinds]
    if root_only:
        position_data.append("root-only")
    if tag_scope is None and folders_first(kinds):
        position_data.append("folders-first")
    if tag_scope is not None:
        position_data.append([tag_scope[0], tag_scope[1]])
    position = json.dumps(position_data)
    signature = hmac.digest(secret.encode("utf-8"), position.encode("utf-8"), "sha256").hex()
    return f"{item_id.hex}.{signature}"


def cursor_position(
    access: ItemAccess, secret: str, space_id: UUID | None, parent_id: UUID | None, cursor: str, kinds: list[CatalogKind],
    tag_scope: tuple[list[str], str] | None = None, *, root_only: bool = False,
) -> tuple[str, UUID]:
    match = CURSOR_PATTERN.fullmatch(cursor)
    if match is None:
        raise invalid_request("CATALOG_CURSOR_INVALID", access.trace_id)
    anchor = UUID(hex=match[1])
    if tag_scope is not None:
        position = access.connection.execute(
            "SELECT name_key, id FROM kb_item WHERE id=%s AND space_id=%s AND state='ACTIVE' AND kind <> 'FOLDER'",
            (anchor, space_id),
        ).fetchone()
    elif space_id is None:
        position = access.connection.execute("SELECT name_key, id FROM kb_item WHERE id=%s", (anchor,)).fetchone()
    else:
        position = access.connection.execute(
            "SELECT name_key, id FROM kb_item WHERE id=%s AND space_id=%s AND parent_id IS NOT DISTINCT FROM %s",
            (anchor, space_id, parent_id),
        ).fetchone()
    if position is None:
        reason = "CATALOG_CURSOR_INVALID" if space_id is None else "CATALOG_CURSOR_POSITION_MISSING"
        raise invalid_request(reason, access.trace_id)
    expected = signed_cursor(secret, access.user_id, space_id, parent_id, position, kinds, tag_scope, root_only=root_only)
    if not hmac.compare_digest(cursor, expected):
        raise invalid_request("CATALOG_CURSOR_INVALID", access.trace_id)
    return position


def inherited_folder_path(access: ItemAccess, parent_id: UUID | None) -> bool:
    # Call after the existing path checks have validated this chain.
    while parent_id is not None:
        parent = access.item(parent_id)
        if parent.mode != "INHERIT" or parent.has_source:
            return False
        parent_id = parent.parent_id
    return True


def item_metadata(access: ItemAccess, decisions: list[ItemRead]) -> list[dict]:
    if not decisions:
        return []
    source_column = "v.declared_source_platform" if access.local_source_identity else "NULL"
    rows = access.connection.execute(
        f"""
        SELECT i.id, i.title, c.provider, {source_column}, {("v.original_file_name" if access.local_source_identity else "NULL")}
        FROM unnest(%s::uuid[], %s::uuid[]) AS allowed(item_id, version_id)
        JOIN kb_item i ON i.id = allowed.item_id
        LEFT JOIN kb_version v ON v.id = allowed.version_id AND v.item_id = i.id
        LEFT JOIN source_object s ON s.id = coalesce(i.source_object_id, i.message_source_object_id)
        LEFT JOIN kb_meeting m ON m.id = i.meeting_id
        LEFT JOIN source_connection c ON c.id = coalesce(s.connection_id, m.connection_id)
        """,
        ([decision.item_id for decision in decisions], [decision.version_id for decision in decisions]),
    ).fetchall()
    metadata = {row[0]: row[1:] for row in rows}
    tags = active_tag_details(access.connection, [decision.version_id for decision in decisions if decision.version_id])
    modules = set(effective_modules(access.connection, access.user_id)) if access.local_source_identity else None
    items = []
    for decision in decisions:
        item = access.item(decision.item_id)
        title, platform, declared_source, original_name = metadata[item.id]
        actions = list(decision.actions)
        if item.kind == "FOLDER":
            actions = ["VIEW"]
        can_trash = modules is None or ("trash" in modules and ("lifecycle" in modules or access.space_entry(item.space_id)["kind"] == "PERSONAL"))
        if can_trash and access.can_write_space(item.space_id):
            actions.append("TRASH")
        if item.kind in {"FOLDER", "DOCUMENT"}:
            try:
                access.require_manual_write(item.id)
            except AuthError as error:
                if error.status != 403:
                    raise
            else:
                actions.append("RENAME")
                if item.mode == "INHERIT" and inherited_folder_path(access, item.parent_id):
                    actions.append("MOVE")
                if item.kind == "FOLDER":
                    actions.append("CREATE_FOLDER")
                elif access.matches_append_base(item.id, decision.version_id):
                    actions.append("APPEND_VERSION")
        items.append({
            "id": str(item.id), "spaceId": str(item.space_id), "parentId": str(item.parent_id) if item.parent_id else None,
            "kind": item.kind, "title": title, "sourcePlatform": platform, "revision": item.revision, "actions": actions,
            "declaredSourcePlatform": declared_source,
            **({"originalFileName": original_name} if access.local_source_identity and access.can_write_space(item.space_id) else {}),
            "defaultVersionId": str(decision.version_id) if decision.version_id else None,
            "tags": tags.get(decision.version_id, []),
            "createdAt": item.created_at.isoformat(), "updatedAt": item.updated_at.isoformat(),
        })
    return items


def version_metadata(access: ItemAccess, decisions: tuple[ItemRead, ...]) -> list[dict]:
    if not decisions:
        return []
    source_column = "v.declared_source_platform" if access.local_source_identity else "NULL"
    rows = access.connection.execute(
        f"""
        SELECT v.id, v.version_no, v.created_at, v.released_at, v.content_at, {source_column},
               CASE WHEN b.id IS NOT NULL THEN {("COALESCE(v.upload_content_type,b.content_type)" if access.local_source_identity else "b.content_type")}
                    WHEN v.body_text IS NOT NULL THEN 'text/plain'
                    WHEN v.source_payload IS NOT NULL THEN 'application/json' END,
               CASE WHEN b.id IS NOT NULL THEN b.size_bytes
                    WHEN v.body_text IS NOT NULL THEN octet_length(convert_to(v.body_text, 'UTF8'))
                    WHEN v.source_payload IS NOT NULL THEN octet_length(convert_to(v.source_payload::text, 'UTF8')) END
        FROM kb_version v LEFT JOIN kb_blob b ON b.id = v.blob_id
        WHERE v.id = ANY(%s)
        """,
        ([decision.version_id for decision in decisions],),
    ).fetchall()
    versions = {row[0]: row[1:] for row in rows}
    tag_info = {}
    if access.local_source_identity:
        from app.tag_routes import classifications
        tag_info = classifications(access.connection, list(versions), access.user_id)
    from app.version_processing import content_states
    if access.local_source_identity:
        preview_allowed = "preview" in set(effective_modules(access.connection, access.user_id))
    else:
        preview_allowed = True
    content_info = {}
    if preview_allowed:
        content_ids = [
            decision.version_id for decision in decisions
            if decision.version_id is not None and "PREVIEW" in decision.actions
        ]
        if content_ids:
            content_info = content_states(access.connection, content_ids)
    result = []
    for decision in decisions:
        number, created_at, released_at, content_at, declared_source, content_type, size_bytes = versions[decision.version_id]
        entry = {
            "id": str(decision.version_id), "versionNo": number, "contentType": content_type, "sizeBytes": size_bytes,
            "createdAt": created_at.isoformat(), "releasedAt": released_at.isoformat(),
            "declaredSourcePlatform": declared_source,
            "classification": tag_info.get(decision.version_id),
            "contentAt": content_at.isoformat() if content_at is not None else None, "actions": list(decision.actions),
        }
        if decision.version_id in content_info:
            entry["contentIndex"] = content_info[decision.version_id]
        result.append(entry)
    return result


def list_directory(
    access: ItemAccess, secret: str, space_id: UUID | None, parent_id: UUID | None, cursor: str | None, limit: int,
    kinds: list[CatalogKind], *, root_only: bool = False,
) -> dict[str, object]:
    filters = ["state = 'ACTIVE'"]
    parameters = []
    locations = {}
    if space_id is None:
        spaces = list_accessible_spaces(access.connection, access.corp_id, access.user_id)
        if access.local_source_identity and "personal" in effective_modules(access.connection, access.user_id):
            owned = personal_space(access.connection, access.user_id)
            if owned is not None:
                spaces.append(owned)
        locations = {space["id"]: space for space in spaces}
        filters.append("space_id = ANY(%s::uuid[])")
        parameters.append(list(locations))
        if root_only:
            filters.append("parent_id IS NULL")
    else:
        access.space_role(space_id)
        if parent_id is not None:
            folder_in_space(access, space_id, parent_id)
            access.read(parent_id)
        filters.append("space_id = %s")
        parameters.append(space_id)
        if parent_id is None:
            filters.append("parent_id IS NULL")
        else:
            filters.append("parent_id = %s")
            parameters.append(parent_id)
    if kinds:
        filters.append("kind = ANY(%s)")
        parameters.append(kinds)
    # PostgreSQL sorts false before true. Use the same key for ordering and resuming a page.
    mixed = folders_first(kinds)
    order = "(kind <> 'FOLDER'), name_key, id" if mixed else "name_key, id"
    if cursor is not None:
        name, anchor = cursor_position(access, secret, space_id, parent_id, cursor, kinds, root_only=root_only)
        position = (access.item(anchor).kind != "FOLDER", name, anchor) if mixed else (name, anchor)
        filters.append(f"({order}) > ({', '.join(['%s'] * len(position))})")
        parameters.extend(position)
    matches: list[tuple[tuple[str, UUID], ItemRead]] = []
    unavailable: dict[str, int] = {}
    # Stream candidates and fill the page with authorized entries only.
    with access.connection.cursor(name="catalog_candidates") as candidates:
        candidates.itersize = 128
        candidates.execute(
            f"SELECT name_key, id FROM kb_item WHERE {' AND '.join(filters)} ORDER BY {order}",
            parameters,
        )
        for name_key, item_id in candidates:
            try:
                decision = access.read(item_id)
            except AuthError as error:
                if error.status == 404:
                    continue
                if space_id is None and error.status == 503:
                    unavailable[error.reason] = unavailable.get(error.reason, 0) + 1
                    continue
                raise
            matches.append(((name_key, item_id), decision))
            if len(matches) > limit:
                break
    next_cursor = None
    if len(matches) > limit:
        next_cursor = signed_cursor(secret, access.user_id, space_id, parent_id, matches[limit - 1][0], kinds,
                                    root_only=root_only)
    items = item_metadata(access, [decision for _, decision in matches[:limit]])
    if space_id is None:
        add_catalog_locations(access, items, locations)
    response = page(items, next_cursor)
    if unavailable:
        LOGGER.warning("catalog_overview_partial trace_id=%s reasons=%s", access.trace_id, unavailable)
        response["partial"] = True
    return response


def list_tagged_items(
    access: ItemAccess, secret: str, space_id: UUID, tag_ids: list[UUID], tag_match: str,
    cursor: str | None, limit: int, kinds: list[CatalogKind],
) -> dict[str, object]:
    access.space_role(space_id)
    selected_tags = sorted(set(tag_ids))
    tag_scope = ([str(tag) for tag in selected_tags], tag_match)
    cursor_anchor = (
        cursor_position(access, secret, space_id, None, cursor, kinds, tag_scope) if cursor is not None else None
    )
    matching_versions = tag_matching_versions(access.connection, [space_id], selected_tags, tag_match)
    if not matching_versions:
        return page([])
    filters = ["i.state = 'ACTIVE'", "i.kind <> 'FOLDER'", "i.space_id = %s"]
    parameters: list[object] = [list(matching_versions), space_id]
    if kinds:
        filters.append("i.kind = ANY(%s)")
        parameters.append(kinds)
    if cursor_anchor is not None:
        filters.append("(i.name_key, i.id) > (%s, %s)")
        parameters.extend(cursor_anchor)
    matches: list[tuple[tuple[str, UUID], ItemRead]] = []
    with access.connection.cursor(name="tag_catalog_candidates") as candidates:
        candidates.itersize = 128
        candidates.execute(
            f"""
            SELECT DISTINCT i.name_key, i.id
            FROM unnest(%s::uuid[]) AS matched(version_id)
            JOIN kb_version v ON v.id = matched.version_id
            JOIN kb_item i ON i.id = v.item_id
            WHERE {' AND '.join(filters)}
            ORDER BY i.name_key, i.id
            """,
            parameters,
        )
        for name_key, item_id in candidates:
            try:
                decision = access.read(item_id)
            except AuthError as error:
                if error.status not in {403, 404, 503}:
                    raise
                continue
            if decision.version_id not in matching_versions:
                continue
            matches.append(((name_key, item_id), decision))
            if len(matches) > limit:
                break
    next_cursor = None
    if len(matches) > limit:
        next_cursor = signed_cursor(secret, access.user_id, space_id, None, matches[limit - 1][0], kinds, tag_scope)
    items = item_metadata(access, [decision for _, decision in matches[:limit]])
    add_folder_paths(access, items)
    return page(items, next_cursor)


def add_folder_paths(access: ItemAccess, items: list[dict]) -> None:
    # The item read checks have already validated and cached the complete ancestor chains.
    paths = {}
    parent_ids = set()
    for item in items:
        path = []
        parent_id = UUID(item["parentId"]) if item["parentId"] else None
        while parent_id is not None:
            path.append(parent_id)
            parent_ids.add(parent_id)
            parent_id = access.item(parent_id).parent_id
        paths[item["id"]] = list(reversed(path))
    names = dict(access.connection.execute("SELECT id,title FROM kb_item WHERE id=ANY(%s::uuid[])",
                                           (list(parent_ids),)).fetchall()) if parent_ids else {}
    for item in items:
        item["folderPath"] = [names[id_] for id_ in paths[item["id"]]]


def add_catalog_locations(access: ItemAccess, items: list[dict], spaces: dict[str, dict]) -> None:
    add_folder_paths(access, items)
    for item in items:
        item["space"] = spaces[item["spaceId"]]


def require_folder_creation(access: ItemAccess, space_id: UUID, parent_id: UUID | None) -> None:
    if parent_id is not None:
        access.space_role(space_id)
        folder_in_space(access, space_id, parent_id)
        access.require_manual_write(parent_id)
    elif not access.can_write_space(space_id):
        raise AuthError(403, "ACTION_FORBIDDEN", "CATALOG_ROOT_WRITE_FORBIDDEN", access.trace_id)


def require_available_document_name(
    access: ItemAccess, space_id: UUID, parent_id: UUID | None, name_key: str, *, exclude: UUID | None = None,
) -> None:
    # Only inherited documents are considered, so this check does not reveal protected names.
    duplicate, = access.connection.execute(
        """SELECT EXISTS (
               SELECT FROM kb_item WHERE space_id=%s AND parent_id IS NOT DISTINCT FROM %s
                 AND id IS DISTINCT FROM %s AND kind='DOCUMENT' AND state='ACTIVE' AND access_mode='INHERIT'
                 AND source_object_id IS NULL AND message_source_object_id IS NULL AND meeting_id IS NULL AND name_key=%s
           )""", (space_id, parent_id, exclude, name_key),
    ).fetchone()
    if duplicate:
        raise AuthError(409, "FILE_NAME_CONFLICT", "CATALOG_SIBLING_FILE_EXISTS", access.trace_id,
                        public_message="目标目录已有同名文件。")


def lock_folder_destination(access: ItemAccess, space_id: UUID, parent_id: UUID | None) -> None:
    space = access.connection.execute(
        "SELECT id FROM kb_space WHERE id = %s AND active FOR NO KEY UPDATE", (space_id,),
    ).fetchone()
    if space is None:
        raise access.denied("CATALOG_SPACE_NOT_FOUND")
    if parent_id is not None:
        parent = access.connection.execute(
            """
            SELECT id FROM kb_item WHERE id = %s AND space_id = %s AND kind = 'FOLDER' FOR NO KEY UPDATE
            """,
            (parent_id, space_id),
        ).fetchone()
        if parent is None:
            raise access.denied("CATALOG_PARENT_NOT_FOUND")


def store_folder(
    access: ItemAccess, space_id: UUID, parent_id: UUID | None, title: str, name_key: str,
) -> tuple[UUID, dict[str, object]]:
    row = access.connection.execute(
        """
        INSERT INTO kb_item (space_id, parent_id, title, name_key, kind, state, allow_manual_write, created_by)
        VALUES (%s, %s, %s, %s, 'FOLDER', 'ACTIVE', true, %s)
        ON CONFLICT (space_id, parent_id, name_key) WHERE kind = 'FOLDER' AND state IN ('PENDING', 'ACTIVE') DO NOTHING
        RETURNING id, revision
        """,
        (space_id, parent_id, title, name_key, access.user_id),
    ).fetchone()
    if row is None:
        raise AuthError(409, "FOLDER_NAME_CONFLICT", "CATALOG_SIBLING_FOLDER_EXISTS", access.trace_id)
    item_id, revision = row
    return item_id, {"id": str(item_id), "revision": revision}


def replay_folder(access: ItemAccess, space_id: UUID, original_trace: str) -> dict:
    row = access.connection.execute(
        """
        SELECT resource_id, details -> 'response' FROM audit_event WHERE trace_id = %s
        AND actor_user_id = %s AND space_id = %s AND action = 'FOLDER_CREATE' AND result = 'SUCCESS'
        """,
        (original_trace, access.user_id, space_id),
    ).fetchone()
    if row is None or row[0] is None or not isinstance(row[1], dict):
        raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "CATALOG_IDEMPOTENCY_RESULT_MISSING", access.trace_id)
    folder_in_space(access, space_id, row[0])
    access.read(row[0])
    return row[1]


class CatalogRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle = super().get_route_handler()

        async def validate(request: Request) -> Response:
            try:
                return await handle(request)
            except RequestValidationError:
                raise invalid_request("CATALOG_REQUEST_INVALID", uuid4().hex) from None

        return validate


def register_catalog(app: FastAPI, database_url: str, oauth: DingTalkClient | None) -> None:
    router = APIRouter(route_class=CatalogRoute)
    corp_id = oauth.config.corp_id if oauth is not None else None

    def browse(request: Request, trace_id: str):
        return item_web_access(request, database_url, oauth, trace_id, failure_reason="CATALOG_READ_DATABASE_ERROR", module="browse")

    @router.get("/api/v1/spaces")
    def spaces(request: Request) -> JSONResponse:
        trace_id = uuid4().hex
        with browse(request, trace_id) as (access, _):
            return result(trace_id, page(list_accessible_spaces(access.connection, access.corp_id, access.user_id)))

    @router.get("/api/v1/spaces/{space_id}/items")
    def items(
        request: Request, space_id: UUID, parent: str | None = Query(default=None, alias="parentId", max_length=36),
        cursor: str | None = Query(default=None, max_length=97), limit: int = Query(default=50, ge=1, le=100),
        kinds: list[CatalogKind] | None = Query(default=None, max_length=8),
        tag_ids: list[UUID] | None = Query(default=None, alias="tagIds", max_length=50),
        tag_match: Literal["ANY", "ALL"] = Query(default="ANY", alias="tagMatch"),
    ) -> JSONResponse:
        trace_id = uuid4().hex
        try:
            parent_id = UUID(parent) if parent else None
        except ValueError:
            raise invalid_request("CATALOG_PARENT_INVALID", trace_id) from None
        with browse(request, trace_id) as (access, cursor_key):
            if tag_ids:
                directory = list_tagged_items(
                    access, cursor_key, space_id, tag_ids, tag_match, cursor, limit, sorted(set(kinds or [])),
                )
            else:
                directory = list_directory(access, cursor_key, space_id, parent_id, cursor, limit, sorted(set(kinds or [])))
            return result(trace_id, directory)

    @router.get("/api/v1/items")
    def all_items(
        request: Request, cursor: str | None = Query(default=None, max_length=97), limit: int = Query(default=50, ge=1, le=100),
        kinds: list[CatalogKind] | None = Query(default=None, max_length=8),
        root_only: bool = Query(default=False, alias="rootOnly"),
    ) -> JSONResponse:
        trace_id = uuid4().hex
        with browse(request, trace_id) as (access, cursor_key):
            directory = list_directory(access, cursor_key, None, None, cursor, limit, sorted(set(kinds or [])),
                                       root_only=root_only)
            return result(trace_id, directory)

    @router.get("/api/v1/items/{item_id}")
    def item(request: Request, item_id: UUID) -> JSONResponse:
        trace_id = uuid4().hex
        with browse(request, trace_id) as (access, _):
            return result(trace_id, item_metadata(access, [access.read(item_id)])[0])

    @router.get("/api/v1/items/{item_id}/versions")
    def versions(request: Request, item_id: UUID) -> JSONResponse:
        trace_id = uuid4().hex
        with browse(request, trace_id) as (access, _):
            return result(trace_id, page(version_metadata(access, access.readable_versions(item_id))))

    @router.get("/api/v1/items/{item_id}/versions/{version_id}")
    def version(request: Request, item_id: UUID, version_id: UUID) -> JSONResponse:
        trace_id = uuid4().hex
        with browse(request, trace_id) as (access, _):
            allowed = access.read(item_id, version_id=version_id)
            return result(trace_id, version_metadata(access, (allowed,))[0])

    @router.post("/api/v1/spaces/{space_id}/folders", status_code=FOLDER_CREATED)
    def create_folder(request: Request, space_id: UUID, folder: FolderCreate) -> JSONResponse:
        trace_id = uuid4().hex
        key = request_key_digest(request)
        if key is None:
            raise invalid_request("CATALOG_IDEMPOTENCY_KEY_INVALID", trace_id)
        parent_id = folder.parent_id
        title, name_key = folder_title(folder.title, trace_id)
        payload = [str(space_id), str(parent_id) if parent_id is not None else None, title]
        fingerprint = digest_token(json.dumps(payload, ensure_ascii=False))
        with (
            auth_connection(database_url, trace_id, failure_reason="CATALOG_WRITE_DATABASE_ERROR") as connection,
            connection.transaction(),
        ):
            actor = lock_item_web_actor(connection, oauth, request, trace_id, module="create_folder")
            initial = ItemAccess(connection, corp_id, actor.user_id, trace_id)
            require_folder_creation(initial, space_id, parent_id)
            lock_folder_destination(initial, space_id, parent_id)
            read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace_id)
            access = ItemAccess(connection, corp_id, actor.user_id, trace_id)
            require_folder_creation(access, space_id, parent_id)
            slot = (actor.user_id, "FOLDER_CREATE", key)
            replay = reserve_request(connection, slot, fingerprint, trace_id, "CATALOG", status_code=FOLDER_CREATED)
            if replay is not None:
                data = replay_folder(access, space_id, replay)
            else:
                item_id, data = store_folder(access, space_id, parent_id, title, name_key)
                append_audit(
                    connection, actor_kind="USER", actor_user_id=actor.user_id, space_id=space_id,
                    resource_id=item_id, action="FOLDER_CREATE", result="SUCCESS", trace_id=trace_id,
                    details={"parentId": payload[1], "response": data},
                )
                complete_request(connection, slot, trace_id, status_code=FOLDER_CREATED)
        LOGGER.info("folder_create trace_id=%s result_trace_id=%s space_id=%s item_id=%s actor_user_id=%s",
                    trace_id, replay or trace_id, space_id, data["id"], actor.user_id)
        return result(replay or trace_id, data, status_code=FOLDER_CREATED)

    app.include_router(router)
