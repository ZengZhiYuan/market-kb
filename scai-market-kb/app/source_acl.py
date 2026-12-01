import json
import logging
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Request
from pydantic import Field, StrictBool, model_validator

from app.audit import append_audit
from app.catalog import CatalogRoute, result
from app.dingtalk import DingTalkClient
from app.idempotency import complete_request, reserve_request
from app.ingest import lock_scope_for_run
from app.item_access import ItemAccess, REQUIRED_ACTIONS, ReadAction
from app.item_web_access import lock_item_web_actor, read_item_web_actor
from app.outbox import enqueue
from app.policy_routes import expected_revision, key_digest, replay_response, validate_evidence
from app.source_contract import ExternalID
from app.source_scopes import ConfigModel, Proof, source_invalid, source_missing
from app.web_auth import SESSION_COOKIE, AuthError, auth_connection, digest_token


LOGGER = logging.getLogger(__name__)


class SourceGrant(ConfigModel):
    user: ExternalID = Field(alias="externalUserKey")
    actions: set[ReadAction] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def valid_actions(self):
        if not self.user.isprintable() or any(not REQUIRED_ACTIONS[action] <= self.actions for action in self.actions):
            raise ValueError("Source actions must include their required permissions")
        return self


class VersionACL(ConfigModel):
    version: UUID = Field(alias="versionId")
    grants: list[SourceGrant] = Field(min_length=1, max_length=500)


class SourceACL(ConfigModel):
    proof: Proof = Field(alias="authorizationRef")
    checked_at: datetime = Field(alias="checkedAt")
    valid_until: datetime = Field(alias="validUntil")
    agent_allowed: StrictBool = Field(default=False, alias="agentAllowed")
    versions: list[VersionACL] = Field(max_length=50)

    @model_validator(mode="after")
    def unique_versions_and_users(self):
        if len({entry.version for entry in self.versions}) != len(self.versions):
            raise ValueError("Each archived version can be approved once per snapshot")
        for version in self.versions:
            if len({grant.user for grant in version.grants}) != len(version.grants):
                raise ValueError("Each source user can appear once per version")
            if not self.agent_allowed and any("AGENT_READ" in grant.actions for grant in version.grants):
                raise ValueError("Enable Agent use before granting Agent read")
        return self


def apply_snapshot(access: ItemAccess, item_id: UUID, revision: int, scope, body: SourceACL, trace: str) -> dict:
    item = access.item_for_management(item_id)
    if item.mode != "SOURCE" or item.source_object_id is None or item.state not in {"ACTIVE", "PENDING"}:
        raise AuthError(409, "ITEM_STATE_CONFLICT", "SOURCE_ACL_ITEM_STATE_INVALID", trace)
    if item.revision != revision:
        raise AuthError(409, "REVISION_CONFLICT", "SOURCE_ACL_REVISION_CHANGED", trace)
    connection = access.connection
    row = connection.execute(
        """SELECT o.scope_id,o.source_state,s.acl_max_age_seconds,s.authorization_expires_at
           FROM public.source_object o JOIN public.source_scope s ON o.scope_id=s.id WHERE o.id=%s FOR SHARE OF o""",
        (item.source_object_id,),
    ).fetchone()
    if row is None or row[0] != scope.id or row[1] != "ACTIVE" or scope.space_id != item.space_id:
        raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "SOURCE_ACL_OBJECT_INACTIVE", trace)
    if any(point.utcoffset() is None for point in (body.checked_at, body.valid_until)) or not body.checked_at <= access.now < body.valid_until:
        raise source_invalid(trace, "SOURCE_ACL_TIMESTAMPS_INVALID")
    if (row[2] is not None and body.valid_until - body.checked_at > timedelta(seconds=row[2])) or (row[3] is not None and body.valid_until > row[3]):
        raise source_invalid(trace, "SOURCE_ACL_VALIDITY_OUTSIDE_SCOPE")
    if item.checked_at is not None and body.checked_at < item.checked_at:
        raise AuthError(409, "REVISION_CONFLICT", "SOURCE_ACL_OBSERVATION_SUPERSEDED", trace)

    versions = {spec.version for spec in body.versions}
    employee_archive = ""
    arguments = [item.id, list(versions), item.source_object_id, scope.id]
    if access.local_source_identity:
        employee_archive = """OR EXISTS (SELECT FROM public.dws_archive_output d
                              WHERE d.scope_id=%s AND d.item_id=v.item_id AND d.version_id=v.id)"""
        arguments.append(scope.id)
    archive = connection.execute(
        f"""SELECT v.id,v.version_no FROM public.kb_version v WHERE v.item_id=%s AND v.id=ANY(%s::uuid[])
           AND (EXISTS (SELECT FROM public.ingest_item a JOIN public.ingest_run r ON a.run_id=r.id
                       WHERE a.item_id=v.item_id AND a.version_id=v.id AND a.source_object_id=%s
                         AND r.scope_id=%s AND a.state='STORED')
                {employee_archive})
           ORDER BY v.version_no DESC""",
        arguments,
    ).fetchall()
    if len(archive) != len(versions):
        raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "SOURCE_ACL_VERSION_NOT_ARCHIVED", trace)

    external = {grant.user for entry in body.versions for grant in entry.grants}
    if access.local_source_identity:
        verified_links = connection.execute(
            """
            SELECT l.external_user_key,l.id,l.verified_at FROM public.source_user_link l JOIN public.kb_user u ON l.user_id=u.id
            WHERE l.connection_id=%s AND l.external_user_key=ANY(%s::text[]) AND l.state='VERIFIED' AND u.status='ACTIVE'
            FOR SHARE OF l
            """, (scope.connection_id, list(external)),
        ).fetchall()
        if any(verified_at > body.checked_at for _, _, verified_at in verified_links):
            raise AuthError(409, "REVISION_CONFLICT", "SOURCE_ACL_BINDING_CHANGED", trace,
                            public_message="来源账号绑定已变化，请重新核验资料权限。")
        mapping = {key: link for key, link, _ in verified_links}
    else:
        mapping = dict(connection.execute(
            """SELECT l.external_user_key,l.id FROM public.source_user_link l JOIN public.org_user u ON l.user_id=u.id
               WHERE l.connection_id=%s AND l.external_user_key=ANY(%s::text[]) AND l.state='VERIFIED' AND u.corp_id=%s AND u.status='ACTIVE'
               FOR SHARE OF l""", (scope.connection_id, list(external), access.corp_id),
        ).fetchall())
    if external != mapping.keys():
        raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "SOURCE_ACL_USER_NOT_VERIFIED", trace)

    connection.execute("DELETE FROM public.kb_item_grant WHERE item_id=%s", (item.id,))
    rows = [(item.id, mapping[grant.user], entry.version, action) for entry in body.versions
            for grant in entry.grants for action in sorted(grant.actions)]
    with connection.cursor() as cursor:
        cursor.executemany("""INSERT INTO public.kb_item_grant (item_id,source_user_link_id,version_id,action)
                              VALUES (%s,%s,%s,%s)""", rows)
    released = connection.execute(
        """UPDATE public.kb_version SET released_at=clock_timestamp() WHERE id=ANY(%s::uuid[]) AND released_at IS NULL RETURNING id""",
        (list(versions),),
    ).fetchall()
    published = archive[0][0] if archive else None
    state = "ACTIVE" if published else "PENDING"
    updated, = connection.execute(
        """UPDATE public.kb_item SET state=%s,current_version_id=%s,agent_allowed=%s,policy_evidence_ref=%s,policy_checked_at=%s,
                  policy_valid_until=%s,revision=revision+1,updated_at=clock_timestamp() WHERE id=%s RETURNING revision""",
        (state, published, body.agent_allowed and bool(published), body.proof, body.checked_at, body.valid_until, item.id),
    ).fetchone()
    for (key,) in released:
        enqueue(connection, event_type="ITEM_VERSION_RELEASED", aggregate_id=item.id, dedupe_key=f"release-version:{key}",
                trace_id=trace, payload={"versionId": str(key), "itemId": str(item.id), "revision": updated, "released": True})
    enqueue(connection, event_type="ITEM_POLICY_CHANGED", aggregate_id=item.id, dedupe_key=f"source-acl:{item.id}:{updated}",
            payload={"itemId": str(item.id), "revision": updated, "state": state}, trace_id=trace)
    return {"id": str(item.id), "state": state, "revision": updated, "versionId": str(published) if published else None}


