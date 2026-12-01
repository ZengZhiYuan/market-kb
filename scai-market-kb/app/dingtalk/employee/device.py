"""员工 DWS 设备授权进程与独立凭证槽。调用方仅接收一次性提示和实际登录身份。"""

import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryFile
from typing import Callable
from urllib.parse import urlsplit
from uuid import UUID


class DeviceConfigurationError(RuntimeError):
    """运行账号、可执行文件或持久化位置不满足本地设备授权条件。"""


class DeviceLoginError(RuntimeError):
    """仅携带可公开的失败分类，不附带可能含有凭证的 CLI 原始输出。"""


def employee_executable() -> Path:
    executable = Path(os.environ.get("DWS_EXECUTABLE", ""))
    if not executable.is_absolute() or not executable.is_file():
        raise DeviceConfigurationError("请配置 DWS_EXECUTABLE 为已安装 DWS 的绝对路径。")
    return executable


def employee_environment(credential_ref: UUID) -> dict[str, str]:
    configured = os.environ.get("DWS_EMPLOYEE_STATE_DIR") or os.environ.get("DWS_CONFIG_DIR", "")
    root = Path(configured)
    if not root.is_absolute():
        raise DeviceConfigurationError("请配置 DWS_EMPLOYEE_STATE_DIR 为服务账号私有的持久化绝对路径。")
    # 槽位来自服务端 UUID。Windows 上 DWS_KEYCHAIN_DIR 同时决定 DPAPI 注册表命名空间。
    directory = root / "employees" / UUID(str(credential_ref)).hex
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as error:
        raise DeviceConfigurationError("DWS 凭证目录不可写，请检查运行账号权限。") from error
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR",
               "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    environment = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    environment.update({
        "HOME": str(directory), "USERPROFILE": str(directory), "LOCALAPPDATA": str(directory / "local"),
        "APPDATA": str(directory / "roaming"), "XDG_DATA_HOME": str(directory / "data"),
        "XDG_CONFIG_HOME": str(directory / "config"), "XDG_CACHE_HOME": str(directory / "cache"),
        "DWS_CONFIG_DIR": str(directory / ".dws"), "DWS_KEYCHAIN_DIR": str(directory / "keychain"),
        "DWS_LANG": "zh", "DWS_NO_SKILLS": "1",
    })
    # 自有应用的 OAuth 配置仅注入完整的一对；禁止继承宿主的当前登录态。
    if os.environ.get("DWS_CLIENT_ID") and os.environ.get("DWS_CLIENT_SECRET"):
        environment.update({key: os.environ[key] for key in ("DWS_CLIENT_ID", "DWS_CLIENT_SECRET")})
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


def login_device(slot: UUID, publish: Callable, attached: Callable) -> str:
    environment = employee_environment(slot)
    # CLI 在 stderr 逐行发布设备提示，stdout 最终返回 JSON；不把原始诊断或令牌送入应用日志。
    with TemporaryFile() as output, subprocess.Popen(
        [str(employee_executable()), "auth", "login", "--device", "--no-browser", "--format", "json"],
        stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.PIPE, env=environment,
        cwd=environment["HOME"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process:
        try:
            attached(process)
            code = None
            expiry = None
            sent = False
            for raw in process.stderr:
                line = re.sub(r"\x1b\[[0-9;]*m", "", raw.decode("utf-8", "replace")).strip()
                if match := re.fullmatch(r"授权码[:：]\s*(\S+)", line):
                    code, expiry, sent = match[1], None, False
                elif match := re.fullmatch(r"授权码将在 (\d+) 秒后过期。", line):
                    expiry = datetime.now(timezone.utc) + timedelta(seconds=int(match[1]))
                elif code and expiry and not sent and _official_url(line):
                    publish(line, code, expiry)
                    sent = True
            if process.wait() != 0:
                raise DeviceLoginError("DEVICE_LOGIN_FAILED")
            output.seek(0)
            try:
                receipt = json.load(output)
            except (ValueError, UnicodeDecodeError):
                raise DeviceLoginError("DEVICE_RECEIPT_INVALID") from None
            profile = (safe_profile(receipt.get("corp_id"), receipt.get("user_id"))
                       if isinstance(receipt, dict) and receipt.get("success") is True else None)
            if not profile:
                raise DeviceLoginError("DEVICE_RECEIPT_INVALID")
            checked = subprocess.run(
                [str(employee_executable()), "auth", "status", "--readonly", "--profile", profile, "--format", "json"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment,
                cwd=environment["HOME"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                status = json.loads(checked.stdout)
            except (ValueError, UnicodeError):
                status = None
            if (checked.returncode or not isinstance(status, dict) or status.get("authenticated") is not True
                    or status.get("reason") or safe_profile(status.get("corp_id"), status.get("user_id")) != profile):
                raise DeviceLoginError("DEVICE_STORAGE_UNVERIFIED")
            return profile
        finally:
            if process.poll() is None:
                process.kill()


def logout_slot(slot: UUID, profile: str) -> bool:
    if ":" not in profile or safe_profile(*profile.split(":", 1)) != profile:
        return False
    environment = employee_environment(slot)
    result = subprocess.run(
        [str(employee_executable()), "auth", "logout", "--profile", profile, "--format", "json"],
        cwd=environment["HOME"], env=environment, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return result.returncode == 0
