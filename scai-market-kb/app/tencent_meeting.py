import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.client import HTTPException, HTTPSConnection
from math import ceil, floor
from pathlib import Path
from time import time
from urllib.parse import urlencode

from app.outbox import PermanentTaskError, RetryableTaskError
from app.remote_media import verified_file_info
from app.source_contract import Artifact, CapturePage, MeetingInfo, TimedSegment
from app.upload_validation import content_type_for_filename


HOST = "api.meeting.qq.com"
RECORDS = "/v1/records"
ADDRESS = "/v1/addresses"
TRANSCRIPT = "/v1/records/transcripts/details"
MINUTES = "/v1/smart/minutes"
WINDOW = timedelta(days=30)
MAX_JSON = 32 * 1024 * 1024
ID = re.compile(r"[A-Za-z0-9_.@-]{1,128}")
PARTS = {"MEETING_RECORDING": ("recording", "录制"), "MEETING_MINUTES": ("summary", "纪要"),
         "MEETING_TRANSCRIPT": ("transcript", "逐字稿")}


class TencentNotReady(RetryableTaskError):
    pass


class TencentNotGenerated(PermanentTaskError):
    pass


class TencentDeleted(PermanentTaskError):
    pass


def external_id(value: object) -> str:
    if not isinstance(value, str) or not ID.fullmatch(value) or value in {".", ".."}:
        raise PermanentTaskError("TENCENT_MEETING_ID_INVALID")
    return value


def timestamp(value) -> datetime:
    if type(value) not in {int, str} or not re.fullmatch(r"[0-9]{13}", str(value)):
        raise PermanentTaskError("TENCENT_MEETING_TIMESTAMP_INVALID")
    return datetime.fromtimestamp(int(value) / 1000, timezone.utc)


def immutable_key(value) -> str:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def credentials(scope):
    prefix, _, name = scope.credential_ref.partition(":")
    raw = os.environ.get(name) if prefix == "env" else None
    if not raw:
        raise PermanentTaskError("TENCENT_MEETING_CREDENTIAL_NOT_CONFIGURED")
    try:
        settings = json.loads(raw)
    except (ValueError, RecursionError):
        raise PermanentTaskError("TENCENT_MEETING_CREDENTIAL_INVALID") from None
    if not isinstance(settings, dict) or settings.get("app_id") != scope.tenant:
        raise PermanentTaskError("TENCENT_MEETING_TENANT_MISMATCH")
    for key in ("app_id", "sdk_id", "secret_id", "operator_id"):
        external_id(settings.get(key))
    secret = settings.get("secret_key")
    if not isinstance(secret, str) or not secret or not secret.isascii() or not secret.isprintable():
        raise PermanentTaskError("TENCENT_MEETING_CREDENTIAL_INVALID")
    return settings


def sts_token(settings) -> str:
    path = settings.get("sts_token_file")
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise PermanentTaskError("TENCENT_MEETING_STS_NOT_CONFIGURED")
    try:
        with Path(path).open("rb") as stream:
            token = stream.read(4097).decode("ascii").strip()
    except (OSError, UnicodeError):
        raise RetryableTaskError("TENCENT_MEETING_STS_UNREADABLE") from None
    if not token or len(token) > 4096 or not token.isprintable() or any(char.isspace() for char in token):
        raise RetryableTaskError("TENCENT_MEETING_STS_INVALID")
    return token


def sign_headers(settings, uri: str, now: int, nonce: int) -> dict[str, str]:
    inputs = {"X-TC-Key": settings["secret_id"], "X-TC-Nonce": str(nonce), "X-TC-Timestamp": str(now)}
    canonical = "&".join(f"{name}={value}" for name, value in sorted(inputs.items()))
    message = f"GET\n{canonical}\n{uri}\n".encode()
    digest = hmac.new(settings["secret_key"].encode(), message, hashlib.sha256).hexdigest()
    return {**inputs, "X-TC-Signature": base64.b64encode(digest.encode()).decode(), "Content-Type": "application/json",
            "AppId": settings["app_id"], "SdkId": settings["sdk_id"], "X-TC-Registered": "1", "Accept-Encoding": "identity"}


@contextmanager
def response_for(uri, headers):
    conn = HTTPSConnection(HOST, timeout=25)
    try:
        conn.request("GET", uri, headers=headers)
        with conn.getresponse() as response:
            yield response
    finally:
        conn.close()


