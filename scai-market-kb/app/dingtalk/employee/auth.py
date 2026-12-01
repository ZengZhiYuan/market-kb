"""钉钉工作台的员工设备授权、管理员看板及代办身份校验。"""

import logging
import os
import threading
from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid4

import psycopg
from fastapi import APIRouter, FastAPI, Query, Request
from psycopg import Connection
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
from pydantic import Field

from app.audit import append_audit
from app.dingtalk.employee.device import (
    DeviceConfigurationError, DeviceLoginError, employee_environment, employee_executable, login_device, logout_slot, safe_profile,
)
from app.local_accounts import require_admin
from app.local_auth import AuthInput, LocalAuthRoute, auth_result, lock_local_web_actor, read_local_session
from app.web_auth import SESSION_COOKIE, AuthError, auth_connection

LOGGER = logging.getLogger("uvicorn.error")
CONSENT_VERSION = "1"
GrantState = Literal["UNBOUND", "UNAUTHORIZED", "PENDING", "AUTHORIZED", "REAUTH_REQUIRED", "REVOKED"]


@dataclass(frozen=True)
class EmployeeGrant:
    owner_id: UUID
    version: int
    profile: str
    corp_id: str
    credential_ref: UUID


class Consent(AuthInput):
    consent_version: Literal["1"] = Field(alias="consentVersion")


class EmployeeBinding(AuthInput):
    corp_id: str = Field(alias="corpId")
    external_user_id: str = Field(alias="externalUserId")
    expected_binding_id: UUID | None = Field(None, alias="expectedBindingId", strict=False)


def _denied(trace: str):
    return AuthError(403, "ACTION_FORBIDDEN", "DWS_EMPLOYEE_GRANT_REQUIRED", trace,
                     public_message="员工账号、钉钉绑定或 DWS 授权已不可用，请刷新授权状态。")


def resolve_grant(connection: Connection, actor_id: UUID, owner_id: UUID, trace: str, *, lock=False) -> EmployeeGrant:
    """同时校验当前操作人、代办资格、数据所有者及有效授权；交付事务可持共享锁。"""
    suffix = " FOR SHARE" if lock else ""
    rows = connection.execute("SELECT id FROM public.kb_user WHERE id=ANY(%s) AND status='ACTIVE' ORDER BY id" + suffix,
                              (list({actor_id, owner_id}),)).fetchall()
    if {row[0] for row in rows} != {actor_id, owner_id}:
        raise _denied(trace)
    if actor_id != owner_id and not connection.execute(
        "SELECT 1 FROM public.kb_system_admin WHERE user_id=%s AND revoked_at IS NULL" + suffix, (actor_id,),
    ).fetchone():
        raise AuthError(403, "ACTION_FORBIDDEN", "DWS_DELEGATION_DENIED", trace)
    row = connection.execute(
        """SELECT g.version,g.profile,i.corp_id,g.credential_ref FROM public.dws_employee_grant g
           JOIN public.kb_login_identity i ON i.id=g.identity_id AND i.user_id=g.owner_id AND i.revoked_at IS NULL
           WHERE g.owner_id=%s AND g.state='AUTHORIZED' AND g.consent_version=%s
             AND i.corp_id=coalesce(%s,i.corp_id)
             AND i.provider='DINGTALK' AND g.profile=i.corp_id||':'||i.external_user_id""" + suffix,
        (owner_id, CONSENT_VERSION, _corp()),
    ).fetchone()
    if row is None:
        raise _denied(trace)
    return EmployeeGrant(owner_id, *row)


def mark_grant_invalid(database_url: str, grant: EmployeeGrant) -> None:
    """仅供 CLI 明确返回未认证时调用，过时请求不能使员工的新授权失效。"""
    with psycopg.connect(database_url) as connection:
        connection.execute("""UPDATE public.dws_employee_grant SET state='REAUTH_REQUIRED',version=version+1,
                              verified_at=clock_timestamp() WHERE owner_id=%s AND version=%s AND state='AUTHORIZED'""",
                           (grant.owner_id, grant.version))


