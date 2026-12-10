"""Space-owned filename templates used by Web uploads, Agent uploads and previews."""

from contextlib import contextmanager
from datetime import timedelta, timezone
from pathlib import PurePosixPath
from string import Formatter
from typing import Annotated, Literal
from unicodedata import category, normalize
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from app.audit import append_audit
from app.catalog import CatalogRoute, result
from app.item_access import ItemAccess
from app.local_auth import lock_local_web_actor, read_local_session
from app.web_auth import SESSION_COOKIE, AuthError, auth_connection

BUILTIN_FIELDS = {"原名", "空间", "上传人", "日期"}
FORBIDDEN = frozenset('/\\:<>|"?*')
SEPARATORS = " -_.,，、·—–　"
BRACKETS = {"(": ")", "（": "）", "[": "]", "【": "】", "《": "》", "「": "」"}
SHANGHAI = timezone(timedelta(hours=8))
Revision = Annotated[int, Field(strict=True, ge=1)]
NamingValues = Annotated[dict[str, str], Field(max_length=54)]


class FieldRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["system", "manual", "agent"]
    description: str = Field(default="", max_length=1000)
    required: StrictBool = True


FieldRules = Annotated[dict[str, FieldRule], Field(max_length=54)]


class RuleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: Revision
    pattern: str
    defaults: NamingValues = Field(default_factory=dict)
    fieldRules: FieldRules | None = None


class RulePreview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fileName: str = Field(min_length=1, max_length=255)
    namingValues: NamingValues = Field(default_factory=dict)
    pattern: str | None = None
    defaults: NamingValues | None = None
    fieldRules: FieldRules | None = None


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


def template_fields(parts):
    return list(dict.fromkeys(field for _, field, _, _ in parts if field is not None))


def normalize_field_rules(fields, configured, trace):
    if set(configured).difference(fields):
        raise invalid("NAMING_FIELD_UNKNOWN", trace, "字段配置包含当前模板未使用的字段。")
    rules = {}
    for name in fields:
        default_mode = "system" if name in BUILTIN_FIELDS else "manual"
        try:
            rule = FieldRule.model_validate(configured.get(name, {"mode": default_mode}))
        except ValidationError as error:
            raise invalid("NAMING_FIELD_RULE_INVALID", trace, f"「{name}」的字段配置无效。") from error
        if rule.mode == "system" and name not in BUILTIN_FIELDS:
            raise invalid("NAMING_FIELD_MODE_INVALID", trace, f"「{name}」没有对应的系统值。")
        description = rule.description.strip()
        if any(category(ch) in {"Cc", "Cs"} and ch not in "\r\n\t" for ch in description):
            raise invalid("NAMING_DESCRIPTION_INVALID", trace, f"「{name}」的说明包含无效控制字符。")
        if rule.mode == "agent" and not description:
            raise invalid("NAMING_DESCRIPTION_REQUIRED", trace, f"请填写「{name}」的 Agent 提取说明。")
        rules[name] = {**rule.model_dump(), "description": description}
    return rules


def validate_values(values, fields, trace):
    for key, value in values.items():
        if key not in fields:
            raise invalid("NAMING_FIELD_UNKNOWN", trace, "填写的字段不在当前模板中或已设为系统填充。")
        if not value.strip() or len(value) > 255 or not value.isprintable() or FORBIDDEN.intersection(value):
            raise invalid("NAMING_VALUE_INVALID", trace, f"「{key}」需填写 1 至 255 个可用于文件名的字符。")


def rule_data(space, pattern, defaults, revision, trace, field_rules=None):
    fields = template_fields(template_parts(pattern, trace))
    rules = normalize_field_rules(fields, field_rules or {}, trace)
    validate_values(defaults, {key for key, entry in rules.items() if entry["mode"] != "system"}, trace)
    return {"spaceId": str(space), "pattern": pattern, "defaults": defaults, "revision": revision,
            "fields": [field for field in fields if field not in BUILTIN_FIELDS], "fieldRules": rules}


def require_manager(access, space):
    if not access.can_write_space(space):
        raise AuthError(403, "ACTION_FORBIDDEN", "NAMING_SPACE_MANAGER_REQUIRED", access.trace_id,
                        public_message="当前账号无权管理该空间的命名规则。")


def read_rule(access, space):
    require_manager(access, space)
    pattern, defaults, revision, field_rules = access.connection.execute(
        "SELECT naming_pattern,naming_defaults,naming_revision,naming_field_rules FROM kb_space WHERE id=%s", (space,)
    ).fetchone()
    return rule_data(space, pattern, defaults, revision, access.trace_id, field_rules)


