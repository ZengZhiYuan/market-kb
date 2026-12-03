"""为知识库钉钉登录和员工 DWS 提供统一的环境变量与 TOML 配置入口。"""

import os
import tomllib
from functools import lru_cache
from pathlib import Path


_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_FIELDS = {
    "login": {
        "enabled": "KB_DINGTALK_SCAN_LOGIN",
        "scan_only": "KB_DINGTALK_SCAN_ONLY",
        "corp_id": "DINGTALK_CORP_ID",
        "client_id": "DINGTALK_CLIENT_ID",
        "client_secret": "DINGTALK_CLIENT_SECRET",
        "redirect_uri": "DINGTALK_REDIRECT_URI",
        "public_origin": "KB_PUBLIC_ORIGIN",
    },
    "dws": {
        "executable": "DWS_EXECUTABLE",
        "employee_state_dir": "DWS_EMPLOYEE_STATE_DIR",
        "config_dir": "DWS_CONFIG_DIR",
        "client_id": "DWS_CLIENT_ID",
        "client_secret": "DWS_CLIENT_SECRET",
    },
}


@lru_cache(maxsize=1)
def _file_settings(configured_path: str | None) -> dict[str, str]:
    # 按项目目录定位，可从不同工作目录启动 API、worker 或命令行。
    path = _PROJECT_ROOT / (configured_path if configured_path is not None else "dingtalk.toml")
    try:
        content = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        if configured_path is None:
            return {}
        raise ValueError("KB_DINGTALK_CONFIG_FILE 指定的钉钉配置文件不存在。") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        # TOML 解析器的原始诊断可能包含配置片段，其中可能有应用密钥。
        raise ValueError("钉钉配置文件需要使用 UTF-8 编码和有效的 TOML 语法。") from None
    except OSError:
        raise ValueError("无法读取钉钉配置文件，请检查文件路径和读取权限。") from None

    settings = {}
    for section, entries in content.items():
        if section not in _FIELDS:
            raise ValueError("钉钉配置文件的顶层只接受 [login] 和 [dws] 分组。")
        if not isinstance(entries, dict):
            raise ValueError(f"钉钉配置文件的 [{section}] 必须是 TOML 表。")
        for key, value in entries.items():
            if key not in _FIELDS[section]:
                raise ValueError(f"钉钉配置文件的 [{section}] 含有未知字段，请对照配置示例检查拼写。")
            if section == "login" and key in {"enabled", "scan_only"}:
                if not isinstance(value, bool):
                    raise ValueError(f"钉钉配置字段 {section}.{key} 需要 TOML 布尔值。")
                value = "true" if value else "false"
            elif not isinstance(value, str):
                raise ValueError(f"钉钉配置字段 {section}.{key} 需要字符串。")
            settings[_FIELDS[section][key]] = value
    return settings


def validate_settings() -> None:
    """在启动时核对配置文件，避免首次扫码或下载时才发现部署错误。"""
    _file_settings(os.environ.get("KB_DINGTALK_CONFIG_FILE"))


def setting(name: str, default: str = "") -> str:
    """读取一个设置。显式环境变量（含空字符串）优先，文件值缺失时沿用调用方默认值。"""
    file_values = _file_settings(os.environ.get("KB_DINGTALK_CONFIG_FILE"))
    return os.environ.get(name, file_values.get(name, default))
