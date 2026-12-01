import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from app.dingtalk.capture.runtime import MAX_JSON, DwsRunner, after_scope, checkpoint_for
from app.dingtalk.payload import digest, field, file_metadata, file_path, read_file_chunks, read_json, source_time
from app.outbox import PermanentTaskError
from app.source_contract import Artifact, CapturePage, CaptureScope, MeetingInfo, TimedSegment, linked_meeting


PARTS = {"MEETING_RECORDING": "media", "MEETING_TRANSCRIPT": "transcript", "MEETING_MINUTES": "summary"}
LABELS = {"media": "录制原件", "transcript": "逐字稿", "summary": "源纪要"}


def media_file(root: Path, task: str, output: str, result: dict, name: str) -> Path:
    if result.get("taskUuid") != task or result.get("published") is not True or result.get("complete") is not True:
        raise PermanentTaskError("DINGTALK_MINUTES_EXPORT_INCOMPLETE")
    manifest_path = file_path(root, field(result, "manifest"))
    folder = (root / output).resolve()
    if manifest_path.parent != folder or manifest_path.stat().st_size > MAX_JSON:
        raise PermanentTaskError("DINGTALK_MINUTES_MANIFEST_INVALID")
    manifest = read_json(manifest_path.read_bytes())
    files = manifest.get("files")
    if manifest.get("taskUuid") != task or manifest.get("complete") is not True or not isinstance(files, dict):
        raise PermanentTaskError("DINGTALK_MINUTES_MANIFEST_INVALID")
    entry = files.get(name)
    if not isinstance(entry, dict) or entry.get("complete") is not True:
        raise PermanentTaskError("DINGTALK_MINUTES_FILE_MISSING")
    selected = file_path(folder, field(entry, "file"))
    if selected.stat().st_size != entry.get("sizeBytes"):
        raise PermanentTaskError("DINGTALK_MINUTES_FILE_SIZE_MISMATCH")
    return selected


def parse_transcript(raw: dict, task: str) -> tuple[TimedSegment, ...]:
    rows = raw.get("paragraphList")
    if raw.get("taskUuid") != task or raw.get("complete") is not True or not isinstance(rows, list):
        raise PermanentTaskError("DINGTALK_TRANSCRIPT_INCOMPLETE")
    segments = []
    for row in rows:
        if not isinstance(row, dict):
            raise PermanentTaskError("DINGTALK_TRANSCRIPT_SHAPE_UNSUPPORTED")
        text = row.get("text")
        if not isinstance(text, str):
            raise PermanentTaskError("DINGTALK_TRANSCRIPT_SHAPE_UNSUPPORTED")
        # Only an explicitly millisecond-labelled pair proves a safe playback offset.
        begin, end = row.get("startMs"), row.get("endMs")
        if type(begin) is not int or type(end) is not int or not 0 <= begin <= end:
            raise PermanentTaskError("DINGTALK_TRANSCRIPT_TIME_UNIT_UNVERIFIED")
        speaker = row.get("speakerId")
        segments.append(TimedSegment(begin, end, text, speaker if isinstance(speaker, str) else None))
    return tuple(segments)


class DwsMinutes:
    def __init__(self, runner: DwsRunner):
        self.runner = runner

    def meeting(self, scope: CaptureScope, task: str) -> MeetingInfo:
        if scope.selector.kind != "MINUTES" or task not in scope.selector.ids or task.startswith("-"):
            raise PermanentTaskError("DINGTALK_MINUTES_SELECTOR_REQUIRED")
        response = self.runner.run(scope, ["minutes", "get", "info", "--id", task])
        info = response.get("result")
        if not isinstance(info, dict) or field(info, "taskUuid") != task or response.get("success") is False:
            raise PermanentTaskError("DINGTALK_MEETING_IDENTITY_UNVERIFIED")
        start = source_time(info.get("startTime"))
        end = source_time(info["endTime"]) if info.get("endTime") else None
        return linked_meeting(scope, task, field(info, "title"), start, end)

    def discover(self, scope: CaptureScope, start: datetime, end: datetime, checkpoint: dict | None) -> CapturePage:
        index, _ = checkpoint_for(scope, start, end, checkpoint)
        task = scope.selector.ids[index]
        meeting = self.meeting(scope, task)
        output = []
        if start <= meeting.started_at <= end:
            for kind in PARTS:
                output.append(self.load_part(scope, task, meeting, kind))
        next_cursor, more = after_scope(scope, start, end, index, None)
        return CapturePage(tuple(output), next_cursor, more)

    def load_part(self, scope: CaptureScope, task: str, meeting: MeetingInfo, kind: str) -> Artifact:
        name = PARTS[kind]
        locator = {"taskUuid": task}
        entry = Artifact(f"{task}:{name}", f"pending:{name}", kind, task, meeting.started_at,
                         f"{meeting.subject[:220]} · {LABELS[name]}", "AVAILABLE", locator, meeting=meeting)
        try:
            with TemporaryDirectory(prefix="kb-dws-minutes-") as temp:
                folder = Path(temp)
                path = self.export_part(scope, task, name, folder)
                if name == "media":
                    file = file_metadata(path, locator, path.name)
                    return replace(entry, file=file, revision=file.sha256)
                if path.stat().st_size > MAX_JSON:
                    raise PermanentTaskError("DINGTALK_MINUTES_TEXT_TOO_LARGE")
                text = path.read_text(encoding="utf-8")
                if name == "summary" and text.strip():
                    return replace(entry, body=text, revision=digest(text))
                if name == "transcript":
                    raw = json.loads(text)
                    if not isinstance(raw, dict):
                        raise PermanentTaskError("DINGTALK_TRANSCRIPT_SHAPE_UNSUPPORTED")
                    timed = parse_transcript(raw, task)
                    if timed:
                        return replace(entry, transcript=timed, revision=digest(raw["paragraphList"]))
        except PermanentTaskError as error:
            return replace(entry, state="BLOCKED", reason=error.code)
        except (UnicodeError, ValueError):
            return replace(entry, state="BLOCKED", reason="DINGTALK_MINUTES_TEXT_INVALID")
        return replace(entry, state="WAITING_SOURCE", reason="DINGTALK_MINUTES_ARTIFACT_EMPTY")

    def export_part(self, scope: CaptureScope, task: str, name: str, workspace: Path) -> Path:
        args = ["minutes", "+export-pack", "--id", task, "--output", "export", "--artifacts", "basic" if name == "media" else name]
        if name == "media":
            args.append("--include-media")
        response = self.runner.run(scope, args, workspace)
        return media_file(workspace, task, "export", response, name)

    def refresh(self, scope: CaptureScope, key: str, revision: str, kind, locator: dict) -> Artifact:
        task = field(locator, "taskUuid")
        if kind not in PARTS or key != f"{task}:{PARTS[kind]}":
            raise PermanentTaskError("DINGTALK_MINUTES_ARTIFACT_INVALID")
        entry = self.load_part(scope, task, self.meeting(scope, task), kind)
        return entry if entry.state == "AVAILABLE" else replace(entry, revision=revision)

    @contextmanager
    def read_file(self, scope: CaptureScope, artifact: Artifact):
        task = field(artifact.source_locator, "taskUuid")
        if artifact.kind != "MEETING_RECORDING" or task not in scope.selector.ids:
            raise PermanentTaskError("DINGTALK_MINUTES_ARTIFACT_INVALID")
        with TemporaryDirectory(prefix="kb-dws-minutes-media-") as temp:
            path = self.export_part(scope, task, "media", Path(temp))
            yield read_file_chunks(path)
