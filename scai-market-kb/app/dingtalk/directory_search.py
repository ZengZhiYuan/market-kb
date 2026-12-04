"""为管理端姓名搜索短时复用钉钉应用可见的员工列表。"""

import logging
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from typing import Annotated
from unicodedata import normalize

from fastapi import BackgroundTasks
from pydantic import Field, StringConstraints

from app.dingtalk import DingTalkProviderError
from app.dingtalk.live_directory import LiveDirectory
from app.local_auth import AuthInput
from app.org_directory import ROOT_DEPARTMENT_ID, Employee

LOGGER = logging.getLogger("uvicorn.error")
INDEX_TTL_SECONDS = 300
FAILURE_TTL_SECONDS = 5
RESULT_LIMIT = 30


class DirectorySearchQuery(AuthInput):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    offset: int = Field(0, ge=0)
    index_revision: int | None = Field(None, ge=1, alias="indexRevision")


def name_key(name: str) -> str:
    return normalize("NFKC", name).casefold()


@dataclass(frozen=True)
class SearchEmployee:
    employee: Employee
    departments: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class SearchPage:
    items: list[SearchEmployee]
    total: int
    offset: int
    index_revision: int


class DirectorySearch:
    def __init__(self, directory: LiveDirectory) -> None:
        self.directory = directory
        self._lock = Lock()
        self._generation = 0
        self._refreshing = False
        self._expires_at = 0.0
        self._index: tuple[SearchEmployee, ...] = ()
        self._error: tuple[str, str, int | None] | None = None

    def invalidate(self) -> None:
        with self._lock:
            self._generation += 1
            self._expires_at = 0.0

    def find(self, query: DirectorySearchQuery, tasks: BackgroundTasks, trace: str) -> SearchPage | None:
        with self._lock:
            if monotonic() >= self._expires_at:
                if not self._refreshing:
                    self._refreshing = True
                    self._generation += 1
                    tasks.add_task(self._refresh, trace, self._generation)
                return None
            if self._error is not None:
                raise DingTalkProviderError(*self._error)
            index = self._index
            revision = self._generation

        name = name_key(query.name)
        matches = []
        for hit in index:
            key = name_key(hit.employee.name)
            if name in key:
                matches.append((key != name, key, hit.employee.id, hit))
        matches.sort(key=lambda match: match[:3])
        offset = query.offset if query.index_revision == revision else 0
        page = matches[offset:offset + RESULT_LIMIT]
        return SearchPage([match[3] for match in page], len(matches), offset, revision)

    def _refresh(self, trace: str, generation: int) -> None:
        LOGGER.info("DingTalk directory search refresh started trace_id=%s", trace)
        index: tuple[SearchEmployee, ...] = ()
        error = None
        try:
            index = self._read_index()
        except DingTalkProviderError as failure:
            error = (failure.step, failure.reason, failure.status)
            LOGGER.warning("DingTalk directory search refresh failed trace_id=%s step=%s reason=%s upstream_code=%s",
                           trace, *error)
        except Exception:
            error = ("directory_search", "SEARCH_REFRESH_FAILED", None)
            LOGGER.exception("DingTalk directory search refresh failed trace_id=%s", trace)
        else:
            LOGGER.info("DingTalk directory search refresh complete trace_id=%s employee_count=%d", trace, len(index))
        finally:
            with self._lock:
                if generation == self._generation:
                    self._index = index
                    self._error = error
                    self._expires_at = monotonic() + (FAILURE_TTL_SECONDS if error else INDEX_TTL_SECONDS)
                self._refreshing = False

    def _read_index(self) -> tuple[SearchEmployee, ...]:
        # 只记录通讯录接口实际返回的部门和成员关系，避免展示不可见部门。
        paths = {ROOT_DEPARTMENT_ID: "企业通讯录"}
        pending = [ROOT_DEPARTMENT_ID]
        employees: dict[str, Employee] = {}
        memberships: dict[str, set[str]] = {}
        while pending:
            department_id = pending.pop()
            parent = paths[department_id]
            for child in self.directory.children(department_id):
                if child.id in paths:
                    raise DingTalkProviderError("directory_search", "DEPARTMENT_TREE_CHANGED")
                paths[child.id] = f"{parent} / {child.name}" if department_id != ROOT_DEPARTMENT_ID else child.name
                pending.append(child.id)
            cursor = 0
            while cursor is not None:
                page, cursor = self.directory.employees(department_id, cursor)
                for employee in page:
                    if employees.setdefault(employee.id, employee).name != employee.name:
                        raise DingTalkProviderError("directory_search", "EMPLOYEE_ROSTER_CHANGED")
                    memberships.setdefault(employee.id, set()).add(department_id)
        return tuple(
            SearchEmployee(employee, tuple(sorted(
                ((dept, paths[dept]) for dept in memberships[employee.id]), key=lambda department: (department[1], department[0]),
            )))
            for employee in employees.values()
        )
