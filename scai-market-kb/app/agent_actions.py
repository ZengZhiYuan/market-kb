"""对话内资料管理试点：先生成待确认清单，员工在网页会话确认后一次性受控执行。

只复用网页目录写操作已有的业务检查与写函数，不另建权限判断：
- 新建目录：require_folder_creation / lock_folder_destination / store_folder
- 重命名：手工写权限 / 标题规范化 / update_item
- 同空间移动：validate_move / update_item
"""

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Request
from psycopg import Connection
from psycopg.types.json import Jsonb

from app.audit import append_audit
from app.catalog import (
    CatalogRoute, folder_title, lock_folder_destination, require_folder_creation, result, store_folder,
)
from app.catalog_mutations import update_item, validate_move
from app.dingtalk import DingTalkClient
from app.item_access import ItemAccess
from app.item_web_access import lock_item_web_actor, read_item_web_actor
from app.module_access import require_module
from app.search_index import update_title_terms
from app.web_auth import SESSION_COOKIE, AuthError, auth_connection
from app.workbuddy_auth import manage_pilot_enabled


APPROVAL_TTL_SECONDS = 600
REQUEST_KEY_PATTERN = re.compile(r"^[\x21-\x7e]{1,128}$")
ACTION_MODULES = {"create_folder": "create_folder", "rename": "rename", "move": "move"}
APPROVAL_COLUMNS = (
    "id,user_id,client_id,client_module,action,params,target_revision,digest,"
    "expires_at,confirmed_at,cancelled_at,consumed_at,consumed_key,result,created_at"
)


def invalid_action(trace: str, reason: str, message: str = "对话内资料请求参数无效。") -> AuthError:
    return AuthError(400, "INVALID_ARGUMENT", reason, trace, public_message=message)


def action_conflict(trace: str, reason: str, message: str = "该批准当前不可执行。") -> AuthError:
    return AuthError(409, "ITEM_STATE_CONFLICT", reason, trace, public_message=message)


def _require_pilot(trace: str) -> None:
    if not manage_pilot_enabled():
        raise AuthError(403, "ACTION_FORBIDDEN", "AGENT_ACTIONS_PILOT_DISABLED", trace,
                        public_message="对话内资料管理试点尚未开放。")


def _uuid(value, trace: str, reason: str) -> UUID:
    try:
        return value if isinstance(value, UUID) else UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        raise invalid_action(trace, reason) from None


def _optional_uuid(value, trace: str, reason: str) -> UUID | None:
    if value is None:
        return None
    return _uuid(value, trace, reason)


def _param(params: dict, *names: str):
    for name in names:
        if name in params:
            return params[name]
    return None


def _has_param(params: dict, *names: str) -> bool:
    return any(name in params for name in names)


def _digest(user_id: UUID, client_id: str, client_module: str, action: str,
            params: dict, target_revision: int) -> str:
    serialized = json.dumps(
        [str(user_id), client_id, client_module, action, params, target_revision],
        ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode()).hexdigest()


def _approval_row(connection: Connection, approval_id: UUID, *, lock: bool = False):
    return connection.execute(
        f"SELECT {APPROVAL_COLUMNS} FROM agent_action_approval WHERE id=%s"
        + (" FOR UPDATE" if lock else ""),
        (approval_id,),
    ).fetchone()


