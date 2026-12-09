"""Upload naming, agent classification and version-scoped tag suggestions."""

import http.client
import json
import os
import re
from collections import Counter
from datetime import timedelta, timezone
from pathlib import PurePosixPath
from string import Formatter
from unicodedata import normalize
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.audit import append_audit
from app.item_access import ItemAccess
from app.module_access import effective_modules, require_module
from app.object_storage import OSSStorage, StorageError
from app.outbox import PermanentTaskError, RetryableTaskError
from app.upload_validation import InvalidUpload
from app.web_auth import AuthError


NO_TAG_PERMISSION = "您暂无此权限，请向管理员申请开通后添加"
NAME_FIELDS = {"原名", "空间", "日期", "上传人"}
SHANGHAI = timezone(timedelta(hours=8))


def validate_pattern(pattern):
    parts = list(Formatter().parse(pattern))
    if (
        not any(field for _, field, _, _ in parts)
        or any(
            (field is not None and field not in NAME_FIELDS) or spec or conversion
            for _, field, spec, conversion in parts
        )
        or not pattern.isprintable()
        or any(c in pattern for c in '/\\:<>|"?*')
    ):
        raise ValueError("命名规则包含无效字符或字段")


def upload_title(access, spec):
    (pattern,) = access.connection.execute("SELECT pattern FROM kb_naming_rule WHERE singleton").fetchone()
    (employee,) = access.connection.execute(
        "SELECT display_name FROM kb_user WHERE id=%s", (access.user_id,)
    ).fetchone()
    suffix = PurePosixPath(spec.title).suffix
    stem = spec.title.removesuffix(suffix) if suffix else spec.title
    title = (
        pattern.format_map(
            {
                "原名": stem,
                "空间": access.space_entry(spec.space_id)["name"],
                "日期": access.now.astimezone(SHANGHAI).date().isoformat(),
                "上传人": employee,
            }
        )
        + suffix
    )
    if not title.strip() or len(title) > 255 or not title.isprintable() or any(ch in title for ch in "/\\"):
        raise AuthError(
            400,
            "INVALID_ARGUMENT",
            "UPLOAD_GENERATED_NAME_INVALID",
            access.trace_id,
            public_message="生成的文件名无效或超过 255 字，请调整规则或保留原文件名。",
        )
    return title


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=48)
    reason: str = Field(min_length=1, max_length=240)

    @field_validator("name", "reason")
    @classmethod
    def printable(cls, value):
        if not value.isprintable():
            raise ValueError("标签或理由包含无效字符")
        return value


class Analysis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tags: list[Candidate] = Field(max_length=24)


def tag_key(name):
    return normalize("NFKC", name).strip().casefold()


def require_tag_creator(connection, user, trace):
    if "create_tag" not in effective_modules(connection, user):
        raise AuthError(
            403, "MODULE_FORBIDDEN", "MODULE_CREATE_TAG_FORBIDDEN", trace, public_message=NO_TAG_PERMISSION
        )


def local_analysis(text, names):
    folded = tag_key(text)
    existing = [Candidate(name=name, reason="正文包含该标签") for name in names if tag_key(name) in folded]
    # Explicit keywords and document headings provide explainable suggestions when the library is small.
    keywords = []
    for line in text.splitlines():
        match = re.match(r"\s*(?:关键词|关键字|标签|keywords)\s*[:：]\s*(.+)", line, re.I)
        if match:
            keywords.extend(re.split(r"[,，、；;\s]+", match[1]))
        heading = re.match(r"^#{1,3}\s+(.{2,24})$", line.strip())
        if heading:
            keywords.append(heading[1])
    if not keywords:
        phrases = re.findall(
            r"[\u4e00-\u9fff]{2,12}(?:管理|方案|流程|复盘|演出|服务|运营|疏散)|\b[A-Za-z][A-Za-z-]{3,32}\b", text
        )
        keywords = [value for value, _ in Counter(phrases).most_common(4)]
    seen = {tag_key(tag.name) for tag in existing}
    for word in keywords:
        key = tag_key(word)
        if key and key not in seen and len(word) <= 48 and word.isprintable():
            existing.append(Candidate(name=word, reason=f"正文中出现了「{word}」，建议用作检索标签。"))
            seen.add(key)
    return Analysis(tags=existing[:24])


