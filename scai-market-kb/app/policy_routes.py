import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from psycopg import Connection
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints

from app.audit import append_audit
from app.dingtalk import DingTalkClient
from app.idempotency import RequestSlot, complete_request, request_key_digest, reserve_request
from app.item_access import Item, ItemAccess, ReadAction
from app.item_web_access import item_web_access, lock_item_web_actor, read_item_web_actor
from app.module_access import effective_modules
from app.outbox import enqueue
from app.web_auth import (
    PRIVATE_HEADERS, SESSION_COOKIE, AuthError, auth_connection, digest_token, lock_web_actor,
    read_web_session, require_oauth,
)

LOGGER = logging.getLogger(__name__)
REVISION_HEADER = re.compile(r'(?:(\d{1,19})|"(\d{1,19})")', re.ASCII)
Evidence = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=512)]


class PolicyGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_type: Literal["USER", "DEPARTMENT", "ROLE"] = Field(alias="subjectType")
    subject_id: UUID = Field(alias="subjectId")
    action: ReadAction
    version_id: UUID | None = Field(default=None, alias="versionId")
    include_descendants: StrictBool = Field(default=False, alias="includeDescendants")


class PolicyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["INHERIT", "SOURCE", "PUBLISHED"]
    authorization_ref: Evidence | None = Field(default=None, alias="authorizationRef")
    agent_allowed: StrictBool = Field(alias="agentAllowed")
    grants: list[PolicyGrant] = Field(max_length=500)


class SourceIdentityUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    external_key: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=256)] = Field(alias="externalUserKey")
    user_id: UUID | None = Field(default=None, alias="userId")
    state: Literal["VERIFIED", "REVOKED"]
    verification_ref: Evidence | None = Field(default=None, alias="verificationRef")


def invalid_request(reason: str, trace_id: str) -> AuthError:
    return AuthError(400, "INVALID_ARGUMENT", reason, trace_id, public_message="资料策略或来源身份请求参数无效。")


def expected_revision(request: Request, trace_id: str) -> int:
    values = request.headers.getlist("If-Match")
    match = REVISION_HEADER.fullmatch(values[0]) if len(values) == 1 else None
    if match is None:
        raise invalid_request("ITEM_POLICY_REVISION_REQUIRED", trace_id)
    revision = int(match[1] or match[2])
    if revision > 2**63 - 1:
        raise invalid_request("ITEM_POLICY_REVISION_INVALID", trace_id)
    return revision


def key_digest(request: Request, trace_id: str) -> str:
    key = request_key_digest(request)
    if key is None:
        raise invalid_request("POLICY_IDEMPOTENCY_KEY_INVALID", trace_id)
    return key


def validate_evidence(reference: str | None, trace_id: str) -> None:
    if reference is not None and not reference.isprintable():
        raise invalid_request("POLICY_EVIDENCE_INVALID", trace_id)


def replay_response(connection: Connection, slot: RequestSlot, stored_trace: str, trace_id: str) -> dict[str, object]:
    row = connection.execute(
        """
        SELECT details -> 'response' FROM audit_event
        WHERE trace_id = %s AND actor_user_id = %s AND action = %s AND result = 'SUCCESS'
        """,
        (stored_trace, slot[0], slot[1]),
    ).fetchone()
    if row is None or not isinstance(row[0], dict):
        raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "POLICY_IDEMPOTENCY_RESULT_MISSING", trace_id)
    return row[0]


def record_change(
    connection: Connection, slot: RequestSlot, trace_id: str, *, space_id: UUID | None, resource_id: UUID,
    before: dict[str, object] | None, after: dict[str, object], response: dict[str, object],
    event_type: str, event_payload: dict[str, object],
) -> None:
    append_audit(
        connection, actor_kind="USER", actor_user_id=slot[0], action=slot[1], result="SUCCESS", trace_id=trace_id,
        space_id=space_id, resource_id=resource_id, details={"before": before, "after": after, "response": response},
    )
    enqueue(
        connection, event_type=event_type, aggregate_id=resource_id, dedupe_key=f"{event_type}:{trace_id}",
        payload=event_payload, trace_id=trace_id,
    )
    complete_request(connection, slot, trace_id)


