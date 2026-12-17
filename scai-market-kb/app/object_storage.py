import os
import re
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import BinaryIO, ContextManager, Iterator, Protocol
from urllib.parse import urlsplit
from uuid import UUID

import alibabacloud_oss_v2 as oss
from requests.exceptions import RequestException


def object_key(relative_key: str) -> str:
    prefix = os.environ.get("OSS_OBJECT_PREFIX", "")
    if not prefix:
        return relative_key
    directory = prefix.removesuffix("/")
    if not re.fullmatch(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*", directory) or any(
        part in {".", ".."} for part in directory.split("/")
    ):
        raise ValueError("OSS_OBJECT_PREFIX must be a relative object prefix, for example sc-market-kb/test/")
    return f"{directory}/{relative_key}"


def matches_upload_staging_key(key: str, upload_id: UUID) -> bool:
    original = f"staging/uploads/{upload_id}"
    # Existing sessions retain the exact key that was signed before enabling a prefix.
    return key in (object_key(original), original)


class StorageError(RuntimeError):
    def __init__(self, code: str, retryable: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class ObjectStore(Protocol):
    bucket: str

    def start_multipart(self, key: str, content_type: str) -> str: ...
    def sign_put(self, key: str, length: int, seconds: int, *, content_type: str | None = None,
                 upload_id: str | None = None, part_number: int | None = None) -> dict: ...
    def complete_multipart(self, key: str, upload_id: str, parts: list[dict]) -> None: ...
    def abort_multipart(self, bucket: str, key: str, upload_id: str) -> None: ...
    def open(self, bucket: str, key: str, *, byte_range: str | None = None) -> ContextManager[Iterator[bytes]]: ...
    def put(self, key: str, body: BinaryIO, content_type: str, size: int) -> None: ...
    def delete(self, bucket: str, key: str) -> None: ...


def configured_storage() -> ObjectStore | None:
    backend = os.environ.get("KB_STORAGE_BACKEND", "oss").strip().lower()
    if backend == "oss":
        return OSSStorage.from_env()
    if backend != "local":
        raise ValueError("KB_STORAGE_BACKEND must be oss or local")
    from app.local_storage import LocalStorage

    return LocalStorage.from_env()


@contextmanager
def storage_operation() -> Iterator[None]:
    try:
        yield
    except oss.exceptions.BaseError as error:
        cause = error
        while isinstance(cause, oss.exceptions.OperationError):
            cause = cause.unwrap()
        if isinstance(cause, oss.exceptions.ServiceError):
            if cause.code == "NoSuchUpload":
                raise StorageError("OSS_MULTIPART_NOT_FOUND") from None
            if cause.status_code == 404:
                raise StorageError("OSS_OBJECT_NOT_FOUND", retryable=True) from None
            if cause.code in {"InvalidPart", "InvalidPartOrder", "EntityTooSmall"}:
                raise StorageError("OSS_MULTIPART_INVALID") from None
            if cause.status_code in {401, 403}:
                raise StorageError("OSS_ACCESS_DENIED") from None
            raise StorageError("OSS_REQUEST_FAILED", retryable=cause.status_code >= 500 or cause.status_code == 429) from None
        raise StorageError("OSS_TRANSPORT_OR_SIGNATURE_ERROR", retryable=True) from None
    except RequestException:
        raise StorageError("OSS_STREAM_INTERRUPTED", retryable=True) from None


class OSSStorage:
    def __init__(self, client: oss.Client, bucket: str) -> None:
        self.client = client
        self.bucket = bucket

    @classmethod
    def from_env(cls) -> "OSSStorage | None":
        object_key("")  # Validate the namespace before accepting traffic, even if OSS is disabled.
        region, bucket, endpoint = (os.environ.get(key, "").strip() for key in ("OSS_REGION", "OSS_BUCKET", "OSS_ENDPOINT"))
        if not any((region, bucket, endpoint)):
            return None
        if not region or not bucket:
            raise RuntimeError("OSS_REGION and OSS_BUCKET must both be configured")
        if endpoint:
            parsed = urlsplit(endpoint)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
                raise RuntimeError("OSS_ENDPOINT must be an HTTPS service origin")
        config = oss.config.load_default()
        config.credentials_provider = oss.credentials.EnvironmentVariableCredentialsProvider()
        config.region = region
        config.endpoint = endpoint or None
        return cls(oss.Client(config), bucket)

    def start_multipart(self, key: str, content_type: str) -> str:
        if not key.startswith(object_key("staging/uploads/")):
            raise StorageError("OSS_WRITE_OUTSIDE_PREFIX")
        with storage_operation():
            return self.client.initiate_multipart_upload(oss.InitiateMultipartUploadRequest(
                bucket=self.bucket, key=key, content_type=content_type,
            )).upload_id

    def sign_put(self, key: str, length: int, seconds: int, *, content_type: str | None = None,
                 upload_id: str | None = None, part_number: int | None = None) -> dict:
        if upload_id is None:
            request = oss.PutObjectRequest(bucket=self.bucket, key=key, content_type=content_type, content_length=length)
        else:
            request = oss.UploadPartRequest(bucket=self.bucket, key=key, upload_id=upload_id,
                                            part_number=part_number, content_length=length)
        with storage_operation():
            signed = self.client.presign(request, expires=timedelta(seconds=seconds))
        # The SDK signs the OSS operation and key. The worker verifies the byte count.
        headers = {key: value for key, value in signed.signed_headers.items() if key.lower() not in {"content-length", "host"}}
        return {"url": signed.url, "method": "PUT", "headers": headers, "sizeBytes": length}

    def complete_multipart(self, key: str, upload_id: str, parts: list[dict]) -> None:
        manifest = oss.CompleteMultipartUpload(parts=[
            oss.UploadPart(part_number=part["partNumber"], etag=part["eTag"]) for part in parts
        ])
        with storage_operation():
            self.client.complete_multipart_upload(oss.CompleteMultipartUploadRequest(
                bucket=self.bucket, key=key, upload_id=upload_id, complete_multipart_upload=manifest,
            ))

    def abort_multipart(self, bucket: str, key: str, upload_id: str) -> None:
        self.require_bucket(bucket)
        with storage_operation():
            self.client.abort_multipart_upload(oss.AbortMultipartUploadRequest(bucket=bucket, key=key, upload_id=upload_id))

    def list_final_objects(self, cursor: str | None) -> tuple[list[tuple[str, datetime]], str | None]:
        prefix = object_key("final/")
        with storage_operation():
            result = self.client.list_objects_v2(oss.ListObjectsV2Request(
                bucket=self.bucket, prefix=prefix, max_keys=500, continuation_token=cursor,
            ))
        after = result.next_continuation_token
        contents = result.contents
        if (type(result.is_truncated) is not bool or (result.is_truncated and (not isinstance(after, str) or not after.strip()))
                or (contents is not None and (not isinstance(contents, list) or len(contents) > 500))):
            raise StorageError("OSS_LIST_PAGE_INVALID")
        objects = []
        for obj in contents or ():
            if (not isinstance(obj.key, str) or not obj.key.startswith(prefix) or not obj.key.isprintable()
                    or not isinstance(obj.last_modified, datetime) or obj.last_modified.utcoffset() is None):
                raise StorageError("OSS_LIST_OBJECT_INVALID")
            objects.append((obj.key, obj.last_modified))
        if len({key for key, _ in objects}) != len(objects):
            raise StorageError("OSS_LIST_OBJECT_DUPLICATED")
        return objects, after if result.is_truncated else None

    @contextmanager
    def open(self, bucket: str, key: str, *, byte_range: str | None = None) -> Iterator[Iterator[bytes]]:
        self.require_bucket(bucket)
        with storage_operation():
            obj = self.client.get_object(oss.GetObjectRequest(bucket=bucket, key=key, range_header=byte_range))
            with obj.body as stream:
                if byte_range is not None and (
                    obj.status_code != 206 or not (obj.content_range or "").startswith(f"bytes {byte_range[6:]}/")
                ):
                    raise StorageError("OSS_RANGE_MISMATCH")
                def chunks():
                    with storage_operation():
                        yield from stream.iter_bytes(chunk_size=1024 * 1024)

                yield chunks()

    def put(self, key: str, body: BinaryIO, content_type: str, size: int) -> None:
        if not key.startswith(object_key("final/")):
            raise StorageError("OSS_WRITE_OUTSIDE_PREFIX")
        with storage_operation():
            self.client.put_object(oss.PutObjectRequest(
                bucket=self.bucket, key=key, body=body, content_type=content_type, content_length=size,
            ))

    def require_bucket(self, bucket: str) -> None:
        if bucket != self.bucket:
            raise StorageError("OSS_BUCKET_MISMATCH")

    def delete(self, bucket: str, key: str) -> None:
        self.require_bucket(bucket)
        with storage_operation():
            self.client.delete_object(oss.DeleteObjectRequest(bucket=bucket, key=key))
