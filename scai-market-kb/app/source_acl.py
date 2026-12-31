import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Query, Request
from pydantic import Field, StrictBool, model_validator

from app.audit import append_audit
from app.catalog import CatalogRoute, result
from app.dingtalk import DingTalkClient
from app.idempotency import complete_request, reserve_request
from app.ingest import lock_scope_for_run
from app.item_access import Item, ItemAccess, REQUIRED_ACTIONS, ReadAction
from app.item_web_access import item_web_access, lock_item_web_actor, read_item_web_actor
from app.outbox import enqueue
from app.policy_routes import expected_revision, key_digest, replay_response, validate_evidence
from app.source_contract import ExternalID
from app.source_scopes import ConfigModel, Proof, source_invalid, source_missing
from app.web_auth import SESSION_COOKIE, AuthError, auth_connection, digest_token


LOGGER = logging.getLogger(__name__)
SNAPSHOT_DIGEST_HEADER = "X-Source-ACL-Digest"
MAX_VERSIONS = 50
MAX_GRANTS_PER_VERSION = 500
ACTION_ORDER = ("VIEW", "PREVIEW", "DOWNLOAD", "AGENT_READ")
DIGEST_PATTERN = re.compile(r"[0-9a-f]{64}")
REVIEW_CURSOR_PATTERN = re.compile(r"([A-Za-z0-9_-]{1,2048})\.([0-9a-f]{64})")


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
           FROM source_object o JOIN source_scope s ON o.scope_id=s.id WHERE o.id=%s FOR SHARE OF o""",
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
        employee_archive = """OR EXISTS (SELECT FROM dws_archive_output d
                              WHERE d.scope_id=%s AND d.item_id=v.item_id AND d.version_id=v.id)"""
        arguments.append(scope.id)
    archive = connection.execute(
        f"""SELECT v.id,v.version_no FROM kb_version v WHERE v.item_id=%s AND v.id=ANY(%s::uuid[])
           AND (EXISTS (SELECT FROM ingest_item a JOIN ingest_run r ON a.run_id=r.id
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
            SELECT l.external_user_key,l.id,l.verified_at FROM source_user_link l JOIN kb_user u ON l.user_id=u.id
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
            """SELECT l.external_user_key,l.id FROM source_user_link l JOIN org_user u ON l.user_id=u.id
               WHERE l.connection_id=%s AND l.external_user_key=ANY(%s::text[]) AND l.state='VERIFIED' AND u.corp_id=%s AND u.status='ACTIVE'
               FOR SHARE OF l""", (scope.connection_id, list(external), access.corp_id),
        ).fetchall())
    if external != mapping.keys():
        raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "SOURCE_ACL_USER_NOT_VERIFIED", trace)

    connection.execute("DELETE FROM kb_item_grant WHERE item_id=%s", (item.id,))
    rows = [(item.id, mapping[grant.user], entry.version, action) for entry in body.versions
            for grant in entry.grants for action in sorted(grant.actions)]
    with connection.cursor() as cursor:
        cursor.executemany("""INSERT INTO kb_item_grant (item_id,source_user_link_id,version_id,action)
                              VALUES (%s,%s,%s,%s)""", rows)
    released = connection.execute(
        """UPDATE kb_version SET released_at=clock_timestamp() WHERE id=ANY(%s::uuid[]) AND released_at IS NULL RETURNING id""",
        (list(versions),),
    ).fetchall()
    published = archive[0][0] if archive else None
    state = "ACTIVE" if published else "PENDING"
    updated, = connection.execute(
        """UPDATE kb_item SET state=%s,current_version_id=%s,agent_allowed=%s,policy_evidence_ref=%s,policy_checked_at=%s,
                  policy_valid_until=%s,revision=revision+1,updated_at=clock_timestamp() WHERE id=%s RETURNING revision""",
        (state, published, body.agent_allowed and bool(published), body.proof, body.checked_at, body.valid_until, item.id),
    ).fetchone()
    for (key,) in released:
        enqueue(connection, event_type="ITEM_VERSION_RELEASED", aggregate_id=item.id, dedupe_key=f"release-version:{key}",
                trace_id=trace, payload={"versionId": str(key), "itemId": str(item.id), "revision": updated, "released": True})
    enqueue(connection, event_type="ITEM_POLICY_CHANGED", aggregate_id=item.id, dedupe_key=f"source-acl:{item.id}:{updated}",
            payload={"itemId": str(item.id), "revision": updated, "state": state}, trace_id=trace)
    return {"id": str(item.id), "state": state, "revision": updated, "versionId": str(published) if published else None}