def validated_grant_rows(
    access: ItemAccess, item: Item, policy: PolicyUpdate, released: set[UUID], trace_id: str,
) -> list[tuple[UUID, UUID | None, UUID | None, bool, ReadAction, UUID | None]]:
    rows = []
    seen = set()
    for grant in policy.grants:
        if grant.version_id is not None and grant.version_id not in released:
            raise invalid_request("ITEM_POLICY_GRANT_VERSION_INVALID", trace_id)
        if grant.include_descendants and grant.subject_type != "DEPARTMENT":
            raise invalid_request("ITEM_POLICY_GRANT_DESCENDANTS_INVALID", trace_id)
        if grant.action == "AGENT_READ" and not policy.agent_allowed:
            raise invalid_request("ITEM_POLICY_AGENT_GRANT_DISABLED", trace_id)
        if grant.subject_type == "USER":
            if access.corp_id is None:
                result = access.connection.execute(
                    "SELECT id FROM kb_user WHERE id=%s AND status='ACTIVE'", (grant.subject_id,),
                ).fetchone()
            else:
                result = access.connection.execute(
                    "SELECT id FROM org_user WHERE id = %s AND corp_id = %s AND status = 'ACTIVE'",
                    (grant.subject_id, access.corp_id),
                ).fetchone()
            user_id, unit_id = grant.subject_id, None
        else:
            if access.corp_id is None:
                raise invalid_request("ITEM_POLICY_LOCAL_USER_REQUIRED", trace_id)
            result = access.connection.execute(
                "SELECT id FROM org_unit WHERE id = %s AND corp_id = %s AND kind = %s AND active",
                (grant.subject_id, access.corp_id, grant.subject_type),
            ).fetchone()
            user_id, unit_id = None, grant.subject_id
        identity = (grant.subject_type, grant.subject_id, grant.action, grant.version_id)
        if result is None or identity in seen:
            raise invalid_request("ITEM_POLICY_GRANT_SUBJECT_INVALID", trace_id)
        seen.add(identity)
        rows.append((item.id, user_id, unit_id, grant.include_descendants, grant.action, grant.version_id))
    return rows


def narrows_local_publication(access: ItemAccess, item: Item, policy: PolicyUpdate) -> bool:
    if (access.corp_id is not None or item.mode != "PUBLISHED" or policy.mode != "PUBLISHED"
            or (policy.agent_allowed and not item.agent_allowed)):
        return False
    if not policy.grants:
        return True
    if policy.authorization_ref != item.evidence_ref:
        return False
    existing = access.connection.execute(
        "SELECT user_id,action,version_id FROM kb_item_grant WHERE item_id=%s AND user_id IS NOT NULL",
        (item.id,),
    ).fetchall()
    return {(grant.subject_id, grant.action, grant.version_id) for grant in policy.grants} <= set(existing)


def set_item_policy(access: ItemAccess, item: Item, policy: PolicyUpdate, trace_id: str) -> int:
    if item.mode == "SOURCE" or policy.mode == "SOURCE":
        raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "ITEM_POLICY_SOURCE_CAPTURE_REQUIRED", trace_id)
    if policy.mode == "INHERIT" and policy.grants:
        raise invalid_request("ITEM_POLICY_INHERIT_GRANTS_INVALID", trace_id)
    validate_evidence(policy.authorization_ref, trace_id)
    if (policy.mode == "PUBLISHED" or policy.agent_allowed) and policy.authorization_ref is None:
        raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "ITEM_POLICY_EVIDENCE_REQUIRED", trace_id)

    releases = access.released_versions(item.id)
    if policy.mode == "INHERIT" and (item.has_source or access.has_derived_versions(item.id)):
        raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "ITEM_POLICY_PROVENANCE_REQUIRED", trace_id)
    released_ids = {version.id for version in releases}
    rows = validated_grant_rows(access, item, policy, released_ids, trace_id)
    if not narrows_local_publication(access, item, policy):
        exact_grants = {grant.version_id for grant in policy.grants}
        targets = released_ids if not exact_grants or None in exact_grants else exact_grants
        downloads = {grant.version_id for grant in policy.grants if grant.action == "DOWNLOAD"}
        inherit_download = policy.mode == "INHERIT" and item.mode != "INHERIT"
        try:
            for version in targets or {None}:
                access.read(item.id, "PREVIEW", version)
                if inherit_download or None in downloads or version in downloads:
                    access.read(item.id, "DOWNLOAD", version)
        except AuthError as error:
            if error.status not in {403, 404}:
                raise
            raise AuthError(403, "ACTION_FORBIDDEN", "ITEM_POLICY_CONTENT_AUTHORIZATION_REQUIRED", trace_id) from None

    connection = access.connection
    connection.execute("DELETE FROM kb_item_grant WHERE item_id = %s", (item.id,))
    if rows:
        with connection.cursor() as cursor:
            cursor.executemany(
                """
                INSERT INTO kb_item_grant (item_id, user_id, unit_id, include_descendants, action, version_id)
                VALUES (%s, %s, %s, %s, %s, %s)
                """, rows,
            )
    return connection.execute(
        """
        UPDATE kb_item SET access_mode = %s, policy_evidence_ref = %s, agent_allowed = %s,
                                  policy_checked_at = NULL, policy_valid_until = NULL,
                                  revision = revision + 1, updated_at = clock_timestamp()
        WHERE id = %s RETURNING revision
        """,
        (policy.mode, policy.authorization_ref, policy.agent_allowed, item.id),
    ).fetchone()[0]