def touch_grant(database_url: str, grant: EmployeeGrant) -> None:
    with psycopg.connect(database_url) as connection:
        connection.execute("""UPDATE public.dws_employee_grant SET verified_at=clock_timestamp()
                              WHERE owner_id=%s AND version=%s AND state='AUTHORIZED'""", (grant.owner_id, grant.version))


# 管理看板以知识库已开户员工为基数。设备提示只在本人详情投影中返回。
DIRECTORY = """
 SELECT u.id AS owner_id,u.login_name,u.display_name,u.status AS account_status,u.login_method,
        i.id AS binding_id,i.corp_id,i.external_user_id,g.version,g.verified_at,
        g.confirmed_at,g.consent_version,a.reason,a.verification_url,a.user_code,a.expires_at,
        CASE WHEN a.state='PENDING' AND a.identity_id IS NOT DISTINCT FROM i.id AND (a.expires_at IS NULL OR a.expires_at>clock_timestamp())
                  AND NOT pg_try_advisory_xact_lock(hashtextextended(a.id::text, 19701)) THEN 'PENDING'
             WHEN i.id IS NULL THEN 'UNBOUND'
             WHEN g.identity_id=i.id THEN g.state
             ELSE 'UNAUTHORIZED' END AS state
 FROM public.kb_user u
 LEFT JOIN LATERAL (SELECT id,corp_id,external_user_id FROM public.kb_login_identity WHERE user_id=u.id AND provider='DINGTALK'
                    AND revoked_at IS NULL AND (%(corp)s::text IS NULL OR corp_id=%(corp)s)
                    ORDER BY verified_at DESC LIMIT 1) i ON true
 LEFT JOIN public.dws_employee_grant g ON g.owner_id=u.id
 LEFT JOIN public.dws_employee_attempt a ON a.owner_id=u.id
 WHERE u.login_name IS NOT NULL
"""
MESSAGES = {
    "DEVICE_LOGIN_FAILED": "钉钉授权未完成，可重新发起。",
    "DEVICE_RECEIPT_INVALID": "未能核验钉钉授权回执，请重新授权。",
    "DEVICE_STORAGE_UNVERIFIED": "钉钉确认后未能核实本机凭证，请检查服务运行账号和凭证存储。",
    "DEVICE_IDENTITY_MISMATCH": "扫码的钉钉账号与已验证员工身份不一致，请使用本人绑定的账号。",
    "DEVICE_CORP_MISMATCH": "确认的钉钉企业与知识库配置不一致，请切换到正确的企业后重试。",
    "DEVICE_IDENTITY_TAKEN": "该钉钉身份已绑定其他知识库账号，请使用本人的钉钉身份或联系管理员核实。",
    "DEVICE_BINDING_CHANGED": "授权期间账号或绑定已变化，请刷新后重新发起授权。",
    "DEVICE_PROCESS_FAILED": "设备授权进程不可用，请检查 DWS 配置后重新发起。",
}


def _employee(row, *, own=False):
    state = row["state"]
    result = {"userId": str(row["owner_id"]), "displayName": row["display_name"], "loginName": row["login_name"],
              "accountStatus": row["account_status"], "state": state, "version": row["version"] or 0,
              "loginMethod": row["login_method"], "bindingId": str(row["binding_id"]) if row["binding_id"] else None,
              "corpId": row["corp_id"], "externalUserId": row["external_user_id"],
              "canManageBinding": row["login_method"] == "PASSWORD" and row["account_status"] != "DISABLED",
              "consentVersion": row["consent_version"] or CONSENT_VERSION,
              "confirmedAt": row["confirmed_at"].isoformat() if row["confirmed_at"] else None,
              "verifiedAt": row["verified_at"].isoformat() if row["verified_at"] else None}
    if own and row["reason"] in MESSAGES:
        result["message"] = MESSAGES[row["reason"]]
    if own and state == "PENDING":
        result.update(verificationUrl=row["verification_url"], userCode=row["user_code"],
                      expiresAt=row["expires_at"].isoformat() if row["expires_at"] else None)
    return result


def _corp():
    return os.environ.get("DINGTALK_CORP_ID") or None


def _one(connection, owner, trace, *, own=False):
    with connection.cursor(row_factory=dict_row) as rows:
        row = rows.execute(DIRECTORY + " AND u.id=%(owner)s", {"corp": _corp(), "owner": owner}).fetchone()
    if row is None:
        raise _denied(trace)
    return _employee(row, own=own)