def checked_status(status: int, payload: dict):
    error = payload.get("error_info")
    if status == 200 and error is None:
        return
    code = error.get("error_code") if isinstance(error, dict) else None
    if type(code) is int and 0 < code < 10_000_000:
        name = f"TENCENT_MEETING_API_{code}"
        if code in {30003, 500051}:
            raise TencentNotReady(name)
        if code in {30001, 30002}:
            raise TencentNotGenerated(name)
        if code == 4051:
            raise TencentDeleted(name)
        if code in {28, 41, 190310, 50055, 500029, 960000}:
            raise RetryableTaskError(name)
        raise PermanentTaskError(name)
    if status in {408, 429} or 500 <= status < 600:
        raise RetryableTaskError(f"TENCENT_MEETING_HTTP_{status}")
    raise PermanentTaskError(f"TENCENT_MEETING_HTTP_{status}" if status != 200 else "TENCENT_MEETING_RESPONSE_STATUS_INVALID")


class TencentAPI:
    def __init__(self, responder=response_for, *, clock=time, nonce=lambda: 1 + secrets.randbelow(2_147_483_646)):
        self.responder = responder
        self.clock = clock
        self.nonce = nonce

    def get(self, scope, path, selector, query=None):
        settings = credentials(scope)
        operator = external_id(selector) if scope.selector.kind == "MEETING_HOST" else settings["operator_id"]
        if operator != settings["operator_id"]:
            raise PermanentTaskError("TENCENT_MEETING_HOST_OPERATOR_MISMATCH")
        fields = {"operator_id": operator, "operator_id_type": 1, **(query or {})}
        uri = path + "?" + urlencode(fields)
        headers = sign_headers(settings, uri, int(self.clock()), self.nonce())
        if path.startswith(ADDRESS + "/") or path == TRANSCRIPT:
            headers["STS-Token"] = sts_token(settings)
        try:
            with self.responder(uri, headers) as response:
                status, raw = response.status, response.read(MAX_JSON + 1)
        except (OSError, HTTPException):
            raise RetryableTaskError("TENCENT_MEETING_NETWORK_ERROR") from None
        if len(raw) > MAX_JSON:
            raise PermanentTaskError("TENCENT_MEETING_RESPONSE_TOO_LARGE")
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            if status != 200:
                checked_status(status, {})
            raise PermanentTaskError("TENCENT_MEETING_RESPONSE_INVALID") from None
        if not isinstance(payload, dict):
            raise PermanentTaskError("TENCENT_MEETING_RESPONSE_INVALID")
        checked_status(status, payload)
        return payload


