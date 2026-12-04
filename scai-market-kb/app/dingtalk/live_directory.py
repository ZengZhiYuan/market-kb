"""管理端读取钉钉应用可见的部门和在用员工，并在开户时重新核对所选员工。"""

from typing import Any

from app.dingtalk import DingTalkProviderError, required_text
from app.org_directory import (
    PAGE_SIZE,
    Department,
    DingTalkDirectory,
    Employee,
    flag_value,
    list_value,
    object_value,
    positive_id,
)


def _employee(step: str, value: Any) -> Employee:
    row = object_value(step, value)
    departments = tuple(positive_id(step, item) for item in list_value(step, row.get("dept_id_list")))
    activated = flag_value(step, row.get("active"))
    disabled = flag_value(step, row["disable_status"]) if "disable_status" in row else False
    return Employee(
        required_text(step, row, "userid"), required_text(step, row, "name"),
        activated and not disabled, departments,
    )


class LiveDirectory(DingTalkDirectory):
    """浏览、姓名搜索和开户复核使用相同的通讯录读取规则。"""

    def children(self, department_id: str) -> list[Department]:
        step = "directory_children"
        response = self.directory_call(step, "/topapi/v2/department/listsub", self.client.application_access_token(),
                                       {"dept_id": int(department_id)})
        departments = []
        for value in list_value(step, response.get("result")):
            row = object_value(step, value)
            child = positive_id(step, row.get("dept_id"))
            if child == department_id or positive_id(step, row.get("parent_id")) != department_id:
                raise DingTalkProviderError(step, "DEPARTMENT_TREE_CHANGED")
            departments.append(Department(child, required_text(step, row, "name"), department_id))
        return departments

    def employees(self, department_id: str, cursor: int = 0) -> tuple[list[Employee], int | None]:
        step = "directory_employees"
        # 只请求当前页，排除钉钉标记为访问受限的员工；浏览时不会读取角色或下级部门的成员。
        response = self.directory_call(step, "/topapi/v2/user/list", self.client.application_access_token(), {
            "dept_id": int(department_id), "cursor": cursor, "size": PAGE_SIZE, "contain_access_limit": False,
        })
        page = object_value(step, response.get("result"))
        employees = []
        for row in list_value(step, page.get("list")):
            employee = _employee(step, row)
            if employee.active and department_id in employee.department_ids:
                employees.append(employee)
        if not flag_value(step, page.get("has_more")):
            return employees, None
        next_cursor = int(positive_id(step, page.get("next_cursor")))
        if next_cursor <= cursor:
            raise DingTalkProviderError(step, "PAGINATION_STALLED")
        return employees, next_cursor

    def verify_employee(self, employee_id: str, department_id: str) -> Employee:
        step = "directory_employee_detail"
        token = self.client.application_access_token()
        try:
            response = self.directory_call(step, "/topapi/v2/user/get", token, {"userid": employee_id})
        except DingTalkProviderError as error:
            # 用户无效或找不到该用户，须重新选人。权限与网络故障保留上游原因。
            if error.reason == "API_ERROR" and error.status in (33012, 60121):
                raise DingTalkProviderError(step, "EMPLOYEE_UNAVAILABLE", error.status) from None
            raise
        employee = _employee(step, response.get("result"))
        if employee.id != employee_id or not employee.active or department_id not in employee.department_ids:
            raise DingTalkProviderError(step, "EMPLOYEE_UNAVAILABLE")
        return employee