def _logout(slot, profile):
    try:
        return logout_slot(slot, profile)
    except (OSError, DeviceConfigurationError):
        return False


def _confirmed_binding(connection, owner, identity, expected, returned, method, trace):
    """在员工行锁内核对设备身份。首次确认才可创建绑定，不替换已有的钉钉身份。"""
    corp, user = returned.split(":", 1)  # login_device 已核实回执、精确 profile 和对应凭证槽。
    configured_corp = _corp()
    if configured_corp and corp != configured_corp:
        raise DeviceLoginError("DEVICE_CORP_MISMATCH")
    if identity is not None:
        if returned != expected:
            raise DeviceLoginError("DEVICE_IDENTITY_MISMATCH")
        if not connection.execute("""SELECT 1 FROM public.kb_login_identity WHERE id=%s AND user_id=%s
                AND provider='DINGTALK' AND corp_id=%s AND external_user_id=%s AND revoked_at IS NULL FOR SHARE""",
                                  (identity, owner, corp, user)).fetchone():
            raise DeviceLoginError("DEVICE_BINDING_CHANGED")
        return identity

    if method != "PASSWORD" or connection.execute("""SELECT 1 FROM public.kb_login_identity
            WHERE user_id=%s AND provider='DINGTALK' AND revoked_at IS NULL""", (owner,)).fetchone():
        raise DeviceLoginError("DEVICE_BINDING_CHANGED")
    result = connection.execute("""INSERT INTO public.kb_login_identity
            (user_id,provider,corp_id,external_user_id,verified_by,scan_login_enabled)
            VALUES (%s,'DINGTALK',%s,%s,%s,false)
            ON CONFLICT (provider,corp_id,external_user_id) WHERE revoked_at IS NULL DO NOTHING RETURNING id""",
                                (owner, corp, user, owner)).fetchone()
    if not result:
        raise DeviceLoginError("DEVICE_IDENTITY_TAKEN")
    append_audit(connection, actor_kind="USER", actor_user_id=owner, resource_id=owner,
                 action="DWS_EMPLOYEE_IDENTITY_VERIFIED", result="SUCCESS", trace_id=trace,
                 details={"bindingId": str(result[0]), "verificationMethod": "DWS_DEVICE"})
    return result[0]