def update_identity(
    connection: Connection, connection_id: UUID, connection_state: str, corp_id: str, actor_id: UUID,
    update: SourceIdentityUpdate, trace_id: str,
) -> tuple[UUID, dict[str, object] | None, dict[str, object]]:
    if not update.external_key.isprintable() or update.external_key.strip() != update.external_key:
        raise invalid_request("SOURCE_LINK_EXTERNAL_KEY_INVALID", trace_id)
    validate_evidence(update.verification_ref, trace_id)
    existing = connection.execute(
        """
        SELECT id, user_id, state FROM source_user_link
        WHERE connection_id = %s AND external_user_key = %s FOR UPDATE
        """,
        (connection_id, update.external_key),
    ).fetchone()
    before = None if existing is None else {
        "state": existing[2], "userId": str(existing[1]) if existing[1] is not None else None,
    }
    if update.state == "REVOKED":
        if existing is None:
            raise AuthError(404, "RESOURCE_NOT_FOUND", "SOURCE_LINK_NOT_FOUND", trace_id)
        link_id, user_id, _ = existing
        if update.user_id is not None and update.user_id != user_id:
            raise invalid_request("SOURCE_LINK_SUBJECT_MISMATCH", trace_id)
        connection.execute("UPDATE source_user_link SET state = 'REVOKED' WHERE id = %s", (link_id,))
    else:
        if connection_state != "ACTIVE" or update.user_id is None or update.verification_ref is None:
            raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "SOURCE_LINK_VERIFICATION_REQUIRED", trace_id)
        target = connection.execute(
            "SELECT id FROM org_user WHERE id = %s AND corp_id = %s AND status = 'ACTIVE'",
            (update.user_id, corp_id),
        ).fetchone()
        if target is None:
            raise AuthError(404, "RESOURCE_NOT_FOUND", "SOURCE_LINK_EMPLOYEE_NOT_FOUND", trace_id)
        if existing is not None and existing[2] == "VERIFIED" and existing[1] != update.user_id:
            raise AuthError(409, "SOURCE_LINK_CONFLICT", "SOURCE_LINK_REVOKE_REQUIRED", trace_id)
        if existing is not None and existing[2] == "REVOKED":
            connection.execute("DELETE FROM kb_item_grant WHERE source_user_link_id = %s", (existing[0],))
        user_id = update.user_id
        (link_id,) = connection.execute(
            """
            INSERT INTO source_user_link
                (connection_id, external_user_key, user_id, state, verification_ref, verified_by, verified_at)
            VALUES (%s, %s, %s, 'VERIFIED', %s, %s, clock_timestamp())
            ON CONFLICT (connection_id, external_user_key) DO UPDATE SET
                user_id = EXCLUDED.user_id, state = EXCLUDED.state, verification_ref = EXCLUDED.verification_ref,
                verified_by = EXCLUDED.verified_by, verified_at = EXCLUDED.verified_at
            RETURNING id
            """,
            (connection_id, update.external_key, user_id, update.verification_ref, actor_id),
        ).fetchone()
    return link_id, before, {"state": update.state, "userId": str(user_id) if user_id is not None else None}


class PolicyRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle = super().get_route_handler()

        async def validate(request: Request) -> Response:
            try:
                return await handle(request)
            except RequestValidationError:
                raise invalid_request("POLICY_REQUEST_INVALID", uuid4().hex) from None

        return validate


POLICY_ACTION_ORDER = {"VIEW": 0, "PREVIEW": 1, "DOWNLOAD": 2, "AGENT_READ": 3}


