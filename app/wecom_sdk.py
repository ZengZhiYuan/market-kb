import base64
import binascii
import ctypes
import json
import os
from contextlib import contextmanager
from pathlib import Path

from Crypto.Cipher import PKCS1_v1_5
from Crypto.PublicKey import RSA
from Crypto.Random import get_random_bytes

from app.outbox import PermanentTaskError, RetryableTaskError


MAX_JSON = 16 * 1024 * 1024
SDK_TIMEOUT = 12
POINTER = ctypes.c_void_p
CHAR = ctypes.c_char_p
INT = ctypes.c_int
SDK_ABI = {
    "NewSdk": (POINTER, []), "DestroySdk": (None, [POINTER]), "Init": (INT, [POINTER, CHAR, CHAR]),
    "NewSlice": (POINTER, []), "FreeSlice": (None, [POINTER]), "GetContentFromSlice": (POINTER, [POINTER]), "GetSliceLen": (INT, [POINTER]),
    "GetChatData": (INT, [POINTER, ctypes.c_uint64, ctypes.c_uint, CHAR, CHAR, INT, POINTER]),
    "DecryptData": (INT, [CHAR, CHAR, POINTER]),
    "NewMediaData": (POINTER, []), "FreeMediaData": (None, [POINTER]), "GetMediaData": (INT, [POINTER, CHAR, CHAR, CHAR, CHAR, INT, POINTER]),
    "GetData": (POINTER, [POINTER]), "GetDataLen": (INT, [POINTER]), "GetOutIndexBuf": (POINTER, [POINTER]),
    "GetIndexLen": (INT, [POINTER]), "IsMediaDataFinish": (INT, [POINTER]),
}


def json_object(content):
    try:
        result = json.loads(content)
    except (ValueError, RecursionError):
        raise PermanentTaskError("WECOM_RESPONSE_INVALID") from None
    if not isinstance(result, dict):
        raise PermanentTaskError("WECOM_RESPONSE_INVALID")
    return result


def settings_for(scope):
    prefix, _, name = scope.credential_ref.partition(":")
    raw = os.environ.get(name) if prefix == "env" else None
    if not raw:
        raise PermanentTaskError("WECOM_CREDENTIAL_NOT_CONFIGURED")
    settings = json_object(raw)
    if settings.get("corp_id") != scope.tenant:
        raise PermanentTaskError("WECOM_CREDENTIAL_TENANT_MISMATCH")
    return settings


def configured_secret(settings, name):
    secret = settings.get(name)
    if (not isinstance(secret, str) or not secret.isascii() or not secret.isprintable() or not 0 < len(secret) <= 4096
            or any(character.isspace() for character in secret)):
        raise PermanentTaskError("WECOM_CREDENTIAL_SECRET_INVALID")
    return secret


def sdk_status(code, operation):
    if type(code) is int and code == 0:
        return
    if type(code) is int and 0 < code <= 999_999:
        reason = f"WECOM_SDK_{operation}_{code}"
        if code in {10001, 10003, 10008, 10009, 10011, 45009}:
            raise RetryableTaskError(reason)
        raise PermanentTaskError(reason)
    raise PermanentTaskError(f"WECOM_SDK_{operation}_STATUS_INVALID")


def bytes_from(pointer, length, maximum):
    if not 0 <= length <= maximum or (length and not pointer):
        raise PermanentTaskError("WECOM_SDK_BUFFER_INVALID")
    return ctypes.string_at(pointer, length) if length else b""


def rsa_key(settings, version):
    keyring = settings.get("private_key_files")
    path = keyring.get(str(version)) if isinstance(keyring, dict) and type(version) is int and version > 0 else None
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise PermanentTaskError("WECOM_SDK_KEY_VERSION_NOT_CONFIGURED")
    try:
        with Path(path).open("rb") as handle:
            pem = handle.read(32769)
        if len(pem) > 32768:
            raise ValueError("Key over limit")
        key = RSA.import_key(pem)
    except (OSError, ValueError, IndexError, TypeError):
        raise PermanentTaskError("WECOM_SDK_RSA_KEY_INVALID") from None
    if not key.has_private() or key.size_in_bits() != 2048:
        raise PermanentTaskError("WECOM_SDK_RSA_KEY_INVALID")
    return key