def source_snapshot_digest(item: Item, scope: dict, grants: list[dict]) -> str:
    """对资料修订、范围/连接修订、版本、绑定、核验时间、状态及动作求稳定摘要。"""
    normalized = []
    for row in grants:
        normalized.append({
            "versionId": str(row["versionId"]) if row.get("versionId") else None,
            "action": row.get("action"),
            "linkId": str(row["linkId"]) if row.get("linkId") else None,
            "externalUserKey": row.get("externalUserKey"),
            "userId": str(row["userId"]) if row.get("userId") else None,
            "verifiedAt": row.get("verifiedAt"),
            "linkState": row.get("linkState"),
            "accountStatus": row.get("accountStatus"),
        })
    normalized.sort(key=lambda entry: (
        entry["versionId"] or "", entry["externalUserKey"] or "", entry["linkId"] or "",
        entry["action"] or "", entry["userId"] or "",
    ))
    payload = {
        "itemId": str(item.id),
        "revision": item.revision,
        "scopeId": str(scope["scopeId"]),
        "scopeRevision": scope["scopeRevision"],
        "connectionRevision": scope["connectionRevision"],
        "grants": normalized,
    }
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")).hexdigest()


def snapshot_digest_header(request: Request, trace: str) -> str | None:
    values = request.headers.getlist(SNAPSHOT_DIGEST_HEADER)
    if len(values) > 1:
        raise AuthError(400, "INVALID_ARGUMENT", "SOURCE_ACL_SNAPSHOT_HEADER_INVALID", trace,
                        public_message="来源授权快照摘要请求头无效。")
    if not values:
        return None
    value = values[0]
    if not DIGEST_PATTERN.fullmatch(value):
        raise AuthError(400, "INVALID_ARGUMENT", "SOURCE_ACL_SNAPSHOT_HEADER_INVALID", trace,
                        public_message="来源授权快照摘要请求头无效。")
    return value


def source_acl_scope(access: ItemAccess, item: Item) -> dict:
    if item.mode != "SOURCE" or item.source_object_id is None:
        raise AuthError(409, "ITEM_STATE_CONFLICT", "SOURCE_ACL_ITEM_STATE_INVALID", access.trace_id)
    if item.state not in {"ACTIVE", "PENDING"}:
        raise AuthError(409, "ITEM_STATE_CONFLICT", "SOURCE_ACL_ITEM_STATE_INVALID", access.trace_id)
    row = access.connection.execute(
        """SELECT o.scope_id, o.source_state, s.space_id, s.state, s.revision, c.revision, c.state,
                  s.authorization_expires_at, s.acl_max_age_seconds, k.active, k.kind
           FROM source_object o JOIN source_scope s ON s.id=o.scope_id
           JOIN source_connection c ON c.id=o.connection_id
           JOIN kb_space k ON k.id=s.space_id WHERE o.id=%s""",
        (item.source_object_id,),
    ).fetchone()
    if row is None:
        raise source_missing(access.trace_id, "SOURCE_ACL_OBJECT_NOT_FOUND")
    (scope_id, object_state, space_id, scope_state, scope_revision, connection_revision,
     connection_state, expires_at, acl_max_age, active, kind) = row
    if (object_state != "ACTIVE" or space_id != item.space_id or scope_state != "ACTIVE"
            or connection_state != "ACTIVE" or not active or kind not in {"GROUP", "PARK"}
            or (expires_at is not None and expires_at <= access.now)):
        raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "SOURCE_ACL_SCOPE_INACTIVE", access.trace_id)
    return {
        "scopeId": scope_id, "scopeRevision": scope_revision, "connectionRevision": connection_revision,
        "authorizationExpiresAt": expires_at, "aclMaxAgeSeconds": acl_max_age,
    }