def read_item_policy(access: ItemAccess, item_id: UUID) -> dict:
    item = access.item(item_id)
    space = access.space_entry(item.space_id)
    if space["kind"] == "PERSONAL":
        raise AuthError(403, "ACTION_FORBIDDEN", "ITEM_POLICY_PERSONAL_ITEM_FORBIDDEN", access.trace_id,
                        public_message="个人资料请使用专用发布流程。")
    if space["role"] != "SPACE_ADMIN":
        access.read(item_id)
        raise AuthError(403, "ACTION_FORBIDDEN", "ITEM_SPACE_ADMIN_REQUIRED", access.trace_id)
    if item.mode == "SOURCE" or item.has_source:
        raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "ITEM_POLICY_SOURCE_CAPTURE_REQUIRED",
                        access.trace_id, public_message="来源资料请通过来源授权审核维护授权。")
    rows = access.connection.execute(
        """SELECT g.user_id, g.unit_id, g.action, g.version_id,
                  CASE WHEN g.user_id IS NOT NULL THEN 'USER'
                       WHEN g.unit_id IS NOT NULL THEN COALESCE(
                           (SELECT kind FROM org_unit WHERE id = g.unit_id), 'USER')
                       ELSE 'USER' END
           FROM kb_item_grant g WHERE g.item_id = %s""",
        (item.id,),
    ).fetchall()
    grants = []
    for user_id, unit_id, action, version_id, subject_type in rows:
        subject_id = user_id if user_id is not None else unit_id
        if subject_id is None:
            continue
        grants.append({
            "subjectType": subject_type, "subjectId": str(subject_id), "action": action,
            "versionId": str(version_id) if version_id is not None else None,
        })
    grants.sort(key=lambda entry: (
        entry["subjectType"], entry["subjectId"], POLICY_ACTION_ORDER.get(entry["action"], 99),
        entry["versionId"] or "",
    ))
    versions = [
        {"versionId": str(version_id), "versionNo": version_no}
        for version_id, version_no in access.connection.execute(
            """SELECT id, version_no FROM kb_version
               WHERE item_id = %s AND released_at IS NOT NULL ORDER BY version_no""",
            (item.id,),
        ).fetchall()
    ]
    if access.local_source_identity:
        can_view_evidence = "source_acl" in set(effective_modules(access.connection, access.user_id))
    else:
        can_view_evidence = True
    data = {
        "itemId": str(item.id), "revision": item.revision, "mode": item.mode,
        "agentAllowed": item.agent_allowed, "grants": grants, "versions": versions,
    }
    if can_view_evidence:
        data["authorizationRef"] = item.evidence_ref
    return data


