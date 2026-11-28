import hashlib
import re
from contextlib import contextmanager
from tempfile import TemporaryFile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from app.dingtalk import NoRedirect
from app.outbox import PermanentTaskError, RetryableTaskError
from app.source_contract import FileInfo
from app.upload_validation import FORMATS, matches_format
from app.uploads import MAX_SIZE


HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\.[a-z][a-z0-9-]+")
COOKIE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")
COOKIE_VALUE = re.compile(r'[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]{1,4096}')


def verified_file_info(stream, mime: str, locator: dict, prefix: str, *, expected_size=None, expected_md5=None) -> FileInfo:
    if mime not in FORMATS:
        raise PermanentTaskError(f"{prefix}_DOWNLOAD_FORMAT_UNVERIFIED")
    with TemporaryFile() as target:
        digest, size = hashlib.sha256(), 0
        upstream = hashlib.md5(usedforsecurity=False) if expected_md5 is not None else None
        while block := stream.read(1024 * 1024):
            size += len(block)
            if size > MAX_SIZE:
                raise PermanentTaskError(f"{prefix}_DOWNLOAD_TOO_LARGE")
            digest.update(block)
            if upstream is not None:
                upstream.update(block)
            target.write(block)
        if ((expected_size is not None and size != expected_size)
                or (upstream is not None and upstream.hexdigest() != expected_md5)):
            raise PermanentTaskError(f"{prefix}_FINGERPRINT_MISMATCH")
        target.seek(0)
        if not size or not matches_format(target, mime, size):
            raise PermanentTaskError(f"{prefix}_DOWNLOAD_FORMAT_INVALID")
    return FileInfo(size, digest.hexdigest(), mime, locator)


class RemoteMedia:
    def __init__(self, hosts: str, error_prefix: str, open_request=None):
        self.hosts = {host.strip().lower() for host in hosts.split(",") if host.strip()}
        self.error_prefix = error_prefix
        self.open_request = open_request or build_opener(NoRedirect()).open

    @contextmanager
    def download(self, url, *, cookie=None):
        if not self.hosts:
            raise PermanentTaskError(f"{self.error_prefix}_MEDIA_HOST_NOT_CONFIGURED")
        if any(not HOST.fullmatch(host) or len(host) > 253 for host in self.hosts):
            raise PermanentTaskError(f"{self.error_prefix}_MEDIA_HOST_CONFIG_INVALID")
        try:
            parts = urlsplit(url) if isinstance(url, str) and url.isascii() and url.isprintable() and not any(char.isspace() for char in url) else None
            verified = (parts is not None and parts.scheme == "https" and parts.netloc.lower() in self.hosts
                        and parts.path.startswith("/") and not parts.fragment and "\\" not in parts.path and len(url) <= 8192)
        except ValueError:
            verified = False
        if not verified:
            raise PermanentTaskError(f"{self.error_prefix}_MEDIA_URL_UNAPPROVED")
        headers = {"Accept-Encoding": "identity"}
        if cookie is not None:
            name, value = cookie
            if not isinstance(name, str) or not isinstance(value, str) or not COOKIE_NAME.fullmatch(name) or not COOKIE_VALUE.fullmatch(value):
                raise PermanentTaskError(f"{self.error_prefix}_MEDIA_COOKIE_INVALID")
            headers["Cookie"] = f"{name}={value}"
        try:
            with self.open_request(Request(url, headers=headers), timeout=30) as response:
                yield response
        except HTTPError as error:
            error.close()
            if error.code in {408, 429} or 500 <= error.code < 600:
                raise RetryableTaskError(f"{self.error_prefix}_MEDIA_HTTP_{error.code}") from None
            raise PermanentTaskError(f"{self.error_prefix}_MEDIA_HTTP_{error.code}") from None
        except (URLError, TimeoutError, ConnectionError):
            raise RetryableTaskError(f"{self.error_prefix}_MEDIA_NETWORK_ERROR") from None
