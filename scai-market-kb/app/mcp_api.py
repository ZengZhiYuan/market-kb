import json
import logging
from datetime import datetime
from typing import Literal
from urllib.parse import urlencode, urlsplit
from uuid import UUID, uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from starlette.concurrency import run_in_threadpool

from app.catalog import folder_in_space, require_folder_creation
from app.agent_upload_tools import OPERATIONS, invoke
from app.dingtalk import DingTalkClient
from app.item_access import ItemAccess
from app.module_access import require_any_module, require_module
from app.search import SearchKind, SearchRequest, citation_path, excerpt, search
from app.space_access import list_accessible_spaces
from app.web_auth import PRIVATE_HEADERS, AuthError, auth_connection
from app.workbuddy_auth import MCP_PATH, OAuthFailure, WorkBuddyConfig, read_agent_actor, required


LOGGER = logging.getLogger(__name__)
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
MAX_REQUEST = 64 * 1024


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchInput(ToolInput):
    query: str = Field(min_length=1, max_length=128)
    space_ids: list[UUID] = Field(default_factory=list, max_length=100,
                                 description="景区或集团空间 ID，取自 list_knowledge_spaces。省略则搜索当前可访问的空间。")
    kinds: list[SearchKind] = Field(default_factory=list, max_length=7)
    since: datetime | None = Field(None, alias="from")
    until: datetime | None = Field(None, alias="to")
    limit: int = Field(10, ge=1, le=20)
    cursor: str | None = Field(None, max_length=250)


class Locator(ToolInput):
    ordinal: int | None = Field(None, ge=0, le=2**31 - 1)
    page: int | None = Field(None, ge=1, le=2**31 - 1)
    start_ms: int | None = Field(None, ge=0, le=2**63 - 1)

    @model_validator(mode="after")
    def single_position(self):
        if sum(value is not None for value in (self.ordinal, self.page, self.start_ms)) != 1:
            raise ValueError("Specify one locator field")
        return self


class ExcerptInput(ToolInput):
    item_id: UUID
    version_id: UUID | None = None
    locator: Locator | None = None


class OpenInput(ToolInput):
    item_id: UUID | None = None
    version_id: UUID | None = None
    space_id: UUID | None = None
    parent_id: UUID | None = None
    action: Literal["view", "preview", "download", "upload", "manage"] = "view"

    @model_validator(mode="after")
    def valid_target(self):
        if ((self.item_id is None) == (self.space_id is None) or (self.parent_id is not None and self.space_id is None)
                or (self.version_id is not None and self.item_id is None)):
            raise ValueError("Specify one item or space target")
        if (self.item_id is None and self.action in {"preview", "download"}) or (self.item_id is not None and self.action == "manage"):
            raise ValueError("Action does not support this target")
        return self


def spaces_tool(access: ItemAccess, _arguments: ToolInput, _config: WorkBuddyConfig) -> dict:
    if access.local_source_identity:
        require_module(access.connection, access.user_id, "browse", access.trace_id)
    return {"items": list_accessible_spaces(access.connection, access.corp_id, access.user_id)}


def search_tool(access: ItemAccess, arguments: SearchInput, config: WorkBuddyConfig) -> dict:
    if access.local_source_identity:
        require_module(access.connection, access.user_id, "search", access.trace_id)
    request = SearchRequest.model_validate({"q": arguments.query, "spaceIds": arguments.space_ids, "kinds": arguments.kinds,
                                           "from": arguments.since, "to": arguments.until,
                                           "limit": arguments.limit, "cursor": arguments.cursor})
    result = search(access, request, config.client_secret, agent=True)
    for item in result["items"]:
        citation = item["citation"]
        citation["path"] = config.mount_path + citation["path"]
        citation["url"] = config.issuer + citation["path"]
    return result


def excerpt_tool(access: ItemAccess, arguments: ExcerptInput, config: WorkBuddyConfig) -> dict:
    if access.local_source_identity:
        require_module(access.connection, access.user_id, "preview", access.trace_id)
    decision = access.read(arguments.item_id, "AGENT_READ", arguments.version_id)
    if decision.version_id is None:
        raise access.denied("MCP_EXCERPT_REQUIRES_VERSION")
    locator = arguments.locator
    ordinal = locator.ordinal if locator else None
    if ordinal is None:
        page, timestamp = (locator.page, locator.start_ms) if locator else (None, None)
        row = access.connection.execute(
            """SELECT ordinal FROM kb_search_chunk WHERE version_id=%s
               AND (%s::integer IS NULL OR page_no=%s) AND (%s::bigint IS NULL OR (start_ms<=%s AND end_ms>=%s))
               ORDER BY ordinal LIMIT 1""", (decision.version_id, page, page, timestamp, timestamp, timestamp),
        ).fetchone()
        if row is None:
            raise access.denied("SEARCH_EXCERPT_UNAVAILABLE")
        ordinal = row[0]
    data = excerpt(access, arguments.item_id, decision.version_id, ordinal, agent=True)
    data["path"] = config.mount_path + data["path"]
    data["url"] = config.issuer + data["path"]
    return data


