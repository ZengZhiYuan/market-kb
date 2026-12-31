"""隔离测试样本：随机 PostgreSQL 临时库、可控对象存储和回环 HTTP 客户端。

数据库集成用例必须显式配置 TEST_IDENTITY_ADMIN_DATABASE_URL，指向可创建/删除临时库的
隔离 PostgreSQL 实例。未配置时绝不回落到业务 DATABASE_URL。
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import threading
import time
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Iterator
from uuid import UUID, uuid4

from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from app.database import connect_database
from app.local_accounts import UserCreate, bootstrap_admin
from app.migrate import load_migrations, migrate
from app.object_storage import ObjectStore, StorageError
from app.worker import OutboxWorker
from app.pilot_bootstrap import SpaceManifest, SpaceSpec, bootstrap_local_spaces

ADMIN_DATABASE_URL_ENV = "TEST_IDENTITY_ADMIN_DATABASE_URL"
SKIP_REASON = f"{ADMIN_DATABASE_URL_ENV} 未配置（隔离测试库未就绪）"
TEST_DATABASE_PREFIX = "kb_test_"
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 清理这些环境变量，避免本机凭据或配置影响测试行为。
_SCRUBBED_ENV = (
    "DATABASE_URL",
    "KB_DATABASE_SCHEMA",
    "KB_URL_PREFIX",
    "KB_PUBLIC_ORIGIN",
    "KB_DINGTALK_CONFIG_FILE",
    "DWS_EXECUTABLE",
    "DWS_EMPLOYEE_STATE_DIR",
    "DWS_CONFIG_DIR",
    "KB_DWS_REQUIRED",
    "KB_DINGTALK_SCAN_LOGIN",
    "KB_DINGTALK_SCAN_ONLY",
    "KB_NAMING_AGENT_URL",
    "KB_NAMING_AGENT_TOKEN",
    "KB_TAG_AGENT_URL",
    "KB_TAG_AGENT_TOKEN",
    "KB_WORKBUDDY_LOCAL_CLIENT_ID",
    "KB_WORKBUDDY_LOCAL_CLIENT_SECRET",
    "KB_WORKBUDDY_LOCAL_KEY",
    "WORKBUDDY_CLIENT_ID",
    "WORKBUDDY_CLIENT_SECRET",
    "WORKBUDDY_REDIRECT_URI",
    "CODEX_MCP_CLIENT_ID",
    "CODEX_MCP_CURSOR_SECRET",
    "CODEX_MCP_REDIRECT_URI",
    "OSS_REGION",
    "KB_STORAGE_BACKEND",
    "KB_LOCAL_STORAGE_DIR",
    "OSS_BUCKET",
    "OSS_ENDPOINT",
    "OSS_OBJECT_PREFIX",
    "OSS_ACCESS_KEY_ID",
    "OSS_ACCESS_KEY_SECRET",
)


def admin_database_url() -> str | None:
    value = os.environ.get(ADMIN_DATABASE_URL_ENV, "").strip()
    return value or None


def require_admin_database_url() -> str:
    value = admin_database_url()
    if value is None:
        raise RuntimeError(f"Set {ADMIN_DATABASE_URL_ENV} to an isolated PostgreSQL admin URL")
    return value


def database_available() -> bool:
    return admin_database_url() is not None


def _with_dbname(url: str, database: str) -> str:
    info = conninfo_to_dict(url)
    info["dbname"] = database
    return make_conninfo(**info)


def database_name(url: str) -> str:
    return conninfo_to_dict(url).get("dbname", "")


@contextmanager
def isolated_database() -> Iterator[str]:
    """创建随机临时库并迁移到当前版本；退出时只回收本次创建且名称匹配的库。"""
    admin_url = require_admin_database_url()
    name = f"{TEST_DATABASE_PREFIX}{uuid4().hex[:12]}"
    if not re.fullmatch(r"kb_test_[0-9a-f]{12}", name):
        raise RuntimeError("Unexpected temporary database name")
    with connect_database(admin_url, autocommit=True, connect_timeout=5) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = _with_dbname(admin_url, name)
    try:
        migrate(url, expected_database=name)
        yield url
    finally:
        try:
            with connect_database(admin_url, autocommit=True, connect_timeout=5) as admin:
                admin.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)),
                )
        except Exception:
            # 临时库回收失败不能掩盖用例本身的失败；记录名称供运维清理。
            print(f"WARNING: failed to drop isolated test database {name}")


class MemoryStorage:
    """实现 ObjectStore 协议的内存对象存储，用于隔离测试。"""

    bucket = "kb-test-bucket"

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.multiparts: dict[tuple[str, str], dict] = {}
        self.part_objects: dict[tuple[str, str, int], bytes] = {}
        self.deleted: list[tuple[str, str]] = []

    def start_multipart(self, key: str, content_type: str) -> str:
        upload_id = f"mp-{uuid4().hex}"
        self.multiparts[(key, upload_id)] = {"content_type": content_type}
        return upload_id

    def sign_put(self, key: str, length: int, seconds: int, *, content_type: str | None = None,
                 upload_id: str | None = None, part_number: int | None = None) -> dict:
        return {"url": f"memory://{self.bucket}/{key}", "method": "PUT", "headers": {}, "sizeBytes": length}

    def complete_multipart(self, key: str, upload_id: str, parts: list[dict]) -> None:
        if (key, upload_id) not in self.multiparts:
            raise StorageError("OSS_MULTIPART_NOT_FOUND")
        data = bytearray()
        for part in parts:
            chunk = self.part_objects.get((key, upload_id, int(part["partNumber"])))
            if chunk is None:
                raise StorageError("OSS_MULTIPART_INVALID")
            data.extend(chunk)
        self.objects[(self.bucket, key)] = bytes(data)

    def abort_multipart(self, bucket: str, key: str, upload_id: str) -> None:
        self.require_bucket(bucket)
        if (key, upload_id) not in self.multiparts:
            raise StorageError("OSS_MULTIPART_NOT_FOUND")
        del self.multiparts[(key, upload_id)]
        for part in [item for item in self.part_objects if item[0] == key and item[1] == upload_id]:
            del self.part_objects[part]

    @contextmanager
    def open(self, bucket: str, key: str, *, byte_range: str | None = None) -> Iterator[Iterator[bytes]]:
        self.require_bucket(bucket)
        if (bucket, key) not in self.objects:
            raise StorageError("OSS_OBJECT_NOT_FOUND", retryable=True)
        data = self.objects[(bucket, key)]
        if byte_range is not None:
            match = re.fullmatch(r"bytes=(\d+)-(\d+)", byte_range)
            if match is None:
                raise StorageError("OSS_RANGE_MISMATCH")
            start, end = int(match[1]), int(match[2])
            data = data[start:end + 1]

        def chunks():
            size = 1024 * 1024
            for offset in range(0, len(data), size):
                yield data[offset:offset + size]

        yield chunks()

    def put(self, key: str, body: BinaryIO, content_type: str, size: int) -> None:
        data = body.read()
        if len(data) != size:
            raise StorageError("OSS_PUT_SIZE_MISMATCH")
        self.objects[(self.bucket, key)] = data

    def require_bucket(self, bucket: str) -> None:
        if bucket != self.bucket:
            raise StorageError("OSS_BUCKET_MISMATCH")

    def delete(self, bucket: str, key: str) -> None:
        self.require_bucket(bucket)
        if (bucket, key) not in self.objects:
            raise StorageError("OSS_OBJECT_NOT_FOUND", retryable=True)
        del self.objects[(bucket, key)]
        self.deleted.append((bucket, key))

    def list_final_objects(self, cursor: str | None) -> tuple[list[tuple[str, datetime]], str | None]:
        stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
        items = sorted((key, stamp) for (bucket, key) in self.objects if bucket == self.bucket and key.startswith("final/"))
        start = int(cursor) if cursor else 0
        page = items[start:start + 500]
        return page, str(start + 500) if start + 500 < len(items) else None

    # 测试辅助：直接写入暂存对象模拟浏览器 PUT 成功。
    def write_staging(self, key: str, data: bytes) -> None:
        self.objects[(self.bucket, key)] = data

    def write_object(self, key: str, data: bytes) -> None:
        self.objects[(self.bucket, key)] = data


class ApiResponse:
    def __init__(self, status: int, headers: dict[str, str], body: object, raw: bytes) -> None:
        self.status = status
        self.headers = headers
        self.body = body
        self.raw = raw

    @property
    def data(self):
        if isinstance(self.body, dict):
            return self.body.get("data")
        return None

    @property
    def error(self):
        if isinstance(self.body, dict):
            return self.body.get("error")
        return None

    @property
    def trace_id(self):
        if isinstance(self.body, dict):
            return self.body.get("traceId")
        return self.headers.get("x-trace-id")


class ApiClient:
    """使用标准库 http.client 访问回环 Uvicorn 的网页 API 客户端。"""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.origin = f"http://{host}:{port}"
        self.cookies: dict[str, str] = {}
        self.csrf_token: str | None = None
        self.user_id: str | None = None
        self.display_name: str | None = None

    def clone(self) -> "ApiClient":
        other = ApiClient(self.host, self.port)
        other.cookies = dict(self.cookies)
        other.csrf_token = self.csrf_token
        other.user_id = self.user_id
        other.display_name = self.display_name
        return other

    def request(self, method: str, path: str, body: object | None = None, *,
                headers: dict[str, str] | None = None, use_csrf: bool = True,
                send_origin: bool = True) -> ApiResponse:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=30)
        payload: bytes | None = None
        request_headers = {"Accept": "application/json"}
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        if method != "GET" and send_origin:
            request_headers["Origin"] = self.origin
        if self.cookies:
            request_headers["Cookie"] = "; ".join(f"{key}={value}" for key, value in self.cookies.items())
        if use_csrf and self.csrf_token and method not in {"GET", "HEAD"}:
            request_headers["X-CSRF-Token"] = self.csrf_token
        if headers:
            request_headers.update(headers)
        try:
            conn.request(method, path, body=payload, headers=request_headers)
            response = conn.getresponse()
            raw = response.read()
            lowered = {key.lower(): value for key, value in response.getheaders()}
            parsed: object = None
            if raw and "json" in lowered.get("content-type", ""):
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except ValueError:
                    parsed = raw
            for cookie in response.headers.get_all("Set-Cookie") or []:
                name, _, rest = cookie.partition("=")
                value = rest.split(";", 1)[0]
                if value:
                    self.cookies[name.strip()] = value
                else:
                    self.cookies.pop(name.strip(), None)
            if isinstance(parsed, dict) and isinstance(parsed.get("data"), dict):
                if "csrfToken" in parsed["data"]:
                    self.csrf_token = parsed["data"]["csrfToken"]
                if "userId" in parsed["data"]:
                    self.user_id = parsed["data"]["userId"]
                if "displayName" in parsed["data"]:
                    self.display_name = parsed["data"]["displayName"]
            return ApiResponse(response.status, lowered, parsed, raw)
        finally:
            conn.close()

    def get(self, path: str, **kwargs) -> ApiResponse:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, body: object | None = None, **kwargs) -> ApiResponse:
        return self.request("POST", path, body, **kwargs)

    def put(self, path: str, body: object | None = None, **kwargs) -> ApiResponse:
        return self.request("PUT", path, body, **kwargs)

    def patch(self, path: str, body: object | None = None, **kwargs) -> ApiResponse:
        return self.request("PATCH", path, body, **kwargs)

    def delete(self, path: str, **kwargs) -> ApiResponse:
        return self.request("DELETE", path, **kwargs)

    def login(self, login_name: str, password: str) -> ApiResponse:
        response = self.post("/api/v1/session/login", {"loginName": login_name, "password": password})
        return response

    def idempotent(self, method: str, path: str, body: object | None = None, *, key: str | None = None,
                   revision: int | None = None, extra_headers: dict[str, str] | None = None) -> ApiResponse:
        headers = {"Idempotency-Key": key or str(uuid4())}
        if revision is not None:
            headers["If-Match"] = f'"{revision}"'
        if extra_headers:
            headers.update(extra_headers)
        return self.request(method, path, body, headers=headers)


class KbTestApp:
    """一个完整的隔离知识库实例：临时库、应用、回环 Uvicorn 和内存对象存储。"""

    def __init__(self, *, admin_login: str = "operator", admin_display: str = "配置管理员",
                 workbuddy=None, codex=None, local_assistant=None) -> None:
        self._stack = ExitStack()
        self._saved_env: dict[str, str | None] = {}
        self.database_url = ""
        self.database_name = ""
        self.storage = MemoryStorage()
        self.app = None
        self.server = None
        self.thread: threading.Thread | None = None
        self.host = "127.0.0.1"
        self.port = 0
        self.admin_login = admin_login
        self.admin_display = admin_display
        self.admin_token: str | None = None
        self.admin_user_id: str | None = None
        self.spaces: dict[str, dict] = {}
        self.workbuddy = workbuddy
        self.codex = codex
        self.local_assistant = local_assistant

    def __enter__(self) -> "KbTestApp":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    def start(self) -> None:
        for key in _SCRUBBED_ENV:
            self._saved_env[key] = os.environ.pop(key, None)
        try:
            self.database_url = self._stack.enter_context(isolated_database())
            self.database_name = database_name(self.database_url)
            with connect_database(self.database_url, autocommit=True, connect_timeout=5) as connection:
                manifest = SpaceManifest(
                    change_ref="test-bootstrap",
                    spaces=[
                        SpaceSpec(code="group-g", name="集团 G", kind="GROUP"),
                        SpaceSpec(code="park-p", name="景区 P", kind="PARK"),
                    ],
                )
                bootstrap_local_spaces(connection, manifest, uuid4().hex, apply=True)
                body = UserCreate(loginName=self.admin_login, displayName=self.admin_display)
                created = bootstrap_admin(connection, body, uuid4().hex)
                self.admin_token = created["token"]
                self.admin_user_id = created["userId"]
                self.spaces = {
                    code: {"id": str(identity), "code": code, "name": name, "kind": kind}
                    for identity, code, name, kind in connection.execute(
                        "SELECT id,code,name,kind FROM kb_space ORDER BY code",
                    ).fetchall()
                }

            import uvicorn
            from app.main import create_app

            self.app = create_app(
                database_url=self.database_url, storage=self.storage, workbuddy=self.workbuddy,
                codex=self.codex, local_assistant=self.local_assistant,
            )
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind((self.host, 0))
                self.port = probe.getsockname()[1]
            config = uvicorn.Config(self.app, host=self.host, port=self.port, log_level="warning", access_log=False)
            self.server = uvicorn.Server(config)
            self.server.install_signal_handlers = lambda: None
            self.thread = threading.Thread(target=self.server.run, name="kb-test-server", daemon=True)
            self.thread.start()
            deadline = time.time() + 20
            while not self.server.started:
                if time.time() > deadline or not self.thread.is_alive():
                    raise RuntimeError("Test API server did not start")
                time.sleep(0.02)
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        try:
            if self.server is not None:
                self.server.should_exit = True
            if self.thread is not None:
                self.thread.join(timeout=15)
        finally:
            self.thread = None
            self.server = None
            self.app = None
            self._stack.close()
            for key, value in self._saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            self._saved_env.clear()

    def client(self) -> ApiClient:
        return ApiClient(self.host, self.port)

    def admin_client(self, password: str = "AdminTest123!") -> ApiClient:
        client = self.client()
        activation = client.post(
            "/api/v1/session/enrollment/complete",
            {"token": self.admin_token, "newPassword": password},
        )
        if activation.status != 204:
            raise RuntimeError(f"Admin activation failed: {activation.status} {activation.body}")
        response = client.login(self.admin_login, password)
        if response.status != 200:
            raise RuntimeError(f"Admin login failed: {response.status} {response.body}")
        return client

    def create_user(
        self,
        admin: ApiClient,
        login_name: str,
        display_name: str,
        *,
        password: str = "EmployeeTest123!",
        modules: list[str] | None = None,
        roles: dict[str, str] | None = None,
    ) -> tuple[ApiClient, dict]:
        created = admin.idempotent(
            "POST", "/api/v1/admin/users", {"loginName": login_name, "displayName": display_name},
        )
        if created.status != 201:
            raise RuntimeError(f"Create user failed: {created.status} {created.body}")
        user = created.data
        user_id = user["userId"]
        issued = admin.idempotent(
            "POST", f"/api/v1/admin/users/{user_id}/enrollment", {"kind": "ACTIVATE"},
            revision=user["revision"],
        )
        if issued.status != 201:
            raise RuntimeError(f"Issue enrollment failed: {issued.status} {issued.body}")
        client = self.client()
        activation = client.post(
            "/api/v1/session/enrollment/complete",
            {"token": issued.data["token"], "newPassword": password},
        )
        if activation.status != 204:
            raise RuntimeError(f"Employee activation failed: {activation.status} {activation.body}")
        login = client.login(login_name, password)
        if login.status != 200:
            raise RuntimeError(f"Employee login failed: {login.status} {login.body}")
        me = client.get("/api/v1/me")
        if me.status != 200:
            raise RuntimeError(f"Employee profile failed: {me.status} {me.body}")
        if modules is not None:
            self.set_modules(admin, user_id, modules)
        if roles:
            self.set_space_roles(admin, user_id, roles)
        refreshed = client.get("/api/v1/me")
        return client, refreshed.data

    def set_modules(self, admin: ApiClient, user_id: str, modules: list[str], *, mode: str = "PERSONAL") -> dict:
        current = admin.get(f"/api/v1/admin/users/{user_id}/module-permissions")
        if current.status != 200:
            raise RuntimeError(f"Read module permissions failed: {current.status} {current.body}")
        revision = current.data["revision"]
        response = admin.idempotent(
            "PUT", f"/api/v1/admin/users/{user_id}/module-permissions",
            {"mode": mode, "modules": sorted(set(modules))}, revision=revision,
        )
        if response.status != 200:
            raise RuntimeError(f"Save module permissions failed: {response.status} {response.body}")
        return response.data

    def set_space_roles(self, admin: ApiClient, user_id: str, roles: dict[str, str]) -> dict:
        detail = admin.get(f"/api/v1/admin/users/{user_id}")
        if detail.status != 200:
            raise RuntimeError(f"Read user failed: {detail.status} {detail.body}")
        revision = detail.data["revision"]
        body = {"roles": [{"spaceId": space_id, "role": role} for space_id, role in sorted(roles.items())]}
        response = admin.idempotent("PUT", f"/api/v1/admin/users/{user_id}/space-roles", body, revision=revision)
        if response.status != 200:
            raise RuntimeError(f"Save space roles failed: {response.status} {response.body}")
        return response.data

    def query(self, sql_text: str, params=None) -> list[tuple]:
        with connect_database(self.database_url, autocommit=True, connect_timeout=5) as connection:
            return connection.execute(sql_text, params).fetchall()

    def execute(self, sql_text: str, params=None) -> None:
        with connect_database(self.database_url, autocommit=True, connect_timeout=5) as connection:
            connection.execute(sql_text, params)

    def run_worker(self, handlers: dict, *, max_steps: int = 1000, lease_seconds: int = 60) -> int:
        steps = 0
        with connect_database(self.database_url, autocommit=True, connect_timeout=5) as connection:
            worker = OutboxWorker(connection, handlers, lease_seconds=lease_seconds)
            while steps < max_steps and worker.run_once():
                steps += 1
        return steps

    def space_id(self, code: str) -> str:
        return self.spaces[code]["id"]

    def admin_me(self, admin: ApiClient) -> dict:
        response = admin.get("/api/v1/me")
        if response.status != 200:
            raise RuntimeError(f"Admin profile failed: {response.status} {response.body}")
        return response.data


def migration_count() -> int:
    return len(load_migrations())


__all__ = [
    "ADMIN_DATABASE_URL_ENV", "SKIP_REASON", "PROJECT_ROOT", "MemoryStorage", "ApiClient", "ApiResponse",
    "KbTestApp", "admin_database_url", "require_admin_database_url", "database_available", "isolated_database",
    "migration_count", "database_name",
]
