import re
from contextlib import contextmanager
from dataclasses import replace

from app.outbox import PermanentTaskError
from app.remote_media import verified_file_info
from app.source_contract import Artifact, CapturePage
from app.upload_validation import content_type_for_filename
from app.uploads import MAX_SIZE
from app.wecom_chat import external_key, fingerprint, source_time
from app.wecom_sdk import settings_for


DRIVE = "wedrive/"


def folder_id(raw):
    if not isinstance(raw, str) or raw.count("/") != 1:
        raise PermanentTaskError("WECOM_DRIVE_SCOPE_INVALID")
    space, folder = raw.split("/")
    return external_key(space), external_key(folder)


def number(value, limit):
    if type(value) is int and 0 <= value <= limit:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,18}", value) and int(value) <= limit:
        return int(value)
    raise PermanentTaskError("WECOM_DRIVE_NUMBER_INVALID")


class WeComDrive:
    def __init__(self, api, media):
        self.api = api
        self.media = media

    def invoke(self, scope, endpoint, data):
        user = external_key(settings_for(scope).get("drive_user_id"))
        return self.api.post(scope, "drive", DRIVE + endpoint, {"userid": user, **data})

    def record(self, selector, row):
        space, folder = folder_id(selector)
        if not isinstance(row, dict) or (row.get("spaceid"), row.get("fatherid")) != (space, folder):
            raise PermanentTaskError("WECOM_DRIVE_BOUNDARY_MISMATCH")
        identity = external_key(row.get("fileid"))
        kind = number(row.get("file_type"), 50)
        if kind == 1:
            return None
        title, status = row.get("file_name"), number(row.get("file_status"), 2)
        if not isinstance(title, str) or not title.strip() or not title.isprintable() or len(title) > 512 or status not in {1, 2}:
            raise PermanentTaskError("WECOM_DRIVE_METADATA_INVALID")
        modified = source_time(row.get("mtime"), millis=False)
        revision = fingerprint([identity, kind, status, title, modified.isoformat(), row.get("sha"), row.get("md5"), row.get("file_size")])
        mime = content_type_for_filename(title)
        state = "REMOVED" if status == 2 else "AVAILABLE" if kind == 2 and mime is not None else "BLOCKED"
        reason = "WECOM_DRIVE_APPROVED_EXPORT_REQUIRED" if state == "BLOCKED" else None
        return Artifact(identity, revision, "DOCUMENT", selector, modified, title, state, {"directory": selector, "fileId": identity},
                        modified_at=modified, reason=reason)

    def discover(self, scope, start, end, checkpoint):
        if not checkpoint or checkpoint.get("complete") is True:
            index, cursor = 0, 0
        else:
            index, cursor = checkpoint.get("scopeIndex"), number(checkpoint.get("cursor"), 2**32 - 1)
            if type(index) is not int or not 0 <= index < len(scope.selector.ids) or checkpoint.get("start") != start.isoformat() or checkpoint.get("end") != end.isoformat():
                raise PermanentTaskError("WECOM_DRIVE_CURSOR_INVALID")
        selector = scope.selector.ids[index]
        space, folder = folder_id(selector)
        payload = self.invoke(scope, "file_list", {"spaceid": space, "fatherid": folder, "sort_type": 1, "start": cursor, "limit": 50})
        file_list, more = payload.get("file_list"), payload.get("has_more")
        rows = file_list.get("item", []) if isinstance(file_list, dict) else [] if file_list is None and more is False else None
        if not isinstance(rows, list) or type(more) is not bool or len(rows) > 50:
            raise PermanentTaskError("WECOM_DRIVE_PAGE_INVALID")
        if more:
            next_cursor = number(payload.get("next_start"), 2**32 - 1)
            if next_cursor <= cursor:
                raise PermanentTaskError("WECOM_DRIVE_CURSOR_NOT_ADVANCING")
        else:
            index, next_cursor = index + 1, 0
        entries = [entry for row in rows if (entry := self.record(selector, row)) is not None and start <= entry.source_time <= end]
        if index >= len(scope.selector.ids):
            return CapturePage(tuple(entries), {"complete": True, "through": end.isoformat()})
        return CapturePage(tuple(entries), {"scopeIndex": index, "cursor": next_cursor, "start": start.isoformat(), "end": end.isoformat()}, True)

    def current(self, scope, key, revision, locator):
        selector = locator.get("directory")
        if selector not in scope.selector.ids or external_key(locator.get("fileId")) != key:
            raise PermanentTaskError("WECOM_DRIVE_SCOPE_INVALID")
        row = self.invoke(scope, "file_info", {"fileid": key}).get("file_info")
        artifact = self.record(selector, row)
        if artifact is None or artifact.key != key:
            raise PermanentTaskError("WECOM_DRIVE_FILE_ID_MISMATCH")
        if artifact.revision != revision:
            raise PermanentTaskError("WECOM_DRIVE_VERSION_CHANGED")
        return artifact, row

    def download(self, scope, key):
        data = self.invoke(scope, "file_download", {"fileid": key})
        return self.media.download(data.get("download_url"), cookie=(data.get("cookie_name"), data.get("cookie_value")))

    def refresh(self, scope, key, revision, kind, locator):
        if kind != "DOCUMENT":
            raise PermanentTaskError("WECOM_DRIVE_KIND_INVALID")
        artifact, metadata = self.current(scope, key, revision, locator)
        if artifact.state != "AVAILABLE":
            return artifact
        mime = content_type_for_filename(artifact.title)
        size = number(metadata.get("file_size"), MAX_SIZE)
        md5 = metadata.get("md5")
        if not isinstance(md5, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", md5) or not size:
            raise PermanentTaskError("WECOM_DRIVE_CHECKSUM_UNVERIFIED")
        with self.download(scope, key) as response:
            file = verified_file_info(response, mime, locator, "WECOM_DRIVE", expected_size=size, expected_md5=md5.lower())
        self.current(scope, key, revision, locator)
        return replace(artifact, file=file)

    @contextmanager
    def read_file(self, scope, artifact):
        self.current(scope, artifact.key, artifact.revision, artifact.source_locator)
        with self.download(scope, artifact.key) as response:
            yield iter(lambda: response.read(1024 * 1024), b"")
        self.current(scope, artifact.key, artifact.revision, artifact.source_locator)