def grant_rows_for_snapshot(access: ItemAccess, item: Item) -> list[dict]:
    if access.local_source_identity:
        account_join = "LEFT JOIN kb_user u ON u.id=l.user_id"
        params = (item.id,)
    else:
        account_join = "LEFT JOIN org_user u ON u.id=l.user_id AND u.corp_id=%s"
        params = (access.corp_id, item.id)
    rows = access.connection.execute(
        f"""SELECT g.version_id, v.version_no, g.action, g.source_user_link_id,
                   l.external_user_key, l.state, l.user_id, l.verified_at, u.status
            FROM kb_item_grant g
            LEFT JOIN kb_version v ON v.id=g.version_id AND v.item_id=g.item_id
            LEFT JOIN source_user_link l ON l.id=g.source_user_link_id
            {account_join}
            WHERE g.item_id=%s
            ORDER BY g.version_id NULLS FIRST, g.action, g.source_user_link_id""",
        params,
    ).fetchall()
    return [
        {
            "versionId": version_id, "versionNo": version_no, "action": action, "linkId": link_id,
            "externalUserKey": external_key, "linkState": link_state, "userId": user_id,
            "verifiedAt": verified_at.isoformat() if verified_at is not None else None,
            "accountStatus": account_status,
        }
        for version_id, version_no, action, link_id, external_key, link_state, user_id, verified_at, account_status in rows
    ]


def read_source_snapshot(access: ItemAccess, identity: UUID) -> dict:
    """返回审核所需的当前来源授权清单；不包含正文、凭据或无关员工目录。"""
    item = access.item_for_management(identity)
    scope = source_acl_scope(access, item)
    rows = grant_rows_for_snapshot(access, item)
    digest = source_snapshot_digest(item, scope, rows)
    editable = True
    invalid: dict[tuple[str | None, str], dict] = {}
    grouped: dict[UUID, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    version_numbers: dict[UUID, int] = {}

    def mark_invalid(external_key: str | None, reason: str) -> None:
        nonlocal editable
        editable = False
        invalid[(external_key, reason)] = {"externalUserKey": external_key, "reason": reason}

    for row in rows:
        if row["versionId"] is None or row["versionNo"] is None:
            editable = False
            continue
        if row["action"] not in REQUIRED_ACTIONS:
            editable = False
            continue
        key = row["externalUserKey"]
        if row["linkId"] is None or key is None:
            mark_invalid(key, "LINK_MISSING")
            continue
        if row["linkState"] != "VERIFIED":
            mark_invalid(key, "LINK_REVOKED" if row["linkState"] == "REVOKED" else "LINK_INACTIVE")
        elif row["accountStatus"] != "ACTIVE":
            mark_invalid(key, "ACCOUNT_INACTIVE")
        grouped[row["versionId"]][key].add(row["action"])
        version_numbers[row["versionId"]] = row["versionNo"]

    versions = []
    for version_id in sorted(grouped, key=lambda value: (version_numbers[value], str(value))):
        grants = []
        for key in sorted(grouped[version_id]):
            actions = [action for action in ACTION_ORDER if action in grouped[version_id][key]]
            action_set = set(actions)
            if any(not REQUIRED_ACTIONS[action] <= action_set for action in actions):
                editable = False
            if "AGENT_READ" in action_set and not item.agent_allowed:
                editable = False
            grants.append({"externalUserKey": key, "actions": actions})
        if len(grants) > MAX_GRANTS_PER_VERSION:
            editable = False
            grants = grants[:MAX_GRANTS_PER_VERSION]
        versions.append({"versionId": str(version_id), "grants": grants})
    if len(grouped) > MAX_VERSIONS:
        editable = False
        versions = versions[:MAX_VERSIONS]

    invalid_links = sorted(invalid.values(), key=lambda entry: (entry["externalUserKey"] or "", entry["reason"]))
    valid_until_limit = None
    if scope["aclMaxAgeSeconds"] is not None:
        valid_until_limit = access.now + timedelta(seconds=scope["aclMaxAgeSeconds"])
    expires_at = scope["authorizationExpiresAt"]
    if expires_at is not None and (valid_until_limit is None or expires_at < valid_until_limit):
        valid_until_limit = expires_at
    return {
        "itemId": str(item.id),
        "revision": item.revision,
        "snapshotDigest": digest,
        "checkedAt": item.checked_at.isoformat() if item.checked_at is not None else None,
        "validUntil": item.valid_until.isoformat() if item.valid_until is not None else None,
        "validUntilLimit": valid_until_limit.isoformat() if valid_until_limit is not None else None,
        "agentAllowed": item.agent_allowed,
        "editable": editable,
        "versions": versions,
        "invalidLinks": invalid_links,
    }


def encode_review_cursor(secret: str, user_id: UUID, space_id: UUID, item_id: UUID, version_id: UUID) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(
        ["source-reviews-v1", str(user_id), str(space_id), item_id.hex, version_id.hex],
        separators=(",", ":"),
    ).encode("ascii")).decode("ascii").rstrip("=")
    signature = hmac.digest(secret.encode("utf-8"), payload.encode("ascii"), "sha256").hex()
    return f"{payload}.{signature}"