def register_source_acl(app: FastAPI, app_url: str, oauth: DingTalkClient | None) -> None:
    router = APIRouter(route_class=CatalogRoute)

    @router.put("/api/v1/items/{identity}/source-acl")
    def put_acl(request: Request, identity: UUID, spec: SourceACL):
        trace = uuid4().hex
        corp_id = oauth.config.corp_id if oauth is not None else None
        key, revision = key_digest(request, trace), expected_revision(request, trace)
        validate_evidence(spec.proof, trace)
        payload = spec.model_dump(mode="json")
        for version in payload["versions"]:
            for grant in version["grants"]:
                grant["actions"].sort()
        fingerprint = digest_token(json.dumps([str(identity), revision, payload], sort_keys=True))
        with auth_connection(app_url, trace, failure_reason="SOURCE_ACL_DATABASE_ERROR") as connection, connection.transaction():
            actor = lock_item_web_actor(connection, oauth, request, trace, module="source_acl")
            old = ItemAccess(connection, corp_id, actor.user_id, trace).item_for_management(identity)
            scope_row = connection.execute("SELECT scope_id FROM public.source_object WHERE id=%s", (old.source_object_id,)).fetchone()
            if scope_row is None:
                raise source_missing(trace, "SOURCE_ACL_OBJECT_NOT_FOUND")
            scope = lock_scope_for_run(connection, scope_row[0], trace)
            connection.execute("SELECT id FROM public.kb_space WHERE id=%s FOR NO KEY UPDATE", (old.space_id,)).fetchone()
            connection.execute("SELECT id FROM public.kb_item WHERE id=%s FOR NO KEY UPDATE", (identity,)).fetchone()
            read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
            access = ItemAccess(connection, corp_id, actor.user_id, trace)
            access.item_for_management(identity)
            slot = (actor.user_id, "SOURCE_ACL_SET", key)
            replay = reserve_request(connection, slot, fingerprint, trace, "SOURCE_ACL")
            if replay:
                return result(replay, replay_response(connection, slot, replay, trace))
            data = apply_snapshot(access, identity, revision, scope, spec, trace)
            append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, space_id=scope.space_id,
                         resource_id=identity, action=slot[1], result="SUCCESS", trace_id=trace,
                         details={"response": data, "versionCount": len(spec.versions), "requestDigest": fingerprint})
            complete_request(connection, slot, trace)
        LOGGER.info("source_acl_written trace_id=%s item_id=%s actor_user_id=%s revision=%s version_count=%s",
                    trace, identity, actor.user_id, data["revision"], len(spec.versions))
        return result(trace, data)

    app.include_router(router)
