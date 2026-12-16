"""知识库钉钉工作台的登录会话、员工视角、下载与归档接口。"""

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import FileResponse

from app.audit import append_audit
from app.dingtalk.employee.archive import ArchiveRequest, checked_grant, submit, writable_spaces
from app.dingtalk.employee.auth import mark_grant_invalid, touch_grant
from app.dingtalk.employee.content import DwsContentError, EmployeeContent
from app.idempotency import request_key_digest
from app.item_access import ItemAccess
from app.local_auth import LocalAuthRoute, auth_result, lock_local_web_actor, read_local_session
from app.web_auth import AuthError, PRIVATE_HEADERS, SESSION_COOKIE, auth_connection


class OriginalDownload(FileResponse):
    """客户端断开或发送完成后均清理本次请求的临时原件。"""

    def __init__(self, path, name, directory):
        self.directory = directory
        super().__init__(path, filename=name, media_type="application/octet-stream",
                         headers={**PRIVATE_HEADERS, "X-Content-Type-Options": "nosniff"})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.directory.cleanup()


def read_actor(connection, request):
    return read_local_session(connection, request.cookies.get(SESSION_COOKIE), request.state.trace_id)


def archive_actor(connection, request, owner):
    actor = read_actor(connection, request)
    if actor.user_id != owner and not actor.system_admin:
        raise AuthError(403, "ACTION_FORBIDDEN", "DWS_OWNER_FORBIDDEN", request.state.trace_id)
    return actor