def draft_rule(access, space, *, pattern=None, defaults=None, field_rules=None, revision=None):
    current = read_rule(access, space)
    trace = access.trace_id
    if revision is not None:
        require_revision(current["revision"], revision, trace)
    if pattern is None:
        if defaults is not None or field_rules is not None:
            raise invalid("NAMING_PREVIEW_PATTERN_REQUIRED", trace, "提供字段配置或默认值时请同时提供命名模板。")
        return current
    if field_rules is None:
        # Clients predating field rules can edit a template without erasing its extraction instructions.
        fields = template_fields(template_parts(pattern, trace))
        field_rules = {key: current["fieldRules"][key] for key in fields if key in current["fieldRules"]}
    return rule_data(space, pattern, defaults or {}, current["revision"], trace, field_rules)


def original_name(raw, trace):
    title = normalize("NFC", raw.strip())
    if not title or len(title) > 255 or not title.isprintable() or any(ch in title for ch in "/\\"):
        raise invalid("UPLOAD_FILENAME_INVALID", trace, "原文件名无效或超过 255 字。")
    return title


def render_stem(parts, replacements):
    # Even positions hold literals so cleanup never strips characters from an adjacent field value.
    tokens = [""]
    for literal, field, _, _ in parts:
        tokens[-1] += literal
        if field is not None:
            tokens.extend((replacements.get(field), ""))
    while None in tokens:
        index = tokens.index(None)
        left, right = tokens[index - 1], tokens[index + 1]
        while left and right and BRACKETS.get(left[-1]) == right[0]:
            left, right = left[:-1], right[1:]
        if index == 1 and not left.rstrip(SEPARATORS):
            left, right = "", right.lstrip(SEPARATORS)
        elif index == len(tokens) - 2 and not right.lstrip(SEPARATORS):
            left, right = left.rstrip(SEPARATORS), ""
        elif left and right and left[-1] in SEPARATORS and right[0] in SEPARATORS:
            right = right.lstrip(SEPARATORS)
        tokens[index - 1:index + 2] = [left + right]
    return "".join(tokens)


def render_name(pattern, defaults, values, *, file_name, space_name, employee, now, trace, field_rules=None):
    parts = template_parts(pattern, trace)
    rules = normalize_field_rules(template_fields(parts), field_rules or {}, trace)
    writable = {key for key, rule in rules.items() if rule["mode"] != "system"}
    validate_values(defaults, writable, trace)
    validate_values(values, writable, trace)
    replacements = {**defaults, **values}
    original = original_name(file_name, trace)
    suffix = PurePosixPath(original).suffix
    system = {"原名": original.removesuffix(suffix), "空间": space_name, "上传人": employee,
              "日期": now.astimezone(SHANGHAI).date().isoformat()}
    replacements.update({key: system[key] for key, rule in rules.items() if rule["mode"] == "system"})
    missing = [key for key, rule in rules.items() if rule["required"] and key not in replacements]
    if missing:
        raise invalid("NAMING_FIELD_REQUIRED", trace, "请填写命名字段：" + "、".join(missing))
    stem = render_stem(parts, replacements)
    title = normalize("NFC", stem + suffix)
    if not stem.strip() or len(title) > 255 or not title.isprintable() or any(ch in title for ch in "/\\"):
        raise invalid("UPLOAD_GENERATED_NAME_INVALID", trace, "生成的文件名无效或超过 255 字，请调整规则或保留原文件名。")
    return title


def evaluate_rule(access, space, rule, file_name, values):
    employee, = access.connection.execute("SELECT display_name FROM kb_user WHERE id=%s", (access.user_id,)).fetchone()
    return render_name(rule["pattern"], rule["defaults"], values, file_name=file_name, employee=employee,
                       space_name=access.space_entry(space)["name"], now=access.now, trace=access.trace_id,
                       field_rules=rule["fieldRules"])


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


def save_rule(access, space, rule, expected, *, source=None):
    # The caller locked every participating space and verified all permissions.
    row = access.connection.execute(
        """UPDATE kb_space SET naming_pattern=%s,naming_defaults=%s,naming_field_rules=%s,naming_revision=naming_revision+1
           WHERE id=%s AND naming_revision=%s RETURNING naming_revision""",
        (rule["pattern"], Jsonb(rule["defaults"]), Jsonb(rule["fieldRules"]), space, expected),
    ).fetchone()
    if row is None:
        raise revision_conflict(access.trace_id)
    rule = {**rule, "spaceId": str(space), "revision": row[0]}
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
            rule = draft_rule(access, space_id, pattern=body.pattern, defaults=body.defaults, field_rules=body.fieldRules,
                              revision=body.revision)
            return result(access.trace_id, save_rule(access, space_id, rule, body.revision))

    @router.post("/preview")
    def preview(space_id: UUID, request: Request, body: RulePreview):
        with authorized(request) as access:
            rule = draft_rule(access, space_id, pattern=body.pattern, defaults=body.defaults, field_rules=body.fieldRules)
            title = evaluate_rule(access, space_id, rule, body.fileName, body.namingValues)
            return result(access.trace_id, {"fileName": title, "fieldRules": rule["fieldRules"]})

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
            saved = [save_rule(access, target, source, body.targetRevisions[target], source=source)
                     for target in body.targetSpaceIds]
            return result(access.trace_id, {"targets": saved})

    app.include_router(router)
