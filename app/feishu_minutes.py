import re
from contextlib import contextmanager
from dataclasses import replace

from app.feishu_capture import (MAX_JSON, FeishuAPI, FeishuDeleted, FeishuNotReady, checked_timestamp,
                               download_metadata, fingerprint, page_end, paged, stable_key)
from app.outbox import PermanentTaskError
from app.source_contract import Artifact, TimedSegment, linked_meeting


MINUTES = "/open-apis/minutes/v1/minutes"
PARTS = {"MEETING_RECORDING": ("media", "录制"), "MEETING_MINUTES": ("summary", "纪要"),
         "MEETING_TRANSCRIPT": ("transcript", "逐字稿")}
SRT_TIMESTAMP = r"([0-9]{2,3}):([0-5][0-9]):([0-5][0-9]),([0-9]{3})"
SRT_RANGE = re.compile(SRT_TIMESTAMP + r" +--> +" + SRT_TIMESTAMP)


def milliseconds(fields):
    hours, minutes, seconds, millis = map(int, fields)
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


def parse_transcript(raw):
    try:
        text = raw.decode("utf-8-sig").replace("\r\n", "\n").strip()
    except UnicodeError:
        raise PermanentTaskError("FEISHU_TRANSCRIPT_ENCODING_INVALID") from None
    if not text:
        return ()
    offsets, last_time = [], -1
    for block in re.split(r"\n[ \t]*\n", text):
        lines = block.splitlines()
        match = SRT_RANGE.fullmatch(lines[1].strip()) if len(lines) >= 3 and lines[0].strip().isdigit() else None
        if match is None or not any(line.strip() for line in lines[2:]):
            raise PermanentTaskError("FEISHU_TRANSCRIPT_SRT_INVALID")
        begin, end = milliseconds(match.groups()[:4]), milliseconds(match.groups()[4:])
        if begin < last_time or end < begin or "\0" in block:
            raise PermanentTaskError("FEISHU_TRANSCRIPT_OFFSET_INVALID")
        offsets.append(TimedSegment(begin, end, "\n".join(lines[2:])))
        last_time = begin
    return tuple(offsets)


class FeishuMinutes:
    def __init__(self, api, media):
        self.api = api
        self.media = media

    def meeting(self, scope, key):
        if scope.selector.kind != "MINUTES" or key not in scope.selector.ids:
            raise PermanentTaskError("FEISHU_MINUTES_SCOPE_MISMATCH")
        info = self.api.json(scope, f"{MINUTES}/{key}").get("minute")
        if not isinstance(info, dict) or info.get("token") != key:
            raise PermanentTaskError("FEISHU_MINUTES_IDENTITY_MISMATCH")
        created = checked_timestamp(info.get("create_time"), unit="milliseconds")
        title = info.get("title")
        if not isinstance(title, str) or not title.strip() or not title.isprintable():
            raise PermanentTaskError("FEISHU_MINUTES_TITLE_INVALID")
        return title[:220], created

    def pending(self, scope, minute, title, created, kind):
        meeting = linked_meeting(scope, minute, title, created)
        name, label = PARTS[kind]
        locator = {"minuteToken": minute, "createdAt": int(created.timestamp() * 1000)}
        return Artifact(f"{minute}:{name}", f"pending:{name}", kind, minute, meeting.started_at,
                        f"{meeting.subject} · {label}", "AVAILABLE", locator, meeting=meeting)

    def discover(self, scope, start, end, checkpoint):
        if scope.selector.kind != "MINUTES":
            raise PermanentTaskError("FEISHU_MEETING_MINUTES_MAPPING_REQUIRED")
        index, token = paged(scope, start, end, checkpoint)
        if token is not None:
            raise PermanentTaskError("FEISHU_MINUTES_CURSOR_INVALID")
        key = stable_key(scope.selector.ids[index])
        title, created = self.meeting(scope, key)
        entries = (self.pending(scope, key, title, created, kind) for kind in PARTS)
        return page_end(scope, start, end, index, None, (entry for entry in entries if start <= entry.source_time <= end))

    def download(self, scope, key):
        data = self.api.json(scope, f"{MINUTES}/{key}/media")
        return self.media.download(data.get("download_url"))

    def fetch_part(self, scope, entry):
        key = entry.selector_id
        if entry.kind == "MEETING_RECORDING":
            with self.download(scope, key) as response:
                info = download_metadata(response, "飞书妙记录制", entry.source_locator)
            if not info.mime.startswith(("video/", "audio/")):
                raise PermanentTaskError("FEISHU_MINUTES_MEDIA_FORMAT_INVALID")
            return replace(entry, file=info, revision=info.sha256)
        if entry.kind == "MEETING_MINUTES":
            summary = self.api.json(scope, f"{MINUTES}/{key}/artifacts").get("summary")
            if summary is not None and not isinstance(summary, str):
                raise PermanentTaskError("FEISHU_MINUTES_SUMMARY_INVALID")
            if summary and summary.strip():
                return replace(entry, body=summary, revision=fingerprint(summary))
        else:
            query = {"need_speaker": "true", "need_timestamp": "true", "file_format": "srt"}
            with self.api.binary(scope, f"{MINUTES}/{key}/transcript", query=query) as response:
                if response.headers.get("Content-Type", "").split(";")[0].lower() == "application/json":
                    FeishuAPI.envelope(response)
                    raise PermanentTaskError("FEISHU_TRANSCRIPT_FILE_MISSING")
                raw = response.read(MAX_JSON + 1)
            if len(raw) > MAX_JSON:
                raise PermanentTaskError("FEISHU_TRANSCRIPT_TOO_LARGE")
            transcript = parse_transcript(raw)
            if transcript:
                revision = fingerprint([(cue.start_ms, cue.end_ms, cue.text) for cue in transcript])
                return replace(entry, transcript=transcript, revision=revision)
        return replace(entry, state="WAITING_SOURCE", reason="FEISHU_MINUTES_ARTIFACT_EMPTY")

    def refresh(self, scope, key, revision, kind, locator):
        minute = stable_key(locator.get("minuteToken"))
        if kind not in PARTS or key != f"{minute}:{PARTS[kind][0]}" or scope.selector.kind != "MINUTES" or minute not in scope.selector.ids:
            raise PermanentTaskError("FEISHU_MINUTES_SCOPE_MISMATCH")
        created = checked_timestamp(locator.get("createdAt"), unit="milliseconds")
        base = self.pending(scope, minute, "飞书妙记", created, kind)
        try:
            title, actual_created = self.meeting(scope, minute)
            if actual_created != created:
                raise PermanentTaskError("FEISHU_MINUTES_TIME_CHANGED")
            result = self.fetch_part(scope, self.pending(scope, minute, title, created, kind))
            return result if result.state == "AVAILABLE" else replace(result, revision=revision)
        except FeishuNotReady as error:
            return replace(base, revision=revision, state="WAITING_SOURCE", reason=error.code)
        except FeishuDeleted as error:
            return replace(base, revision=revision, state="REMOVED", reason=error.code)

    @contextmanager
    def read_file(self, scope, artifact):
        key = stable_key(artifact.source_locator.get("minuteToken"))
        if artifact.kind != "MEETING_RECORDING" or scope.selector.kind != "MINUTES" or key not in scope.selector.ids:
            raise PermanentTaskError("FEISHU_MINUTES_SCOPE_MISMATCH")
        with self.download(scope, key) as response:
            yield iter(lambda: response.read(1024 * 1024), b"")
