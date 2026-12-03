"""按企业来源配置运行 DWS，并维护采集窗口的分页位置。"""

import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from app.dingtalk.payload import read_json
from app.dingtalk.settings import setting
from app.outbox import PermanentTaskError, RetryableTaskError
from app.source_contract import CaptureScope


MAX_JSON = 16 * 1024 * 1024
PROFILE_PART = re.compile(r"[A-Za-z0-9._-]{1,160}")


class DwsRunner:
    def __init__(self, executable: Path):
        self.executable = executable

    def run(self, scope: CaptureScope, arguments: list[str], workspace: Path | None = None) -> dict:
        if not self.executable.is_absolute() or not self.executable.is_file():
            raise PermanentTaskError("DINGTALK_CLI_PATH_INVALID")
        prefix, _, ref = scope.credential_ref.partition(":")
        identity = os.environ.get(ref, "") if prefix == "env" else ""
        corp, separator, user = identity.partition(":")
        if not separator or corp != scope.tenant or not PROFILE_PART.fullmatch(corp) or not PROFILE_PART.fullmatch(user):
            raise PermanentTaskError("DINGTALK_CAPTURE_PROFILE_NOT_CONFIGURED")
        allowed = {
            "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR",
            "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
            "DWS_PROXY", "DWS_NO_PROXY", "DWS_CHANNEL", "SSL_CERT_FILE", "SSL_CERT_DIR",
        }
        environment = {key: value for key, value in os.environ.items() if key.upper() in allowed}
        if config_dir := setting("DWS_CONFIG_DIR"):
            environment["DWS_CONFIG_DIR"] = config_dir
        client_id = setting("DWS_CLIENT_ID")
        client_secret = setting("DWS_CLIENT_SECRET")
        if client_id and client_secret:
            environment.update({"DWS_CLIENT_ID": client_id, "DWS_CLIENT_SECRET": client_secret})
        environment["DWS_NO_SKILLS"] = "1"
        if workspace is None:
            with TemporaryDirectory(prefix="kb-dws-") as temporary:
                return self.execute(identity, arguments, Path(temporary), environment)
        return self.execute(identity, arguments, workspace, environment)

    def execute(self, profile: str, arguments: list[str], workspace: Path, environment: dict) -> dict:
        with TemporaryFile() as output, TemporaryFile() as errors:
            try:
                call = subprocess.run([str(self.executable), "--profile", profile, *arguments, "--format", "json"],
                                      input=b"", stdout=output, stderr=errors, cwd=workspace, env=environment,
                                      check=False, timeout=240,
                                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except subprocess.TimeoutExpired:
                raise RetryableTaskError("DINGTALK_CLI_TIMEOUT") from None
            except OSError:
                raise PermanentTaskError("DINGTALK_CLI_NOT_EXECUTABLE") from None
            output.seek(0)
            raw_output = output.read(MAX_JSON + 1)
            if len(raw_output) > MAX_JSON:
                raise PermanentTaskError("DINGTALK_CLI_RESPONSE_TOO_LARGE")
            parsed_output = None
            if raw_output:
                try:
                    parsed_output = read_json(raw_output)
                except PermanentTaskError:
                    parsed_output = None
            if (call.returncode or not isinstance(parsed_output, dict) or parsed_output.get("ok") is False
                    or parsed_output.get("success") is False or isinstance(parsed_output.get("error"), dict)):
                errors.seek(0)
                raw = errors.read(200_000)
                error = None
                try:
                    error = read_json(raw).get("error")
                except PermanentTaskError:
                    if isinstance(parsed_output, dict):
                        error = parsed_output.get("error")
                if not isinstance(error, dict):
                    raise PermanentTaskError("DINGTALK_CLI_UNCLASSIFIED_FAILURE") from None
                category = error.get("category") or error.get("type")
                if error.get("retryable") is True:
                    raise RetryableTaskError("DINGTALK_CLI_RETRYABLE")
                if category in {"auth", "permission", "authorization"}:
                    raise PermanentTaskError("DINGTALK_CLI_SCOPE_UNAUTHORIZED")
                raise PermanentTaskError("DINGTALK_CLI_REJECTED")
            if isinstance(parsed_output.get("data"), dict):
                data = parsed_output["data"]
                pagination = (parsed_output.get("meta") or {}).get("pagination") or {}
                if pagination.get("next_token") is not None:
                    data = {**data, "nextToken": pagination["next_token"]}
                return data
            return parsed_output


def checkpoint_for(scope: CaptureScope, start: datetime, end: datetime, checkpoint: dict | None) -> tuple[int, str | None]:
    if not checkpoint or checkpoint.get("complete") is True:
        return 0, None
    if checkpoint.get("start") != start.isoformat() or checkpoint.get("end") != end.isoformat():
        raise PermanentTaskError("DINGTALK_CURSOR_WINDOW_MISMATCH")
    index, token = checkpoint.get("scopeIndex"), checkpoint.get("token")
    if type(index) is not int or not 0 <= index < len(scope.selector.ids) or token is not None and not isinstance(token, str):
        raise PermanentTaskError("DINGTALK_CURSOR_INVALID")
    return index, token


def after_scope(scope: CaptureScope, start: datetime, end: datetime, index: int, next_token: str | None) -> tuple[dict, bool]:
    if not next_token:
        index += 1
    more = index < len(scope.selector.ids)
    if more:
        return {"start": start.isoformat(), "end": end.isoformat(), "scopeIndex": index, "token": next_token}, True
    return {"complete": True, "through": end.isoformat()}, False