def open_tool(access: ItemAccess, arguments: OpenInput, config: WorkBuddyConfig) -> dict:
    action = arguments.action
    if access.local_source_identity:
        if action == "manage":
            require_any_module(access.connection, access.user_id, ("lifecycle", "publishing"), access.trace_id)
        else:
            require_module(access.connection, access.user_id, "browse" if action == "view" else action, access.trace_id)
        if (action == "upload" and (arguments.item_id is not None or arguments.parent_id is not None)
                or action == "manage" and arguments.parent_id is not None):
            require_module(access.connection, access.user_id, "browse", access.trace_id)
    space = access.item(arguments.item_id).space_id if arguments.item_id is not None else arguments.space_id
    entry = access.space_entry(space)
    if entry["kind"] == "PERSONAL":
        raise access.denied("MCP_PERSONAL_SPACE_UNAVAILABLE")
    if arguments.item_id is not None:
        item = access.item(arguments.item_id)
        if item.kind == "FOLDER":
            if action not in {"view", "upload"} or arguments.version_id is not None:
                raise access.denied("MCP_FOLDER_ACTION_INVALID")
            access.read(item.id)
            if action == "upload":
                require_folder_creation(access, item.space_id, item.id)
            path = f"/kb/items/{item.id}?action={action}"
        else:
            decision = access.read(item.id, "AGENT_READ", arguments.version_id)
            if action == "download":
                access.read(item.id, "DOWNLOAD", decision.version_id)
            if action == "upload":
                access.require_manual_write(item.id)
                if not access.matches_append_base(item.id, decision.version_id):
                    raise AuthError(409, "VERSION_CONFLICT", "MCP_UPLOAD_BASE_CHANGED", access.trace_id)
            path = citation_path(item.id, decision.version_id) + f"&action={action}"
    else:
        role = entry["role"]
        if action == "manage" and role != "SPACE_ADMIN":
            raise AuthError(403, "ACTION_FORBIDDEN", "ITEM_SPACE_ADMIN_REQUIRED", access.trace_id)
        if arguments.parent_id is not None:
            folder_in_space(access, space, arguments.parent_id)
            access.read(arguments.parent_id)
        if action == "upload":
            require_folder_creation(access, space, arguments.parent_id)
        base = f"/kb/items/{arguments.parent_id}" if arguments.parent_id is not None else "/kb"
        path = base + "?" + urlencode({"spaceId": str(space), "action": action})
    path = config.mount_path + path
    return {"url": config.issuer + path, "path": path, "action": action}


TOOLS = {
    "list_knowledge_spaces": (ToolInput, spaces_tool, "按当前账号列出可用景区和集团空间，返回名称、空间 ID 和角色。用于按空间搜索或打开网页入口。"),
    "search_knowledge": (SearchInput, search_tool, "搜索获准通过 Agent 使用的宋城知识，返回摘录和版本引用。指定景区时使用已查询的空间 ID。"),
    "get_knowledge_excerpt": (ExcerptInput, excerpt_tool, "按资料、版本和段号、页码或会议时间读取一段获准正文。"),
    "open_knowledge_page": (OpenInput, open_tool, "返回知识库网页入口。上传、预览、下载和管理在网页中再次核对权限。"),
}


def rpc_ok(message_id: str | int, result: dict, trace: str) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": message_id, "result": result}, headers={**PRIVATE_HEADERS, "X-Trace-Id": trace})


def rpc_error(message_id: str | int | None, code: int, message: str, trace: str, status: int = 200) -> JSONResponse:
    LOGGER.warning("mcp_request_failed trace_id=%s code=%d status=%d", trace, code, status)
    return JSONResponse({"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": message, "data": {"traceId": trace}}},
                        status_code=status, headers={**PRIVATE_HEADERS, "X-Trace-Id": trace})


def tool_result(data: dict, *, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}], "structuredContent": data, "isError": error}


def reject_json_constant(value: str):
    raise ValueError("Invalid JSON constant")


