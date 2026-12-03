"""员工工作台只读命令执行器。所有调用均显式选择本次授权的员工身份。"""

import json
import logging
import subprocess
from pathlib import Path
from tempfile import TemporaryFile

from app.dingtalk.employee.device import (
    DeviceConfigurationError, employee_environment, employee_executable, verify_slot_authenticated,
)
from app.dingtalk.payload import source_time
from app.outbox import PermanentTaskError

LOGGER = logging.getLogger("uvicorn.error")
# 沿用企业采集端（capture/runtime.py）一致的 CLI 超时与单次 JSON 输出上限。
CLI_TIMEOUT_SECONDS = 240
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_ERROR_BYTES = 200_000
_AUTH_INVALID_REASONS = {"not_authenticated", "auth_refresh_failed", "token_expired"}
_PERMISSION_REASONS = {"permission_denied", "forbidden", "access_denied"}


class DwsContentError(Exception):
    def __init__(self, code: str, status: int = 502):
        super().__init__(code)
        self.code = code
        self.status = status
        self.public_message = {
            "DWS_NOT_AUTHENTICATED": "该员工的钉钉授权已失效，请由员工本人重新授权。",
            "DWS_SOURCE_PERMISSION_DENIED": "该员工当前无权读取此项钉钉内容。",
            "DWS_DIRECT_PEER_UNVERIFIED": "钉钉没有返回可核实的单聊对方，请重新选择会话。",
            "DWS_CONVERSATION_NOT_VISIBLE": "该会话已不在此员工的会话清单中。",
            "DWS_MESSAGE_NOT_VISIBLE": "原消息已不可见，请刷新会话。",
            "DWS_MESSAGE_RESOURCE_NOT_VISIBLE": "此资源已不可用，或不属于当前消息。",
            "DWS_MEETING_NOT_VISIBLE": "该员工已无法在听记清单中找到此次会议。",
            "DWS_MEETINGS_INCOMPLETE": "未完整取得员工的听记清单，请重新加载。",
            "DWS_TRANSCRIPT_INCOMPLETE": "未完整取得逐字稿，请重新读取。",
            "DWS_DOWNLOAD_INCOMPLETE": "钉钉下载回执与原件不一致，请重新下载。",
            "DWS_SHARED_FILE_NO_ORIGINAL": "这项分享没有可直接下载的普通文件原件，可打开钉钉文档查看。",
            "DWS_SHARED_FILE_INFO_INVALID": "钉钉未返回完整的文件信息，请打开钉钉文档查看。",
            "DWS_EXECUTION_UNAVAILABLE": "DWS 执行环境不可用，请检查服务端配置。",
            "DWS_SOURCE_TIMEOUT": "钉钉 CLI 响应超时，请稍后重试。",
            "DWS_SOURCE_UNAVAILABLE": "钉钉服务暂时不可用，请稍后重试。",
            "DWS_RESPONSE_TOO_LARGE": "钉钉返回的数据量超出单次读取上限，请缩小筛选范围后重试。",
        }.get(code)


def source_date(value):
    if value is None:
        return None
    try:
        return source_time(value).isoformat()
    except PermanentTaskError as exc:
        raise DwsContentError("DWS_TIMESTAMP_INVALID") from exc


def identifier(value) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise DwsContentError("DWS_RESPONSE_IDENTITY_INVALID")
    return value


def objects(value) -> list[dict]:
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise DwsContentError("DWS_RESPONSE_INVALID")
    return value


def page_cursor(value, seen):
    if not isinstance(value, (str, int)) or isinstance(value, bool) or not str(value).strip() or str(value) in seen:
        raise DwsContentError("DWS_PAGINATION_INCOMPLETE")
    seen.add(str(value))
    return str(value)


def decode_json(raw: bytes):
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError):
        return None


def _looks_like_missing_slot(message: str) -> bool:
    lowered = message.lower()
    return ("organization" in lowered and "not found" in lowered) or "reading secure data file" in lowered


