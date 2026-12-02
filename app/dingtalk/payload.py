"""企业采集和员工工作台共用的 DWS 回执、时间与原件校验。"""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.outbox import PermanentTaskError
from app.source_contract import FileInfo
from app.upload_validation import FORMATS, content_type_for_filename, matches_format
from app.uploads import MAX_SIZE


DOMESTIC_TIMEZONE = timezone(timedelta(hours=8))


def field(record: dict, name: str) -> str:
    value = record.get(name)
    if not isinstance(value, str) or not value or len(value) > 512 or not value.isprintable():
        raise PermanentTaskError("DINGTALK_RESPONSE_IDENTITY_INVALID")
    return value


def source_time(value) -> datetime:
    try:
        if type(value) is int or isinstance(value, str) and value.isdecimal():
            raw = int(value)
            if 1_000_000_000_000 <= raw < 10_000_000_000_000:
                return datetime.fromtimestamp(raw / 1000, timezone.utc)
            raise ValueError("Timestamp unit is not milliseconds")
        if not isinstance(value, str):
            raise ValueError("Timestamp missing")
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=DOMESTIC_TIMEZONE)
    except (ValueError, OverflowError, OSError):
        raise PermanentTaskError("DINGTALK_SOURCE_TIMESTAMP_INVALID") from None


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def read_json(data: bytes):
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        raise PermanentTaskError("DINGTALK_CLI_RESPONSE_INVALID") from None
    if not isinstance(value, dict):
        raise PermanentTaskError("DINGTALK_CLI_RESPONSE_INVALID")
    return value


def file_path(root: Path, relative: str) -> Path:
    local = Path(relative)
    candidate = (root / local).resolve()
    if local.is_absolute() or local.anchor or ".." in local.parts or not candidate.is_relative_to(root.resolve()) or not candidate.is_file():
        raise PermanentTaskError("DINGTALK_EXPORT_PATH_INVALID")
    return candidate


def file_metadata(path: Path, locator: dict, filename: str) -> FileInfo:
    size = path.stat().st_size
    if not 0 < size <= MAX_SIZE:
        raise PermanentTaskError("DINGTALK_EXPORT_SIZE_INVALID")
    guessed = content_type_for_filename(filename)
    with path.open("rb") as stream:
        if guessed not in FORMATS:
            # 手机语音可能没有后缀；AMR 有独立签名，M4A 的主品牌可区分纯音频与普通 MP4。
            header = stream.read(12)
            mp4_kind = "audio/mp4" if header[8:12] in {b"M4A ", b"M4B "} else "video/mp4"
            candidates = ("application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp", "audio/amr",
                          "audio/mpeg", "audio/wav", mp4_kind, "video/webm")
            for kind in candidates:
                stream.seek(0)
                if matches_format(stream, kind, size):
                    guessed = kind
                    break
        stream.seek(0)
        if guessed is None or not matches_format(stream, guessed, size):
            raise PermanentTaskError("DINGTALK_EXPORT_FORMAT_UNVERIFIED")
        stream.seek(0)
        sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    return FileInfo(size, sha256, guessed, locator)


def read_file_chunks(path: Path):
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            yield chunk