def register_employee_content(app: FastAPI, database_url: str):
    router = APIRouter(prefix="/api/v1/dws/employees/{owner}", route_class=LocalAuthRoute)

    def with_content(request, owner, version, operation, read):
        trace = request.state.trace_id
        with auth_connection(database_url, trace) as connection, connection.transaction():
            actor = read_actor(connection, request)
            grant = checked_grant(connection, actor.user_id, owner, version, trace)
        # CLI 可能需要完成多页读取，在对外返回正文或文件前再次核对当前会话和授权。
        try:
            data = read(EmployeeContent(grant))
        except DwsContentError as error:
            if error.code == "DWS_NOT_AUTHENTICATED":
                mark_grant_invalid(database_url, grant)
            raise AuthError(error.status, error.code, error.code, trace,
                            public_message=getattr(error, "public_message", None) or
                            f"钉钉操作未完成（{error.code}）。") from None
        touch_grant(database_url, grant)
        with auth_connection(database_url, trace) as connection, connection.transaction():
            actor = read_actor(connection, request)
            checked_grant(connection, actor.user_id, owner, version, trace, lock=True)
            append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, resource_id=owner,
                         action=operation, result="SUCCESS", trace_id=trace,
                         details={"ownerId": str(owner), "grantVersion": version})
        return data

    @router.get("/conversations")
    def conversations(owner: UUID, grantVersion: int, request: Request, cursor: str | None = None):
        data = with_content(request, owner, grantVersion, "DWS_CONVERSATIONS",
                            lambda content: content.conversations(cursor=cursor))
        return auth_result(data, request.state.trace_id)

    @router.get("/messages")
    def messages(owner: UUID, grantVersion: int, conversationId: str, conversationKind: Literal["GROUP","DIRECT"],
                 request: Request, start: datetime | None = None, end: datetime | None = None, cursor: str | None = None):
        if any(value is not None and value.utcoffset() is None for value in (start, end)) or (start and end and start >= end):
            raise AuthError(400, "INVALID_ARGUMENT", "DWS_TIME_RANGE_INVALID", request.state.trace_id,
                            public_message="请选择带时区的起止时间，结束时间须晚于开始时间。")
        data = with_content(request, owner, grantVersion, "DWS_MESSAGES", lambda content: content.messages(
            conversationId, start=start, end=end, cursor=cursor, conversation_kind=conversationKind))
        return auth_result(data, request.state.trace_id)

    @router.get("/resource")
    def download(owner: UUID, grantVersion: int, conversationId: str, conversationKind: Literal["GROUP","DIRECT"],
                 messageId: str, resourceId: str, resourceType: str, request: Request):
        directory = TemporaryDirectory(prefix="kb-employee-download-")
        try:
            path, name = with_content(request, owner, grantVersion, "DWS_RESOURCE_DOWNLOAD", lambda content: content.download(
                conversationId, messageId, resourceId, Path(directory.name), resource_type=resourceType,
                conversation_kind=conversationKind))
            response = OriginalDownload(path, name, directory)
        except BaseException:
            directory.cleanup()
            raise
        return response

    @router.get("/meetings")
    def meetings(owner: UUID, grantVersion: int, request: Request):
        data = with_content(request, owner, grantVersion, "DWS_MEETINGS", lambda content: content.meetings())
        return auth_result(data, request.state.trace_id)

    @router.get("/meeting")
    def meeting(owner: UUID, grantVersion: int, meetingId: str, part: Literal["summary","transcript"], request: Request):
        data = with_content(request, owner, grantVersion, "DWS_MEETING_PART",
                            lambda content: content.meeting_part(meetingId, part))
        return auth_result(data, request.state.trace_id)

    @router.get("/destinations")
    def destinations(owner: UUID, grantVersion: int, request: Request):
        trace = request.state.trace_id
        with auth_connection(database_url, trace) as connection, connection.transaction():
            actor = read_actor(connection, request)
            checked_grant(connection, actor.user_id, owner, grantVersion, trace)
            spaces = writable_spaces(connection, actor.user_id)
        return auth_result({"spaces": spaces, "personalOwnerId": str(owner)}, trace)

    @router.post("/archives", status_code=202)
    def create_archive(owner: UUID, grantVersion: int, spec: ArchiveRequest, request: Request):
        trace = request.state.trace_id
        key = request_key_digest(request)
        if key is None:
            raise AuthError(400, "INVALID_ARGUMENT", "DWS_ARCHIVE_REQUEST_KEY_REQUIRED", trace,
                            public_message="提交归档需要有效的幂等键。")
        with auth_connection(database_url, trace) as connection, connection.transaction():
            actor = lock_local_web_actor(connection, request, trace)
            grant = checked_grant(connection, actor.user_id, owner, grantVersion, trace, lock=True)
            job = submit(connection, actor.user_id, grant, spec, key, trace)
        return auth_result({"id": str(job)}, trace, 202)

    @router.get("/archives")
    @router.get("/archives/{job}")
    def archives(owner: UUID, request: Request, job: UUID | None = None):
        trace = request.state.trace_id
        with auth_connection(database_url, trace) as connection, connection.transaction():
            actor = archive_actor(connection, request, owner)
            rows = connection.execute(
                """SELECT a.id,a.actor_id,u.display_name,a.owner_id,w.display_name,a.space_id,p.name,a.created_at,p.kind
                   FROM dws_archive a JOIN kb_user u ON u.id=a.actor_id
                   JOIN kb_user w ON w.id=a.owner_id JOIN kb_space p ON p.id=a.space_id
                   WHERE a.owner_id=%s AND (%s::uuid IS NULL OR a.id=%s) ORDER BY a.created_at DESC""",
                (owner, job, job)).fetchall()
            summaries = [dict(id=str(r[0]), actorId=str(r[1]), actorName=r[2], ownerId=str(r[3]), ownerName=r[4],
                              spaceId=str(r[5]), spaceName=r[6], createdAt=r[7].isoformat(), spaceKind=r[8]) for r in rows]
            if job is None:
                return auth_result({"items": summaries}, trace)
            if not summaries:
                raise AuthError(404, "RESOURCE_NOT_FOUND", "DWS_ARCHIVE_NOT_FOUND", trace)
            entries = connection.execute(
                """SELECT s.selection->>'kind',o.state,o.error_code,d.item_id,d.version_id
                   FROM dws_archive_selection s JOIN outbox_event o ON o.id=s.outbox_id
                   LEFT JOIN dws_archive_output d ON d.selection_id=s.id AND d.is_selected
                   WHERE s.archive_id=%s ORDER BY s.position""", (job,)).fetchall()
            access = ItemAccess(connection, None, actor.user_id, trace)
            items = []
            for kind, state, error_code, item_id, version_id in entries:
                can_read = False
                if state in {"COMPLETED", "STORED"} and item_id is not None and version_id is not None:
                    try:
                        access.read(item_id, "VIEW", version_id)
                    except AuthError:
                        can_read = False
                    else:
                        can_read = True
                items.append(dict(
                    kind=kind, state=state, errorCode=error_code, canRead=can_read,
                    itemId=str(item_id) if can_read and item_id else None,
                    versionId=str(version_id) if can_read and version_id else None,
                ))
        return auth_result({**summaries[0], "items": items}, trace)

    app.include_router(router)
