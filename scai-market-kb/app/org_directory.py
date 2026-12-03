from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request

from app.dingtalk import DingTalkClient, DingTalkProviderError, required_text

API_ROOT = "https://oapi.dingtalk.com"
ROOT_DEPARTMENT_ID = "1"
PAGE_SIZE = 20


@dataclass(frozen=True)
class Department:
    id: str
    name: str
    parent_id: str | None


@dataclass(frozen=True)
class Role:
    id: str
    name: str


@dataclass(frozen=True)
class RoleAssignment:
    role_id: str
    department_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Employee:
    id: str
    name: str
    active: bool
    department_ids: tuple[str, ...]
    roles: tuple[RoleAssignment, ...] = ()


@dataclass(frozen=True)
class DirectorySnapshot:
    corp_id: str
    departments: tuple[Department, ...]
    roles: tuple[Role, ...]
    employees: tuple[Employee, ...]


def object_value(step: str, value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DingTalkProviderError(step, "INVALID_RESPONSE")
    return value


def list_value(step: str, value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise DingTalkProviderError(step, "INVALID_RESPONSE")
    return value


def is_positive_id_text(value: Any) -> bool:
    return isinstance(value, str) and value.isascii() and value.isdigit() and not value.startswith("0")


def positive_id(step: str, value: Any) -> str:
    if type(value) is int and value > 0:
        return str(value)
    if is_positive_id_text(value):
        return value
    raise DingTalkProviderError(step, "INVALID_RESPONSE")


def flag_value(step: str, value: Any) -> bool:
    if type(value) is bool:
        return value
    if value in ("true", "false"):
        return value == "true"
    raise DingTalkProviderError(step, "INVALID_RESPONSE")


class DingTalkDirectory:
    """Read the authorized root directory, including role assignments."""

    def __init__(self, client: DingTalkClient) -> None:
        self.client = client

    def directory_call(
        self, step: str, path: str, token: str, body: dict[str, int | bool | str] | None = None
    ) -> dict[str, Any]:
        url = f"{API_ROOT}{path}?{urlencode({'access_token': token})}"
        response = self.client.send(step, Request(url)) if body is None else self.client.post(step, url, body)
        error_code = response.get("errcode")
        if type(error_code) is not int:
            raise DingTalkProviderError(step, "INVALID_RESPONSE")
        if error_code:
            raise DingTalkProviderError(step, "API_ERROR", error_code)
        return response

    def verify_scope(self, token: str) -> None:
        step = "directory_scope"
        response = self.directory_call(step, "/auth/scopes", token)
        scopes = object_value(step, response.get("auth_org_scopes"))
        departments = list_value(step, scopes.get("authed_dept"))
        if ROOT_DEPARTMENT_ID not in {positive_id(step, department) for department in departments}:
            raise DingTalkProviderError(step, "ROOT_SCOPE_REQUIRED")

    def read_departments(self, token: str) -> dict[str, Department]:
        step = "directory_department"
        root_result = self.directory_call(step, "/topapi/v2/department/get", token, {"dept_id": 1}).get("result")
        root = object_value(step, root_result)
        if positive_id(step, root.get("dept_id")) != ROOT_DEPARTMENT_ID:
            raise DingTalkProviderError(step, "ROOT_DEPARTMENT_MISMATCH")
        departments = {ROOT_DEPARTMENT_ID: Department(ROOT_DEPARTMENT_ID, required_text(step, root, "name"), None)}
        pending = [ROOT_DEPARTMENT_ID]
        while pending:
            parent = pending.pop()
            result = self.directory_call(
                step, "/topapi/v2/department/listsub", token, {"dept_id": int(parent)}
            ).get("result")
            for raw in list_value(step, result):
                child = object_value(step, raw)
                identifier = positive_id(step, child.get("dept_id"))
                if identifier in departments or positive_id(step, child.get("parent_id")) != parent:
                    raise DingTalkProviderError(step, "DEPARTMENT_TREE_CHANGED")
                departments[identifier] = Department(identifier, required_text(step, child, "name"), parent)
                pending.append(identifier)
        return departments

    def read_employee_pages(self, token: str, department: str) -> Iterator[dict[str, Any]]:
        step = "directory_employee"
        cursor = 0
        while True:
            result = object_value(step, self.directory_call(
                step, "/topapi/v2/user/list", token,
                {"dept_id": int(department), "cursor": cursor, "size": PAGE_SIZE, "contain_access_limit": True},
            ).get("result"))
            for employee in list_value(step, result.get("list")):
                yield object_value(step, employee)
            if not flag_value(step, result.get("has_more")):
                return
            next_cursor = int(positive_id(step, result.get("next_cursor")))
            if next_cursor <= cursor:
                raise DingTalkProviderError(step, "PAGINATION_STALLED")
            cursor = next_cursor

    def read_role_pages(
        self, step: str, path: str, token: str, extra: dict[str, int]
    ) -> Iterator[dict[str, Any]]:
        offset = 0
        while True:
            page = object_value(step, self.directory_call(
                step, path, token, {**extra, "offset": offset, "size": PAGE_SIZE}
            ).get("result"))
            values = list_value(step, page.get("list"))
            for item in values:
                yield object_value(step, item)
            if not flag_value(step, page.get("hasMore")):
                return
            next_offset = int(positive_id(step, page["nextCursor"])) if "nextCursor" in page else offset + len(values)
            if not values or next_offset <= offset:
                raise DingTalkProviderError(step, "PAGINATION_STALLED")
            offset = next_offset

    def read_snapshot(self) -> DirectorySnapshot:
        token = self.client.application_access_token()
        self.verify_scope(token)
        departments = self.read_departments(token)
        employees: dict[str, Employee] = {}
        seen_departments: dict[str, set[str]] = {}
        step = "directory_employee"
        for department_id in departments:
            for row in self.read_employee_pages(token, department_id):
                uid = required_text(step, row, "userid")
                name = required_text(step, row, "name")
                active = flag_value(step, row.get("active"))
                disabled = flag_value(step, row["disable_status"]) if "disable_status" in row else False
                department_ids = {
                    positive_id(step, value) for value in list_value(step, row.get("dept_id_list"))
                }
                employee = Employee(uid, name, active and not disabled, tuple(sorted(department_ids)))
                seen = seen_departments.setdefault(uid, set())
                if employees.setdefault(uid, employee) != employee or department_id in seen:
                    raise DingTalkProviderError(step, "EMPLOYEE_ROSTER_CHANGED")
                seen.add(department_id)
        if any(seen_departments[uid] != set(employee.department_ids) for uid, employee in employees.items()):
            raise DingTalkProviderError(step, "EMPLOYEE_ROSTER_CHANGED")

        roles: dict[str, Role] = {}
        for group in self.read_role_pages("directory_role", "/topapi/role/list", token, {}):
            for raw in list_value("directory_role", group.get("roles")):
                role = object_value("directory_role", raw)
                role_id = positive_id("directory_role", role.get("id"))
                if role_id in roles:
                    raise DingTalkProviderError("directory_role", "DUPLICATE_ROLE")
                roles[role_id] = Role(role_id, required_text("directory_role", role, "name"))

        assignments: dict[str, dict[str, RoleAssignment]] = {}
        step = "directory_role_member"
        for role_id in roles:
            for row in self.read_role_pages(step, "/topapi/role/simplelist", token, {"role_id": int(role_id)}):
                uid = required_text(step, row, "userid")
                for_employee = assignments.setdefault(uid, {})
                if uid not in employees or role_id in for_employee:
                    raise DingTalkProviderError(step, "ROLE_ROSTER_CHANGED")
                raw_scopes = list_value(step, row["manageScopes"]) if "manageScopes" in row else []
                scope_ids = {positive_id(step, object_value(step, scope).get("dept_id")) for scope in raw_scopes}
                # 角色范围引用的是钉钉部门 ID。即使部门不在本次目录中也保留原值，
                # 避免把受限角色变成空范围角色；授权查询只匹配本企业有效部门。
                for_employee[role_id] = RoleAssignment(role_id, tuple(sorted(scope_ids)))
        self.verify_scope(token)
        return DirectorySnapshot(
            self.client.config.corp_id,
            tuple(departments.values()),
            tuple(roles.values()),
            tuple(
                replace(employee, roles=tuple(assignments.get(employee.id, {}).values()))
                for employee in employees.values()
            ),
        )