def register_policy_routes(app: FastAPI, database_url: str, oauth: DingTalkClient | None) -> None:
    router = APIRouter(route_class=PolicyRoute)

    @router.get("/api/v1/items/{item_id}/policy")
    def get_policy(request: Request, item_id: UUID) -> JSONResponse:
        trace_id = uuid4().hex
        with item_web_access(
            request, database_url, oauth, trace_id, failure_reason="ITEM_POLICY_DATABASE_ERROR",
            module="publishing", read_only=True,
        ) as (access, _):
            data = read_item_policy(access, item_id)
        return JSONResponse({"traceId": trace_id, "data": data}, headers=PRIVATE_HEADERS)

    @router.put("/api/v1/items/{item_id}/policy")
    def put_policy(request: Request, item_id: UUID, policy: PolicyUpdate) -> JSONResponse:
        trace_id = uuid4().hex
        corp_id = oauth.config.corp_id if oauth is not None else None
        key = key_digest(request, trace_id)
        revision = expected_revision(request, trace_id)
        fingerprint = digest_token(json.dumps([str(item_id), revision, policy.model_dump(mode="json")], sort_keys=True))
        with (
            auth_connection(database_url, trace_id, failure_reason="ITEM_POLICY_DATABASE_ERROR") as connection,
            connection.transaction(),
        ):
            actor = lock_item_web_actor(connection, oauth, request, trace_id, module="publishing")
            initial = ItemAccess(connection, corp_id, actor.user_id, trace_id).item_for_management(item_id)
            # Serialize writes to policy and catalogue state for this space and item.
            space = connection.execute(
                "SELECT id FROM kb_space WHERE id = %s AND active FOR NO KEY UPDATE", (initial.space_id,),
            ).fetchone()
            target = connection.execute(
                "SELECT id FROM kb_item WHERE id = %s AND space_id = %s FOR NO KEY UPDATE",
                (item_id, initial.space_id),
            ).fetchone()
            if space is None or target is None:
                raise AuthError(404, "RESOURCE_NOT_FOUND", "ITEM_NOT_FOUND", trace_id)
            read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace_id)
            access = ItemAccess(connection, corp_id, actor.user_id, trace_id)
            item = access.item_for_management(item_id)
            slot = (actor.user_id, "ITEM_POLICY_SET", key)
            replay = reserve_request(connection, slot, fingerprint, trace_id, "ITEM_POLICY")
            if replay is not None:
                response = replay_response(connection, slot, replay, trace_id)
            else:
                if item.revision != revision:
                    raise AuthError(409, "REVISION_CONFLICT", "ITEM_POLICY_REVISION_CONFLICT", trace_id)
                new_revision = set_item_policy(access, item, policy, trace_id)
                response = {"itemId": str(item.id), "revision": new_revision}
                record_change(
                    connection, slot, trace_id, space_id=item.space_id, resource_id=item.id,
                    before={"mode": item.mode, "agentAllowed": item.agent_allowed, "revision": item.revision},
                    after={"mode": policy.mode, "agentAllowed": policy.agent_allowed, "revision": new_revision,
                           "grantCount": len(policy.grants), "requestDigest": fingerprint}, response=response,
                    event_type="ITEM_POLICY_CHANGED", event_payload=response,
                )
        LOGGER.info("item_policy_write trace_id=%s result_trace_id=%s item_id=%s actor_user_id=%s",
                    trace_id, replay or trace_id, item_id, actor.user_id)
        return JSONResponse({"traceId": replay or trace_id, "data": response}, headers=PRIVATE_HEADERS)

    if oauth is None:
        app.include_router(router)
        return

    @router.put("/api/v1/admin/sources/{connection_id}/user-links")
    def put_source_identity(request: Request, connection_id: UUID, update: SourceIdentityUpdate) -> JSONResponse:
        trace_id = uuid4().hex
        config = require_oauth(oauth, trace_id).config
        key = key_digest(request, trace_id)
        fingerprint = digest_token(json.dumps([str(connection_id), update.model_dump(mode="json")], sort_keys=True))
        with (
            auth_connection(database_url, trace_id, failure_reason="SOURCE_LINK_DATABASE_ERROR") as connection,
            connection.transaction(),
        ):
            actor = lock_web_actor(connection, config, request, trace_id)
            manager = connection.execute(
                "SELECT user_id FROM kb_system_admin WHERE user_id = %s FOR SHARE", (actor.user_id,),
            ).fetchone()
            if manager is None:
                raise AuthError(403, "ACTION_FORBIDDEN", "SYSTEM_ADMIN_REQUIRED", trace_id)
            row = connection.execute(
                "SELECT state FROM source_connection WHERE id = %s FOR NO KEY UPDATE", (connection_id,),
            ).fetchone()
            if row is None:
                raise AuthError(404, "RESOURCE_NOT_FOUND", "SOURCE_CONNECTION_NOT_FOUND", trace_id)
            read_web_session(connection, config, request.cookies.get(SESSION_COOKIE), trace_id)
            slot = (actor.user_id, "SOURCE_USER_LINK_SET", key)
            replay = reserve_request(connection, slot, fingerprint, trace_id, "SOURCE_LINK")
            if replay is not None:
                response = replay_response(connection, slot, replay, trace_id)
            else:
                link_id, before, after = update_identity(connection, connection_id, row[0], config.corp_id,
                                                         actor.user_id, update, trace_id)
                response = {"id": str(link_id), **after}
                record_change(
                    connection, slot, trace_id, space_id=None, resource_id=link_id, before=before,
                    after={**after, "evidenceDigest": digest_token(update.verification_ref) if update.verification_ref else None},
                    response=response, event_type="SOURCE_USER_LINK_CHANGED",
                    event_payload={"connectionId": str(connection_id), "linkId": str(link_id), "state": update.state},
                )
        LOGGER.info("source_identity_write trace_id=%s result_trace_id=%s connection_id=%s actor_user_id=%s",
                    trace_id, replay or trace_id, connection_id, actor.user_id)
        return JSONResponse({"traceId": replay or trace_id, "data": response}, headers=PRIVATE_HEADERS)

    app.include_router(router)
