"""Private on-disk objects for a single local development server and its workers."""

import hashlib
import hmac
import os
import re
import secrets
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO, Iterator
from uuid import UUID, uuid4

from fastapi import FastAPI, Request, Response
from starlette.concurrency import run_in_threadpool

from app.object_storage import StorageError, object_key


@contextmanager
def disk_operation():
    try:
        yield
    except FileNotFoundError:
        raise StorageError("OSS_OBJECT_NOT_FOUND", retryable=True) from None
    except OSError:
        raise StorageError("LOCAL_STORAGE_IO_ERROR", retryable=True) from None


@contextmanager
def atomic_write(target: Path):
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = NamedTemporaryFile(dir=target.parent, delete=False)
    try:
        with temp:
            yield temp
        os.replace(temp.name, target)
    finally:
        Path(temp.name).unlink(missing_ok=True)


class LocalStorage:
    bucket = "local-development"

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._secret = secrets.token_bytes(32)
        self.prefix = ""

    @classmethod
    def from_env(cls):
        project = Path(__file__).resolve().parents[1]
        directory = os.environ.get("KB_LOCAL_STORAGE_DIR", "").strip() or ".local-storage"
        return cls(project / directory)

    def _path(self, bucket: str, key: str) -> Path:
        if bucket != self.bucket:
            raise StorageError("LOCAL_BUCKET_MISMATCH")
        if not key.startswith((object_key("staging/uploads/"), object_key("final/"))) or any(
            not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", part) for part in key.split("/")
        ):
            raise StorageError("LOCAL_INVALID_KEY")
        path = self.root / key
        if path.resolve() != path:
            raise StorageError("LOCAL_INVALID_KEY")
        return path

    @contextmanager
    def open(self, bucket: str, key: str, *, byte_range: str | None = None) -> Iterator[Iterator[bytes]]:
        with disk_operation(), self._path(bucket, key).open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            start, end = 0, size - 1
            if byte_range is not None:
                match = re.fullmatch(r"bytes=(\d+)-(\d+)", byte_range)
                if not match:
                    raise StorageError("LOCAL_RANGE_MISMATCH")
                start, end = map(int, match.groups())
                if not start <= end < size:
                    raise StorageError("LOCAL_RANGE_MISMATCH")
                source.seek(start)

            def chunks():
                remaining = end - start + 1
                while remaining:
                    block = source.read(min(remaining, 1024 * 1024))
                    if not block:
                        raise StorageError("LOCAL_SHORT_READ")
                    remaining -= len(block)
                    yield block

            yield chunks()

    def put(self, key: str, body: BinaryIO, content_type: str, size: int) -> None:
        if not key.startswith(object_key("final/")):
            raise StorageError("LOCAL_INVALID_KEY")
        with disk_operation(), atomic_write(self._path(self.bucket, key)) as target:
            while block := body.read(1024 * 1024):
                target.write(block)
            if target.tell() != size:
                raise StorageError("LOCAL_SIZE_MISMATCH")

    def delete(self, bucket: str, key: str) -> None:
        with disk_operation():
            self._path(bucket, key).unlink(missing_ok=True)

    def start_multipart(self, key: str, content_type: str) -> str:
        return uuid4().hex

    def _part(self, key: str, upload_id: str, number: int) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", upload_id) or not key.startswith(object_key("staging/uploads/")):
            raise StorageError("LOCAL_INVALID_PART")
        return self._path(self.bucket, f"{key}.{upload_id}.{number}")

    def complete_multipart(self, key: str, upload_id: str, parts: list[dict]) -> None:
        with disk_operation():
            target = self._path(self.bucket, key)
            # A worker can be retried after assembly but before the database commit.
            if target.is_file():
                return
            with atomic_write(target) as merged:
                for part in parts:
                    path = self._part(key, upload_id, part["partNumber"])
                    digest = hashlib.md5(usedforsecurity=False)
                    with path.open("rb") as source:
                        while block := source.read(1024 * 1024):
                            digest.update(block)
                            merged.write(block)
                    if digest.hexdigest() != part["eTag"].strip('"').lower():
                        raise StorageError("OSS_MULTIPART_INVALID")
            self.abort_multipart(self.bucket, key, upload_id)

    def abort_multipart(self, bucket: str, key: str, upload_id: str) -> None:
        with disk_operation():
            target = self._path(bucket, key)
            self._part(key, upload_id, 1)
            for part in target.parent.glob(f"{target.name}.{upload_id}.*"):
                if part.suffix[1:].isdigit():
                    part.unlink(missing_ok=True)

    def _signature(self, parameters: str) -> str:
        return hmac.digest(self._secret, parameters.encode(), "sha256").hex()

    def sign_put(self, key: str, length: int, seconds: int, *, content_type: str | None = None,
                 upload_id: str | None = None, part_number: int | None = None) -> dict:
        identity = UUID(key.split("/")[-1])
        if key != object_key(f"staging/uploads/{identity}"):
            raise StorageError("LOCAL_INVALID_KEY")
        expires = int(time.time()) + seconds
        parameters = f"{identity}:{upload_id or ''}:{part_number or 0}:{length}:{expires}"
        # Keep the short-lived capability out of access logs. No cookies or filesystem paths.
        return {"url": f"{self.prefix}/api/v1/local-uploads", "method": "PUT", "sizeBytes": length,
                "headers": {"X-KB-Upload": f"{parameters}:{self._signature(parameters)}"}}

    def register(self, app: FastAPI):
        self.prefix = app.state.public_prefix

        @app.put("/api/v1/local-uploads")
        async def receive(request: Request):
            token = request.headers.get("X-KB-Upload", "")
            params, _, signature = token.rpartition(":")
            if not signature.isascii() or not hmac.compare_digest(self._signature(params), signature):
                return Response(status_code=403)
            identity, multipart, number, length, expires = params.split(":")
            if int(expires) <= time.time():
                return Response(status_code=403)
            if request.headers.get("content-length") != length:
                return Response(status_code=400)
            # The upload API signs at most one 8 MiB part per request.
            data = bytearray()
            async for block in request.stream():
                if len(data) + len(block) > int(length):
                    return Response(status_code=413)
                data.extend(block)
            if len(data) != int(length):
                return Response(status_code=400)
            key = object_key(f"staging/uploads/{identity}")

            def write():
                path = self._part(key, multipart, int(number)) if multipart else self._path(self.bucket, key)
                with atomic_write(path) as target:
                    target.write(data)
                return hashlib.md5(data, usedforsecurity=False).hexdigest()

            try:
                etag = await run_in_threadpool(write)
            except (StorageError, OSError):
                return Response(status_code=503)
            return Response(status_code=200, headers={"ETag": f'"{etag}"'})
