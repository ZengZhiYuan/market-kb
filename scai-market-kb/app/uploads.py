import json
from contextlib import contextmanager
from datetime import datetime
from typing import Annotated, Literal, NamedTuple
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from psycopg import Connection
from psycopg.types.json import Jsonb

from app.audit import append_audit
from app.catalog import CatalogRoute, require_folder_creation, result
from app.dingtalk import DingTalkClient
from app.idempotency import complete_request, request_key_digest, reserve_request
from app.item_access import ItemAccess
from app.item_web_access import lock_item_web_actor, read_item_web_actor
from app.module_access import require_module
from app.naming_rules import NamingValues, Revision, original_name, read_rule, upload_title
from app.object_storage import ObjectStore, StorageError, matches_upload_staging_key, object_key
from app.outbox import enqueue
from app.source_contract import Provider
from app.upload_validation import FORMATS, MAX_JSON_BYTES
from app.upload_classification import Analysis
from app.workbuddy_auth import WorkBuddyConfig, read_agent_actor, UPLOAD_SCOPE
from app.tag_routes import Decision, classifications, decide
from app.web_auth import SESSION_COOKIE, AuthError, auth_connection, digest_token

PART_SIZE = 8 * 1024 * 1024
MAX_SIZE = 1024 * 1024 * 1024
UPLOAD_VERIFY = "UPLOAD_VERIFY"
DeclaredSource = Provider | Literal["OTHER"]


class UploadSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    space_id: UUID = Field(alias="spaceId")
    parent_id: UUID | None = Field(alias="parentId", default=None)
    target_id: UUID | None = Field(alias="targetItemId", default=None)
    expected_version: UUID | None = Field(alias="expectedVersionId", default=None)
    import_id: UUID | None = Field(alias="importItemId", default=None)
    title: Annotated[str, StringConstraints(strict=True, max_length=255)] = Field(alias="fileName")
    content_type: Annotated[str, StringConstraints(strict=True, max_length=120)] = Field(alias="contentType")
    size: int = Field(alias="sizeBytes", strict=True, ge=1, le=MAX_SIZE)
    sha256: Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]
    declared_source_platform: DeclaredSource | None = Field(alias="declaredSourcePlatform", default=None)
    normalize_name: bool = Field(alias="normalizeName", default=True, strict=True)
    naming_values: NamingValues = Field(alias="namingValues", default_factory=dict)
    naming_revision: Revision | None = Field(alias="namingRevision", default=None)
    auto_tag: bool = Field(alias="autoTag", default=True, strict=True)
    agent_tags: Analysis | None = Field(alias="analysis", default=None)