def decode_review_cursor(token: str, secret: str, user_id: UUID, space_id: UUID, trace: str) -> tuple[UUID, UUID]:
    invalid = AuthError(400, "INVALID_ARGUMENT", "SOURCE_REVIEW_CURSOR_INVALID", trace,
                        public_message="审核列表游标无效，请重新加载列表。")
    match = REVIEW_CURSOR_PATTERN.fullmatch(token)
    if match is None:
        raise invalid
    payload, signature = match.groups()
    expected = hmac.digest(secret.encode("utf-8"), payload.encode("ascii"), "sha256").hex()
    if not hmac.compare_digest(signature, expected):
        raise invalid
    try:
        padded = payload + "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        if (not isinstance(data, list) or len(data) != 5 or data[0] != "source-reviews-v1"
                or data[1] != str(user_id) or data[2] != str(space_id)):
            raise ValueError
        return UUID(hex=data[3]), UUID(hex=data[4])
    except (ValueError, TypeError, binascii.Error):
        raise invalid from None


def review_history_evidence(connection, item_ids: list[UUID]) -> dict[UUID, set[UUID]]:
    """根据 SOURCE_ACL_SET 审计中登记的版本清单识别明确收回的版本。"""
    if not item_ids:
        return {}
    rows = connection.execute(
        """SELECT resource_id, details -> 'versionIds'
           FROM audit_event WHERE action = 'SOURCE_ACL_SET' AND result = 'SUCCESS'
             AND resource_id = ANY(%s::uuid[])
           ORDER BY created_at DESC, id DESC""",
        (item_ids,),
    ).fetchall()
    histories: dict[UUID, list] = defaultdict(list)
    for item_id, version_ids in rows:
        histories[item_id].append(version_ids if isinstance(version_ids, list) else None)
    revoked: dict[UUID, set[UUID]] = {}
    for item_id, history in histories.items():
        latest = history[0]
        if latest is None:
            continue
        latest_set = set(str(value) for value in latest)
        earlier = set()
        for entry in history[1:]:
            if isinstance(entry, list):
                earlier.update(str(value) for value in entry)
        revoked[item_id] = {UUID(value) for value in earlier - latest_set if _is_uuid(value)}
    return revoked


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def list_review_items(
    access: ItemAccess, cursor_secret: str, space_id: UUID, cursor: str | None, limit: int, trace: str,
) -> dict:
    space = access.space_entry(space_id)
    if space["kind"] not in {"GROUP", "PARK"} or space["role"] != "SPACE_ADMIN":
        raise AuthError(403, "ACTION_FORBIDDEN", "SOURCE_REVIEW_SPACE_ADMIN_REQUIRED", trace,
                        public_message="当前账号无权审核该空间的来源资料。")
    anchor = decode_review_cursor(cursor, cursor_secret, access.user_id, space_id, trace) if cursor else None
    params: list = [space_id, space_id, space_id, space_id]
    cursor_sql = ""
    if anchor is not None:
        cursor_sql = "AND (archived.item_id, archived.version_id) > (%s, %s)"
        params.extend(anchor)
    params.append(limit + 1)
    rows = access.connection.execute(
        f"""
        WITH archived AS (
            SELECT a.item_id, a.version_id
            FROM ingest_item a JOIN ingest_run r ON r.id = a.run_id
            JOIN source_scope s ON s.id = r.scope_id
            JOIN kb_item i ON i.id = a.item_id
            WHERE a.state = 'STORED' AND s.space_id = %s AND i.space_id = %s
            UNION
            SELECT d.item_id, d.version_id
            FROM dws_archive_output d
            JOIN source_scope s2 ON s2.id = d.scope_id
            JOIN kb_item i2 ON i2.id = d.item_id
            WHERE s2.space_id = %s AND i2.space_id = %s
        )
        SELECT archived.item_id, archived.version_id, i.revision, i.access_mode, i.state,
               i.policy_valid_until, i.policy_checked_at, v.released_at,
               o.source_state, sc.state, sc.authorization_expires_at, sc.acl_max_age_seconds,
               con.state, sp.active, sp.kind, (o.id IS NOT NULL)
        FROM archived
        JOIN kb_item i ON i.id = archived.item_id
        JOIN kb_version v ON v.id = archived.version_id AND v.item_id = archived.item_id
        LEFT JOIN source_object o ON o.id = i.source_object_id
        LEFT JOIN source_scope sc ON sc.id = o.scope_id
        LEFT JOIN source_connection con ON con.id = o.connection_id
        LEFT JOIN kb_space sp ON sp.id = sc.space_id
        WHERE true {cursor_sql}
        ORDER BY archived.item_id, archived.version_id
        LIMIT %s
        """,
        tuple(params),
    ).fetchall()
    page_rows = rows[:limit]
    item_ids = sorted({row[0] for row in page_rows})
    grant_rows = access.connection.execute(
        """SELECT DISTINCT item_id, version_id FROM kb_item_grant
           WHERE item_id = ANY(%s::uuid[]) AND version_id IS NOT NULL""",
        (item_ids,),
    ).fetchall() if item_ids else []
    granted = {(item_id, version_id) for item_id, version_id in grant_rows}
    revoked = review_history_evidence(access.connection, item_ids) if item_ids else {}
    now = access.now
    items = []
    for (item_id, version_id, revision, mode, state, valid_until, checked_at, released_at,
         source_state, scope_state, authorization_expires_at, acl_max_age,
         connection_state, space_active, space_kind, has_source) in page_rows:
        has_grant = (item_id, version_id) in granted
        source_expired = (
            mode == "SOURCE" and (
                (valid_until is not None and valid_until <= now)
                or (authorization_expires_at is not None and authorization_expires_at <= now)
                or (checked_at is not None and acl_max_age is not None
                    and checked_at <= now - timedelta(seconds=int(acl_max_age)))
            )
        )
        if released_at is None and not has_grant:
            review_state = "PENDING"
        elif source_expired:
            review_state = "EXPIRED"
        elif has_grant:
            review_state = "GRANTED"
        elif version_id in revoked.get(item_id, set()):
            review_state = "REVOKED"
        else:
            review_state = "RECHECK"
        source_active = (
            mode == "SOURCE" and state in {"ACTIVE", "PENDING"} and bool(has_source)
            and source_state == "ACTIVE" and scope_state == "ACTIVE" and connection_state == "ACTIVE"
            and bool(space_active) and space_kind in {"GROUP", "PARK"}
            and (authorization_expires_at is None or authorization_expires_at > now)
        )
        items.append({
            "itemId": str(item_id),
            "versionId": str(version_id),
            "itemRevision": int(revision),
            "reviewState": review_state,
            "canReview": bool(source_active),
        })
    next_cursor = None
    if len(rows) > limit and page_rows:
        last_item, last_version = page_rows[-1][0], page_rows[-1][1]
        next_cursor = encode_review_cursor(cursor_secret, access.user_id, space_id, last_item, last_version)
    return {"items": items, "nextCursor": next_cursor}