def list_position(scope, start, end, checkpoint):
    if not checkpoint or checkpoint.get("complete") is True:
        return 0, 0, 1
    scope_index, window_index, page = (checkpoint.get(name) for name in ("scopeIndex", "windowIndex", "page"))
    if (checkpoint.get("start") != start.isoformat() or checkpoint.get("end") != end.isoformat()
            or any(type(value) is not int for value in (scope_index, window_index, page))
            or not 0 <= scope_index < len(scope.selector.ids) or not 0 <= window_index <= (end - start) // WINDOW or not 1 <= page <= 10000):
        raise PermanentTaskError("TENCENT_MEETING_CURSOR_INVALID")
    return scope_index, window_index, page


def source_record(item, selector, selector_kind):
    if not isinstance(item, dict):
        raise PermanentTaskError("TENCENT_MEETING_RECORD_INVALID")
    meeting = external_id(item.get("meeting_id"))
    record = external_id(item.get("meeting_record_id"))
    host = external_id(item.get("host_user_id"))
    if (meeting if selector_kind == "MEETING" else host) != selector:
        raise PermanentTaskError("TENCENT_MEETING_SCOPE_MISMATCH")
    subject, state = item.get("subject"), item.get("state")
    if not isinstance(subject, str) or not subject.strip() or not subject.isprintable() or type(state) is not int:
        raise PermanentTaskError("TENCENT_MEETING_RECORD_INVALID")
    if type(item.get("record_type")) is not int or item["record_type"] != 0:
        raise PermanentTaskError("TENCENT_MEETING_CLOUD_RECORD_UNVERIFIED")
    if state in {1, 2}:
        raise RetryableTaskError("TENCENT_MEETING_CLOUD_RECORD_PROCESSING")
    files = item.get("record_files")
    if state != 3 or not isinstance(files, list) or not files:
        raise PermanentTaskError("TENCENT_MEETING_RECORD_FILES_MISSING")
    return meeting, record, host, subject[:220], timestamp(item.get("media_start_time")), files


def parse_transcript(payload):
    details = payload.get("minutes")
    if not isinstance(details, dict) or payload.get("more") is not False:
        raise PermanentTaskError("TENCENT_MEETING_TRANSCRIPT_INCOMPLETE")
    if details.get("is_transcripts_complete") is False or details.get("no_permission_ranges"):
        raise PermanentTaskError("TENCENT_MEETING_TRANSCRIPT_RESTRICTED")
    paragraphs = details.get("paragraphs")
    if not isinstance(paragraphs, list):
        raise PermanentTaskError("TENCENT_MEETING_TRANSCRIPT_INVALID")
    result, last = [], -1
    for paragraph in paragraphs:
        if not isinstance(paragraph, dict):
            raise PermanentTaskError("TENCENT_MEETING_TRANSCRIPT_INVALID")
        begin, end, sentences = paragraph.get("start_time"), paragraph.get("end_time"), paragraph.get("sentences")
        if type(begin) is not int or type(end) is not int or begin < 0 or begin < last or end < begin or not isinstance(sentences, list):
            raise PermanentTaskError("TENCENT_MEETING_TRANSCRIPT_INVALID")
        words = []
        for sentence in sentences:
            terms = sentence.get("words") if isinstance(sentence, dict) else None
            if not isinstance(terms, list):
                raise PermanentTaskError("TENCENT_MEETING_TRANSCRIPT_INVALID")
            for term in terms:
                text = term.get("text") if isinstance(term, dict) else None
                if not isinstance(text, str) or "\0" in text:
                    raise PermanentTaskError("TENCENT_MEETING_TRANSCRIPT_INVALID")
                words.append(text)
        speaker = paragraph.get("speaker_info")
        user = (speaker.get("userid") or speaker.get("ms_open_id")) if isinstance(speaker, dict) else None
        if not isinstance(user, str) or not user.isprintable() or len(user) > 256:
            user = None
        text = "".join(words).strip()
        if text:
            result.append(TimedSegment(begin, end, text, user))
        last = begin
    return tuple(result)


class TencentMeeting:
    def __init__(self, api, media):
        self.api = api
        self.media = media

    def discover(self, scope, start, end, checkpoint):
        if scope.selector.kind not in {"MEETING", "MEETING_HOST"}:
            raise PermanentTaskError("TENCENT_MEETING_SCOPE_MISMATCH")
        scope_index, window_index, page = list_position(scope, start, end, checkpoint)
        selector = external_id(scope.selector.ids[scope_index])
        lower = start + WINDOW * window_index
        upper = min(end, lower + WINDOW)
        query = {"page_size": 20, "page": page, "start_time": floor(lower.timestamp()), "end_time": ceil(upper.timestamp()),
                 "query_record_type": 1}
        if scope.selector.kind == "MEETING":
            query["meeting_id"] = selector
        data = self.api.get(scope, RECORDS, selector, query)
        total, current = data.get("total_page"), data.get("current_page")
        rows = data.get("record_meetings", [])
        if (type(total) is not int or type(current) is not int or current != page or not 0 <= total <= 10000
                or page > max(1, total) or not isinstance(rows, list) or total == 0 and rows):
            raise PermanentTaskError("TENCENT_MEETING_PAGINATION_INVALID")
        entries = [entry for item in rows for entry in self.project(scope, selector, item) if lower <= entry.source_time <= upper]
        if page < total:
            page += 1
        elif upper < end:
            window_index, page = window_index + 1, 1
        else:
            scope_index, window_index, page = scope_index + 1, 0, 1
        if scope_index >= len(scope.selector.ids):
            return CapturePage(tuple(entries), {"complete": True, "through": end.isoformat()})
        return CapturePage(tuple(entries), {"scopeIndex": scope_index, "windowIndex": window_index, "page": page,
                                           "start": start.isoformat(), "end": end.isoformat()}, True)

    def project(self, scope, selector, item):
        meeting, record, host, title, started, files = source_record(item, selector, scope.selector.kind)
        for file in files:
            if not isinstance(file, dict):
                raise PermanentTaskError("TENCENT_MEETING_RECORD_INVALID")
            identity = external_id(file.get("record_file_id"))
            begin, end = timestamp(file.get("record_start_time")), timestamp(file.get("record_end_time"))
            if end < begin:
                raise PermanentTaskError("TENCENT_MEETING_TIMESTAMP_INVALID")
            download = file.get("allow_download")
            if download is not None and type(download) is not bool:
                raise PermanentTaskError("TENCENT_MEETING_RECORD_DOWNLOAD_STATE_INVALID")
            locator = {"meetingId": meeting, "recordId": record, "fileId": identity, "host": host, "title": title,
                       "start": int(started.timestamp() * 1000), "fileStart": int(begin.timestamp() * 1000),
                       "fileEnd": int(end.timestamp() * 1000), "downloadAllowed": download}
            for kind, (part, label) in PARTS.items():
                yield Artifact(f"{identity}:{part}", f"pending:{part}", kind, selector, begin, f"{title} · {label}", "AVAILABLE", locator,
                               meeting=MeetingInfo(meeting, title, min(started, begin), organizer_key=host))

    def detail(self, scope, entry):
        locator = entry.source_locator
        file_id = external_id(locator.get("fileId"))
        result = self.api.get(scope, f"{ADDRESS}/{file_id}", entry.selector_id)
        if type(result.get("record_type")) is not int or (result.get("meeting_id"), result.get("meeting_record_id"), result.get("record_file_id"), result.get("record_type")) != (
                locator["meetingId"], locator["recordId"], file_id, 0):
            raise PermanentTaskError("TENCENT_MEETING_RECORD_BOUNDARY_MISMATCH")
        return result

    def recording(self, detail, locator):
        if locator.get("downloadAllowed") is False:
            raise PermanentTaskError("TENCENT_MEETING_RECORD_DOWNLOAD_RESTRICTED")
        url = detail.get("download_address") or detail.get("audio_address")
        extension = detail.get("download_address_file_type") if detail.get("download_address") else detail.get("audio_address_file_type")
        if not url:
            raise PermanentTaskError("TENCENT_MEETING_RECORD_DOWNLOAD_UNAVAILABLE")
        mime = content_type_for_filename(f"record.{extension}")
        if mime is None or not mime.startswith(("video/", "audio/")):
            raise PermanentTaskError("TENCENT_MEETING_RECORD_FORMAT_UNVERIFIED")
        return url, mime

    def refresh(self, scope, key, revision, kind, locator):
        meeting_id, file_id, host = map(external_id, (locator.get("meetingId"), locator.get("fileId"), locator.get("host")))
        selector = meeting_id if scope.selector.kind == "MEETING" else host
        if (scope.selector.kind not in {"MEETING", "MEETING_HOST"} or selector not in scope.selector.ids
                or kind not in PARTS or key != f"{file_id}:{PARTS[kind][0]}"):
            raise PermanentTaskError("TENCENT_MEETING_SCOPE_MISMATCH")
        start, observed, title = timestamp(locator.get("start")), timestamp(locator.get("fileStart")), locator.get("title")
        if not isinstance(title, str) or not title.strip() or not title.isprintable() or len(title) > 220:
            raise PermanentTaskError("TENCENT_MEETING_RECORD_INVALID")
        meeting = MeetingInfo(meeting_id, title, min(start, observed), organizer_key=host)
        entry = Artifact(key, revision, kind, selector, observed, f"{title} · {PARTS[kind][1]}", "AVAILABLE", locator, meeting=meeting)
        try:
            detail = self.detail(scope, entry)
            if kind == "MEETING_RECORDING":
                url, mime = self.recording(detail, locator)
                with self.media.download(url) as media:
                    info = verified_file_info(media, mime, locator, "TENCENT_MEETING")
                return replace(entry, revision=info.sha256, file=info)
            if kind == "MEETING_MINUTES":
                data = self.api.get(scope, f"{MINUTES}/{file_id}", selector, {"minute_type": 2, "text_type": 2, "lang": "default"})
                minute = data.get("meeting_minute")
                text = minute.get("minute") if isinstance(minute, dict) else None
                if not isinstance(text, str):
                    raise PermanentTaskError("TENCENT_MEETING_MINUTES_RESPONSE_INVALID")
                if text.strip():
                    return replace(entry, revision=immutable_key(text), body=text)
            else:
                data = self.api.get(scope, TRANSCRIPT, selector, {"meeting_id": meeting_id, "record_file_id": file_id, "transcripts_type": 0})
                transcript = parse_transcript(data)
                if transcript:
                    stamp = immutable_key([(cue.start_ms, cue.end_ms, cue.text, cue.speaker_key) for cue in transcript])
                    return replace(entry, revision=stamp, transcript=transcript)
        except TencentDeleted as error:
            return replace(entry, state="REMOVED", reason=error.code)
        except TencentNotGenerated as error:
            return replace(entry, state="NOT_GENERATED", reason=error.code)
        except TencentNotReady as error:
            return replace(entry, state="WAITING_SOURCE", reason=error.code)
        return replace(entry, state="WAITING_SOURCE", reason="TENCENT_MEETING_ARTIFACT_EMPTY")

    @contextmanager
    def read_file(self, scope, artifact):
        if artifact.kind != "MEETING_RECORDING" or artifact.selector_id not in scope.selector.ids:
            raise PermanentTaskError("TENCENT_MEETING_SCOPE_MISMATCH")
        url, mime = self.recording(self.detail(scope, artifact), artifact.source_locator)
        if mime != artifact.file.mime:
            raise PermanentTaskError("TENCENT_MEETING_RECORD_FORMAT_CHANGED")
        with self.media.download(url) as response:
            yield iter(lambda: response.read(1024 * 1024), b"")
