"""Space-owned filename templates used by Web uploads, Agent uploads and previews."""

from contextlib import contextmanager
from datetime import timedelta, timezone
from pathlib import PurePosixPath
from string import Formatter
from typing import Annotated
from unicodedata import normalize
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from app.audit import append_audit
from app.catalog import CatalogRoute, result
from app.item_access import ItemAccess
from app.local_auth import lock_local_web_actor, read_local_session
from app.web_auth import SESSION_COOKIE, AuthError, auth_connection

BUILTIN_FIELDS = {"原名", "空间", "上传人", "日期"}
FORBIDDEN = frozenset('/\\:<>|"?*')
SHANGHAI = timezone(timedelta(hours=8))
Revision = Annotated[int, Field(strict=True, ge=1)]
NamingValues = Annotated[dict[str, str], Field(max_length=54)]


class RuleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: Revision
    pattern: str
    defaults: NamingValues = Field(default_factory=dict)


class RulePreview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fileName: str = Field(min_length=1, max_length=255)
    namingValues: NamingValues = Field(default_factory=dict)
    pattern: str | None = None
    defaults: NamingValues | None = None


class RuleSync(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: Revision
    targetSpaceIds: list[UUID] = Field(min_length=1)
    targetRevisions: dict[UUID, Revision]


def invalid(reason, trace, message):
    return AuthError(400, "INVALID_ARGUMENT", reason, trace, public_message=message)


def require_revision(actual, expected, trace):
    if actual != expected:
        raise revision_conflict(trace)


def revision_conflict(trace):
    return AuthError(409, "REVISION_CONFLICT", "NAMING_RULE_CHANGED", trace,
                     public_message="命名规则已变更，请刷新后重试。")


def template_parts(pattern, trace):
    if not 1 <= len(pattern) <= 160 or not pattern.strip() or not pattern.isprintable() or FORBIDDEN.intersection(pattern):
        raise invalid("NAMING_PATTERN_INVALID", trace, "命名规则需为 1 至 160 个可用于文件名的字符。")
    try:
        parts = list(Formatter().parse(pattern))
    except ValueError:
        raise invalid("NAMING_PATTERN_INVALID", trace, "命名规则中的花括号未配对。") from None
    for _, field, spec, conversion in parts:
        if field is None:
            continue
        if (not field or len(field) > 48 or field != field.strip() or spec or conversion
                or not all(ch.isalnum() or ch in " _-" for ch in field)):
            raise invalid("NAMING_FIELD_INVALID", trace, "字段名需为 1 至 48 个字母、汉字、数字、空格、短横线或下划线。")
    return parts


def custom_fields(parts):
    return list(dict.fromkeys(field for _, field, _, _ in parts if field is not None and field not in BUILTIN_FIELDS))


def validate_values(values, fields, trace):
    for key, value in values.items():
        if key not in fields:
            raise invalid("NAMING_FIELD_UNKNOWN", trace, "填写的字段不在当前规则的自定义字段中。")
        if not value.strip() or len(value) > 255 or not value.isprintable() or FORBIDDEN.intersection(value):
            raise invalid("NAMING_VALUE_INVALID", trace, f"「{key}」需填写 1 至 255 个可用于文件名的字符。")


def rule_data(space, pattern, defaults, revision, trace):
    fields = custom_fields(template_parts(pattern, trace))
    validate_values(defaults, fields, trace)
    return {"spaceId": str(space), "pattern": pattern, "defaults": defaults, "revision": revision, "fields": fields}


def require_manager(access, space):
    if not access.can_write_space(space):
        raise AuthError(403, "ACTION_FORBIDDEN", "NAMING_SPACE_MANAGER_REQUIRED", access.trace_id,
                        public_message="当前账号无权管理该空间的命名规则。")


def read_rule(access, space):
    require_manager(access, space)
    pattern, defaults, revision = access.connection.execute(
        "SELECT naming_pattern,naming_defaults,naming_revision FROM kb_space WHERE id=%s", (space,)
    ).fetchone()
    return rule_data(space, pattern, defaults, revision, access.trace_id)


def original_name(raw, trace):
    title = normalize("NFC", raw.strip())
    if not title or len(title) > 255 or not title.isprintable() or any(ch in title for ch in "/\\"):
        raise invalid("UPLOAD_FILENAME_INVALID", trace, "原文件名无效或超过 255 字。")
    return title


def render_name(pattern, defaults, values, *, file_name, space_name, employee, now, trace):
    parts = template_parts(pattern, trace)
    fields = custom_fields(parts)
    validate_values(defaults, fields, trace)
    validate_values(values, fields, trace)
    replacements = {**defaults, **values}
    missing = [field for field in fields if field not in replacements]
    if missing:
        raise invalid("NAMING_FIELD_REQUIRED", trace, "请填写命名字段：" + "、".join(missing))
    original = original_name(file_name, trace)
    suffix = PurePosixPath(original).suffix
    replacements.update({"原名": original.removesuffix(suffix), "空间": space_name, "上传人": employee,
                         "日期": now.astimezone(SHANGHAI).date().isoformat()})
    stem = "".join(literal + (replacements[field] if field is not None else "") for literal, field, _, _ in parts)
    title = normalize("NFC", stem + suffix)
    if not stem.strip() or len(title) > 255 or not title.isprintable() or any(ch in title for ch in "/\\"):
        raise invalid("UPLOAD_GENERATED_NAME_INVALID", trace, "生成的文件名无效或超过 255 字，请调整规则或保留原文件名。")
    return title


def evaluate_rule(access, space, rule, file_name, values):
    employee, = access.connection.execute("SELECT display_name FROM kb_user WHERE id=%s", (access.user_id,)).fetchone()
    return render_name(rule["pattern"], rule["defaults"], values, file_name=file_name, employee=employee,
                       space_name=access.space_entry(space)["name"], now=access.now, trace=access.trace_id)


def upload_title(access, spec):
    rule = read_rule(access, spec.space_id)
    if spec.naming_revision is not None:
        require_revision(rule["revision"], spec.naming_revision, access.trace_id)
    return evaluate_rule(access, spec.space_id, rule, spec.title, spec.naming_values)


def lock_spaces(access, spaces):
    # The ordered locks serialize overlapping syncs and single-space saves.
    access.connection.execute(
        "SELECT id FROM kb_space WHERE id=ANY(%s::uuid[]) ORDER BY id FOR NO KEY UPDATE", (spaces,)
    ).fetchall()


def save_rule(access, space, pattern, defaults, expected, *, source=None):
    # The caller locked every participating space and verified all permissions.
    rule = rule_data(space, pattern, defaults, expected, access.trace_id)
    row = access.connection.execute(
        """UPDATE kb_space SET naming_pattern=%s,naming_defaults=%s,naming_revision=naming_revision+1
           WHERE id=%s AND naming_revision=%s RETURNING naming_revision""",
        (pattern, Jsonb(defaults), space, expected),
    ).fetchone()
    if row is None:
        raise revision_conflict(access.trace_id)
    rule["revision"] = row[0]
    details = {"revision": rule["revision"], "fields": rule["fields"]}
    if source:
        details.update(sourceSpaceId=source["spaceId"], sourceRevision=source["revision"])
    append_audit(access.connection, actor_kind="USER", actor_user_id=access.user_id, space_id=space,
                 action="NAMING_RULE_SYNCED" if source else "NAMING_RULE_SAVED", result="SUCCESS",
                 trace_id=access.trace_id, details=details)
    return rule


def register_naming_rules(app, database_url):
    router = APIRouter(route_class=CatalogRoute, prefix="/api/v1/spaces/{space_id}/naming-rule")

    @contextmanager
    def authorized(request, *, write=False):
        trace = uuid4().hex
        with auth_connection(database_url, trace, failure_reason="NAMING_RULE_DATABASE_ERROR") as db, db.transaction():
            if write:
                actor = lock_local_web_actor(db, request, trace)
            else:
                db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                actor = read_local_session(db, request.cookies.get(SESSION_COOKIE), trace)
            yield ItemAccess(db, None, actor.user_id, trace)

    @router.get("")
    def current(space_id: UUID, request: Request):
        with authorized(request) as access:
            return result(access.trace_id, read_rule(access, space_id))

    @router.put("")
    def update(space_id: UUID, request: Request, body: RuleUpdate):
        with authorized(request, write=True) as access:
            lock_spaces(access, [space_id])
            require_manager(access, space_id)
            return result(access.trace_id, save_rule(access, space_id, body.pattern, body.defaults, body.revision))

    @router.post("/preview")
    def preview(space_id: UUID, request: Request, body: RulePreview):
        with authorized(request) as access:
            rule = read_rule(access, space_id)
            if body.pattern is not None:
                rule = rule_data(space_id, body.pattern, body.defaults or {}, rule["revision"], access.trace_id)
            elif body.defaults is not None:
                raise invalid("NAMING_PREVIEW_PATTERN_REQUIRED", access.trace_id, "预览自定义默认值时请同时提供规则。")
            title = evaluate_rule(access, space_id, rule, body.fileName, body.namingValues)
            return result(access.trace_id, {"fileName": title})

    @router.post("/sync")
    def sync(space_id: UUID, request: Request, body: RuleSync):
        with authorized(request, write=True) as access:
            targets = set(body.targetSpaceIds)
            if space_id in targets or len(targets) != len(body.targetSpaceIds) or targets != body.targetRevisions.keys():
                raise invalid("NAMING_SYNC_TARGETS_INVALID", access.trace_id, "请选择不同的目标空间，并提供每个目标的当前规则版本。")
            lock_spaces(access, [space_id, *targets])
            source = read_rule(access, space_id)
            require_revision(source["revision"], body.revision, access.trace_id)
            for target in body.targetSpaceIds:
                target_rule = read_rule(access, target)
                require_revision(target_rule["revision"], body.targetRevisions[target], access.trace_id)
            saved = [save_rule(access, target, source["pattern"], source["defaults"], body.targetRevisions[target], source=source)
                     for target in body.targetSpaceIds]
            return result(access.trace_id, {"targets": saved})

    app.include_router(router)