def analyze(text, names):
    address = os.environ.get("KB_TAG_AGENT_URL")
    if not address:
        return local_analysis(text, names)
    url = urlsplit(address)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment:
        raise PermanentTaskError("TAG_AGENT_URL_INVALID")
    headers = {"Content-Type": "application/json"}
    if token := os.environ.get("KB_TAG_AGENT_TOKEN"):
        headers["Authorization"] = "Bearer " + token
    client = http.client.HTTPSConnection(url.hostname, url.port, timeout=60)
    try:
        client.request(
            "POST",
            (url.path or "/") + ("?" + url.query if url.query else ""),
            body=json.dumps({"text": text, "existingTags": names}, ensure_ascii=False).encode(),
            headers=headers,
        )
        response = client.getresponse()
        if response.status == 429 or response.status >= 500:
            raise RetryableTaskError("TAG_AGENT_UNAVAILABLE")
        if response.status != 200:
            raise PermanentTaskError("TAG_AGENT_REQUEST_REJECTED")
        body = response.read(65537)
        if len(body) > 65536:
            raise PermanentTaskError("TAG_AGENT_RESPONSE_TOO_LARGE")
        return Analysis.model_validate_json(body)
    except (OSError, http.client.HTTPException) as exc:
        raise RetryableTaskError("TAG_AGENT_CONNECTION_FAILED") from exc
    except ValidationError as exc:
        raise PermanentTaskError("TAG_AGENT_RESPONSE_INVALID") from exc
    finally:
        client.close()


def classify(connection, task, storage):
    from app.file_gateway import original
    from app.search_index import INDEXABLE_BLOBS, MAX_TEXT_CHARS, extract_blob

    version = UUID(task.payload["versionId"])
    user, space, item, supplied = connection.execute(
        """
        SELECT u.user_id,u.space_id,i.id,u.agent_tags FROM upload_session u
        JOIN kb_version v ON v.id=u.result_version_id JOIN kb_item i ON i.id=v.item_id
        WHERE u.id=%s AND v.id=%s AND u.auto_tag AND u.state='COMPLETED'
    """,
        (task.aggregate_id, version),
    ).fetchone()

    def check_access():
        access = ItemAccess(connection, None, user, task.trace_id)
        require_module(connection, user, "upload", task.trace_id)
        access.require_manual_write(item)

    try:
        check_access()
        if supplied is None:
            blob = original(connection, version)
            if blob is None or blob.mime not in INDEXABLE_BLOBS:
                raise PermanentTaskError("TAG_DOCUMENT_FORMAT_UNSUPPORTED")
            text = "\n".join(section.text for section in extract_blob(blob, storage))
            if not text.strip() or len(text) > MAX_TEXT_CHARS:
                raise PermanentTaskError("TAG_DOCUMENT_TEXT_UNAVAILABLE")
            names = [r[0] for r in connection.execute("SELECT name FROM kb_tag WHERE active ORDER BY name_key")]
            analysis = analyze(text, names)
        else:
            analysis = Analysis.model_validate(supplied)
        connection.execute("SELECT id FROM kb_item WHERE id=%s FOR NO KEY UPDATE", (item,))
        check_access()
    except AuthError as exc:
        raise PermanentTaskError(exc.reason) from exc
    except InvalidUpload as exc:
        raise PermanentTaskError(exc.code) from exc
    except StorageError as exc:
        raise (RetryableTaskError if exc.retryable else PermanentTaskError)(exc.code) from exc
    for candidate in analysis.tags:
        key = tag_key(candidate.name)
        row = connection.execute("SELECT id,active FROM kb_tag WHERE name_key=%s FOR SHARE", (key,)).fetchone()
        if row is None:
            connection.execute(
                """INSERT INTO kb_tag_suggestion(version_id,name,name_key,reason) VALUES (%s,%s,%s,%s)
                                  ON CONFLICT (version_id,name_key) DO NOTHING""",
                (version, candidate.name, key, candidate.reason),
            )
        elif row[1]:
            connection.execute(
                "INSERT INTO kb_version_tag VALUES (%s,%s) ON CONFLICT DO NOTHING", (version, row[0])
            )
    append_audit(
        connection,
        actor_kind="SYSTEM",
        actor_user_id=user,
        space_id=space,
        resource_id=item,
        version_id=version,
        action="UPLOAD_CLASSIFIED",
        result="SUCCESS",
        trace_id=task.trace_id,
        details={"candidates": len(analysis.tags)},
    )


def handle_classification(connection, task):
    classify(connection, task, OSSStorage.from_env())
