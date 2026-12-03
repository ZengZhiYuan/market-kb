"""管理员按钉钉实时通讯录选人，用本地账号和身份绑定判断开户状态。"""

import secrets
from contextlib import contextmanager
from itertools import count
from typing import Annotated
from unicodedata import normalize
from uuid import UUID, uuid4

from argon2.exceptions import HashingError
from psycopg import Connection
from pydantic import Field, SecretStr, StringConstraints, ValidationError
from pypinyin import lazy_pinyin

from app.dingtalk import DingTalkProviderError
from app.local_accounts import UserCreate, account_conflict, create_account
from app.local_auth import (
    PASSWORD_HASHER, PASSWORD_SLOTS, AuthInput, LoginName, password_bytes,
)
from app.org_directory import Employee
from app.web_auth import AuthError

# 去除易混淆字符（0/O/o、1/l/I），方便管理员转交及员工首次手工输入。
_PW_UPPER = "ABCDEFGHJKLMNPQRSTUVWXYZ"
_PW_LOWER = "abcdefghijkmnpqrstuvwxyz"
_PW_DIGITS = "23456789"
_PW_ALL = _PW_UPPER + _PW_LOWER + _PW_DIGITS
_INITIAL_PASSWORD_LENGTH = 12


DepartmentId = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]*$")]


class DirectoryAccountCreate(AuthInput):
    external_user_id: Annotated[str, StringConstraints(min_length=1, max_length=256)] = Field(alias="externalUserId")
    department_id: DepartmentId = Field(alias="departmentId")
    login_name: LoginName | None = Field(None, alias="loginName")
    initial_password: SecretStr | None = Field(None, alias="initialPassword", min_length=8, max_length=128)


def generate_initial_password() -> str:
    """生成 12 位包含大小写字母与数字的随机强密码。"""
    chars = [
        secrets.choice(_PW_UPPER),
        secrets.choice(_PW_LOWER),
        secrets.choice(_PW_DIGITS),
        *(secrets.choice(_PW_ALL) for _ in range(_INITIAL_PASSWORD_LENGTH - 3)),
    ]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def set_initial_password(connection: Connection, user_id: UUID, initial_password: SecretStr | None, trace: str) -> str:
    """为新开户的钉钉员工写入密码哈希并激活账号，返回仅供本次展示的明文初始密码。"""
    raw = initial_password if initial_password is not None else SecretStr(generate_initial_password())
    encoded = password_bytes(raw, trace)
    try:
        with PASSWORD_SLOTS:
            password_hash = PASSWORD_HASHER.hash(encoded)
    except HashingError:
        raise AuthError(503, "AUTHORIZATION_UNAVAILABLE", "LOCAL_PASSWORD_HASH_FAILED", trace) from None
    connection.execute(
        """UPDATE kb_user SET status='ACTIVE', login_method='PASSWORD', password_hash=%s,
                  revision=revision+1, updated_at=clock_timestamp()
           WHERE id=%s""",
        (password_hash, user_id),
    )
    return raw.get_secret_value()


@contextmanager
def directory_errors(trace: str):
    try:
        yield
    except DingTalkProviderError as error:
        if error.reason == "EMPLOYEE_UNAVAILABLE":
            raise account_conflict(trace, "DINGTALK_DIRECTORY_EMPLOYEE_UNAVAILABLE",
                                   "该员工已不可用或已调整部门，请刷新通讯录后重新选择。") from None
        message = "读取钉钉通讯录失败，请稍后重试。"
        if error.reason == "API_ERROR" and error.status == 88:
            message = "应用无法读取此通讯录数据，请核对钉钉应用的通讯录权限及可见范围。"
        raise AuthError(502, "DINGTALK_UPSTREAM_ERROR", f"DINGTALK_{error.reason}", trace,
                        upstream_step=error.step, upstream_status=error.status, public_message=message) from None


def directory_accounts(connection: Connection, corp: str, employee_ids: list[str]) -> dict:
    # 从本页钉钉 ID 出发匹配登录身份。只有历史账号才需要经 org_user 还原旧的本地 ID。
    rows = connection.execute(
        """SELECT e.external_id, u.id, k.id,
                  CASE WHEN i.scan_login_enabled THEN 'SCAN_ENABLED'
                       WHEN i.id IS NOT NULL THEN 'DWS_BOUND'
                       WHEN k.id IS NOT NULL AND (k.status <> 'DISABLED' OR k.login_name IS NOT NULL)
                           THEN 'ACCOUNT_EXISTS'
                       ELSE 'AVAILABLE' END AS state
           FROM unnest(%s::text[]) AS e(external_id)
           LEFT JOIN org_user u ON u.corp_id=%s AND u.ding_user_id=e.external_id
           LEFT JOIN kb_user k ON k.id=u.id
           LEFT JOIN kb_login_identity i ON i.provider='DINGTALK' AND i.corp_id=%s
               AND i.external_user_id=e.external_id AND i.revoked_at IS NULL""",
        (employee_ids, corp, corp),
    ).fetchall()
    return {external: (directory_id, historical, state) for external, directory_id, historical, state in rows}


def directory_employees(connection: Connection, corp: str, employees: list[Employee], next_cursor: int | None) -> dict:
    accounts = directory_accounts(connection, corp, [employee.id for employee in employees])
    items = []
    for employee in employees:
        state = accounts[employee.id][2]
        items.append({"id": employee.id, "displayName": employee.name, "bound": state != "AVAILABLE",
                      "accountState": state})
    return {"items": items, "nextCursor": next_cursor}


def open_directory_account(connection: Connection, corp: str, body: DirectoryAccountCreate,
                           employee: Employee, trace: str) -> UUID:
    # 尚未开户的员工没有可锁的数据库行。按企业和钉钉身份串行化并发开户，再读取最新绑定。
    connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                       (f"dingtalk-directory-account:{corp}:{employee.id}",))
    directory_id, historical, state = directory_accounts(connection, corp, [employee.id])[employee.id]
    if state != "AVAILABLE":
        raise account_conflict(trace, "DINGTALK_DIRECTORY_ACCOUNT_EXISTS", "这名员工已有账号或绑定，请在原账号中核对扫码登录。")
    user_id = directory_id or uuid4()
    # 汉字取无声调全拼，英文及数字保留；姓名没有可转换字符时沿用原有的唯一登录名。
    romanized = normalize("NFKD", "".join(lazy_pinyin(normalize("NFKC", employee.name))).casefold())
    base = "".join(char for char in romanized if char.isascii() and char.isalnum()) or f"ding_{user_id.hex}"
    for number in count(1):
        suffix = "" if number == 1 else str(number)
        # 本地登录名上限为 128 字符，生成时为同名序号预留位置。
        login_name = body.login_name or (base[:128 - len(suffix)] + suffix)
        try:
            account = UserCreate(loginName=login_name, displayName=employee.name, existingUserId=historical)
        except ValidationError:
            raise AuthError(422, "INVALID_ARGUMENT", "DINGTALK_DIRECTORY_ACCOUNT_INVALID", trace,
                            public_message="登录名或通讯录姓名不符合开户要求，请核对后重试。") from None
        # 唯一索引同时约束手动和钉钉开户；保存点让同音或并发冲突只重试本次命名。
        try:
            with connection.transaction():
                return create_account(connection, account, trace, new_user_id=user_id)
        except AuthError as error:
            if body.login_name is not None or error.reason != "LOCAL_LOGIN_NAME_EXISTS":
                raise