def dispatch(request: Request, body: bytes | None, database_url: str, oauth: DingTalkClient | None,
             configured: WorkBuddyConfig | None):
    trace = uuid4().hex
    config = required(configured, trace)
    corp = oauth.config.corp_id if oauth is not None else None
    origin = request.headers.getlist("Origin")
    callback = urlsplit(config.redirect_uri)
    trusted_origins = {config.issuer, f"{callback.scheme}://{callback.netloc}"}
    if origin and (len(origin) != 1 or origin[0] not in trusted_origins):
        raise OAuthFailure(trace, "access_denied", "MCP_ORIGIN_INVALID", status=403)
    with auth_connection(database_url, trace, failure_reason="MCP_DATABASE_ERROR") as connection, connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        user_id, _ = read_agent_actor(connection, request, config, corp, trace)
        uploads = request.app.state.agent_upload_operations.get(config.mcp_path) if request.state.agent_upload_authorized else None
        versions = request.headers.getlist("MCP-Protocol-Version")
        if versions and (len(versions) != 1 or versions[0] not in VERSIONS):
            return rpc_error(None, -32600, "Unsupported protocol version", trace, 400)
        if request.method != "POST":
            return Response(status_code=405, headers={**PRIVATE_HEADERS, "Allow": "POST"})
        if body is None:
            return rpc_error(None, -32600, "Request too large", trace, 413)
        if request.headers.get("Content-Type", "").partition(";")[0].strip().lower() != "application/json":
            return rpc_error(None, -32600, "Expected application/json", trace, 415)
        accepted = {entry.partition(";")[0].strip().lower() for entry in request.headers.get("Accept", "*/*").split(",")}
        if not accepted & {"application/json", "application/*", "*/*"}:
            return rpc_error(None, -32600, "Expected application/json in Accept", trace, 406)
        try:
            message = json.loads(body.decode("utf-8"), parse_constant=reject_json_constant)
        except (ValueError, RecursionError):
            return rpc_error(None, -32700, "Invalid JSON", trace, 400)
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return rpc_error(None, -32600, "Invalid request", trace, 400)
        method, params = message.get("method"), message.get("params", {})
        if "id" not in message and isinstance(method, str) and method.startswith("notifications/") and isinstance(params, dict):
            return Response(status_code=202, headers=PRIVATE_HEADERS)
        message_id = message.get("id")
        if type(message_id) not in {str, int} or not isinstance(method, str) or not isinstance(params, dict):
            return rpc_error(None, -32600, "Invalid request", trace, 400)
        if method == "initialize":
            preferred = params.get("protocolVersion")
            if not isinstance(preferred, str):
                return rpc_error(message_id, -32602, "Missing protocol version", trace)
            return rpc_ok(message_id, {"protocolVersion": preferred if preferred in VERSIONS else VERSIONS[0],
                                      "serverInfo": {"name": "songcheng-knowledge-base", "version": "0.1.0"},
                                      "capabilities": {"tools": {"listChanged": False}}}, trace)
        if method == "ping":
            return rpc_ok(message_id, {}, trace)
        if method == "tools/list":
            tools = [{"name": name, "description": description, "inputSchema": schema.model_json_schema(),
                      "annotations": {"readOnlyHint": True, "openWorldHint": False}}
                     for name, (schema, _, description) in TOOLS.items()]
            if uploads:
                tools.extend({"name": n, "description": d, "inputSchema": s.model_json_schema(),
                              "annotations": {"readOnlyHint": op in {"tags","status"}}}
                             for n,(op,s,d) in OPERATIONS.items())
            return rpc_ok(message_id, {"tools": tools}, trace)
        if method != "tools/call":
            return rpc_error(message_id, -32601, "Method not found", trace)
        name = params.get("name")
        if not isinstance(name, str) or (name not in TOOLS and not (uploads and name in OPERATIONS)):
            return rpc_error(message_id, -32602, "Unknown tool", trace)
        if name in TOOLS:
            schema, handler, _ = TOOLS[name]
            try:
                arguments = schema.model_validate(params.get("arguments", {}))
                access = ItemAccess(connection, corp, user_id, trace)
                result = handler(access, arguments, config)
            except ValidationError:
                return rpc_error(message_id, -32602, "Invalid tool arguments", trace)
            except AuthError as error:
                LOGGER.warning("mcp_tool_failed trace_id=%s tool=%s reason=%s", trace, name, error.reason)
                return rpc_ok(message_id, tool_result({"code": error.code, "message": error.public_message, "traceId": trace}, error=True), trace)
            return rpc_ok(message_id, tool_result({**result, "traceId": trace}), trace)
    try:
        envelope = invoke(request, uploads, name, params.get("arguments", {}))
    except ValidationError:
        return rpc_error(message_id, -32602, "Invalid upload arguments", trace)
    except AuthError as error:
        LOGGER.warning("mcp_upload_failed trace_id=%s tool=%s reason=%s", error.trace_id, name, error.reason)
        return rpc_ok(message_id, tool_result({"code": error.code, "message": error.public_message, "traceId": error.trace_id}, error=True), trace)
    return rpc_ok(message_id, tool_result(envelope), trace)


def register_mcp(app: FastAPI, database_url: str, oauth: DingTalkClient | None, config: WorkBuddyConfig | None) -> None:
    @app.api_route(config.mcp_path if config is not None else MCP_PATH, methods=["POST", "GET", "DELETE"])
    async def mcp(request: Request):
        body: bytearray | None = bytearray()
        if request.method == "POST":
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_REQUEST:
                    body = None
                    break
                body.extend(chunk)
        return await run_in_threadpool(dispatch, request, bytes(body) if body is not None else None, database_url, oauth, config)