def _watch(connection, attempt, owner, identity, expected, trace, attached):
    """持有申请专用会话锁。服务停止或连接中断会释放锁，未完成申请随后可重新发起。"""
    returned = None
    accepted = False
    old = None
    database_outcome_known = True
    try:
        def prompt(url, code, expires):
            if not connection.execute("""UPDATE public.dws_employee_attempt SET verification_url=%s,user_code=%s,expires_at=%s
                                      WHERE owner_id=%s AND id=%s AND state='PENDING'""",
                                      (url, code, expires, owner, attempt)).rowcount:
                raise DeviceLoginError("DEVICE_LOGIN_FAILED")

        returned = login_device(attempt, prompt, attached)
        with connection.transaction():
            # 同管理员维护和停用账号一样先锁员工；先领取当前申请，再在同一事务绑定并激活授权。
            account = connection.execute("SELECT login_method FROM public.kb_user WHERE id=%s AND status='ACTIVE' FOR UPDATE",
                                         (owner,)).fetchone()
            if not account or not connection.execute(
                """DELETE FROM public.dws_employee_attempt WHERE owner_id=%s AND id=%s AND state='PENDING'
                   AND identity_id IS NOT DISTINCT FROM %s::uuid AND (expires_at IS NULL OR expires_at>clock_timestamp()) RETURNING id""",
                (owner, attempt, identity),
            ).fetchone():
                return
            identity = _confirmed_binding(connection, owner, identity, expected, returned, account[0], trace)
            old = connection.execute("SELECT credential_ref,profile FROM public.dws_employee_grant WHERE owner_id=%s FOR UPDATE",
                                     (owner,)).fetchone()
            connection.execute("""INSERT INTO public.dws_employee_grant AS g
                                  (owner_id,identity_id,credential_ref,profile,state,version,consent_version,confirmed_at,verified_at)
                                  VALUES (%s,%s,%s,%s,'AUTHORIZED',1,%s,clock_timestamp(),clock_timestamp())
                                  ON CONFLICT(owner_id) DO UPDATE SET identity_id=excluded.identity_id,credential_ref=excluded.credential_ref,
                                  profile=excluded.profile,state='AUTHORIZED',version=g.version+1,consent_version=excluded.consent_version,
                                  confirmed_at=excluded.confirmed_at,verified_at=excluded.verified_at""",
                               (owner, identity, attempt, returned, CONSENT_VERSION))
            append_audit(connection, actor_kind="USER", actor_user_id=owner, resource_id=owner,
                         action="DWS_AUTH_CONFIRMED", result="SUCCESS", trace_id=trace, details={"consentVersion": CONSENT_VERSION})
        accepted = True
    except (DeviceLoginError, DeviceConfigurationError, OSError) as error:
        reason = str(error) if isinstance(error, DeviceLoginError) else "DEVICE_PROCESS_FAILED"
        with connection.transaction():
            connection.execute("""UPDATE public.dws_employee_attempt SET state='FAILED',reason=%s,user_code=NULL,
                                  verification_url=NULL,expires_at=NULL WHERE id=%s AND owner_id=%s""", (reason, attempt, owner))
            append_audit(connection, actor_kind="USER", actor_user_id=owner, resource_id=owner,
                         action="DWS_AUTH_CONFIRMATION_FAILED", result="FAILED", reason_code=reason, trace_id=trace)
    except psycopg.Error as error:
        # 连接可能在提交回执前断开。保留隔离槽以免退出实际上已提交的授权，后续查询以库内记录为准。
        database_outcome_known = False
        LOGGER.error("DWS 授权确认数据库连接失败，员工=%s，trace=%s，sqlstate=%s", owner, trace, error.sqlstate)
    finally:
        connection.close()
        clean = old if accepted else (attempt, returned) if returned else None
        if database_outcome_known and clean and not _logout(*clean):
            LOGGER.warning("DWS 旧凭证槽退出失败，授权员工=%s，trace=%s", owner, trace)


def _owner_lock(connection, owner):
    # 同一员工并行点击发起或解除时，串行决定申请代次；无需锁住其他员工。
    connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 19702))", (str(owner),))