class EmployeeCli:
    def __init__(self, grant):
        self.grant = grant

    def __call__(self, command: list[str], workspace: Path | None = None) -> dict:
        try:
            environment = employee_environment(self.grant.credential_ref)
            # Windows 下 DWS 返回后工作目录仍可能被占用。只读命令沿用该员工授权的私有目录，
            # 下载命令继续使用调用方分配的独立目录以校验和交付原件。
            with TemporaryFile() as stdout_file, TemporaryFile() as stderr_file:
                result = subprocess.run(
                    [str(employee_executable()), "--profile", self.grant.profile, *command, "--format", "json"],
                    env=environment, cwd=workspace if workspace is not None else environment["HOME"],
                    stdin=subprocess.DEVNULL, stdout=stdout_file, stderr=stderr_file,
                    timeout=CLI_TIMEOUT_SECONDS, check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                stdout_file.seek(0)
                raw_stdout = stdout_file.read(MAX_JSON_BYTES + 1)
                stderr_file.seek(0)
                raw_stderr = stderr_file.read(MAX_ERROR_BYTES)
        except subprocess.TimeoutExpired:
            LOGGER.warning("dws_cli_timeout cmd=%s", " ".join(command[:2]))
            raise DwsContentError("DWS_SOURCE_TIMEOUT", 504) from None
        except (OSError, DeviceConfigurationError) as exc:
            raise DwsContentError("DWS_EXECUTION_UNAVAILABLE", 503) from exc
        if len(raw_stdout) > MAX_JSON_BYTES:
            raise DwsContentError("DWS_RESPONSE_TOO_LARGE", 502)
        output = decode_json(raw_stdout)
        if (result.returncode != 0 or not isinstance(output, dict) or output.get("ok") is False
                or output.get("success") is False or isinstance(output.get("error"), dict)):
            # 只根据机器可读的明确认证结果或 auth status 复核结果失效对应代次；网络/业务错误不改授权状态。
            suspect_auth = False
            for candidate in (decode_json(raw_stderr), output):
                error = candidate.get("error") if isinstance(candidate, dict) else None
                if not isinstance(error, dict):
                    continue
                category = error.get("category") or error.get("type")
                reason = error.get("reason") or error.get("subtype")
                message = str(error.get("message") or "")
                LOGGER.warning(
                    "dws_cli_failed cmd=%s rc=%s category=%s reason=%s server_code=%s trace=%s",
                    " ".join(command[:2]), result.returncode, category, reason,
                    error.get("server_error_code"), error.get("trace_id"),
                )
                if category == "auth" and reason in _AUTH_INVALID_REASONS:
                    raise DwsContentError("DWS_NOT_AUTHENTICATED", 401)
                if category == "auth" or _looks_like_missing_slot(message):
                    suspect_auth = True
                    continue
                if (category in {"permission", "authorization"}
                        or (category == "api" and (error.get("http_status") == 403 or reason in _PERMISSION_REASONS))):
                    raise DwsContentError("DWS_SOURCE_PERMISSION_DENIED", 403)
                if error.get("retryable") is True:
                    raise DwsContentError("DWS_SOURCE_UNAVAILABLE", 503)
            if suspect_auth and verify_slot_authenticated(self.grant.credential_ref, self.grant.profile) is False:
                raise DwsContentError("DWS_NOT_AUTHENTICATED", 401)
            raise DwsContentError("DWS_COMMAND_FAILED")
        # DWS 各命令处于不同输出迁移阶段：快捷命令可为顶层结果，也可带统一 data 信封。
        if isinstance(output.get("data"), dict):
            data = output["data"]
            pagination = (output.get("meta") or {}).get("pagination") or {}
            if pagination.get("next_token") is not None:
                data = {**data, "nextToken": pagination["next_token"]}
            return data
        if len(command) > 1 and command[1].startswith("+") and output.get("success") is True and isinstance(output.get("result"), dict):
            return output["result"]
        return output
