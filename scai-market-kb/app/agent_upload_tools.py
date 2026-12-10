"""MCP bindings for the upload service. File bytes travel directly to signed storage."""

import json
from uuid import UUID

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field

from app.uploads import CompleteRequest, PartsRequest, UploadSpec
from app.tag_routes import Decision


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Space(Arguments):
    space_id: UUID = Field(alias="spaceId")


class Start(Arguments):
    key: UUID
    spec: UploadSpec


class Session(Arguments):
    upload_id: UUID


class Sign(Session):
    body: PartsRequest


class Finish(Session):
    key: UUID
    body: CompleteRequest


class Confirm(Session):
    suggestion_id: UUID
    body: Decision


OPERATIONS = {
    "list_upload_tags": ("tags", Space, "查看目标空间的已有标签。解析用户提供的文档正文，优先复用这些标签。"),
    "get_upload_naming_rule": ("naming", Space, "读取目标空间模板与 fieldRules。按 agent 字段的 description 从原文件提取，缺少必填值询问上传人，选填可省略。将取值提交到 namingValues，并传 namingRevision。"),
    "start_knowledge_upload": (
        "begin",
        Start,
        "确认目标空间及文件后上传。传入真实字节的摘要和长度。默认规范化命名，要求保留原名时传 normalizeName=false。analysis.tags 提交基于正文的标签及理由。按签名匿名 PUT 原件。",
    ),
    "sign_upload_parts": ("parts", Sign, "签发分片地址，匿名 PUT 对应字节并记录 ETag。"),
    "finish_knowledge_upload": (
        "complete",
        Finish,
        "字节上传后提交分片回执，单个 PUT 提交空 parts。重试复用 key。",
    ),
    "get_upload_status": ("status", Session, "查看入库和打标状态，逐项向上传人展示新标签和建议理由。"),
    "decide_upload_tag": ("decide", Confirm, "只在上传人明确同意或拒绝某个新标签后提交本人决定。"),
}


def invoke(request, handlers, name, arguments):
    operation, schema, _ = OPERATIONS[name]
    params = dict(schema.model_validate(arguments))
    if "key" in params:
        headers = [(k, v) for k, v in request.scope["headers"] if k.lower() != b"idempotency-key"]
        headers.append((b"idempotency-key", str(params.pop("key")).encode("ascii")))
        request = Request({**request.scope, "headers": headers})
    return json.loads(handlers[operation](request=request, **params).body)