def register_employee_auth(app: FastAPI, database_url: str) -> None:
    router = APIRouter(prefix="/api/v1/dws", route_class=LocalAuthRoute)
    processes = {}
    guard = threading.Lock()

    def stop(attempt):
        with guard:
            process = processes.get(attempt)
            if process and process.poll() is None:
                process.terminate()

    def shutdown():
        # 服务正常退出时立即结束本进程持有的设备流；意外退出由数据库会话锁识别失联申请。
        with guard:
            for process in processes.values():
                if process.poll() is None:
                    process.terminate()

    app.router.add_event_handler("shutdown", shutdown)

    @router.get("/me/authorization")
    def status(request: Request):
        trace = request.state.trace_id
        with auth_connection(database_url, trace) as connection:
            actor = read_local_session(connection, request.cookies.get(SESSION_COOKIE), trace)
            return auth_result(_one(connection, actor.user_id, trace, own=True), trace)

    @router.post("/me/authorization")
    def begin(request: Request, body: Consent):
        trace = request.state.trace_id
        attempt = uuid4()
        lease = None
        try:
            with auth_connection(database_url, trace) as connection, connection.transaction():
                actor = lock_local_web_actor(connection, request, trace)
                owner = actor.user_id
                _owner_lock(connection, owner)
                current = _one(connection, owner, trace, own=True)
                if current["state"] == "PENDING":
                    return auth_result(current, trace)
                corporate = _corp()
                bindings = connection.execute("""SELECT id,corp_id,external_user_id FROM public.kb_login_identity
                    WHERE user_id=%s AND provider='DINGTALK' AND revoked_at IS NULL FOR SHARE""", (owner,)).fetchall()
                identity = profile = None
                if bindings:
                    matching = [row for row in bindings if corporate is None or row[1] == corporate]
                    if len(matching) != 1 or not (profile := safe_profile(*matching[0][1:])):
                        raise AuthError(409, "ACCOUNT_STATE_CONFLICT", "DWS_VERIFIED_BINDING_REQUIRED", trace,
                                        public_message="已有钉钉绑定无法确定唯一的企业账号，请联系管理员核实。")
                    identity = matching[0][0]
                elif current["loginMethod"] != "PASSWORD":
                    raise AuthError(409, "ACCOUNT_STATE_CONFLICT", "DWS_VERIFIED_BINDING_REQUIRED", trace,
                                    public_message="请由管理员核对当前知识库账号的钉钉登录身份和所属企业。")
                employee_executable()
                employee_environment(attempt)
                lease = psycopg.connect(database_url, autocommit=True)
                lease.execute("SELECT pg_advisory_lock(hashtextextended(%s,19701))", (str(attempt),))
                connection.execute("""INSERT INTO public.dws_employee_attempt(owner_id,id,identity_id,consent_version,state)
                    VALUES(%s,%s,%s,%s,'PENDING') ON CONFLICT(owner_id) DO UPDATE SET id=excluded.id,identity_id=excluded.identity_id,
                    consent_version=excluded.consent_version,state='PENDING',reason=NULL,verification_url=NULL,user_code=NULL,expires_at=NULL""",
                                   (owner, attempt, identity, body.consent_version))
                append_audit(connection, actor_kind="USER", actor_user_id=owner, resource_id=owner,
                             action="DWS_AUTH_REQUESTED", result="SUCCESS", trace_id=trace, details={"consentVersion": CONSENT_VERSION})
                pending = _one(connection, owner, trace, own=True)

            def run(db):
                def attached(process):
                    with guard:
                        processes[attempt] = process
                    if not db.execute("SELECT 1 FROM public.dws_employee_attempt WHERE id=%s AND state='PENDING'", (attempt,)).fetchone():
                        process.terminate()
                try:
                    _watch(db, attempt, owner, identity, profile, trace, attached)
                finally:
                    with guard:
                        processes.pop(attempt, None)
            threading.Thread(target=run, args=(lease,), daemon=True, name="dws-device").start()
            lease = None
            return auth_result(pending, trace, 202)
        except DeviceConfigurationError as error:
            raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "DWS_CONFIGURATION_REQUIRED", trace, public_message=str(error)) from None
        finally:
            if lease is not None:
                lease.close()

    @router.delete("/me/authorization")
    def revoke(request: Request):
        trace = request.state.trace_id
        with auth_connection(database_url, trace) as connection, connection.transaction():
            actor = lock_local_web_actor(connection, request, trace)
            _owner_lock(connection, actor.user_id)
            attempt = connection.execute("DELETE FROM public.dws_employee_attempt WHERE owner_id=%s RETURNING id",
                                         (actor.user_id,)).fetchone()
            grant = connection.execute("""UPDATE public.dws_employee_grant SET state='REVOKED',
                    version=version+CASE WHEN state='REVOKED' THEN 0 ELSE 1 END WHERE owner_id=%s RETURNING credential_ref,profile""",
                                       (actor.user_id,)).fetchone()
            append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, resource_id=actor.user_id,
                         action="DWS_AUTH_REVOKED", result="SUCCESS", trace_id=trace)
            result = _one(connection, actor.user_id, trace, own=True)
        if attempt:
            stop(attempt[0])
        if grant and not _logout(*grant):
            result["message"] = "知识库授权已解除，DWS 本机凭证退出尚未确认。"
            LOGGER.warning("DWS 本机退出未确认，员工=%s，trace=%s", actor.user_id, trace)
        return auth_result(result, trace)

    @router.get("/admin/employees")
    def employees(request: Request, q: str = "", state: GrantState | None = None,
                  cursor: UUID | None = None, limit: int = Query(50, ge=1, le=100)):
        trace = request.state.trace_id
        with auth_connection(database_url, trace) as connection:
            require_admin(connection, request, trace)
            with connection.cursor(row_factory=dict_row) as rows:
                data = rows.execute("SELECT * FROM (" + DIRECTORY + """) staff WHERE
                        (%(state)s::text IS NULL OR state=%(state)s) AND (%(cursor)s::uuid IS NULL OR owner_id>%(cursor)s)
                        AND (strpos(lower(display_name),lower(%(q)s))>0 OR strpos(lower(login_name),lower(%(q)s))>0)
                        ORDER BY owner_id LIMIT %(limit)s""",
                                    {"corp": _corp(), "q": q, "cursor": cursor, "state": state, "limit": limit+1}).fetchall()
        return auth_result({"items": [_employee(row) for row in data[:limit]],
                            "nextCursor": str(data[limit-1]["owner_id"]) if len(data)>limit else None}, trace)

    def change_binding(owner, request, expect, new_binding):
        trace = request.state.trace_id
        pending = previous = None
        with auth_connection(database_url, trace) as connection, connection.transaction():
            actor = require_admin(connection, request, trace, write=True, target=owner)
            current = _one(connection, owner, trace)
            if not current["canManageBinding"]:
                raise AuthError(409, "ACCOUNT_STATE_CONFLICT", "DWS_BINDING_MANAGED_BY_LOGIN", trace,
                                public_message="请通过账号管理处理扫码登录身份或停用账号。")
            if new_binding and (not safe_profile(*new_binding) or (_corp() and _corp() != new_binding[0])):
                raise AuthError(422, "INVALID_ARGUMENT", "DWS_BINDING_INVALID", trace, public_message="请核对企业 ID 与员工钉钉 userId。")
            actual = UUID(current["bindingId"]) if current["bindingId"] else None
            if new_binding == (current["corpId"], current["externalUserId"]) and expect in (None, actual):
                return auth_result(current, trace)
            if expect != actual or (new_binding is None and actual is None):
                raise AuthError(409, "REVISION_CONFLICT", "DWS_BINDING_CHANGED", trace,
                                public_message="员工的钉钉绑定已变化，请刷新后核实。")
            pending = connection.execute("""SELECT id FROM public.dws_employee_attempt
                    WHERE owner_id=%s AND identity_id IS NOT DISTINCT FROM %s::uuid""", (owner, actual)).fetchone()
            if actual:
                # 先留取这一代的清理对象，数据库触发器随绑定撤销使所有旧任务立即失效。
                previous = connection.execute("SELECT credential_ref,profile FROM public.dws_employee_grant WHERE owner_id=%s AND identity_id=%s",
                                              (owner, actual)).fetchone()
                connection.execute("UPDATE public.kb_login_identity SET revoked_at=clock_timestamp() WHERE id=%s", (actual,))
            if new_binding:
                try:
                    connection.execute("""INSERT INTO public.kb_login_identity(user_id,provider,corp_id,external_user_id,verified_by)
                        VALUES (%s,'DINGTALK',%s,%s,%s)""", (owner, *new_binding, actor.user_id))
                except UniqueViolation:
                    raise AuthError(409, "ACCOUNT_STATE_CONFLICT", "DWS_IDENTITY_ALREADY_BOUND", trace,
                                    public_message="这个钉钉身份已有有效绑定。") from None
            result = _one(connection, owner, trace)
            append_audit(connection, actor_kind="USER", actor_user_id=actor.user_id, resource_id=owner,
                         action="DWS_EMPLOYEE_IDENTITY_VERIFIED" if new_binding else "DWS_EMPLOYEE_IDENTITY_REMOVED",
                         result="SUCCESS", trace_id=trace, details={"previousBindingId":current["bindingId"],"bindingId":result["bindingId"]})
        if pending:
            stop(pending[0])
        if previous and not _logout(*previous):
            result["message"] = "绑定已更新，原凭证在知识库已失效，DWS 本机退出尚未确认。"
            LOGGER.warning("DWS 更换绑定后原槽位退出未确认，员工=%s，trace=%s", owner, trace)
        return auth_result(result, trace)

    @router.put("/admin/employees/{owner}/binding")
    def bind(owner: UUID, body: EmployeeBinding, request: Request):
        return change_binding(owner, request, body.expected_binding_id, (body.corp_id, body.external_user_id))

    @router.delete("/admin/employees/{owner}/binding")
    def unbind(owner: UUID, bindingId: UUID, request: Request):
        return change_binding(owner, request, bindingId, None)

    app.include_router(router)
