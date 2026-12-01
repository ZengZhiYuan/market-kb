import hashlib
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from psycopg import Connection

from app.audit import append_audit
from app.file_gateway import Blob, CONVERSIONS, original
from app.object_storage import OSSStorage, ObjectStore, StorageError
from app.outbox import OutboxTask, RetryableTaskError
from app.upload_validation import InvalidUpload, matches_format, validate_bytes

EXTENSIONS = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "video/mp4": ".mp4", "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3", "audio/amr": ".amr", "application/pdf": ".pdf",
}
MAX_PREVIEW_SIZE = 1024 * 1024 * 1024
Converter = Callable[[Path, Path, Path, str], None]


def convert(input_path: Path, output: Path, workspace: Path, mime: str) -> None:
    variable = "PREVIEW_OFFICE_COMMAND" if mime == "application/pdf" else "PREVIEW_FFMPEG_COMMAND"
    program = os.environ.get(variable, "").strip()
    if not program:
        raise InvalidUpload("PREVIEW_CONVERTER_NOT_CONFIGURED")
    if mime == "application/pdf":
        profile = workspace / "office-profile"
        user = profile / "user"
        user.mkdir(parents=True)
        (user / "registrymodifications.xcu").write_text(
            '<?xml version="1.0" encoding="UTF-8"?><oor:items xmlns:oor="http://openoffice.org/2001/registry">'
            '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
            '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item></oor:items>', encoding="utf-8",
        )
        command = [program, f"-env:UserInstallation={profile.as_uri()}", "--headless", "--nologo", "--norestore",
                   "--convert-to", "pdf", "--outdir", str(workspace), str(input_path)]
    else:
        codec = (["-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                  "-movflags", "+faststart"] if mime == "video/mp4" else ["-map", "0:a:0", "-c:a", "libmp3lame"])
        command = [program, "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file,pipe", "-i", str(input_path),
                   "-map_metadata", "-1", *codec, str(output)]
    try:
        subprocess.run(command, cwd=workspace, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=600, check=True)
    except FileNotFoundError:
        raise InvalidUpload("PREVIEW_CONVERTER_NOT_FOUND") from None
    except subprocess.TimeoutExpired:
        raise InvalidUpload("PREVIEW_CONVERSION_TIMEOUT") from None
    except subprocess.CalledProcessError:
        raise InvalidUpload("PREVIEW_CONVERSION_FAILED") from None


def render_preview(storage: ObjectStore, blob: Blob, mime: str, task: OutboxTask, converter: Converter):
    with TemporaryDirectory(prefix="kb-preview-") as temporary:
        workspace = Path(temporary).resolve()
        input_path = workspace / f"source{EXTENSIONS[blob.mime]}"
        # LibreOffice uses the input stem; audio and video use a distinct output name.
        output = workspace / ("source.pdf" if mime == "application/pdf" else f"playback{EXTENSIONS[mime]}")
        with storage.open(blob.bucket, blob.key) as chunks, input_path.open("w+b") as source:
            validate_bytes(chunks, source, blob.size, blob.sha256, blob.mime)
        converter(input_path, output, workspace, mime)
        if not output.is_file() or not 0 < (size := output.stat().st_size) <= MAX_PREVIEW_SIZE:
            raise InvalidUpload("PREVIEW_OUTPUT_INVALID")
        with output.open("rb") as contents:
            if not matches_format(contents, mime, size):
                raise InvalidUpload("PREVIEW_OUTPUT_INVALID")
            contents.seek(0)
            sha256 = hashlib.file_digest(contents, "sha256").hexdigest()
            contents.seek(0)
            key = f"final/previews/{task.aggregate_id}/{sha256}"
            storage.put(key, contents, mime, size)
        with storage.open(storage.bucket, key) as chunks, TemporaryFile() as verified:
            validate_bytes(chunks, verified, size, sha256, mime)
        return key, sha256, size


def produce_preview(connection: Connection, task: OutboxTask, storage: ObjectStore, converter: Converter = convert) -> None:
    preview = connection.execute(
        "SELECT version_id,format,state FROM public.kb_preview WHERE id=%s", (task.aggregate_id,),
    ).fetchone()
    if preview is None or preview[2] != "PENDING":
        return
    version_id, mime, _ = preview
    blob = original(connection, version_id)
    state, code, result = "READY", None, None
    if blob is None or CONVERSIONS.get(blob.mime) != mime:
        state, code = "UNSUPPORTED", "PREVIEW_FORMAT_UNSUPPORTED"
    else:
        try:
            result = render_preview(storage, blob, mime, task, converter)
        except InvalidUpload as error:
            state, code = "FAILED", error.code
        except StorageError as error:
            if error.retryable:
                raise RetryableTaskError(error.code) from None
            state, code = "FAILED", error.code

    item = connection.execute("""SELECT i.state FROM public.kb_item i JOIN public.kb_version v ON v.item_id=i.id
                              WHERE v.id=%s FOR NO KEY UPDATE OF i""", (version_id,)).fetchone()
    if item is None or item[0] in {"PURGING", "PURGED"}:
        return
    row = connection.execute("SELECT state FROM public.kb_preview WHERE id=%s FOR NO KEY UPDATE", (task.aggregate_id,)).fetchone()
    if row is None or row[0] != "PENDING":
        return
    blob_id = None
    if result is not None:
        key, sha256, size = result
        blob_id, = connection.execute(
            "INSERT INTO public.kb_blob (bucket,object_key,sha256,size_bytes,content_type) VALUES (%s,%s,%s,%s,%s) RETURNING id",
            (storage.bucket, key, sha256, size, mime),
        ).fetchone()
    connection.execute("UPDATE public.kb_preview SET state=%s,error_code=%s,blob_id=%s,updated_at=clock_timestamp() WHERE id=%s",
                       (state, code, blob_id, task.aggregate_id))
    append_audit(connection, actor_kind="SYSTEM", action="PREVIEW_CONVERT", result=state, reason_code=code,
                 resource_id=task.aggregate_id, version_id=version_id, trace_id=task.trace_id)


def handle_preview(connection: Connection, task: OutboxTask) -> None:
    storage = OSSStorage.from_env()
    if storage is None:
        raise RetryableTaskError("PREVIEW_OSS_NOT_CONFIGURED")
    produce_preview(connection, task, storage)
