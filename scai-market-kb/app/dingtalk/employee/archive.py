"""员工主动选择的钉钉资料：将实际操作人、授权员工和目标空间贯穿排队与交付。"""

from contextlib import contextmanager
from typing import Literal
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.audit import append_audit
from app.config import require_database_url
from app.dingtalk.employee.auth import mark_grant_invalid, resolve_grant
from app.dingtalk.employee.content import DwsContentError, EmployeeContent
from app.dingtalk.payload import digest, read_file_chunks
from app.ingest import Observation, observe_source
from app.ingest_archive import CaptureItem, fetch_and_verify, store_version
from app.module_access import require_module
from app.object_storage import OSSStorage, StorageError
from app.outbox import PermanentTaskError, RetryableTaskError, enqueue
from app.source_contract import ExternalID
from app.source_scopes import load_scope
from app.space_access import list_accessible_spaces
from app.upload_validation import InvalidUpload
from app.web_auth import AuthError


KINDS = {"message": "CHAT_MESSAGE", "resource": "CHAT_ATTACHMENT",
         "summary": "MEETING_MINUTES", "transcript": "MEETING_TRANSCRIPT"}


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["message", "resource", "summary", "transcript"]
    conversationId: ExternalID | None = None
    conversationKind: Literal["GROUP", "DIRECT"] | None = None
    messageId: ExternalID | None = None
    resourceId: ExternalID | None = None
    resourceType: ExternalID | None = None
    meetingId: ExternalID | None = None

    @model_validator(mode="after")
    def require_identity(self):
        fields = set(self.model_dump(exclude_none=True)) - {"kind"}
        if self.kind in ("summary", "transcript"):
            expected = {"meetingId"}
        else:
            expected = {"conversationId", "conversationKind", "messageId"}
            if self.kind == "resource":
                expected.update(("resourceId", "resourceType"))
        if fields != expected:
            raise ValueError("钉钉资料定位字段与内容类型不匹配")
        return self


class ArchiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spaceId: UUID | None = None
    selections: list[Selection] = Field(min_length=1)


def writable_spaces(connection, actor):
    return [s for s in list_accessible_spaces(connection, None, actor) if s["role"] in ("EDITOR", "SPACE_ADMIN")]


def destination(connection, actor, owner, requested, trace, *, create=False):
    """个人空间始终归授权员工。共享归档同时锁住真实操作人的空间角色。"""
    if requested is None:
        require_module(connection, owner, "personal", trace)
        if create:
            identity = uuid4()
            connection.execute(
                """INSERT INTO public.kb_space(id,code,name,kind,personal_owner_id)
                   VALUES (%s,%s,'个人资料','PERSONAL',%s) ON CONFLICT (personal_owner_id) DO NOTHING""",
                (identity, f"personal-{identity.hex}", owner))
        row = connection.execute("SELECT id FROM public.kb_space WHERE personal_owner_id=%s AND active FOR SHARE",
                                 (owner,)).fetchone()
    else:
        row = connection.execute(
            """SELECT s.id FROM public.kb_space s JOIN public.kb_space_role r ON r.space_id=s.id
               WHERE s.id=%s AND s.active AND s.kind<>'PERSONAL' AND r.user_id=%s AND r.revoked_at IS NULL
               AND r.role IN ('EDITOR','SPACE_ADMIN') FOR SHARE OF s,r""", (requested, actor)).fetchone()
    if not row:
        raise AuthError(403, "ACTION_FORBIDDEN", "DWS_TARGET_SPACE_FORBIDDEN", trace,
                        public_message="目标空间不可用或当前操作人没有写权限。")
    return row[0]


