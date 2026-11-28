"""Disk-backed object storage for the local 1 GiB upload and download test."""

import hashlib
import shutil
from contextlib import contextmanager
from uuid import uuid4

from app.object_storage import StorageError


class DiskMultipartStore:
    bucket = "fixture-uploads"
    origin: str

    def __init__(self, root):
        self.root = root
        self.signatures = {}
        self.signed_parts = []
        self.parts = {}
        self.reads = []

    def start_multipart(self, key, content_type):
        (self.root / key).mkdir(parents=True)
        self.parts[key] = {}
        return key

    def sign_put(self, key, length, seconds, *, upload_id, part_number):
        if upload_id != key or key not in self.parts:
            raise StorageError("OSS_MULTIPART_NOT_FOUND")
        token = uuid4().hex
        self.signatures[token] = (key, part_number, length)
        self.signed_parts.append(part_number)
        return {"url": f"{self.origin}/_fixture/put/{token}", "method": "PUT", "headers": {}, "sizeBytes": length}

    async def write_part(self, key, number, length, chunks):
        path = self.root / key / str(number)
        incoming = path.with_suffix(".incoming")
        total = 0
        digest = hashlib.md5(usedforsecurity=False)
        with incoming.open("wb") as target:
            async for chunk in chunks:
                total += len(chunk)
                if total > length:
                    raise ValueError(f"Part {number} exceeded its signed length")
                digest.update(chunk)
                target.write(chunk)
        if total != length:
            raise ValueError(f"Part {number} received {total} bytes, expected {length}")
        incoming.replace(path)
        etag = f'"{digest.hexdigest()}"'
        self.parts[key][number] = etag
        return etag

    def complete_multipart(self, key, upload_id, parts):
        if upload_id != key or key not in self.parts:
            raise StorageError("OSS_MULTIPART_NOT_FOUND")
        receipts = self.parts[key]
        if parts != [{"partNumber": number, "eTag": receipts[number]} for number in sorted(receipts)]:
            raise StorageError("OSS_MULTIPART_INVALID")
        directory = self.root / key
        assembled = directory.with_suffix(".assembling")
        with assembled.open("wb") as target:
            for part in parts:
                path = directory / str(part["partNumber"])
                with path.open("rb") as source:
                    shutil.copyfileobj(source, target, length=1024 * 1024)
                path.unlink()
        directory.rmdir()
        assembled.replace(directory)
        del self.parts[key]

    @contextmanager
    def open(self, bucket, key, *, byte_range=None):
        if bucket != self.bucket:
            raise StorageError("OSS_BUCKET_MISMATCH")
        path = self.root / key
        self.reads.append((key, byte_range))
        with path.open("rb") as source:
            remaining = path.stat().st_size
            if byte_range is not None:
                start, end = (int(value) for value in byte_range.removeprefix("bytes=").split("-"))
                source.seek(start)
                remaining = end - start + 1

            def chunks():
                nonlocal remaining
                while remaining:
                    chunk = source.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise StorageError("OSS_STREAM_INTERRUPTED", retryable=True)
                    remaining -= len(chunk)
                    yield chunk

            yield chunks()

    def put(self, key, body, content_type, size):
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as target:
            shutil.copyfileobj(body, target, length=1024 * 1024)
        if path.stat().st_size != size:
            raise ValueError("Object length differs from its declared size")