class Part(BaseModel):
    model_config = ConfigDict(extra="forbid")
    partNumber: int = Field(strict=True, ge=1, le=MAX_SIZE // PART_SIZE)
    eTag: Annotated[str, StringConstraints(strict=True, pattern=r'^(?:[0-9A-Fa-f]{32}|"[0-9A-Fa-f]{32}")$')]


class PartsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    partNumbers: list[Annotated[int, Field(strict=True, ge=1)]] = Field(min_length=1, max_length=MAX_SIZE // PART_SIZE)


class CompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    parts: list[Part] = Field(default_factory=list, max_length=MAX_SIZE // PART_SIZE)


class Upload(NamedTuple):
    id: UUID
    user_id: UUID
    space_id: UUID
    parent_id: UUID | None
    target_id: UUID | None
    expected_version: UUID | None
    import_id: UUID | None
    title: str
    content_type: str
    size: int
    sha256: str
    bucket: str | None
    key: str
    multipart_id: str | None
    state: str
    expires: datetime
    version_id: UUID | None
    trace_id: str
    error_code: str | None
    parts: list[dict] | None
    declared_source_platform: DeclaredSource | None

    @property
    def part_count(self) -> int:
        return (self.size + PART_SIZE - 1) // PART_SIZE


class ImportTarget(NamedTuple):
    source_id: UUID
    kind: str
    revision: str | None
    state: str
    locator: dict | None
    run_id: UUID
    scope_id: UUID
    connection_id: UUID
    key: str


def invalid_upload(reason: str, trace_id: str) -> AuthError:
    return AuthError(400, "INVALID_ARGUMENT", reason, trace_id, public_message="上传参数无效。")


def load_upload(connection: Connection, upload_id: UUID, trace_id: str, *, local_identity: bool, lock: bool = False) -> Upload:
    source_column = "declared_source_platform" if local_identity else "NULL"
    row = connection.execute(
        f"""
        SELECT id,user_id,space_id,parent_id,target_item_id,expected_version_id,import_item_id,file_name,
               declared_content_type,declared_size_bytes,declared_sha256,staging_bucket,staging_key,multipart_id,
               state,expires_at,result_version_id,trace_id,error_code,completion_parts,{source_column}
        FROM upload_session WHERE id = %s
        """ + (" FOR NO KEY UPDATE" if lock else ""), (upload_id,),
    ).fetchone()
    if row is None:
        raise AuthError(404, "RESOURCE_NOT_FOUND", "UPLOAD_NOT_FOUND", trace_id)
    return Upload(*row)


def authorize_target(access: ItemAccess, destination: UploadSpec | Upload, *, check_revision: bool = True,
                     lock_import: bool = False) -> ImportTarget | None:
    if access.local_source_identity:
        require_module(access.connection, access.user_id, "upload", access.trace_id)
        if destination.import_id is not None:
            require_module(access.connection, access.user_id, "source_tasks", access.trace_id)
    if isinstance(destination, Upload) and access.user_id != destination.user_id:
        raise access.denied("UPLOAD_NOT_FOUND")
    if destination.import_id is not None:
        if access.space_role(destination.space_id) != "SPACE_ADMIN":
            raise AuthError(403, "ACTION_FORBIDDEN", "UPLOAD_IMPORT_PERMISSION_REQUIRED", access.trace_id)
        row = access.connection.execute(
            """
            SELECT a.source_object_id,a.artifact_kind,a.source_revision_key,a.state,a.source_locator,r.id,s.id,c.id,a.discovered_key
            FROM ingest_item a JOIN ingest_run r ON r.id = a.run_id
            JOIN source_scope s ON s.id = r.scope_id JOIN source_connection c ON c.id = s.connection_id
            JOIN source_object o ON o.id = a.source_object_id AND o.scope_id = s.id
            WHERE a.id = %s AND a.acquisition_mode = 'AUTHORIZED_EXPORT' AND s.space_id = %s
            AND s.parent_id IS NOT DISTINCT FROM %s AND s.state = 'ACTIVE' AND c.state = 'ACTIVE'
            AND o.source_state = 'ACTIVE'
            AND r.scope_revision=s.revision AND r.connection_revision=c.revision
            AND (s.authorization_expires_at IS NULL OR s.authorization_expires_at > clock_timestamp())
            """ + (" FOR NO KEY UPDATE OF a" if lock_import else ""),
            (destination.import_id, destination.space_id, destination.parent_id),
        ).fetchone()
        if row is None:
            raise access.denied("UPLOAD_IMPORT_SCOPE_NOT_FOUND")
        if check_revision and row[3] != "PENDING":
            if row[3] == "STORED":
                raise AuthError(409, "VERSION_CONFLICT", "UPLOAD_IMPORT_ALREADY_STORED", access.trace_id)
            raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "UPLOAD_IMPORT_NOT_AVAILABLE", access.trace_id)
        import_target = ImportTarget(*row)
        if import_target.kind.startswith("MEETING_") and import_target.locator is None:
            raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "INGEST_EXPORT_MEETING_METADATA_INVALID", access.trace_id,
                            public_message="请重新登记会议产物并填写会议场次和时间。")
        if import_target.locator is not None:
            file = import_target.locator["export"]["file"]
            if file is None or (file["sha256"], file["sizeBytes"], file["contentType"]) != (
                destination.sha256, destination.size, destination.content_type,
            ):
                raise AuthError(422, "SOURCE_AUTHORIZATION_REQUIRED", "UPLOAD_IMPORT_DECLARATION_MISMATCH", access.trace_id)
        if destination.parent_id is not None:
            access.read(destination.parent_id)
        return import_target

    if destination.target_id is None:
        require_folder_creation(access, destination.space_id, destination.parent_id)
    else:
        item = access.item(destination.target_id)
        if item.kind != "DOCUMENT" or (item.space_id, item.parent_id) != (destination.space_id, destination.parent_id):
            raise access.denied("UPLOAD_TARGET_NOT_FOUND")
        access.require_manual_write(item.id)
        if check_revision and not access.matches_append_base(item.id, destination.expected_version):
            raise AuthError(409, "VERSION_CONFLICT", "UPLOAD_BASE_VERSION_CHANGED", access.trace_id)
    return None


def lock_destination(connection: Connection, destination: UploadSpec | Upload) -> None:
    connection.execute("SELECT id FROM kb_space WHERE id = %s FOR NO KEY UPDATE", (destination.space_id,)).fetchone()
    ids = [value for value in (destination.parent_id, destination.target_id) if value is not None]
    if ids:
        connection.execute("SELECT id FROM kb_item WHERE id = ANY(%s::uuid[]) ORDER BY id FOR NO KEY UPDATE", (ids,)).fetchall()


def require_key(request: Request, trace_id: str) -> str:
    key = request_key_digest(request)
    if key is None:
        raise invalid_upload("UPLOAD_IDEMPOTENCY_KEY_REQUIRED", trace_id)
    return key


def require_store(store: ObjectStore | None, trace_id: str) -> ObjectStore:
    if store is None:
        raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "UPLOAD_OSS_NOT_CONFIGURED", trace_id)
    return store


