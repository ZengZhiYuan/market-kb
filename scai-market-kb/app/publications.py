import json
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field

from app.audit import append_audit
from app.catalog import (
    CatalogRoute, folder_in_space, inherited_folder_path, require_available_document_name, require_folder_creation, result,
)
from app.dingtalk import DingTalkClient
from app.idempotency import complete_request, reserve_request
from app.item_access import Item, ItemAccess
from app.item_web_access import lock_item_web_actor, read_item_web_actor
from app.module_access import require_module
from app.outbox import enqueue
from app.policy_routes import Evidence, PolicyGrant, PolicyUpdate, expected_revision, key_digest, replay_response, validate_evidence, validated_grant_rows
from app.web_auth import SESSION_COOKIE, AuthError, auth_connection, digest_token


class Publication(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: UUID = Field(alias="versionId")
    space: UUID = Field(alias="targetSpaceId")
    parent: UUID | None = Field(default=None, alias="targetParentId")
    evidence: Evidence = Field(alias="authorizationRef")
    grants: list[PolicyGrant] = Field(min_length=1, max_length=500)


class ReleaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence: Evidence = Field(alias="authorizationRef")
    grants: list[PolicyGrant] = Field(min_length=1, max_length=500)


class PersonalPublication(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: UUID = Field(alias="versionId")
    space: UUID = Field(alias="targetSpaceId")
    parent: UUID | None = Field(default=None, alias="targetParentId")


def personal_publication_source(access: ItemAccess, item_id: UUID, version_id: UUID) -> Item:
    access.read(item_id, "PREVIEW", version_id)
    item = access.item(item_id)
    if (
        access.space_entry(item.space_id)["kind"] != "PERSONAL" or item.kind != "DOCUMENT"
        or item.mode != "INHERIT" or item.has_source or not inherited_folder_path(access, item.parent_id)
    ):
        raise AuthError(403, "ACTION_FORBIDDEN", "PERSONAL_PUBLICATION_SOURCE_FORBIDDEN", access.trace_id,
                        public_message="此入口仅支持发布个人空间中由员工自行上传的文件。")
    access.require_manual_write(item.id)
    return item


def require_personal_destination(access: ItemAccess, body: PersonalPublication) -> None:
    if access.space_entry(body.space)["kind"] not in {"GROUP", "PARK"}:
        raise AuthError(403, "ACTION_FORBIDDEN", "PERSONAL_PUBLICATION_TARGET_INVALID", access.trace_id)
    require_folder_creation(access, body.space, body.parent)


def store_personal_publication(access: ItemAccess, origin: Item, body: PersonalPublication) -> dict:
    connection = access.connection
    title, name_key = connection.execute("SELECT title,name_key FROM kb_item WHERE id=%s", (origin.id,)).fetchone()
    require_available_document_name(access, body.space, body.parent, name_key)
    item_id, = connection.execute(
        """INSERT INTO kb_item (space_id,parent_id,kind,title,name_key,allow_manual_write,created_by)
           VALUES (%s,%s,'DOCUMENT',%s,%s,true,%s) RETURNING id""",
        (body.space, body.parent, title, name_key, access.user_id),
    ).fetchone()
    target = connection.execute(
        """INSERT INTO kb_version (item_id,version_no,blob_id,upload_content_type,declared_source_platform,original_file_name,content_at,released_at,created_by)
           SELECT %s,1,blob_id,upload_content_type,declared_source_platform,original_file_name,content_at,clock_timestamp(),%s FROM kb_version
           WHERE id=%s AND item_id=%s AND blob_id IS NOT NULL AND source_revision_key IS NULL RETURNING id""",
        (item_id, access.user_id, body.version, origin.id),
    ).fetchone()
    if target is None:
        raise AuthError(409, "ITEM_STATE_CONFLICT", "PERSONAL_PUBLICATION_CONTENT_MISSING", access.trace_id,
                        public_message="选定版本没有可发布的文件原件。")
    version_id, = target
    copy_publication_tags(connection, body.version, version_id, body.space)
    revision, = connection.execute(
        """UPDATE kb_item SET state='ACTIVE',current_version_id=%s,revision=revision+1,updated_at=clock_timestamp()
           WHERE id=%s RETURNING revision""", (version_id, item_id),
    ).fetchone()
    return {"itemId": str(item_id), "versionId": str(version_id), "revision": revision}


def copy_publication_tags(connection, source_version, published_version, target_space):
    connection.execute(
        """INSERT INTO kb_version_tag(version_id,tag_id)
           SELECT %s,destination.id FROM kb_version_tag vt
           JOIN kb_tag source ON source.id=vt.tag_id AND source.active
           JOIN kb_tag destination ON destination.space_id=%s AND destination.name_key=source.name_key
           WHERE vt.version_id=%s AND destination.active FOR KEY SHARE OF destination""",
        (published_version, target_space, source_version),
    )


def manual_draft(access: ItemAccess, item: Item) -> tuple[UUID, UUID, int] | None:
    if item.state != "ACTIVE" or item.kind != "DOCUMENT" or item.mode != "PUBLISHED" or item.has_source or access.has_derived_versions(item.id):
        return None
    current, draft, number, released_at, blob_id = access.connection.execute(
        """SELECT i.current_version_id, v.id, v.version_no, v.released_at, v.blob_id FROM kb_item i
           LEFT JOIN LATERAL (SELECT id, version_no, released_at, blob_id FROM kb_version
                              WHERE item_id = i.id ORDER BY version_no DESC LIMIT 1) v ON true
           WHERE i.id = %s""", (item.id,),
    ).fetchone()
    if current is None or draft is None or released_at is not None or blob_id is None:
        return None
    return current, draft, number


def release_manual_draft(access: ItemAccess, item_id: UUID, version: UUID, body: ReleaseRequest) -> dict:
    item, connection, trace = access.item_for_management(item_id), access.connection, access.trace_id
    candidate = manual_draft(access, item)
    if candidate is None or candidate[1] != version:
        raise AuthError(409, "VERSION_CONFLICT", "RELEASE_DRAFT_CHANGED", trace)
    current, _, _ = candidate
    access.read(item_id, "PREVIEW", current)
    actions = {grant.action for grant in body.grants}
    for action in actions & {"DOWNLOAD", "AGENT_READ"}:
        access.read(item_id, action, current)
    if any(grant.version_id not in {None, version} for grant in body.grants):
        raise AuthError(400, "INVALID_ARGUMENT", "RELEASE_GRANT_VERSION_INVALID", trace, public_message="授权须对应指定待发布版本。")
    agent_allowed = "AGENT_READ" in actions
    policy = PolicyUpdate.model_validate({"mode": "PUBLISHED", "agentAllowed": agent_allowed, "grants": [
        grant.model_copy(update={"version_id": version}) for grant in body.grants
    ]})
    rows = validated_grant_rows(access, item, policy, {version}, trace)
    # Existing all-version grants keep their previously released coverage without widening the draft's audience.
    connection.execute(
        """
        INSERT INTO kb_item_grant (item_id,user_id,unit_id,source_user_link_id,include_descendants,action,version_id)
        SELECT g.item_id,g.user_id,g.unit_id,g.source_user_link_id,g.include_descendants,g.action,v.id
        FROM kb_item_grant g JOIN kb_version v ON v.item_id=g.item_id AND v.released_at<=clock_timestamp()
        WHERE g.item_id=%s AND g.version_id IS NULL ON CONFLICT DO NOTHING
        """, (item_id,),
    )
    connection.execute("DELETE FROM kb_item_grant WHERE item_id=%s AND (version_id IS NULL OR version_id=%s)", (item_id, version))
    with connection.cursor() as cursor:
        cursor.executemany("""INSERT INTO kb_item_grant (item_id,user_id,unit_id,include_descendants,action,version_id)
                              VALUES (%s,%s,%s,%s,%s,%s)""", rows)
    connection.execute("UPDATE kb_version SET released_at=clock_timestamp() WHERE id=%s", (version,))
    revision, = connection.execute(
        """UPDATE kb_item SET current_version_id=%s,policy_evidence_ref=%s,revision=revision+1,
           updated_at=clock_timestamp() WHERE id=%s RETURNING revision""", (version, body.evidence, item_id),
    ).fetchone()
    return {"itemId": str(item_id), "versionId": str(version), "revision": revision}


def check_publication(access: ItemAccess, item_id: UUID, data: Publication) -> None:
    access.read(item_id, "PREVIEW", data.version)
    origin = access.space_entry(access.item(item_id).space_id)
    if origin["kind"] == "PERSONAL":
        raise AuthError(403, "ACTION_FORBIDDEN", "PERSONAL_SPACE_PUBLICATION_FORBIDDEN", access.trace_id,
                        public_message="发布个人空间中自行上传的文件，请使用「发布到企业知识库」入口。")
    if origin["role"] != "SPACE_ADMIN":
        raise AuthError(403, "ACTION_FORBIDDEN", "PUBLICATION_SOURCE_ADMIN_REQUIRED", access.trace_id)
    if access.space_role(data.space) != "SPACE_ADMIN":
        raise AuthError(403, "ACTION_FORBIDDEN", "PUBLICATION_TARGET_ADMIN_REQUIRED", access.trace_id)
    if data.parent is not None:
        folder_in_space(access, data.space, data.parent)
        access.read(data.parent)
    for action in {grant.action for grant in data.grants} & {"DOWNLOAD", "AGENT_READ"}:
        access.read(item_id, action, data.version)
    if any(grant.version_id not in {None, data.version} for grant in data.grants):
        raise AuthError(400, "INVALID_ARGUMENT", "PUBLICATION_GRANT_VERSION_INVALID", access.trace_id,
                        public_message="发布授权须对应指定来源版本。")


def store_publication(access: ItemAccess, item_id: UUID, data: Publication) -> tuple[dict, int]:
    connection, trace = access.connection, access.trace_id
    target_rows = connection.execute(
        """
        SELECT DISTINCT i.id,i.parent_id,i.state,i.access_mode FROM kb_item i
        JOIN kb_version p ON p.item_id=i.id JOIN kb_version v ON v.id=p.derived_from_version_id
        WHERE v.item_id=%s AND i.space_id=%s
        """, (item_id, data.space),
    ).fetchall()
    if len(target_rows) > 1 or (target_rows and target_rows[0][1:] != (data.parent, "ACTIVE", "PUBLISHED")):
        raise AuthError(409, "ITEM_STATE_CONFLICT", "PUBLICATION_TARGET_CHANGED", trace)

    origin = access.item(item_id)
    agent_allowed = any(grant.action == "AGENT_READ" for grant in data.grants)
    if target_rows:
        target_id = target_rows[0][0]
        if connection.execute(
            "SELECT id FROM kb_version WHERE item_id=%s AND derived_from_version_id=%s", (target_id, data.version),
        ).fetchone() is not None:
            raise AuthError(409, "VERSION_CONFLICT", "PUBLICATION_ALREADY_EXISTS", trace)
    else:
        target_id, = connection.execute(
            """
            INSERT INTO kb_item (space_id,parent_id,kind,title,name_key,access_mode,policy_evidence_ref,agent_allowed,created_by)
            SELECT %s,%s,kind,title,name_key,'PUBLISHED',%s,%s,%s FROM kb_item WHERE id=%s RETURNING id
            """, (data.space, data.parent, data.evidence, agent_allowed, access.user_id, origin.id),
        ).fetchone()
    destination_version = uuid4()
    grants = [grant.model_copy(update={"version_id": destination_version}) for grant in data.grants]
    policy = PolicyUpdate.model_validate({"mode": "PUBLISHED", "agentAllowed": agent_allowed, "grants": grants})
    rows = validated_grant_rows(access, access.item(target_id), policy, {destination_version}, trace)
    connection.execute(
        """
        INSERT INTO kb_version (id,item_id,version_no,blob_id,body_text,source_payload,
                                       derived_from_version_id,content_at,released_at,created_by)
        SELECT %s,%s,COALESCE((SELECT max(version_no) FROM kb_version WHERE item_id=%s),0)+1,
               blob_id,body_text,source_payload,id,content_at,clock_timestamp(),%s FROM kb_version WHERE id=%s
        """, (destination_version, target_id, target_id, access.user_id, data.version),
    )
    if access.local_source_identity:
        connection.execute("""UPDATE kb_version dst SET upload_content_type=src.upload_content_type,
                              original_file_name=src.original_file_name,declared_source_platform=src.declared_source_platform
                              FROM kb_version src WHERE src.id=%s AND dst.id=%s""", (data.version, destination_version))
        copy_publication_tags(connection, data.version, destination_version, data.space)
    connection.execute(
        """
        INSERT INTO kb_transcript_segment (version_id,segment_no,start_ms,end_ms,speaker_external_key,body_text)
        SELECT %s,segment_no,start_ms,end_ms,speaker_external_key,body_text FROM kb_transcript_segment WHERE version_id=%s
        """, (destination_version, data.version),
    )
    with connection.cursor() as cursor:
        cursor.executemany("""
            INSERT INTO kb_item_grant (item_id,user_id,unit_id,include_descendants,action,version_id)
            VALUES (%s,%s,%s,%s,%s,%s)
        """, rows)
    revision, = connection.execute(
        """UPDATE kb_item SET state='ACTIVE',agent_allowed=agent_allowed OR %s,current_version_id=%s,
           revision=revision+1,updated_at=clock_timestamp() WHERE id=%s RETURNING revision""",
        (agent_allowed, destination_version, target_id),
    ).fetchone()
    return {"itemId": str(target_id), "versionId": str(destination_version), "revision": revision}, 200 if target_rows else 201


def register_publications(app: FastAPI, url: str, oauth: DingTalkClient | None) -> None:
    router = APIRouter(route_class=CatalogRoute)
    corp_id = oauth.config.corp_id if oauth is not None else None

    if oauth is None:
        @router.post("/api/v1/items/{item_id}/personal-publication", status_code=201)
        def publish_personal_file(request: Request, item_id: UUID, body: PersonalPublication):
            trace = uuid4().hex
            key = key_digest(request, trace)
            revision = expected_revision(request, trace)
            fingerprint = digest_token(json.dumps([str(item_id), revision, body.model_dump(mode="json", exclude_none=True)],
                                                  sort_keys=True))
            with auth_connection(url, trace, failure_reason="PERSONAL_PUBLICATION_DATABASE_ERROR") as connection, connection.transaction():
                actor = lock_item_web_actor(connection, None, request, trace, module="publishing")
                for module in ("preview", "upload"):
                    require_module(connection, actor.user_id, module, trace)
                initial = ItemAccess(connection, None, actor.user_id, trace)
                origin = personal_publication_source(initial, item_id, body.version)
                require_personal_destination(initial, body)
                connection.execute("SELECT id FROM kb_space WHERE id=ANY(%s::uuid[]) ORDER BY id FOR NO KEY UPDATE",
                                   ([origin.space_id, body.space],)).fetchall()
                item_locks = [item_id] if body.parent is None else [item_id, body.parent]
                connection.execute("SELECT id FROM kb_item WHERE id=ANY(%s::uuid[]) ORDER BY id FOR NO KEY UPDATE",
                                   (item_locks,)).fetchall()
                read_item_web_actor(connection, None, request.cookies.get(SESSION_COOKIE), trace, module="publishing")
                access = ItemAccess(connection, None, actor.user_id, trace)
                origin = personal_publication_source(access, item_id, body.version)
                require_personal_destination(access, body)
                slot = (actor.user_id, "ITEM_PERSONAL_PUBLICATION", key)
                replay = reserve_request(connection, slot, fingerprint, trace, "PERSONAL_PUBLICATION", status_code=201)
                if replay:
                    return result(replay, replay_response(connection, slot, replay, trace), status_code=201)
                if origin.revision != revision:
                    raise AuthError(409, "REVISION_CONFLICT", "PERSONAL_PUBLICATION_ITEM_CHANGED", trace,
                                    public_message="个人文件已更新，请刷新后再发布。")
                data = store_personal_publication(access, origin, body)
                target_id = UUID(data["itemId"])
                append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, space_id=body.space,
                             resource_id=target_id, version_id=UUID(data["versionId"]), action=slot[1], result="SUCCESS",
                             trace_id=trace, details={"sourceVersionId": str(body.version),
                                                      "targetParentId": str(body.parent) if body.parent else None,
                                                      "response": data})
                enqueue(connection, event_type="ITEM_VERSION_STORED", aggregate_id=target_id,
                        dedupe_key=f"version:{data['versionId']}", payload={**data, "released": True}, trace_id=trace)
                complete_request(connection, slot, trace, status_code=201)
            return result(trace, data, status_code=201)

    @router.post("/api/v1/items/{item_id}/publications")
    def publish(request: Request, item_id: UUID, body: Publication):
        trace = uuid4().hex
        validate_evidence(body.evidence, trace)
        key = key_digest(request, trace)
        fingerprint = digest_token(json.dumps([str(item_id), body.model_dump(mode="json")], sort_keys=True))
        with auth_connection(url, trace, failure_reason="PUBLICATION_DATABASE_ERROR") as connection, connection.transaction():
            actor = lock_item_web_actor(connection, oauth, request, trace, module="publishing")
            access = ItemAccess(connection, corp_id, actor.user_id, trace)
            check_publication(access, item_id, body)
            original_space = access.item(item_id).space_id
            connection.execute("SELECT id FROM kb_space WHERE id=ANY(%s::uuid[]) ORDER BY id FOR NO KEY UPDATE",
                               ([original_space, body.space],)).fetchall()
            read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
            access = ItemAccess(connection, corp_id, actor.user_id, trace)
            check_publication(access, item_id, body)
            # Replay status is taken from the original audit; the ledger uses a stable success marker.
            slot = (actor.user_id, "ITEM_PUBLICATION", key)
            replay = reserve_request(connection, slot, fingerprint, trace, "PUBLICATION")
            if replay:
                saved = replay_response(connection, slot, replay, trace)
                return result(replay, saved["publication"], status_code=saved["statusCode"])
            data, status = store_publication(access, item_id, body)
            append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, space_id=body.space,
                         resource_id=UUID(data["itemId"]), version_id=UUID(data["versionId"]), action=slot[1],
                         result="SUCCESS", trace_id=trace, details={"sourceVersionId": str(body.version),
                         "authorizationRef": body.evidence, "response": {"publication": data, "statusCode": status}})
            enqueue(connection, event_type="ITEM_VERSION_STORED", aggregate_id=UUID(data["itemId"]),
                    dedupe_key=f"version:{data['versionId']}", payload={**data, "released": True}, trace_id=trace)
            complete_request(connection, slot, trace)
        return result(trace, data, status_code=status)

    @router.post("/api/v1/items/{item_id}/versions/{version_id}/release")
    def release(request: Request, item_id: UUID, version_id: UUID, body: ReleaseRequest):
        trace = uuid4().hex
        key = key_digest(request, trace)
        validate_evidence(body.evidence, trace)
        revision = expected_revision(request, trace)
        fingerprint = digest_token(json.dumps([str(item_id), str(version_id), revision, body.model_dump(mode="json")], sort_keys=True))
        with auth_connection(url, trace, failure_reason="RELEASE_DATABASE_ERROR") as connection, connection.transaction():
            actor = lock_item_web_actor(connection, oauth, request, trace, module="publishing")
            item = ItemAccess(connection, corp_id, actor.user_id, trace).item_for_management(item_id)
            connection.execute("SELECT id FROM kb_space WHERE id=%s FOR NO KEY UPDATE", (item.space_id,)).fetchone()
            connection.execute("SELECT id FROM kb_item WHERE id=%s FOR NO KEY UPDATE", (item.id,)).fetchone()
            read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
            access = ItemAccess(connection, corp_id, actor.user_id, trace)
            item = access.item_for_management(item.id)
            slot = (actor.user_id, "ITEM_VERSION_RELEASE", key)
            replay = reserve_request(connection, slot, fingerprint, trace, "RELEASE")
            if replay:
                return result(replay, replay_response(connection, slot, replay, trace))
            if item.revision != revision:
                raise AuthError(409, "REVISION_CONFLICT", "RELEASE_ITEM_REVISION_CHANGED", trace)
            data = release_manual_draft(access, item.id, version_id, body)
            append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, space_id=item.space_id,
                         resource_id=item.id, version_id=version_id, action=slot[1], result="SUCCESS", trace_id=trace,
                         details={"authorizationRef": body.evidence, "response": data})
            enqueue(connection, event_type="ITEM_VERSION_RELEASED", aggregate_id=item.id,
                    dedupe_key=f"release-version:{version_id}", payload={**data, "released": True}, trace_id=trace)
            complete_request(connection, slot, trace)
        return result(trace, data)

    app.include_router(router)
