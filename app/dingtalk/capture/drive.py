import json
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from app.dingtalk.capture.runtime import DwsRunner, after_scope, checkpoint_for
from app.dingtalk.payload import field, file_metadata, file_path, read_file_chunks, source_time
from app.outbox import PermanentTaskError
from app.source_contract import Artifact, CapturePage, CaptureScope


FOLDERS = {"folder", "directory"}
ONLINE = {"adoc", "asheet", "apresentation", "able", "doc"}
BINARY = {"file", "normal_file", "normal"}


def drive_page(data: dict, key: str) -> tuple[list[dict], str | None]:
    items = data.get(key)
    after = data.get("nextCursor")
    if (not isinstance(items, list) or any(not isinstance(item, dict) for item in items) or data.get("truncated") is True
            or (data.get("hasMore") is True and (not isinstance(after, str) or not after))):
        raise PermanentTaskError("DINGTALK_DRIVE_PAGE_INCOMPLETE")
    return items, after if data.get("hasMore") is not False and isinstance(after, str) and after else None


def version_number(value) -> str:
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or len(value) > 10 or int(value) < 1:
        raise PermanentTaskError("DINGTALK_DRIVE_VERSION_INVALID")
    return str(int(value))


class DwsDrive:
    def __init__(self, runner: DwsRunner):
        self.runner = runner

    def listing(self, scope: CaptureScope, folder: str, cursor: str | None, limit: int) -> tuple[list[dict], str | None]:
        args = ["drive", "+list", "--folder", folder, "--limit", str(limit)]
        if cursor:
            args += ["--cursor", cursor]
        return drive_page(self.runner.run(scope, args), "files")

    def history(self, scope: CaptureScope, node: str, cursor: str | None) -> tuple[list[dict], str | None]:
        args = ["drive", "+version-history", "--node", node, "--limit", "30"]
        if cursor:
            args += ["--cursor", cursor]
        return drive_page(self.runner.run(scope, args), "versions")

    def discover(self, scope: CaptureScope, start: datetime, end: datetime, checkpoint: dict | None) -> CapturePage:
        index, raw = checkpoint_for(scope, start, end, checkpoint)
        folder = scope.selector.ids[index]
        if folder.startswith("-"):
            raise PermanentTaskError("DINGTALK_DRIVE_FOLDER_INVALID")
        cursor = json.loads(raw) if raw else {}
        node = cursor.get("node")
        if node is None:
            rows, after_folder = self.listing(scope, folder, cursor.get("folderCursor"), 1)
            if len(rows) > 1:
                raise PermanentTaskError("DINGTALK_DRIVE_PAGE_SIZE_UNEXPECTED")
            node = rows[0] if rows else None
        else:
            after_folder = cursor["afterFolder"]
        next_version = None
        records = []
        if node is not None:
            node_id, title, kind = field(node, "nodeId"), field(node, "name"), field(node, "type").lower()
            if kind in BINARY:
                versions, next_version = self.history(scope, node_id, cursor.get("versionCursor"))
                for version in versions:
                    created = source_time(version.get("createTime"))
                    if start <= created <= end:
                        records.append(self.project(folder, node_id, title, version))
            elif kind in ONLINE:
                metadata = self.runner.run(scope, ["drive", "+info", "--node", node_id])
                updated = source_time(metadata.get("modifiedTime") or metadata.get("updateTime") or metadata.get("createTime"))
                if start <= updated <= end:
                    records.append(Artifact(node_id, "pending:online-export", "DOCUMENT", folder, updated, title, "BLOCKED",
                                            {"folderId": folder, "nodeId": node_id}, reason="DINGTALK_ONLINE_DOC_AUTHORIZED_EXPORT_REQUIRED"))
            elif kind not in FOLDERS:
                raise PermanentTaskError("DINGTALK_DRIVE_NODE_TYPE_UNVERIFIED")
        if next_version is not None:
            token = {"node": node, "afterFolder": after_folder, "versionCursor": next_version}
        elif after_folder:
            token = {"folderCursor": after_folder}
        else:
            token = None
        next_cursor, more = after_scope(scope, start, end, index, json.dumps(token, separators=(",", ":")) if token else None)
        return CapturePage(tuple(records), next_cursor, more)

    @staticmethod
    def project(folder: str, node: str, title: str, version: dict) -> Artifact:
        created = source_time(version.get("createTime"))
        revision = version_number(version.get("version"))
        name = version.get("name")
        return Artifact(node, revision, "DOCUMENT", folder, created, name if isinstance(name, str) and name.isprintable() else title,
                        "AVAILABLE", {"folderId": folder, "nodeId": node, "fileName": title})

    def within_folder(self, scope: CaptureScope, folder: str, node: str) -> None:
        if folder not in scope.selector.ids:
            raise PermanentTaskError("DINGTALK_DRIVE_FOLDER_INVALID")
        visited = set()
        page = None
        for _ in range(20):
            items, page = self.listing(scope, folder, page, 50)
            if any(item.get("nodeId") == node for item in items):
                return
            if page is None:
                raise PermanentTaskError("DINGTALK_DRIVE_NODE_LEFT_SCOPE")
            if page in visited:
                break
            visited.add(page)
        raise PermanentTaskError("DINGTALK_DRIVE_FOLDER_MEMBERSHIP_UNVERIFIED")

    def refresh(self, scope: CaptureScope, key: str, revision: str, kind, locator: dict) -> Artifact:
        folder, node = field(locator, "folderId"), field(locator, "nodeId")
        if kind != "DOCUMENT" or key != node:
            raise PermanentTaskError("DINGTALK_DRIVE_NODE_IDENTITY_INVALID")
        if revision == "pending:online-export":
            raise PermanentTaskError("DINGTALK_ONLINE_DOC_AUTHORIZED_EXPORT_REQUIRED")
        self.within_folder(scope, folder, node)
        actual_revision = version_number(revision)
        info = self.runner.run(scope, ["drive", "+version-get", "--node", node, "--version", actual_revision])
        version = info.get("version")
        if info.get("nodeId") != node or not isinstance(version, dict) or version_number(version.get("version")) != actual_revision:
            raise PermanentTaskError("DINGTALK_DRIVE_VERSION_MISMATCH")
        base = self.project(folder, node, field(locator, "fileName"), version)
        with TemporaryDirectory(prefix="kb-dws-drive-") as temporary:
            path = self.download(scope, base, Path(temporary))
            details = file_metadata(path, base.source_locator, base.title)
        return Artifact(base.key, base.revision, base.kind, base.selector_id, base.source_time, base.title,
                        base.state, base.source_locator, file=details)

    def download(self, scope: CaptureScope, artifact: Artifact, workspace: Path) -> Path:
        result = self.runner.run(scope, ["drive", "+version-download", "--node", artifact.key, "--version", artifact.revision, "--output", "payload"], workspace)
        path = file_path(workspace, field(result, "savedPath"))
        if (result.get("success") is not True or result.get("nodeId") != artifact.key or version_number(result.get("version")) != artifact.revision
                or result.get("sizeBytes") != path.stat().st_size):
            raise PermanentTaskError("DINGTALK_DRIVE_DOWNLOAD_UNVERIFIED")
        return path

    @contextmanager
    def read_file(self, scope: CaptureScope, artifact: Artifact):
        with TemporaryDirectory(prefix="kb-dws-drive-") as temporary:
            path = self.download(scope, artifact, Path(temporary))
            yield read_file_chunks(path)