def submit(connection, actor, grant, spec, key, trace):
    fingerprint = digest([str(grant.owner_id), grant.version, spec.model_dump(mode="json")])
    space = destination(connection, actor, grant.owner_id, spec.spaceId, trace, create=True)
    row = connection.execute(
        """INSERT INTO public.dws_archive(actor_id,owner_id,grant_version,space_id,request_key,request_digest)
           VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(actor_id,request_key) DO NOTHING RETURNING id""",
        (actor, grant.owner_id, grant.version, space, key, fingerprint)).fetchone()
    if row is None:
        job, stored = connection.execute("SELECT id,request_digest FROM public.dws_archive WHERE actor_id=%s AND request_key=%s",
                                         (actor, key)).fetchone()
        if stored != fingerprint:
            raise AuthError(409, "IDEMPOTENCY_CONFLICT", "DWS_ARCHIVE_REQUEST_CHANGED", trace)
        return job
    job = row[0]
    selections = {s.model_dump_json(exclude_none=True): s for s in spec.selections}
    for index, entry in enumerate(selections.values()):
        selection, = connection.execute(
            "INSERT INTO public.dws_archive_selection(archive_id,position,selection) VALUES (%s,%s,%s) RETURNING id",
            (job, index, Jsonb(entry.model_dump(exclude_none=True)))).fetchone()
        event = enqueue(connection, event_type="DWS_EMPLOYEE_ARCHIVE", aggregate_id=selection,
                        dedupe_key=f"dws-employee-archive:{selection}", payload={"archiveId": str(job)}, trace_id=trace)
        connection.execute("UPDATE public.dws_archive_selection SET outbox_id=%s WHERE id=%s", (event, selection))
    append_audit(connection, actor_kind="USER", actor_user_id=actor, resource_id=job, space_id=space,
                 action="DWS_ARCHIVE_SUBMIT", result="QUEUED", trace_id=trace,
                 details={"ownerId": str(grant.owner_id), "grantVersion": grant.version, "count": len(selections)})
    return job


class LocalOriginal:
    """复用 DWS 已经下载并校验过的临时原件，交给既有 OSS 验证流程。"""

    def __init__(self, path):
        self.path = path

    @contextmanager
    def read_file(self, scope, entry):
        yield read_file_chunks(self.path)


def archive_scope(connection, grant, space, entry, trace):
    provider = "DINGTALK_MEETING" if entry.meeting else "DINGTALK"
    external = grant.profile.split(":", 1)[1]
    # 为同一员工和空间串行创建来源、会话范围。普通采集的企业连接不参与冲突匹配。
    source, = connection.execute(
        """INSERT INTO public.source_connection(provider,provider_tenant_key,credential_ref,employee_owner_id,
               employee_external_id,employee_space_id) VALUES (%s,%s,%s,%s,%s,%s)
           ON CONFLICT (provider,provider_tenant_key,employee_owner_id,employee_external_id,employee_space_id)
           WHERE employee_owner_id IS NOT NULL DO UPDATE SET employee_owner_id=excluded.employee_owner_id RETURNING id""",
        (provider, grant.corp_id, f"employee:{grant.owner_id}", grant.owner_id, external, space)).fetchone()
    selector = {"kind": "MINUTES" if entry.meeting else "CONVERSATION", "ids": [entry.selector_id]}
    scope = connection.execute("SELECT id FROM public.source_scope WHERE connection_id=%s AND selector=%s",
                               (source, Jsonb(selector))).fetchone()
    if scope is None:
        scope = connection.execute(
            """INSERT INTO public.source_scope(connection_id,space_id,selector,history_from,authorization_ref)
               VALUES (%s,%s,%s,%s,%s) RETURNING id""",
            (source, space, Jsonb(selector), entry.source_time, f"employee-dws:{grant.owner_id}")).fetchone()
    return load_scope(connection, scope[0], trace)


def release_personal(connection, grant, scope, item, version, trace):
    """个人副本仅授予真实来源员工查看、预览、下载；共享空间继续逐版本审核。"""
    external = grant.profile.split(":", 1)[1]
    link = connection.execute(
        """INSERT INTO public.source_user_link(connection_id,external_user_key,user_id,state,verification_ref,verified_by,verified_at)
           VALUES (%s,%s,%s,'VERIFIED',%s,%s,clock_timestamp())
           ON CONFLICT(connection_id,external_user_key) DO NOTHING RETURNING id""",
        (scope.connection_id, external, grant.owner_id, f"dws:{grant.version}", grant.owner_id)).fetchone()
    if not link:
        link = connection.execute("""SELECT id FROM public.source_user_link WHERE connection_id=%s AND external_user_key=%s
                                     AND user_id=%s AND state='VERIFIED' FOR SHARE""",
                                  (scope.connection_id, external, grant.owner_id)).fetchone()
    if not link:
        raise PermanentTaskError("DWS_ARCHIVE_SOURCE_LINK_REVOKED")
    connection.execute(
        """INSERT INTO public.kb_item_grant(item_id,source_user_link_id,version_id,action)
           SELECT %s,%s,%s,action FROM unnest(ARRAY['VIEW','PREVIEW','DOWNLOAD']) action
           WHERE NOT EXISTS (SELECT FROM public.kb_item_grant g WHERE g.item_id=%s AND g.source_user_link_id=%s
                             AND g.version_id=%s AND g.action=action.action)""",
        (item, link[0], version, item, link[0], version))
    released = connection.execute("""UPDATE public.kb_version SET released_at=clock_timestamp()
                                     WHERE id=%s AND released_at IS NULL RETURNING id""", (version,)).fetchone()
    if released:
        connection.execute("""UPDATE public.kb_item SET state='ACTIVE',current_version_id=%s,policy_checked_at=clock_timestamp(),
                              policy_evidence_ref='dws:personal-owner',policy_valid_until=NULL,revision=revision+1,
                              updated_at=clock_timestamp() WHERE id=%s""", (version, item))
        enqueue(connection, event_type="ITEM_VERSION_RELEASED", aggregate_id=item, dedupe_key=f"release-version:{version}",
                payload={"versionId": str(version), "itemId": str(item), "released": True}, trace_id=trace)


