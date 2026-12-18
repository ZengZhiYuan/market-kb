"""Offline device checks by default. Only --network probes DingTalk endpoints."""
import argparse
import logging
import os
import subprocess
from pathlib import Path
from uuid import uuid4

from app.dingtalk.employee.device import (
    DeviceConfigurationError, employee_environment, employee_executable, remove_slot_directory,
)


def check_device() -> None:
    executable = employee_executable()
    slot = uuid4()
    try:
        env = employee_environment(slot)
        marker = Path(env["HOME"]) / ".write-test"
        marker.write_bytes(b"ok")
        marker.unlink()
        # Never initiate a login or use an employee's existing credentials.
        result = subprocess.run(
            [str(executable), "auth", "login", "--help"], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=12, env=env, cwd=env["HOME"],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode or not all(flag in result.stdout for flag in (b"--device", b"--no-browser")):
            raise DeviceConfigurationError("DWS 不能使用设备授权，请检查安装版本和运行依赖。")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DeviceConfigurationError("DWS 启动失败，请检查平台、执行权限和凭据目录。") from exc
    finally:
        remove_slot_directory(slot)


def startup_check(logger: logging.Logger) -> str | None:
    required = os.environ.get("KB_DWS_REQUIRED", "false").strip().lower()
    if required not in {"true", "false"}:
        raise RuntimeError("KB_DWS_REQUIRED must be true or false")
    try:
        check_device()
    except DeviceConfigurationError as error:
        logger.warning("dws_preflight_failed %s", error)
        if required == "true":
            raise
        return str(error)
    logger.info("dws_preflight_ok")
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--network", action="store_true", help="检查钉钉 HTTPS 出口，不登录、不读取员工数据")
    args = parser.parse_args()
    try:
        check_device()
    except DeviceConfigurationError as error:
        raise SystemExit(str(error)) from None
    print("DWS 设备授权命令和凭据目录检查通过。")
    if args.network:
        from app.dingtalk.employee.network_check import check_network
        if not check_network():
            raise SystemExit(1)


if __name__ == "__main__":
    main()
