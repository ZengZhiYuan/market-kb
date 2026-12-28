"""员工 DWS 设备授权进程与独立凭证槽。调用方仅接收一次性提示和实际登录身份。"""

import json
import os
import re
import shutil
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryFile
from typing import Callable
from urllib.parse import urlsplit
from uuid import UUID

from app.dingtalk.settings import setting

# DWS 全局 HTTP 默认超时为 30 秒，状态核验与退出沿用该基线。
STATUS_TIMEOUT_SECONDS = 30
# 设备流启动后若长时间未输出授权码与链接，及时中止以防后台线程和数据库锁泄露。
DEVICE_PROMPT_TIMEOUT_SECONDS = 60
DEVICE_EXPIRY_GRACE_SECONDS = 30
# 兼容中英文设备流输出格式，避免小幅文案调整导致无法提取授权码或有效期。
_CODE_PATTERN = re.compile(r"(?:授权码|user\s*code)\s*[:：]\s*(\S+)", re.IGNORECASE)
_EXPIRY_PATTERN = re.compile(
    r"(?:授权码将在\s*(\d+)\s*秒后过期|expires?\s+in\s+(\d+)\s*seconds?)",
    re.IGNORECASE,
)


class DeviceConfigurationError(RuntimeError):
    """运行账号、可执行文件或持久化位置不满足本地设备授权条件。"""


class DeviceLoginError(RuntimeError):
    """仅携带可公开的失败分类，不附带可能含有凭证的 CLI 原始输出。"""

    def __init__(self, reason: str, *, stage: str = "identity", exit_code: int | None = None):
        super().__init__(reason)
        self.stage = stage
        self.exit_code = exit_code


# DWS 1.0.73 的设备流会在 stderr 输出步骤与错误，也可能将最终错误写入 stdout JSON。
# 只保留固定分类，不能把原文、企业信息、设备链接或返回的凭据拼进错误码。
_FAILURES = (
    ("DEVICE_CODE_EXPIRED", "wait", ("设备授权码已过期", "expired_token", "devicecodeexpired")),
    ("DEVICE_CONSENT_DENIED", "wait", ("用户拒绝了授权请求", "userdeniedtheauthorizationrequest")),
    ("DEVICE_EXCHANGE_FAILED", "exchange", ("换取token失败", "invalid_grant", "failedtoexchangetoken")),
    ("DEVICE_PERMISSION_CHECK_FAILED", "permission", ("无法检查cli数据访问权限状态", "检查cli授权状态失败")),
    ("DEVICE_PERMISSION_DENIED", "permission", ("该组织尚未开启cli数据访问权限", "暂无cli数据访问权限",
        "未授权您通过cli访问个人数据", "user_forbidden", "user_not_allowed", "cli_not_enabled")),
    ("DEVICE_CHANNEL_DENIED", "permission", ("当前组织已开启渠道管控", "未获得该组织授权",
        "channel_not_allowed", "channel_required")),
    ("DEVICE_ENTERPRISE_DENIED", "permission", ("本次请求未通过企业安全认证", "enterprise_not_authorized")),
    ("DEVICE_PERSIST_FAILED", "persist", ("保存token失败", "本地登录态无法安全更新", "failedtosavetoken")),
)
_NETWORK_ERRORS = ("nosuchhost", "connectionrefused", "connectionresetbypeer", "x509:", "tlshandshaketimeout",
                   "i/otimeout", "contextdeadlineexceeded", "networkisunreachable")


class _LoginProgress:
    """最后看到的步骤和明确失败原因独立记录，步骤本身不能证明失败原因。"""

    def __init__(self):
        self.stage = "request"
        self.reason = "DEVICE_LOGIN_FAILED"

    def observe(self, line: str) -> None:
        text = line.casefold().replace(" ", "")
        if "请求设备授权码" in text:
            self.stage, self.reason = "request", "DEVICE_LOGIN_FAILED"
        elif "授权成功!" in text or "authorizationsuccessful" in text:
            self.stage, self.reason = "confirmed", "DEVICE_LOGIN_FAILED"
        elif "使用授权码换取accesstoken" in text:
            self.stage, self.reason = "exchange", "DEVICE_LOGIN_FAILED"
        elif "检查组织cli授权状态" in text:
            self.stage, self.reason = "permission", "DEVICE_LOGIN_FAILED"
        for reason, stage, hints in _FAILURES:
            if any(hint in text for hint in hints):
                self.stage, self.reason = stage, reason
                break
        if any(hint in text for hint in _NETWORK_ERRORS) and not ("继续重试" in text or "retrying" in text):
            self.reason = "DEVICE_NETWORK_FAILED"

    def failed(self, output, exit_code: int) -> DeviceLoginError:
        if self.reason == "DEVICE_LOGIN_FAILED":
            output.seek(0)
            raw = output.read(65537)
            try:
                data = json.loads(raw) if len(raw) <= 65536 else None
            except (ValueError, UnicodeError, RecursionError):
                data = None
            if isinstance(data, dict):
                for block in (data, data.get("error")):
                    if not isinstance(block, dict):
                        continue
                    for key in ("code", "errorCode", "error", "message", "error_description", "reason"):
                        if isinstance(block.get(key), str):
                            self.observe(block[key])
                        if self.reason != "DEVICE_LOGIN_FAILED":
                            break
                    if self.reason != "DEVICE_LOGIN_FAILED":
                        break
        return DeviceLoginError(self.reason, stage=self.stage, exit_code=exit_code)


