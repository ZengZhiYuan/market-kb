import json
import logging
from uuid import UUID

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from psycopg import Connection
from pydantic import Field

from app.idempotency import reserve_request
from app.local_accounts import get_user, require_admin
from app.local_auth import LocalAuthRoute, auth_result
from app.policy_routes import SourceIdentityUpdate, invalid_request, key_digest, record_change, replay_response, validate_evidence
from app.source_contract import ExternalID, Provider
from app.web_auth import AuthError, auth_connection, digest_token


SOURCES_PATH = "/api/v1/admin/sources"
LOGGER = logging.getLogger(__name__)


class LocalSourceIdentityUpdate(SourceIdentityUpdate):
    provider: Provider
    tenant: ExternalID = Field(alias="providerTenantKey")
    user_id: UUID = Field(alias="userId")


def change_link(connection: Connection, source: UUID, active: bool, actor: UUID, update: LocalSourceIdentityUpdate,
                trace: str) -> tuple[UUID, dict | None, dict]:
    if not update.external_key.isprintable() or update.external_key.strip() != update.external_key:
        raise invalid_request("SOURCE_LINK_EXTERNAL_KEY_INVALID", trace)
    validate_evidence(update.verification_ref, trace)
    row = connection.execute(
        """
        SELECT id,user_id,state FROM public.source_user_link
        WHERE connection_id=%s AND external_user_key=%s FOR UPDATE
        """, (source, update.external_key),
    ).fetchone()
    before = None if row is None else {"state": row[2], "userId": str(row[1]) if row[1] else None}
    if update.state == "REVOKED":
        if row is None:
            raise AuthError(404, "RESOURCE_NOT_FOUND", "SOURCE_LINK_NOT_FOUND", trace)
        link, owner, _ = row
        if update.user_id != owner:
            raise AuthError(409, "SOURCE_LINK_CONFLICT", "SOURCE_LINK_SUBJECT_CHANGED", trace,
                            public_message="绑定归属已变化，请刷新后重试。")
        revoked_at, = connection.execute(
            """
            UPDATE public.source_user_link SET state='REVOKED',revoked_at=coalesce(revoked_at,clock_timestamp())
            WHERE id=%s RETURNING revoked_at
            """, (link,),
        ).fetchone()
        connection.execute(
            """
            INSERT INTO public.source_user_revocation (connection_id,user_id,revoked_at) VALUES (%s,%s,%s)
            ON CONFLICT (connection_id,user_id) DO UPDATE
            SET revoked_at=greatest(source_user_revocation.revoked_at,EXCLUDED.revoked_at)
            """, (source, owner, revoked_at),
        )
        connection.execute("DELETE FROM public.kb_item_grant WHERE source_user_link_id=%s", (link,))
    else:
        if not active or not update.verification_ref:
            raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "SOURCE_LINK_VERIFICATION_REQUIRED", trace)
        if get_user(connection, update.user_id, trace)["status"] != "ACTIVE":
            raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "SOURCE_LINK_LOCAL_ACCOUNT_INACTIVE", trace,
                            public_message="请先激活员工的知识库账号。")
        if row is not None and row[2] == "VERIFIED" and row[1] != update.user_id:
            raise AuthError(409, "SOURCE_LINK_CONFLICT", "SOURCE_LINK_REVOKE_REQUIRED", trace)
        if row is not None and row[2] != "VERIFIED":
            connection.execute("DELETE FROM public.kb_item_grant WHERE source_user_link_id=%s", (row[0],))
        link, = connection.execute(
            """
            INSERT INTO public.source_user_link (connection_id,external_user_key,user_id,state,verification_ref,verified_by,verified_at)
            VALUES (%s,%s,%s,'VERIFIED',%s,%s,clock_timestamp())
            ON CONFLICT (connection_id,external_user_key) DO UPDATE
            SET user_id=EXCLUDED.user_id,state='VERIFIED',verification_ref=EXCLUDED.verification_ref,
                verified_by=EXCLUDED.verified_by,verified_at=EXCLUDED.verified_at,revoked_at=NULL
            RETURNING id
            """, (source, update.external_key, update.user_id, update.verification_ref, actor),
        ).fetchone()
    return link, before, {"state": update.state, "userId": str(update.user_id)}


def register_local_source_links(app: FastAPI, database_url: str) -> None:
    router = APIRouter(prefix=SOURCES_PATH, route_class=LocalAuthRoute)

    @router.put("/{connection_id}/user-links")
    def put_link(connection_id: UUID, update: LocalSourceIdentityUpdate, request: Request) -> JSONResponse:
        trace = request.state.trace_id
        key = key_digest(request, trace)
        fingerprint = digest_token(json.dumps([str(connection_id), update.model_dump(mode="json")], sort_keys=True))
        with auth_connection(database_url, trace, failure_reason="SOURCE_LINK_DATABASE_ERROR") as connection, connection.transaction():
            actor = require_admin(connection, request, trace, write=True, target=update.user_id, module="source_identities")
            # The connection lock covers first bind as well as updates of an existing mapping or its ACL.
            source = connection.execute(
                "SELECT provider,provider_tenant_key,state FROM public.source_connection WHERE id=%s FOR NO KEY UPDATE",
                (connection_id,),
            ).fetchone()
            if source is None:
                raise AuthError(404, "RESOURCE_NOT_FOUND", "SOURCE_CONNECTION_NOT_FOUND", trace)
            provider, tenant, state = source
            if (provider, tenant) != (update.provider, update.tenant):
                raise AuthError(409, "SOURCE_CONNECTION_MISMATCH", "SOURCE_LINK_WRONG_TENANT", trace,
                                public_message="平台或租户与来源连接不一致，请核对后重试。")
            slot = (actor.user_id, "SOURCE_USER_LINK_SET", key)
            replay = reserve_request(connection, slot, fingerprint, trace, "SOURCE_LINK")
            if replay is not None:
                return auth_result(replay_response(connection, slot, replay, trace), replay)
            link, before, after = change_link(connection, connection_id, state == "ACTIVE", actor.user_id, update, trace)
            result = {"id": str(link), **after}
            record_change(
                connection, slot, trace, space_id=None, resource_id=link, before=before,
                after={**after, "evidenceDigest": digest_token(update.verification_ref) if update.verification_ref else None},
                response=result, event_type="SOURCE_USER_LINK_CHANGED",
                event_payload={"connectionId": str(connection_id), "linkId": str(link), **after},
            )
        LOGGER.info("local_source_identity_changed trace_id=%s connection_id=%s link_id=%s state=%s", trace, connection_id,
                    link, update.state)
        return auth_result(result, trace)

    app.include_router(router)