class WeComSDK:
    def __init__(self, loader=ctypes.CDLL):
        self.loader = loader

    @contextmanager
    def open(self, scope):
        settings = settings_for(scope)
        path = settings.get("archive_library")
        if not isinstance(path, str) or not Path(path).is_absolute() or not Path(path).is_file():
            raise PermanentTaskError("WECOM_SDK_LIBRARY_NOT_CONFIGURED")
        try:
            sdk = self.loader(path)
            for name, (restype, argtypes) in SDK_ABI.items():
                method = getattr(sdk, name)
                method.restype, method.argtypes = restype, argtypes
        except (OSError, AttributeError):
            raise PermanentTaskError("WECOM_SDK_ABI_UNAVAILABLE") from None
        pointer = sdk.NewSdk()
        if not pointer:
            raise RetryableTaskError("WECOM_SDK_ALLOCATION_FAILED")
        try:
            sdk_status(sdk.Init(pointer, configured_secret(settings, "corp_id").encode(), configured_secret(settings, "archive_secret").encode()), "INIT")
            yield ArchiveSession(sdk, pointer, settings)
        finally:
            sdk.DestroySdk(pointer)


class ArchiveSession:
    def __init__(self, sdk, pointer, settings):
        self.sdk = sdk
        self.pointer = pointer
        self.settings = settings
        self.keys = {}

    @contextmanager
    def slice(self):
        item = self.sdk.NewSlice()
        if not item:
            raise RetryableTaskError("WECOM_SDK_ALLOCATION_FAILED")
        try:
            yield item
        finally:
            self.sdk.FreeSlice(item)

    def slice_object(self, item):
        data = bytes_from(self.sdk.GetContentFromSlice(item), self.sdk.GetSliceLen(item), MAX_JSON)
        return json_object(data)

    def chat(self, sequence, limit):
        with self.slice() as item:
            code = self.sdk.GetChatData(self.pointer, sequence, limit, b"", b"", SDK_TIMEOUT, item)
            sdk_status(code, "CHAT")
            data = self.slice_object(item)
        sdk_status(data.get("errcode"), "CHAT")
        rows = data.get("chatdata")
        if not isinstance(rows, list) or len(rows) > limit:
            raise PermanentTaskError("WECOM_SDK_CHAT_PAGE_INVALID")
        return rows

    def decrypt(self, row):
        version = row.get("publickey_ver")
        if type(version) is not int or version <= 0:
            raise PermanentTaskError("WECOM_SDK_KEY_VERSION_INVALID")
        if version not in self.keys:
            self.keys[version] = rsa_key(self.settings, version)
        raw, encrypted = row.get("encrypt_random_key"), row.get("encrypt_chat_msg")
        if not isinstance(raw, str) or not isinstance(encrypted, str) or not encrypted.isascii() or not encrypted.isprintable():
            raise PermanentTaskError("WECOM_SDK_ENCRYPTED_MESSAGE_INVALID")
        try:
            ciphertext = base64.b64decode(raw, validate=True)
            sentinel = get_random_bytes(64)
            random_key = PKCS1_v1_5.new(self.keys[version]).decrypt(ciphertext, sentinel)
        except (ValueError, binascii.Error):
            raise PermanentTaskError("WECOM_SDK_RSA_DECRYPT_INVALID") from None
        if not random_key or random_key == sentinel or b"\0" in random_key:
            raise PermanentTaskError("WECOM_SDK_RSA_DECRYPT_INVALID")
        with self.slice() as item:
            sdk_status(self.sdk.DecryptData(random_key, encrypted.encode("ascii"), item), "DECRYPT")
            return self.slice_object(item)

    def media(self, file_id):
        cursor = b""
        seen = set()
        for _ in range(8192):
            data = self.sdk.NewMediaData()
            if not data:
                raise RetryableTaskError("WECOM_SDK_ALLOCATION_FAILED")
            try:
                sdk_status(self.sdk.GetMediaData(self.pointer, cursor, file_id.encode("ascii"), b"", b"", SDK_TIMEOUT, data), "MEDIA")
                block = bytes_from(self.sdk.GetData(data), self.sdk.GetDataLen(data), MAX_JSON)
                end = self.sdk.IsMediaDataFinish(data)
                cursor = bytes_from(self.sdk.GetOutIndexBuf(data), self.sdk.GetIndexLen(data), 4096)
            finally:
                self.sdk.FreeMediaData(data)
            if end not in {0, 1} or (not end and (not block or not cursor or b"\0" in cursor or cursor in seen)):
                raise PermanentTaskError("WECOM_SDK_MEDIA_CURSOR_INVALID")
            if block:
                yield block
            if end:
                return
            seen.add(cursor)
        raise PermanentTaskError("WECOM_SDK_MEDIA_SEGMENT_LIMIT")