def employee_executable() -> Path:
    executable = Path(setting("DWS_EXECUTABLE"))
    if not executable.is_absolute() or not executable.is_file():
        raise DeviceConfigurationError("请配置 DWS_EXECUTABLE 为已安装 DWS 的绝对路径。")
    return executable


def slot_directory(credential_ref: UUID) -> Path:
    configured = setting("DWS_EMPLOYEE_STATE_DIR") or setting("DWS_CONFIG_DIR")
    root = Path(configured)
    if not root.is_absolute():
        raise DeviceConfigurationError("请配置 DWS_EMPLOYEE_STATE_DIR 为服务账号私有的持久化绝对路径。")
    # 槽位来自服务端 UUID。Windows 上 DWS_KEYCHAIN_DIR 同时决定 DPAPI 注册表命名空间。
    return root / "employees" / UUID(str(credential_ref)).hex


def remove_slot_directory(slot: UUID) -> None:
    """清理已退出或失败的隔离凭证槽目录，避免长期运行堆积孤儿目录。"""
    try:
        directory = slot_directory(slot)
    except DeviceConfigurationError:
        return
    if directory.exists():
        shutil.rmtree(directory, ignore_errors=True)


def employee_environment(credential_ref: UUID) -> dict[str, str]:
    directory = slot_directory(credential_ref)
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as error:
        raise DeviceConfigurationError("DWS 凭证目录不可写，请检查运行账号权限。") from error
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR",
               "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
               "DWS_PROXY", "DWS_NO_PROXY", "DWS_CHANNEL", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    environment = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    environment.update({
        "HOME": str(directory), "USERPROFILE": str(directory), "LOCALAPPDATA": str(directory / "local"),
        "APPDATA": str(directory / "roaming"), "XDG_DATA_HOME": str(directory / "data"),
        "XDG_CONFIG_HOME": str(directory / "config"), "XDG_CACHE_HOME": str(directory / "cache"),
        "DWS_CONFIG_DIR": str(directory / ".dws"), "DWS_KEYCHAIN_DIR": str(directory / "keychain"),
        "DWS_LANG": "zh", "DWS_NO_SKILLS": "1",
    })
    # 自有应用的 OAuth 配置仅注入完整的一对；禁止继承宿主的当前登录态。
    client_id = setting("DWS_CLIENT_ID")
    client_secret = setting("DWS_CLIENT_SECRET")
    if client_id and client_secret:
        environment.update({"DWS_CLIENT_ID": client_id, "DWS_CLIENT_SECRET": client_secret})
    return environment


def safe_profile(corp, user) -> str | None:
    # DWS 用冒号分隔企业和员工，用逗号分隔多个 profile；这里只接受一个精确身份。
    if all(isinstance(part, str) and part.isprintable() and re.fullmatch(r"[^:,\s]+", part) for part in (corp, user)):
        return f"{corp}:{user}"
    return None


def _official_url(value: str) -> bool:
    if not value.startswith("https://") or any(c.isspace() or c == "\\" for c in value):
        return False
    try:
        uri = urlsplit(value)
        host = uri.hostname or ""
        return (uri.port in (None, 443) and uri.username is None and uri.password is None
                and (host == "dingtalk.com" or host.endswith(".dingtalk.com")))
    except ValueError:
        return False


def _extract_official_url(line: str) -> str | None:
    if _official_url(line):
        return line
    for token in line.split():
        cleaned = token.strip("()[]<>\"'，。；;")
        if _official_url(cleaned):
            return cleaned
    return None