def upload_seconds(upload: Upload, now: datetime, trace_id: str) -> int:
    seconds = int((upload.expires - now).total_seconds())
    if upload.state != "CREATED" or seconds <= 0:
        raise AuthError(409, "UPLOAD_STATE_CONFLICT", "UPLOAD_SESSION_NOT_OPEN", trace_id)
    return min(seconds, 600)


def require_upload_location(store: ObjectStore, upload: Upload, trace_id: str) -> None:
    if upload.bucket != store.bucket:
        raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "UPLOAD_OSS_BUCKET_MISMATCH", trace_id)
    if not matches_upload_staging_key(upload.key, upload.id):
        raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "UPLOAD_OSS_KEY_MISMATCH", trace_id)


def initiation_response(store: ObjectStore, upload: Upload, now: datetime, trace_id: str) -> dict:
    seconds = upload_seconds(upload, now, trace_id)
    require_upload_location(store, upload, trace_id)
    data = {"uploadId": str(upload.id), "mode": "MULTIPART" if upload.multipart_id else "SINGLE", "expiresAt": upload.expires.isoformat()}
    if upload.multipart_id:
        data.update(partSize=PART_SIZE, partCount=upload.part_count)
    else:
        data["upload"] = store.sign_put(upload.key, upload.size, seconds, content_type=upload.content_type)
    return data


@contextmanager
def storage_api(trace_id: str):
    try:
        yield
    except StorageError as error:
        raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", error.code, trace_id) from None


def replay_target(connection: Connection, user_id: UUID, action: str, trace: str, trace_id: str) -> UUID:
    row = connection.execute(
        "SELECT resource_id FROM audit_event WHERE trace_id = %s AND actor_user_id = %s AND action = %s AND result = 'SUCCESS'",
        (trace, user_id, action),
    ).fetchone()
    if row is None or row[0] is None:
        raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "UPLOAD_REPLAY_MISSING", trace_id)
    return row[0]


def upload_release_state(connection: Connection, upload: Upload) -> str:
    row = connection.execute(
        """
        SELECT v.released_at, i.state, i.access_mode, i.kind, i.current_version_id,
               (i.source_object_id IS NOT NULL OR i.message_source_object_id IS NOT NULL OR i.meeting_id IS NOT NULL),
               (SELECT id FROM kb_version WHERE item_id = i.id ORDER BY version_no DESC LIMIT 1),
               (SELECT blob_id FROM kb_version WHERE item_id = i.id ORDER BY version_no DESC LIMIT 1),
               EXISTS (SELECT 1 FROM kb_version WHERE item_id = i.id AND derived_from_version_id IS NOT NULL)
        FROM kb_version v JOIN kb_item i ON i.id = v.item_id WHERE v.id = %s
        """,
        (upload.version_id,),
    ).fetchone()
    if row is None:
        return "UNKNOWN"
    released_at, state, access_mode, kind, current, has_source, tail, tail_blob, has_derived = row
    if released_at is not None:
        return "RELEASED"
    if (state == "ACTIVE" and kind == "DOCUMENT" and access_mode == "PUBLISHED" and not has_source
            and not has_derived and current is not None and tail_blob is not None and tail == upload.version_id):
        return "PENDING_RELEASE"
    return "UNKNOWN"