def register_source_acl(app: FastAPI, app_url: str, oauth: DingTalkClient | None) -> None:
    router = APIRouter(route_class=CatalogRoute)

    @router.get("/api/v1/admin/source-reviews")
    def source_reviews(
        request: Request, space: UUID = Query(alias="spaceId"),
        cursor: str | None = Query(default=None, max_length=512), limit: int = Query(50, ge=1, le=100),
    ):
        trace = uuid4().hex
        with item_web_access(
            request, app_url, oauth, trace, failure_reason="SOURCE_REVIEW_DATABASE_ERROR",
            module="source_acl", read_only=True,
        ) as (access, cursor_key):
            data = list_review_items(access, cursor_key, space, cursor, limit, trace)
        return result(trace, data)

    @router.get("/api/v1/items/{identity}/source-acl")
    def get_acl(request: Request, identity: UUID):
        trace = uuid4().hex
        with item_web_access(
            request, app_url, oauth, trace, failure_reason="SOURCE_ACL_DATABASE_ERROR", module="source_acl", read_only=True,
        ) as (access, _):
            data = read_source_snapshot(access, identity)
        return result(trace, data)

    @router.put("/api/v1/items/{identity}/source-acl")
    def put_acl(request: Request, identity: UUID, spec: SourceACL):
        trace = uuid4().hex
        corp_id = oauth.config.corp_id if oauth is not None else None
        key, revision = key_digest(request, trace), expected_revision(request, trace)
        snapshot_digest = snapshot_digest_header(request, trace)
        validate_evidence(spec.proof, trace)
        payload = spec.model_dump(mode="json")
        for version in payload["versions"]:
            for grant in version["grants"]:
                grant["actions"].sort()
        fingerprint_input = [str(identity), revision, payload]
        if snapshot_digest is not None:
            fingerprint_input.append(snapshot_digest)
        fingerprint = digest_token(json.dumps(fingerprint_input, sort_keys=True))
        with auth_connection(app_url, trace, failure_reason="SOURCE_ACL_DATABASE_ERROR") as connection, connection.transaction():
            actor = lock_item_web_actor(connection, oauth, request, trace, module="source_acl")
            old = ItemAccess(connection, corp_id, actor.user_id, trace).item_for_management(identity)
            scope_row = connection.execute("SELECT scope_id FROM source_object WHERE id=%s", (old.source_object_id,)).fetchone()
            if scope_row is None:
                raise source_missing(trace, "SOURCE_ACL_OBJECT_NOT_FOUND")
            scope = lock_scope_for_run(connection, scope_row[0], trace)
            connection.execute("SELECT id FROM kb_space WHERE id=%s FOR NO KEY UPDATE", (old.space_id,)).fetchone()
            connection.execute("SELECT id FROM kb_item WHERE id=%s FOR NO KEY UPDATE", (identity,)).fetchone()
            read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
            access = ItemAccess(connection, corp_id, actor.user_id, trace)
            item = access.item_for_management(identity)
            slot = (actor.user_id, "SOURCE_ACL_SET", key)
            replay = reserve_request(connection, slot, fingerprint, trace, "SOURCE_ACL")
            if replay:
                return result(replay, replay_response(connection, slot, replay, trace))
            if item.revision != revision:
                raise AuthError(409, "REVISION_CONFLICT", "SOURCE_ACL_REVISION_CHANGED", trace)
            if snapshot_digest is not None:
                current_scope = source_acl_scope(access, item)
                current_digest = source_snapshot_digest(item, current_scope, grant_rows_for_snapshot(access, item))
                if current_digest != snapshot_digest:
                    raise AuthError(
                        409, "REVISION_CONFLICT", "SOURCE_ACL_SNAPSHOT_CHANGED", trace,
                        public_message="来源授权或员工绑定已变化，请重新核对后再保存。",
                    )
            data = apply_snapshot(access, identity, revision, scope, spec, trace)
            append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, space_id=scope.space_id,
                         resource_id=identity, action=slot[1], result="SUCCESS", trace_id=trace,
                         details={"response": data, "versionCount": len(spec.versions),
                                  "versionIds": sorted(str(entry.version) for entry in spec.versions),
                                  "requestDigest": fingerprint})
            complete_request(connection, slot, trace)
        LOGGER.info("source_acl_written trace_id=%s item_id=%s actor_user_id=%s revision=%s version_count=%s",
                    trace, identity, actor.user_id, data["revision"], len(spec.versions))
        if snapshot_digest is None:
            LOGGER.info("source_acl_snapshot_header_missing trace_id=%s item_id=%s actor_user_id=%s",
                        trace, identity, actor.user_id)
        return result(trace, data)

    app.include_router(router)