def login_device(slot: UUID, publish: Callable, attached: Callable) -> str:
    environment = employee_environment(slot)
    # CLI 在 stderr 逐行发布设备提示，stdout 最终返回 JSON；不把原始诊断或令牌送入应用日志。
    completed = False
    progress = _LoginProgress()
    timed_out = threading.Event()
    watchdog: threading.Timer | None = None
    try:
        with TemporaryFile() as output, subprocess.Popen(
            [str(employee_executable()), "auth", "login", "--device", "--no-browser", "--format", "json"],
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.PIPE, env=environment,
            cwd=environment["HOME"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as process:
            def expire() -> None:
                if process.poll() is None:
                    timed_out.set()
                    process.kill()

            def _arm_watchdog(seconds: float) -> None:
                nonlocal watchdog
                if watchdog is not None:
                    watchdog.cancel()
                timer = threading.Timer(seconds, expire)
                timer.daemon = True
                timer.start()
                watchdog = timer

            try:
                _arm_watchdog(DEVICE_PROMPT_TIMEOUT_SECONDS)
                attached(process)
                code = None
                expiry = None
                sent = False
                for raw in process.stderr:
                    line = re.sub(r"\x1b\[[0-9;]*m", "", raw.decode("utf-8", "replace")).strip()
                    if match := _CODE_PATTERN.search(line):
                        progress = _LoginProgress()
                        progress.stage = "wait"
                        code, expiry, sent = match[1], None, False
                    elif match := _EXPIRY_PATTERN.search(line):
                        ttl_seconds = int(match[1] or match[2])
                        expiry = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
                        _arm_watchdog(max(ttl_seconds, STATUS_TIMEOUT_SECONDS) + DEVICE_EXPIRY_GRACE_SECONDS)
                    elif code and expiry and not sent and (url := _extract_official_url(line)):
                        publish(url, code, expiry)
                        sent = True
                    else:
                        progress.observe(line)
                exit_code = process.wait(timeout=STATUS_TIMEOUT_SECONDS)
                if timed_out.is_set():
                    raise DeviceLoginError("DEVICE_LOGIN_TIMEOUT", stage=progress.stage, exit_code=exit_code)
                if exit_code != 0:
                    raise progress.failed(output, exit_code)
                progress.stage = "receipt"
                output.seek(0)
                try:
                    receipt = json.load(output)
                except (ValueError, UnicodeDecodeError):
                    raise DeviceLoginError("DEVICE_RECEIPT_INVALID", stage="receipt") from None
                profile = (safe_profile(receipt.get("corp_id"), receipt.get("user_id"))
                           if isinstance(receipt, dict) and receipt.get("success") is True else None)
                if not profile:
                    raise DeviceLoginError("DEVICE_RECEIPT_INVALID", stage="receipt")
                progress.stage = "verify"
                checked = subprocess.run(
                    [str(employee_executable()), "auth", "status", "--readonly", "--profile", profile, "--format", "json"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment,
                    cwd=environment["HOME"], timeout=STATUS_TIMEOUT_SECONDS,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                try:
                    status = json.loads(checked.stdout)
                except (ValueError, UnicodeError):
                    status = None
                if (checked.returncode or not isinstance(status, dict) or status.get("authenticated") is not True
                        or status.get("reason") or safe_profile(status.get("corp_id"), status.get("user_id")) != profile):
                    raise DeviceLoginError("DEVICE_STORAGE_UNVERIFIED", stage="verify", exit_code=checked.returncode)
                completed = True
                return profile
            except subprocess.TimeoutExpired:
                reason = "DEVICE_VERIFY_TIMEOUT" if progress.stage == "verify" else "DEVICE_LOGIN_TIMEOUT"
                raise DeviceLoginError(reason, stage=progress.stage) from None
            finally:
                if watchdog is not None:
                    watchdog.cancel()
                if process.poll() is None:
                    process.kill()
    finally:
        if not completed:
            remove_slot_directory(slot)


def verify_slot_authenticated(slot: UUID, profile: str) -> bool | None:
    """按 DWS 恢复规范核实指定凭证槽是否仍有效。返回 False 表示明确未认证，None 表示暂时无法判定。"""
    if ":" not in profile or safe_profile(*profile.split(":", 1)) != profile:
        return False
    try:
        environment = employee_environment(slot)
        checked = subprocess.run(
            [str(employee_executable()), "auth", "status", "--profile", profile, "--format", "json"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment,
            cwd=environment["HOME"], timeout=STATUS_TIMEOUT_SECONDS,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired, DeviceConfigurationError):
        return None
    for stream in (checked.stdout, checked.stderr):
        try:
            payload = json.loads(stream)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("authenticated") is True and not payload.get("reason"):
            return safe_profile(payload.get("corp_id"), payload.get("user_id")) == profile
        if payload.get("authenticated") is False:
            return False
        error = payload.get("error")
        if isinstance(error, dict):
            reason = error.get("reason") or error.get("subtype")
            message = str(error.get("message") or "").lower()
            if reason in {"not_authenticated", "auth_refresh_failed", "token_expired"}:
                return False
            if "not found" in message and "organization" in message:
                return False
    return None


def logout_slot(slot: UUID, profile: str) -> bool:
    if ":" not in profile or safe_profile(*profile.split(":", 1)) != profile:
        return False
    environment = employee_environment(slot)
    try:
        result = subprocess.run(
            [str(employee_executable()), "auth", "logout", "--profile", profile, "--format", "json"],
            cwd=environment["HOME"], env=environment, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=STATUS_TIMEOUT_SECONDS,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return False
    if result.returncode == 0:
        remove_slot_directory(slot)
        return True
    return False
