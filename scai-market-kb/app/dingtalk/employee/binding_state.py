"""在调用方的员工身份变更事务中维护 DWS 授权和设备申请，并在提交后清理进程与凭证槽。"""

import logging
import threading
from uuid import UUID

from psycopg import Connection

from app.dingtalk.employee.device import DeviceConfigurationError, logout_slot

LOGGER = logging.getLogger("uvicorn.error")

# 模块级在途设备授权进程表：使员工工作台、账号停用与扫码换绑共享同一套终止能力。
_PROCESSES: dict[UUID, object] = {}
_PROCESSES_LOCK = threading.Lock()


def register_attempt_process(attempt: UUID, process) -> None:
    """登记本进程启动的 DWS 设备授权子进程。"""
    with _PROCESSES_LOCK:
        _PROCESSES[attempt] = process


def unregister_attempt_process(attempt: UUID) -> None:
    """注销已结束的 DWS 设备授权子进程。"""
    with _PROCESSES_LOCK:
        _PROCESSES.pop(attempt, None)


def stop_attempt_process(attempt: UUID | None) -> None:
    """如果指定申请在本进程内仍在运行，立即终止对应 DWS 设备流子进程。"""
    if attempt is None:
        return
    with _PROCESSES_LOCK:
        process = _PROCESSES.get(attempt)
        if process is not None and process.poll() is None:
            process.terminate()


def shutdown_attempt_processes() -> None:
    """服务正常退出时结束本进程持有的全部设备授权子进程。"""
    with _PROCESSES_LOCK:
        for process in _PROCESSES.values():
            if process.poll() is None:
                process.terminate()


def cleanup_revoked_dws(
    attempt: UUID | None,
    grant: tuple[UUID, str] | None,
    *,
    owner: UUID,
    trace: str,
    action_label: str = "撤销授权",
) -> bool:
    """事务提交后终止失效申请的子进程并退出旧 DWS 凭证槽。

    返回值表示本机凭证退出是否已确认（无需退出时返回 True）。
    """
    stop_attempt_process(attempt)
    if grant is None:
        return True
    try:
        logged_out = logout_slot(*grant)
    except (OSError, DeviceConfigurationError):
        logged_out = False
    if not logged_out:
        LOGGER.warning("DWS %s后本机凭证退出未确认，员工=%s，trace=%s", action_label, owner, trace)
    return logged_out


def revoke_employee_grant(
    connection: Connection, owner: UUID, *, identity_id: UUID | None = None,
) -> tuple[UUID | None, tuple[UUID, str] | None]:
    """清理指定员工的申请并撤销授权，返回可在提交后清理的申请和凭据槽。

    调用方在事务内锁定员工。停用账号或员工主动解除时处理其全部身份，
    解绑时只处理指定身份；重复撤销保留版本号，同时允许重试退出旧凭据槽。
    """
    scope = {"owner": owner, "identity": identity_id}
    attempt = connection.execute(
        """DELETE FROM dws_employee_attempt WHERE owner_id=%(owner)s
           AND (%(identity)s::uuid IS NULL OR identity_id=%(identity)s) RETURNING id""", scope,
    ).fetchone()
    grant = connection.execute(
        """UPDATE dws_employee_grant SET state='REVOKED',
                  version=version+CASE WHEN state='REVOKED' THEN 0 ELSE 1 END
           WHERE owner_id=%(owner)s AND (%(identity)s::uuid IS NULL OR identity_id=%(identity)s)
           RETURNING credential_ref,profile""", scope,
    ).fetchone()
    return (attempt[0] if attempt else None), grant


def cancel_first_binding_attempt(connection: Connection, owner: UUID) -> UUID | None:
    """在写入新绑定的同一事务中取消首次设备申请，使迟到回执无法重新绑定。"""
    attempt = connection.execute(
        """DELETE FROM dws_employee_attempt WHERE owner_id=%s AND identity_id IS NULL RETURNING id""",
        (owner,),
    ).fetchone()
    return attempt[0] if attempt else None
