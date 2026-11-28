from contextlib import contextmanager
from dataclasses import replace
from time import sleep

from app.feishu_capture import checked_timestamp, download_metadata, fingerprint, page_end, paged, stable_key
from app.outbox import PermanentTaskError, RetryableTaskError
from app.source_contract import Artifact


FILES = "/open-apis/drive/v1/files"
EXPORT = "/open-apis/drive/v1/export_tasks"
EXPORT_FORMATS = {"doc": "docx", "docx": "docx", "sheet": "xlsx"}


class FeishuDrive:
    def __init__(self, api, *, wait=sleep):
        self.api = api
        self.wait = wait

    def list_files(self, scope, folder, cursor):
        query = {"folder_token": folder, "page_size": 50}
        if cursor:
            query["page_token"] = cursor
        payload = self.api.json(scope, FILES, query=query)
        files, more, token = payload.get("files", []), payload.get("has_more"), payload.get("next_page_token")
        if (not isinstance(files, list) or type(more) is not bool
                or more and (not isinstance(token, str) or not token or token == cursor or len(token) > 4096)):
            raise PermanentTaskError("FEISHU_DRIVE_PAGE_INVALID")
        if any(not isinstance(row, dict) or row.get("parent_token") != folder for row in files):
            raise PermanentTaskError("FEISHU_DRIVE_FOLDER_MISMATCH")
        return files, token if more else None

    def project(self, folder, row):
        key = stable_key(row.get("token"))
        kind = stable_key(row.get("type"))
        title = row.get("name")
        if not isinstance(title, str) or not title.strip() or not title.isprintable() or len(title) > 512:
            raise PermanentTaskError("FEISHU_DRIVE_TITLE_INVALID")
        stamp = checked_timestamp(row.get("modified_time"), unit="seconds")
        supported = kind == "file" or kind in EXPORT_FORMATS
        return Artifact(key, fingerprint([key, kind, stamp.isoformat(), title]), "DOCUMENT", folder, stamp, title,
                        "AVAILABLE" if supported else "BLOCKED", {"folder": folder, "token": key}, modified_at=stamp,
                        reason=None if supported else "FEISHU_DRIVE_AUTHORIZED_EXPORT_REQUIRED")

    def discover(self, scope, start, end, checkpoint):
        index, cursor = paged(scope, start, end, checkpoint)
        folder = stable_key(scope.selector.ids[index])
        rows, after = self.list_files(scope, folder, cursor)
        entries = [self.project(folder, row) for row in rows if row.get("type") != "folder"]
        return page_end(scope, start, end, index, after, (entry for entry in entries if start <= entry.source_time <= end))

    def current(self, scope, key, revision, locator):
        folder = stable_key(locator.get("folder"))
        if folder not in scope.selector.ids or stable_key(locator.get("token")) != key:
            raise PermanentTaskError("FEISHU_DRIVE_SCOPE_MISMATCH")
        cursor, seen = None, set()
        for _ in range(50):
            rows, cursor = self.list_files(scope, folder, cursor)
            for row in rows:
                if row.get("token") == key and row.get("type") != "folder":
                    entry = self.project(folder, row)
                    if entry.revision != revision:
                        raise PermanentTaskError("FEISHU_DRIVE_HISTORICAL_EXPORT_REQUIRED")
                    return entry, row["type"]
            if cursor is None:
                raise PermanentTaskError("FEISHU_DRIVE_FILE_LEFT_SCOPE")
            if cursor in seen:
                raise PermanentTaskError("FEISHU_DRIVE_CURSOR_REPEATED")
            seen.add(cursor)
        raise PermanentTaskError("FEISHU_DRIVE_FOLDER_SCAN_LIMIT")

    def download_target(self, scope, key, kind):
        if kind == "file":
            return f"{FILES}/{key}/download", None, None
        extension = EXPORT_FORMATS[kind]
        created = self.api.json(scope, EXPORT, body={"token": key, "type": kind, "file_extension": extension})
        ticket = stable_key(created.get("ticket"))
        for attempt in range(8):
            result = self.api.json(scope, f"{EXPORT}/{ticket}", query={"token": key}).get("result")
            status = result.get("job_status") if isinstance(result, dict) else None
            if type(status) is not int or status < 0 or status >= 10000:
                raise PermanentTaskError("FEISHU_DRIVE_EXPORT_STATUS_INVALID")
            if status == 0:
                size = result.get("file_size")
                if result.get("file_extension") != extension or type(size) is not int or size < 1:
                    raise PermanentTaskError("FEISHU_DRIVE_EXPORT_RESULT_INVALID")
                return f"{EXPORT}/file/{stable_key(result.get('file_token'))}/download", extension, size
            if status not in {1, 2}:
                if status in {3, 108}:
                    raise RetryableTaskError(f"FEISHU_DRIVE_EXPORT_{status}")
                raise PermanentTaskError(f"FEISHU_DRIVE_EXPORT_{status}")
            if attempt < 7:
                self.wait(1)
        raise RetryableTaskError("FEISHU_DRIVE_EXPORT_PENDING")

    def refresh(self, scope, key, revision, kind, locator):
        if kind != "DOCUMENT":
            raise PermanentTaskError("FEISHU_DRIVE_KIND_INVALID")
        entry, file_kind = self.current(scope, key, revision, locator)
        if entry.state != "AVAILABLE":
            return entry
        path, extension, size = self.download_target(scope, key, file_kind)
        with self.api.binary(scope, path) as response:
            name = f"{entry.title}.{extension}" if extension else entry.title
            info = download_metadata(response, name, {"downloadPath": path})
        if size is not None and info.size != size:
            raise PermanentTaskError("FEISHU_DRIVE_EXPORT_SIZE_MISMATCH")
        self.current(scope, key, revision, locator)
        return replace(entry, file=info)

    @contextmanager
    def read_file(self, scope, artifact):
        self.current(scope, artifact.key, artifact.revision, artifact.source_locator)
        path = artifact.file.locator["downloadPath"]
        with self.api.binary(scope, path) as response:
            yield iter(lambda: response.read(1024 * 1024), b"")
        self.current(scope, artifact.key, artifact.revision, artifact.source_locator)