def _row_dict(row) -> dict:
    (identity, user_id, client_id, client_module, action, params, target_revision, digest,
     expires_at, confirmed_at, cancelled_at, consumed_at, consumed_key, stored_result, created_at) = row
    return {
        "id": identity, "user_id": user_id, "client_id": client_id, "client_module": client_module,
        "action": action, "params": params, "target_revision": target_revision, "digest": digest,
        "expires_at": expires_at, "confirmed_at": confirmed_at, "cancelled_at": cancelled_at,
        "consumed_at": consumed_at, "consumed_key": consumed_key, "result": stored_result,
        "created_at": created_at,
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def approval_status(approval: dict, now: datetime) -> str:
    if approval["consumed_at"] is not None:
        return "EXECUTED"
    if approval["cancelled_at"] is not None:
        return "CANCELLED"
    if approval["expires_at"] <= now:
        return "EXPIRED"
    if approval["confirmed_at"] is not None:
        return "CONFIRMED"
    return "PENDING_CONFIRMATION"


def approval_view(approval: dict, now: datetime) -> dict:
    view = {
        "approvalId": str(approval["id"]),
        "action": approval["action"],
        "status": approval_status(approval, now),
        "params": approval["params"],
        "targetRevision": approval["target_revision"],
        "digest": approval["digest"],
        "expiresAt": _iso(approval["expires_at"]),
        "confirmedAt": _iso(approval["confirmed_at"]),
        "cancelledAt": _iso(approval["cancelled_at"]),
        "consumedAt": _iso(approval["consumed_at"]),
    }
    if approval["result"] is not None:
        view["result"] = approval["result"]
    return view


def _parent_revision(connection: Connection, parent_id: UUID | None, space_id: UUID,
                     access: ItemAccess) -> int | None:
    if parent_id is None:
        return None
    row = connection.execute(
        "SELECT revision FROM kb_item WHERE id=%s AND space_id=%s AND kind='FOLDER'", (parent_id, space_id),
    ).fetchone()
    if row is None:
        raise access.denied("CATALOG_PARENT_NOT_FOUND")
    return row[0]


def _descendant_count(connection: Connection, item_id: UUID, space_id: UUID) -> int:
    row = connection.execute(
        """WITH RECURSIVE tree(id, depth) AS (
               SELECT id, 1 FROM kb_item WHERE space_id=%s AND parent_id=%s AND state<>'PURGED'
               UNION
               SELECT child.id, tree.depth + 1 FROM kb_item child JOIN tree ON child.parent_id=tree.id
               WHERE child.space_id=%s AND child.state<>'PURGED' AND tree.depth < 64
           ) SELECT count(DISTINCT id) FROM tree""",
        (space_id, str(item_id), space_id),
    ).fetchone()
    return int(row[0])


def _required_module_for_action(connection: Connection, user_id: UUID, action: str, trace: str) -> None:
    require_module(connection, user_id, ACTION_MODULES[action], trace)


def prepare_knowledge_action(
    connection: Connection, *, user_id: UUID, client_id: str, client_module: str,
    action: str, params: dict, trace: str,
) -> dict:
    _require_pilot(trace)
    if action not in ACTION_MODULES or not isinstance(params, dict):
        raise invalid_action(trace, "AGENT_ACTION_UNSUPPORTED_ACTION")
    require_module(connection, user_id, client_module, trace)
    _required_module_for_action(connection, user_id, action, trace)
    access = ItemAccess(connection, None, user_id, trace)
    if action == "create_folder":
        space_id = _uuid(_param(params, "space_id", "spaceId"), trace, "AGENT_ACTION_SPACE_REQUIRED")
        parent_id = _optional_uuid(_param(params, "parent_id", "parentId"), trace, "AGENT_ACTION_PARENT_INVALID")
        raw_title = _param(params, "title")
        if not isinstance(raw_title, str):
            raise invalid_action(trace, "AGENT_ACTION_TITLE_REQUIRED")
        title, name_key = folder_title(raw_title, trace)
        require_folder_creation(access, space_id, parent_id)
        parent_revision = _parent_revision(connection, parent_id, space_id, access)
        normalized = {
            "spaceId": str(space_id),
            "parentId": str(parent_id) if parent_id else None,
            "parentRevision": parent_revision if parent_revision is not None else 0,
            "title": title,
            "nameKey": name_key,
        }
        target_revision = normalized["parentRevision"]
    elif action == "rename":
        item_id = _uuid(_param(params, "item_id", "itemId"), trace, "AGENT_ACTION_ITEM_REQUIRED")
        raw_title = _param(params, "title")
        if not isinstance(raw_title, str):
            raise invalid_action(trace, "AGENT_ACTION_TITLE_REQUIRED")
        access.require_manual_write(item_id)
        item = access.item(item_id)
        claimed_space = _optional_uuid(_param(params, "space_id", "spaceId"), trace, "AGENT_ACTION_SPACE_INVALID")
        if claimed_space is not None and claimed_space != item.space_id:
            raise invalid_action(trace, "AGENT_ACTION_SPACE_MISMATCH")
        row = connection.execute(
            """SELECT current_version_id,title,name_key,parent_id,revision
               FROM kb_item WHERE id=%s""", (item_id,),
        ).fetchone()
        if row is None:
            raise access.denied("ITEM_NOT_FOUND")
        version_id, old_title, old_name_key, parent_id, revision = row
        title, name_key = folder_title(raw_title, trace)
        normalized = {
            "spaceId": str(item.space_id),
            "itemId": str(item_id),
            "versionId": str(version_id) if version_id else None,
            "originalTitle": old_title,
            "originalNameKey": old_name_key,
            "parentId": str(parent_id) if parent_id else None,
            "itemRevision": revision,
            "title": title,
            "nameKey": name_key,
        }
        target_revision = revision
    else:
        item_id = _uuid(_param(params, "item_id", "itemId"), trace, "AGENT_ACTION_ITEM_REQUIRED")
        if not _has_param(params, "target_parent_id", "targetParentId"):
            raise invalid_action(trace, "AGENT_ACTION_TARGET_PARENT_REQUIRED")
        target_parent_id = _optional_uuid(
            _param(params, "target_parent_id", "targetParentId"), trace, "AGENT_ACTION_TARGET_PARENT_INVALID",
        )
        access.require_manual_write(item_id)
        item = access.item(item_id)
        claimed_space = _optional_uuid(_param(params, "space_id", "spaceId"), trace, "AGENT_ACTION_SPACE_INVALID")
        if claimed_space is not None and claimed_space != item.space_id:
            raise invalid_action(trace, "AGENT_ACTION_SPACE_MISMATCH")
        validate_move(access, item, target_parent_id)
        row = connection.execute(
            """SELECT current_version_id,title,name_key,parent_id,revision
               FROM kb_item WHERE id=%s""", (item_id,),
        ).fetchone()
        if row is None:
            raise access.denied("ITEM_NOT_FOUND")
        version_id, title, name_key, source_parent_id, revision = row
        source_parent_revision = _parent_revision(connection, source_parent_id, item.space_id, access)
        target_parent_revision = _parent_revision(connection, target_parent_id, item.space_id, access)
        normalized = {
            "spaceId": str(item.space_id),
            "itemId": str(item_id),
            "versionId": str(version_id) if version_id else None,
            "title": title,
            "nameKey": name_key,
            "sourceParentId": str(source_parent_id) if source_parent_id else None,
            "targetParentId": str(target_parent_id) if target_parent_id else None,
            "itemRevision": revision,
            "sourceParentRevision": source_parent_revision,
            "targetParentRevision": target_parent_revision,
            "descendantCount": _descendant_count(connection, item_id, item.space_id),
        }
        target_revision = revision

    expires_at = datetime.now(timezone.utc) + timedelta(seconds=APPROVAL_TTL_SECONDS)
    digest = _digest(user_id, client_id, client_module, action, normalized, target_revision)
    row = connection.execute(
        """INSERT INTO agent_action_approval
               (user_id,client_id,client_module,action,params,target_revision,digest,expires_at)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
           RETURNING id,created_at""",
        (user_id, client_id, client_module, action, Jsonb(normalized), target_revision, digest, expires_at),
    ).fetchone()
    approval_id, created_at = row
    approval = {
        "id": approval_id, "user_id": user_id, "client_id": client_id, "client_module": client_module,
        "action": action, "params": normalized, "target_revision": target_revision, "digest": digest,
        "expires_at": expires_at, "confirmed_at": None, "cancelled_at": None,
        "consumed_at": None, "consumed_key": None, "result": None, "created_at": created_at,
    }
    view = approval_view(approval, datetime.now(timezone.utc))
    view["confirmationPath"] = f"/kb/actions/{approval_id}"
    space_id = UUID(normalized["spaceId"])
    append_audit(
        connection, actor_kind="USER", actor_user_id=user_id, space_id=space_id, resource_id=approval_id,
        action="AGENT_ACTION_PREPARE", result="SUCCESS", trace_id=trace,
        details={"action": action, "digest": digest, "expiresAt": expires_at.isoformat()},
    )
    return view


def confirm_knowledge_action(connection: Connection, *, approval_id: UUID, user_id: UUID, trace: str) -> dict:
    _require_pilot(trace)
    row = _approval_row(connection, approval_id, lock=True)
    if row is None:
        raise AuthError(404, "RESOURCE_NOT_FOUND", "AGENT_ACTION_NOT_FOUND", trace)
    approval = _row_dict(row)
    if approval["user_id"] != user_id:
        raise AuthError(403, "ACTION_FORBIDDEN", "AGENT_ACTION_FORBIDDEN", trace,
                        public_message="该批准不属于当前员工。")
    now = connection.execute("SELECT clock_timestamp()").fetchone()[0]
    if approval["consumed_at"] is not None:
        raise action_conflict(trace, "AGENT_ACTION_ALREADY_CONSUMED", "该批准已经执行。")
    if approval["cancelled_at"] is not None:
        raise action_conflict(trace, "AGENT_ACTION_CANCELLED", "该批准已取消。")
    if approval["expires_at"] <= now:
        raise action_conflict(trace, "AGENT_ACTION_EXPIRED", "该批准已过期，请重新发起。")
    if approval["confirmed_at"] is None:
        confirmed_at, = connection.execute(
            "UPDATE agent_action_approval SET confirmed_at=clock_timestamp() WHERE id=%s RETURNING confirmed_at",
            (approval_id,),
        ).fetchone()
        approval["confirmed_at"] = confirmed_at
        append_audit(
            connection, actor_kind="USER", actor_user_id=user_id,
            space_id=UUID(approval["params"]["spaceId"]), resource_id=approval_id,
            action="AGENT_ACTION_CONFIRM", result="SUCCESS", trace_id=trace,
            details={"action": approval["action"], "digest": approval["digest"]},
        )
    return approval_view(approval, now)


def cancel_knowledge_action(connection: Connection, *, approval_id: UUID, user_id: UUID, trace: str) -> dict:
    _require_pilot(trace)
    row = _approval_row(connection, approval_id, lock=True)
    if row is None:
        raise AuthError(404, "RESOURCE_NOT_FOUND", "AGENT_ACTION_NOT_FOUND", trace)
    approval = _row_dict(row)
    if approval["user_id"] != user_id:
        raise AuthError(403, "ACTION_FORBIDDEN", "AGENT_ACTION_FORBIDDEN", trace,
                        public_message="该批准不属于当前员工。")
    now = connection.execute("SELECT clock_timestamp()").fetchone()[0]
    if approval["consumed_at"] is not None:
        raise action_conflict(trace, "AGENT_ACTION_ALREADY_CONSUMED", "该批准已经执行，不能取消。")
    if approval["cancelled_at"] is None:
        cancelled_at, = connection.execute(
            "UPDATE agent_action_approval SET cancelled_at=clock_timestamp() WHERE id=%s RETURNING cancelled_at",
            (approval_id,),
        ).fetchone()
        approval["cancelled_at"] = cancelled_at
        append_audit(
            connection, actor_kind="USER", actor_user_id=user_id,
            space_id=UUID(approval["params"]["spaceId"]), resource_id=approval_id,
            action="AGENT_ACTION_CANCEL", result="SUCCESS", trace_id=trace,
            details={"action": approval["action"], "digest": approval["digest"]},
        )
    return approval_view(approval, now)


def read_knowledge_action(connection: Connection, *, approval_id: UUID, user_id: UUID, trace: str) -> dict:
    row = _approval_row(connection, approval_id)
    if row is None:
        raise AuthError(404, "RESOURCE_NOT_FOUND", "AGENT_ACTION_NOT_FOUND", trace)
    approval = _row_dict(row)
    if approval["user_id"] != user_id:
        raise AuthError(403, "ACTION_FORBIDDEN", "AGENT_ACTION_FORBIDDEN", trace,
                        public_message="该批准不属于当前员工。")
    now = connection.execute("SELECT clock_timestamp()").fetchone()[0]
    return approval_view(approval, now)


def _target_changed(trace: str) -> AuthError:
    return action_conflict(trace, "AGENT_ACTION_TARGET_CHANGED", "批准后目标已变化，请重新发起。")


def _execute_create_folder(connection: Connection, access: ItemAccess, approval: dict, trace: str) -> dict:
    params = approval["params"]
    space_id = _uuid(params["spaceId"], trace, "AGENT_ACTION_PARAMS_INVALID")
    parent_id = _optional_uuid(params.get("parentId"), trace, "AGENT_ACTION_PARAMS_INVALID")
    want_revision = approval["target_revision"]
    require_folder_creation(access, space_id, parent_id)
    lock_folder_destination(access, space_id, parent_id)
    fresh = ItemAccess(connection, None, approval["user_id"], trace)
    require_folder_creation(fresh, space_id, parent_id)
    current_revision: int | None = None
    if parent_id is not None:
        row = connection.execute(
            "SELECT revision,kind,space_id FROM kb_item WHERE id=%s", (parent_id,),
        ).fetchone()
        if row is None or row[1] != "FOLDER" or row[2] != space_id:
            raise fresh.denied("CATALOG_PARENT_NOT_FOUND")
        current_revision = row[0]
    expected = params.get("parentRevision", 0)
    if (current_revision if current_revision is not None else 0) != expected or want_revision != expected:
        raise _target_changed(trace)
    title, name_key = folder_title(params["title"], trace)
    if title != params["title"] or name_key != params.get("nameKey"):
        raise _target_changed(trace)
    item_id, data = store_folder(fresh, space_id, parent_id, title, name_key)
    return {
        "itemId": str(item_id), "spaceId": str(space_id),
        "parentId": str(parent_id) if parent_id else None,
        "title": title, "revision": data["revision"],
    }


def _execute_rename(connection: Connection, access: ItemAccess, approval: dict, trace: str) -> dict:
    params = approval["params"]
    item_id = _uuid(params["itemId"], trace, "AGENT_ACTION_PARAMS_INVALID")
    space_id = _uuid(params["spaceId"], trace, "AGENT_ACTION_PARAMS_INVALID")
    access.require_manual_write(item_id)
    lock_folder_destination(access, space_id, None)
    connection.execute("SELECT id FROM kb_item WHERE id=%s FOR NO KEY UPDATE", (item_id,)).fetchone()
    fresh = ItemAccess(connection, None, approval["user_id"], trace)
    fresh.require_manual_write(item_id)
    item = fresh.item(item_id)
    if item.space_id != space_id:
        raise _target_changed(trace)
    row = connection.execute(
        """SELECT current_version_id,title,name_key,parent_id,revision
           FROM kb_item WHERE id=%s""", (item_id,),
    ).fetchone()
    if row is None:
        raise fresh.denied("ITEM_NOT_FOUND")
    version_id, old_title, old_name_key, parent_id, revision = row
    expected_version = params.get("versionId")
    if (str(version_id) if version_id else None) != expected_version:
        raise _target_changed(trace)
    if (revision != approval["target_revision"] or revision != params.get("itemRevision")
            or old_title != params.get("originalTitle") or old_name_key != params.get("originalNameKey")
            or (str(parent_id) if parent_id else None) != params.get("parentId")):
        raise _target_changed(trace)
    title, name_key = folder_title(params["title"], trace)
    if title != params["title"] or name_key != params.get("nameKey"):
        raise _target_changed(trace)
    renamed = (title, name_key) != (old_title, old_name_key)
    updated = update_item(fresh, item, title, name_key, item.parent_id) if renamed else revision
    if renamed and item.kind == "DOCUMENT":
        update_title_terms(connection, item_id, title)
    return {
        "itemId": str(item_id), "spaceId": str(item.space_id),
        "parentId": str(parent_id) if parent_id else None,
        "title": title, "revision": updated, "renamed": renamed,
    }


def _execute_move(connection: Connection, access: ItemAccess, approval: dict, trace: str) -> dict:
    params = approval["params"]
    item_id = _uuid(params["itemId"], trace, "AGENT_ACTION_PARAMS_INVALID")
    space_id = _uuid(params["spaceId"], trace, "AGENT_ACTION_PARAMS_INVALID")
    source_parent_id = _optional_uuid(params.get("sourceParentId"), trace, "AGENT_ACTION_PARAMS_INVALID")
    target_parent_id = _optional_uuid(params.get("targetParentId"), trace, "AGENT_ACTION_PARAMS_INVALID")
    access.require_manual_write(item_id)
    item0 = access.item(item_id)
    validate_move(access, item0, target_parent_id)
    lock_folder_destination(access, space_id, None)
    lock_ids = sorted({str(value) for value in (item_id, source_parent_id, target_parent_id) if value is not None})
    rows = connection.execute(
        """SELECT id,revision,parent_id,current_version_id,title,name_key,state,kind
           FROM kb_item WHERE space_id=%s AND id=ANY(%s::uuid[]) ORDER BY id FOR NO KEY UPDATE""",
        (space_id, lock_ids),
    ).fetchall()
    locked = {row[0]: row for row in rows}
    if item_id not in locked:
        raise access.denied("ITEM_NOT_FOUND")
    fresh = ItemAccess(connection, None, approval["user_id"], trace)
    fresh.require_manual_write(item_id)
    item = fresh.item(item_id)
    validate_move(fresh, item, target_parent_id)
    item_row = locked[item_id]
    _, revision, parent_id, version_id, title, name_key, state, kind = item_row
    if state != "ACTIVE" or kind not in {"FOLDER", "DOCUMENT"}:
        raise _target_changed(trace)
    if (revision != approval["target_revision"] or revision != params.get("itemRevision")
            or parent_id != source_parent_id
            or (str(parent_id) if parent_id else None) != params.get("sourceParentId")
            or (str(version_id) if version_id else None) != params.get("versionId")
            or title != params.get("title") or name_key != params.get("nameKey")):
        raise _target_changed(trace)
    if source_parent_id is None:
        if params.get("sourceParentRevision") is not None:
            raise _target_changed(trace)
    else:
        source_row = locked.get(source_parent_id)
        if (source_row is None or source_row[7] != "FOLDER"
                or source_row[1] != params.get("sourceParentRevision")):
            raise _target_changed(trace)
    if target_parent_id is None:
        if params.get("targetParentRevision") is not None:
            raise _target_changed(trace)
    else:
        target_row = locked.get(target_parent_id)
        if (target_row is None or target_row[7] != "FOLDER"
                or target_row[1] != params.get("targetParentRevision")):
            raise _target_changed(trace)
    if _descendant_count(connection, item_id, space_id) != params.get("descendantCount"):
        raise _target_changed(trace)
    moved = parent_id != target_parent_id
    updated = update_item(fresh, item, title, name_key, target_parent_id) if moved else revision
    return {
        "itemId": str(item_id), "spaceId": str(space_id),
        "sourceParentId": str(source_parent_id) if source_parent_id else None,
        "targetParentId": str(target_parent_id) if target_parent_id else None,
        "revision": updated, "moved": moved,
        "descendantCount": params.get("descendantCount"),
    }


def execute_knowledge_action(
    connection: Connection, *, user_id: UUID, client_id: str, client_module: str,
    approval_id: UUID, request_key: str, trace: str,
) -> dict:
    _require_pilot(trace)
    if not isinstance(request_key, str) or not REQUEST_KEY_PATTERN.fullmatch(request_key):
        raise invalid_action(trace, "AGENT_ACTION_REQUEST_KEY_INVALID")
    row = _approval_row(connection, approval_id, lock=True)
    if row is None:
        raise AuthError(404, "RESOURCE_NOT_FOUND", "AGENT_ACTION_NOT_FOUND", trace)
    approval = _row_dict(row)
    if approval["user_id"] != user_id:
        raise AuthError(403, "ACTION_FORBIDDEN", "AGENT_ACTION_FORBIDDEN", trace,
                        public_message="该批准不属于当前员工。")
    if approval["client_id"] != client_id or approval["client_module"] != client_module:
        raise AuthError(403, "ACTION_FORBIDDEN", "AGENT_ACTION_CLIENT_MISMATCH", trace,
                        public_message="当前客户端与批准时不一致。")
    if approval["consumed_at"] is not None:
        if approval["consumed_key"] == request_key:
            return approval["result"]
        raise action_conflict(trace, "AGENT_ACTION_ALREADY_CONSUMED", "该批准已执行，且请求键不一致。")
    if approval["cancelled_at"] is not None:
        raise action_conflict(trace, "AGENT_ACTION_CANCELLED", "该批准已取消。")
    if approval["confirmed_at"] is None:
        raise action_conflict(trace, "AGENT_ACTION_NOT_CONFIRMED", "该批准尚未由员工本人确认。")
    now = connection.execute("SELECT clock_timestamp()").fetchone()[0]
    if approval["expires_at"] <= now:
        raise action_conflict(trace, "AGENT_ACTION_EXPIRED", "该批准已过期，请重新发起。")
    expected_digest = _digest(
        approval["user_id"], approval["client_id"], approval["client_module"], approval["action"],
        approval["params"], approval["target_revision"],
    )
    if expected_digest != approval["digest"]:
        raise action_conflict(trace, "AGENT_ACTION_INTEGRITY_FAILED", "批准记录校验失败。")
    require_module(connection, user_id, client_module, trace)
    _required_module_for_action(connection, user_id, approval["action"], trace)
    access = ItemAccess(connection, None, user_id, trace)
    handlers = {"create_folder": _execute_create_folder, "rename": _execute_rename, "move": _execute_move}
    business_result = handlers[approval["action"]](connection, access, approval, trace)
    consumed_at = connection.execute("SELECT clock_timestamp()").fetchone()[0]
    response = {
        "approvalId": str(approval_id),
        "action": approval["action"],
        "status": "EXECUTED",
        "result": business_result,
        "consumedAt": consumed_at.isoformat(),
        "traceId": trace,
    }
    updated = connection.execute(
        """UPDATE agent_action_approval
           SET consumed_at=%s, consumed_key=%s, result=%s
           WHERE id=%s AND consumed_at IS NULL AND cancelled_at IS NULL AND confirmed_at IS NOT NULL
           RETURNING id""",
        (consumed_at, request_key, Jsonb(response), approval_id),
    ).fetchone()
    if updated is None:
        raise action_conflict(trace, "AGENT_ACTION_ALREADY_CONSUMED", "该批准已被其他请求处理。")
    append_audit(
        connection, actor_kind="USER", actor_user_id=user_id,
        space_id=UUID(approval["params"]["spaceId"]), resource_id=approval_id,
        action="AGENT_ACTION_EXECUTE", result="SUCCESS", trace_id=trace,
        details={"approvalId": str(approval_id), "action": approval["action"], "response": response},
    )
    return response


def register_agent_actions(app: FastAPI, database_url: str, oauth: DingTalkClient | None) -> None:
    router = APIRouter(route_class=CatalogRoute)

    @router.get("/api/v1/agent-actions/{approval_id}")
    def get_action(request: Request, approval_id: UUID):
        trace = uuid4().hex
        with auth_connection(database_url, trace, failure_reason="AGENT_ACTION_DATABASE_ERROR") as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            actor = read_item_web_actor(connection, oauth, request.cookies.get(SESSION_COOKIE), trace)
            data = read_knowledge_action(connection, approval_id=approval_id, user_id=actor.user_id, trace=trace)
        return result(trace, data)

    @router.post("/api/v1/agent-actions/{approval_id}/confirm")
    def confirm_action(request: Request, approval_id: UUID):
        trace = uuid4().hex
        with auth_connection(database_url, trace, failure_reason="AGENT_ACTION_DATABASE_ERROR") as connection, connection.transaction():
            actor = lock_item_web_actor(connection, oauth, request, trace, module=None)
            data = confirm_knowledge_action(connection, approval_id=approval_id, user_id=actor.user_id, trace=trace)
        return result(trace, data)

    @router.post("/api/v1/agent-actions/{approval_id}/cancel")
    def cancel_action(request: Request, approval_id: UUID):
        trace = uuid4().hex
        with auth_connection(database_url, trace, failure_reason="AGENT_ACTION_DATABASE_ERROR") as connection, connection.transaction():
            actor = lock_item_web_actor(connection, oauth, request, trace, module=None)
            data = cancel_knowledge_action(connection, approval_id=approval_id, user_id=actor.user_id, trace=trace)
        return result(trace, data)

    app.include_router(router)