def checked_grant(connection, actor, owner, version, trace, *, lock=False):
    grant = resolve_grant(connection, actor, owner, trace, lock=lock)
    if grant.version != version:
        raise AuthError(409, "REVISION_CONFLICT", "DWS_AUTHORIZATION_CHANGED", trace,
                        public_message="员工授权已变化，请返回工作台重新选择。")
    return grant


def handle_selection(connection, task):
    row = connection.execute(
        """SELECT a.actor_id,a.owner_id,a.grant_version,a.space_id,p.kind,r.selection
           FROM public.dws_archive_selection r JOIN public.dws_archive a ON a.id=r.archive_id
           JOIN public.kb_space p ON p.id=a.space_id WHERE r.id=%s""", (task.aggregate_id,)).fetchone()
    if not row:
        raise PermanentTaskError("DWS_ARCHIVE_SELECTION_MISSING")
    actor, owner, version_no, space, space_kind, spec = row
    trace = task.trace_id
    try:
        grant = checked_grant(connection, actor, owner, version_no, trace)
        content = EmployeeContent(grant)
        selection = {**spec, "kind": KINDS[spec["kind"]]}
        with content.materialize(selection) as artifacts:
            # 慢速 CLI 调用结束后再锁定绑定和目标权限，直到 worker 提交本次归档事务。
            grant = checked_grant(connection, actor, owner, version_no, trace, lock=True)
            target = destination(connection, actor, owner, None if space_kind == "PERSONAL" else space, trace)
            if target != space:
                raise PermanentTaskError("DWS_ARCHIVE_TARGET_CHANGED")
            if not artifacts or artifacts[-1][0].kind != selection["kind"]:
                raise PermanentTaskError("DWS_SELECTION_UNAVAILABLE")
            for entry, path in artifacts:
                if entry.state != "AVAILABLE":
                    raise PermanentTaskError(entry.reason or "DWS_SELECTION_UNAVAILABLE")
                scope = archive_scope(connection, grant, space, entry, trace)
                source, observation = observe_source(connection, scope, entry)
                if observation != Observation.CURRENT:
                    raise PermanentTaskError("DWS_ARCHIVE_SOURCE_CHANGED")
                blob = fetch_and_verify(scope, entry, LocalOriginal(path), OSSStorage.from_env() if path else None, source)
                capture = CaptureItem(task.aggregate_id, source, entry.key, entry.revision, entry.kind, entry.source_locator, "PENDING")
                item, saved = store_version(connection, scope, capture, entry, blob, trace)
                if space_kind == "PERSONAL":
                    release_personal(connection, grant, scope, item, saved, trace)
                connection.execute(
                    """INSERT INTO public.dws_archive_output(selection_id,scope_id,item_id,version_id,is_selected)
                       VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                    (task.aggregate_id, scope.id, item, saved, entry.kind == selection["kind"]))
                append_audit(connection, actor_kind="USER", actor_user_id=actor, action="DWS_ARCHIVE_STORED",
                             result="SUCCESS", resource_id=item, version_id=saved, space_id=space, trace_id=trace,
                             details={"ownerId": str(owner), "grantVersion": grant.version, "selectionId": str(task.aggregate_id)})
    except DwsContentError as error:
        if error.code == "DWS_NOT_AUTHENTICATED":
            mark_grant_invalid(require_database_url(), grant)
        failure = RetryableTaskError if error.status >= 500 or error.status == 429 else PermanentTaskError
        raise failure(error.code) from None
    except AuthError as error:
        raise PermanentTaskError(error.reason) from None
    except InvalidUpload as error:
        raise PermanentTaskError(error.code) from None
    except StorageError as error:
        failure = RetryableTaskError if error.retryable else PermanentTaskError
        raise failure("DWS_ARCHIVE_OSS_ERROR") from None
