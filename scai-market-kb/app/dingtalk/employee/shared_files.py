"""从员工可访问消息中的钉钉分享链接定位并下载普通文件。"""

import re
from pathlib import Path
from urllib.parse import urlsplit

from app.dingtalk.employee.cli import DwsContentError, identifier


def shared_file_url(text: str, resource_id: str) -> str:
    # 只接受正文中实际出现的链接目标。Markdown 标题、客户端唤起参数和外站查询串不能证明节点属于此消息。
    text = re.sub(r"(?m)^(\[[^\]\n]*\])[ \t]*\r?\n[ \t]*(\(\S+\))[ \t]*$", r"\1\2", text)
    for line in text.splitlines():
        address = line.strip()
        linked = re.fullmatch(r"\[[^\]]*\]\((\S+)\)", address)
        if linked:
            address = linked[1]
        if not re.match(r"^https://alidocs\.dingtalk\.com(?::443)?/", address, re.I):
            continue
        url = urlsplit(address)
        node = re.fullmatch(r"/i/nodes/([^/\s\\]+)/?", url.path)
        if node and node[1] == resource_id and node[1] not in {".", ".."}:
            return f"https://alidocs.dingtalk.com/i/nodes/{node[1]}"
    raise DwsContentError("DWS_MESSAGE_RESOURCE_NOT_VISIBLE", 404)


def verified_download_path(workspace: Path, relative_name, size) -> Path:
    relative = Path(identifier(relative_name))
    path = workspace / relative
    if (relative.parent != Path(".") or relative.anchor or path.resolve().parent != workspace.resolve()
            or path.is_symlink() or not path.is_file() or type(size) is not int or path.stat().st_size != size):
        raise DwsContentError("DWS_DOWNLOAD_INCOMPLETE")
    return path


def download_shared_file(call, message, resource_id: str, workspace: Path):
    url = shared_file_url(message["text"], resource_id)
    # 网页标识可能与 dentryUuid 不同。使用同一个员工的 DWS 从已核对的链接解析实际文件节点。
    answer = call(["drive", "info", "--node", url])
    info = answer.get("result", answer)
    if not isinstance(info, dict):
        raise DwsContentError("DWS_SHARED_FILE_INFO_INVALID")
    node = identifier(info.get("fileId"))
    name = identifier(info.get("name") or info.get("fileName"))
    name = Path(name.replace("\\", "/")).name
    extension = info.get("extension") or ""
    if not isinstance(extension, str):
        raise DwsContentError("DWS_SHARED_FILE_INFO_INVALID")
    extension = extension.lstrip(".")
    kind = str(info.get("nodeType") or info.get("type") or info.get("fileType") or "").lower()
    if kind in {"folder", "directory", "dir", "alidoc"} or extension.lower() in {
        "adoc", "axls", "able", "amind", "dlink",
    }:
        raise DwsContentError("DWS_SHARED_FILE_NO_ORIGINAL", 422)
    if not name or name in {".", ".."} or not extension.isprintable() or "/" in extension or "\\" in extension:
        raise DwsContentError("DWS_SHARED_FILE_INFO_INVALID")
    if extension and not name.lower().endswith("." + extension.lower()):
        name += "." + extension
    ack = call(["drive", "+download", "--node", node, "--output", "payload"], workspace)
    if ack.get("nodeId") != node or ack.get("success") is not True:
        raise DwsContentError("DWS_DOWNLOAD_INCOMPLETE")
    path = verified_download_path(workspace, ack.get("savedPath"), ack.get("sizeBytes"))
    if ack["sizeBytes"] <= 0:
        # 钉盘 shortcut 明确把零字节标记为 empty_download_artifact。
        raise DwsContentError("DWS_DOWNLOAD_INCOMPLETE")
    return path, name