def upload_status(connection: Connection, upload: Upload, now: datetime) -> dict:
    state, error = upload.state, upload.error_code
    if state == "CREATED" and upload.expires <= now:
        state, error = "EXPIRED", "UPLOAD_EXPIRED"
    if state == "VERIFYING":
        row = connection.execute(
            "SELECT error_code FROM outbox_event WHERE dedupe_key = %s AND state = 'FAILED'", (f"upload:{upload.id}",),
        ).fetchone()
        if row is not None:
            state, error = "FAILED", row[0]
    data = {"uploadId": str(upload.id), "state": state, "errorCode": error}
    if upload.version_id is not None:
        item, revision = connection.execute(
            "SELECT i.id,i.revision FROM kb_version v JOIN kb_item i ON v.item_id = i.id WHERE v.id = %s",
            (upload.version_id,),
        ).fetchone()
        data.update(itemId=str(item), versionId=str(upload.version_id), revision=revision)
    return data


def register_uploads(app: FastAPI, database_url: str, oauth: DingTalkClient | None, storage: ObjectStore | None,
                     agent: WorkBuddyConfig | None = None) -> None:
    router = APIRouter(route_class=CatalogRoute, prefix=agent.path_prefix + "/agent" if agent else "")
    corp_id = oauth.config.corp_id if oauth is not None else None
    local_identity = corp_id is None

    @contextmanager
    def authorized(request: Request, trace_id: str, *, write: bool = False):
        with auth_connection(database_url, trace_id, failure_reason="UPLOAD_DATABASE_ERROR") as connection:
            with connection.transaction(), storage_api(trace_id):
                if agent:
                    user, _ = read_agent_actor(connection, request, agent, None, trace_id, required_scope=UPLOAD_SCOPE)
                    if write:
                        connection.execute("SELECT id FROM kb_user WHERE id=%s FOR UPDATE", (user,))
                        read_agent_actor(connection, request, agent, None, trace_id, required_scope=UPLOAD_SCOPE)
                    require_module(connection, user, "upload", trace_id)
                    yield ItemAccess(connection, None, user, trace_id)
                    return
                if write:
                    actor = lock_item_web_actor(connection, oauth, request, trace_id, module="upload")
                else:
                    connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                    actor = read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace_id, module="upload")
                yield ItemAccess(connection, corp_id, actor.user_id, trace_id)

    def check_agent_target(access, target):
        if agent and (target.import_id or access.space_entry(target.space_id)["kind"] == "PERSONAL"):
            raise access.denied("AGENT_UPLOAD_DESTINATION_FORBIDDEN")

    if agent:
        @router.get("/api/v1/spaces/{space_id}/naming-rule")
        def agent_naming_rule(request: Request, space_id: UUID):
            with authorized(request, uuid4().hex) as access:
                if access.space_entry(space_id)["kind"] == "PERSONAL":
                    raise access.denied("AGENT_UPLOAD_DESTINATION_FORBIDDEN")
                return result(access.trace_id, read_rule(access, space_id))

    @router.post("/api/v1/uploads", status_code=201)
    def initiate(request: Request, spec: UploadSpec):
        trace_id = uuid4().hex
        key = require_key(request, trace_id)
        spec.title = original_name(spec.title, trace_id)
        if spec.content_type not in FORMATS or (spec.content_type == "application/json" and spec.size > MAX_JSON_BYTES):
            raise invalid_upload("UPLOAD_FORMAT_NOT_SUPPORTED", trace_id)
        if (spec.target_id is None) != (spec.expected_version is None) or (spec.import_id is not None and spec.target_id is not None):
            raise invalid_upload("UPLOAD_DESTINATION_INVALID", trace_id)
        fields = spec.model_dump(mode="json")
        for option in ("normalize_name", "auto_tag", "agent_tags", "naming_values", "naming_revision"):
            if option not in spec.model_fields_set:
                fields.pop(option)
        if spec.agent_tags is not None and (not agent or not spec.auto_tag):
            raise invalid_upload("UPLOAD_AGENT_ANALYSIS_NOT_ALLOWED", trace_id)
        if spec.declared_source_platform is None:
            # Keep the request fingerprint for sessions created before 0022.
            fields.pop("declared_source_platform")
        elif not local_identity or spec.import_id is not None:
            raise invalid_upload("UPLOAD_DECLARED_SOURCE_NOT_ALLOWED", trace_id)
        fingerprint = digest_token(json.dumps(fields, sort_keys=True))
        with authorized(request, trace_id, write=True) as access:
            connection = access.connection
            check_agent_target(access, spec)
            authorize_target(access, spec, check_revision=False)
            store = require_store(storage, trace_id)
            slot = (access.user_id, "UPLOAD_CREATE", key)
            replay = reserve_request(connection, slot, fingerprint, trace_id, "UPLOAD", status_code=201)
            if replay:
                upload_id = replay_target(connection, access.user_id, slot[1], replay, trace_id)
                upload = load_upload(connection, upload_id, trace_id, local_identity=local_identity)
            else:
                authorize_target(access, spec)
                apply_naming = local_identity and spec.normalize_name and not (spec.import_id or spec.target_id)
                if (spec.naming_values or spec.naming_revision is not None) and not apply_naming:
                    raise invalid_upload("UPLOAD_NAMING_NOT_APPLICABLE", trace_id)
                file_name = upload_title(access, spec) if apply_naming else spec.title
                upload_id = uuid4()
                stage = object_key(f"staging/uploads/{upload_id}")
                multipart = store.start_multipart(stage, spec.content_type) if spec.size > PART_SIZE else None
                connection.execute(
                    """
                    INSERT INTO upload_session (id,user_id,space_id,parent_id,target_item_id,expected_version_id,
                        import_item_id,file_name,declared_content_type,declared_size_bytes,declared_sha256,
                        staging_key,staging_bucket,multipart_id,expires_at,trace_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp()+interval '1 hour',%s)
                    """, (upload_id, access.user_id, spec.space_id, spec.parent_id, spec.target_id, spec.expected_version,
                          spec.import_id, file_name, spec.content_type, spec.size, spec.sha256, stage, store.bucket, multipart, trace_id),
                )
                if local_identity:
                    connection.execute("""UPDATE upload_session SET original_file_name=%s,auto_tag=%s,agent_tags=%s
                                          WHERE id=%s""",
                                       (spec.title, spec.import_id is None and spec.auto_tag,
                                        Jsonb(spec.agent_tags.model_dump()) if spec.agent_tags else None, upload_id))
                if spec.declared_source_platform is not None:
                    connection.execute("UPDATE upload_session SET declared_source_platform=%s WHERE id=%s",
                                       (spec.declared_source_platform, upload_id))
                upload = load_upload(connection, upload_id, trace_id, local_identity=local_identity)
                append_audit(connection, actor_kind="USER", actor_user_id=access.user_id, space_id=spec.space_id, resource_id=upload.id,
                             action=slot[1], result="SUCCESS", trace_id=trace_id,
                             details={"declaredSourcePlatform": upload.declared_source_platform} if upload.declared_source_platform else None)
                complete_request(connection, slot, trace_id, status_code=201)
            return result(replay or trace_id, initiation_response(store, upload, access.now, trace_id), status_code=201)

    @router.post("/api/v1/uploads/{upload_id}/parts")
    def parts(request: Request, upload_id: UUID, body: PartsRequest):
        trace_id = uuid4().hex
        with authorized(request, trace_id, write=True) as access:
            upload = load_upload(access.connection, upload_id, trace_id, local_identity=local_identity)
            check_agent_target(access, upload)
            authorize_target(access, upload)
            seconds = upload_seconds(upload, access.now, trace_id)
            if upload.multipart_id is None or len(set(body.partNumbers)) != len(body.partNumbers) or max(body.partNumbers) > upload.part_count:
                raise invalid_upload("UPLOAD_PART_NUMBERS_INVALID", trace_id)
            store = require_store(storage, trace_id)
            require_upload_location(store, upload, trace_id)
            return result(trace_id, {"parts": [
                {"partNumber": number, **store.sign_put(upload.key, min(PART_SIZE, upload.size - (number - 1) * PART_SIZE),
                                                          seconds, upload_id=upload.multipart_id, part_number=number)}
                for number in sorted(body.partNumbers)
            ]})

    @router.post("/api/v1/uploads/{upload_id}/complete", status_code=202)
    def complete(request: Request, upload_id: UUID, body: CompleteRequest):
        trace_id = uuid4().hex
        key = require_key(request, trace_id)
        manifest = [{"partNumber": part.partNumber, "eTag": '"' + part.eTag.strip('"') + '"'}
                    for part in sorted(body.parts, key=lambda part: part.partNumber)]
        with authorized(request, trace_id, write=True) as access:
            connection = access.connection
            upload = load_upload(connection, upload_id, trace_id, local_identity=local_identity, lock=True)
            check_agent_target(access, upload)
            authorize_target(access, upload, check_revision=False)
            expected = list(range(1, upload.part_count + 1)) if upload.multipart_id else []
            if [part["partNumber"] for part in manifest] != expected:
                raise invalid_upload("UPLOAD_PART_MANIFEST_INVALID", trace_id)
            slot = (access.user_id, "UPLOAD_COMPLETE", key)
            fingerprint = digest_token(json.dumps([str(upload_id), manifest], sort_keys=True))
            replay = reserve_request(connection, slot, fingerprint, trace_id, "UPLOAD", status_code=202)
            if not replay:
                if upload.state == "CREATED":
                    authorize_target(access, upload)
                    upload_seconds(upload, access.now, trace_id)
                    require_upload_location(require_store(storage, trace_id), upload, trace_id)
                    connection.execute("UPDATE upload_session SET state = 'VERIFYING', completion_parts = %s WHERE id = %s",
                                       (Jsonb(manifest), upload.id))
                    enqueue(connection, event_type=UPLOAD_VERIFY, aggregate_id=upload.id, dedupe_key=f"upload:{upload.id}",
                            trace_id=trace_id, payload={"corpId": corp_id})
                elif upload.state not in {"VERIFYING", "COMPLETED"} or upload.parts != manifest:
                    raise AuthError(409, "UPLOAD_STATE_CONFLICT", "UPLOAD_COMPLETION_CONFLICT", trace_id)
                append_audit(connection, actor_kind="USER", actor_user_id=access.user_id, space_id=upload.space_id,
                             resource_id=upload.id, action=slot[1], result="SUCCESS", trace_id=trace_id)
                complete_request(connection, slot, trace_id, status_code=202)
            return result(replay or trace_id, {"uploadId": str(upload_id), "state": "VERIFYING"}, status_code=202)

    @router.get("/api/v1/uploads/{upload_id}")
    def status(request: Request, upload_id: UUID):
        trace_id = uuid4().hex
        with authorized(request, trace_id) as access:
            upload = load_upload(access.connection, upload_id, trace_id, local_identity=local_identity)
            check_agent_target(access, upload)
            authorize_target(access, upload, check_revision=False)
            data = upload_status(access.connection, upload, access.now)
            if local_identity and upload.import_id is None and upload.version_id is not None:
                data["releaseState"] = upload_release_state(access.connection, upload)
                # A draft can be pending release. Its uploader can check upload progress;
                # classification details follow the version read permission.
                if any(v.version_id == upload.version_id for v in access.readable_versions(UUID(data["itemId"]))):
                    data["classification"] = classifications(access.connection,[upload.version_id],access.user_id)[upload.version_id]
            return result(trace_id, data)

    @router.post("/api/v1/uploads/{upload_id}/suggestions/{suggestion_id}")
    def decide_tag(request: Request, upload_id: UUID, suggestion_id: UUID, body: Decision):
        trace = uuid4().hex
        with authorized(request, trace, write=True) as access:
            upload = load_upload(access.connection, upload_id, trace, local_identity=local_identity)
            check_agent_target(access, upload)
            authorize_target(access, upload, check_revision=False)
            if not local_identity or not access.connection.execute(
                "SELECT 1 FROM kb_tag_suggestion WHERE id=%s AND version_id=%s", (suggestion_id,upload.version_id),
            ).fetchone():
                raise access.denied("TAG_SUGGESTION_NOT_FOUND")
            return result(trace, decide(access, suggestion_id, body.accept))

    if agent:
        @router.get("/api/v1/upload-tags")
        def library(request: Request, space_id: Annotated[UUID, Query(alias="spaceId")]):
            trace = uuid4().hex
            with authorized(request,trace) as access:
                destination = access.space_entry(space_id)
                if destination["kind"] == "PERSONAL" or destination["role"] != "SPACE_ADMIN":
                    raise access.denied("AGENT_UPLOAD_DESTINATION_FORBIDDEN")
                tags = [row[0] for row in access.connection.execute(
                    "SELECT name FROM kb_tag WHERE space_id=%s AND active ORDER BY name_key", (space_id,)
                )]
                return result(trace, {"tags": tags})
        app.state.agent_upload_operations[agent.mcp_path] = {
            "begin": initiate, "parts": parts, "complete": complete, "status": status, "decide": decide_tag, "tags": library, "naming": agent_naming_rule,
        }
    app.include_router(router)
