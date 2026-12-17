import os
from pathlib import Path

from psycopg import Connection

from app.dingtalk.capture.chat import DwsChat
from app.dingtalk.capture.drive import DwsDrive
from app.dingtalk.capture.minutes import DwsMinutes
from app.dingtalk.capture.runtime import DwsRunner
from app.dingtalk.settings import setting
from app.feishu_capture import FeishuAPI, FeishuChat
from app.feishu_drive import FeishuDrive
from app.feishu_minutes import FeishuMinutes
from app.ingest import discover_page, fail_run, run_record
from app.ingest_archive import archive_item
from app.object_storage import configured_storage
from app.outbox import OutboxTask, PermanentTaskError
from app.remote_media import RemoteMedia
from app.source_contract import Artifact, CaptureScope, SourceAdapter
from app.tencent_meeting import TencentAPI, TencentMeeting
from app.wecom_chat import WeComChat
from app.wecom_drive import WeComDrive
from app.wecom_http import WeComAPI
from app.wecom_sdk import WeComSDK


class CollaborationAdapter:
    def __init__(self, chat: SourceAdapter, drive: SourceAdapter):
        self.chat = chat
        self.drive = drive

    def choose(self, scope: CaptureScope) -> SourceAdapter:
        if scope.selector.kind == "CONVERSATION":
            return self.chat
        if scope.selector.kind == "DOCUMENT_FOLDER":
            return self.drive
        raise PermanentTaskError("INGEST_COLLABORATION_SELECTOR_UNSUPPORTED")

    def discover(self, scope, start, end, checkpoint):
        return self.choose(scope).discover(scope, start, end, checkpoint)

    def refresh(self, scope, key, revision, kind, locator):
        return self.choose(scope).refresh(scope, key, revision, kind, locator)

    def read_file(self, scope: CaptureScope, artifact: Artifact):
        return self.choose(scope).read_file(scope, artifact)


def configured_adapters() -> dict[str, SourceAdapter]:
    feishu = FeishuAPI()
    wecom = WeComAPI()
    adapters = {
        "FEISHU": CollaborationAdapter(FeishuChat(feishu), FeishuDrive(feishu)),
        "FEISHU_MEETING": FeishuMinutes(feishu, RemoteMedia(os.environ.get("FEISHU_MEDIA_HOSTS", ""), "FEISHU")),
        "TENCENT_MEETING": TencentMeeting(TencentAPI(), RemoteMedia(os.environ.get("TENCENT_MEETING_MEDIA_HOSTS", ""), "TENCENT_MEETING")),
        "WECOM": CollaborationAdapter(WeComChat(WeComSDK(), wecom), WeComDrive(wecom, RemoteMedia(os.environ.get("WECOM_MEDIA_HOSTS", ""), "WECOM"))),
    }
    executable = setting("DWS_EXECUTABLE").strip()
    if executable:
        runner = DwsRunner(Path(executable))
        adapters["DINGTALK"] = CollaborationAdapter(DwsChat(runner), DwsDrive(runner))
        adapters["DINGTALK_MEETING"] = DwsMinutes(runner)
    return adapters


def handle_discovery(connection: Connection, task: OutboxTask) -> None:
    discover_page(connection, task, configured_adapters())


def handle_archive(connection: Connection, task: OutboxTask) -> None:
    archive_item(connection, task, configured_adapters(), configured_storage())


def handle_configuration(connection: Connection, task: OutboxTask) -> None:
    is_connection = task.event_type == "SOURCE_CONNECTION_CHANGED"
    active = connection.execute(
        """SELECT r.id FROM ingest_run r JOIN source_scope s ON s.id=r.scope_id
           JOIN source_connection c ON c.id=s.connection_id
           WHERE (CASE WHEN %s THEN c.id ELSE s.id END)=%s AND r.state IN ('QUEUED','RUNNING')
             AND (r.scope_revision<>s.revision OR r.connection_revision<>c.revision)
           FOR UPDATE OF r SKIP LOCKED""", (is_connection, task.aggregate_id),
    ).fetchall()
    for (identity,) in active:
        fail_run(connection, run_record(connection, identity), "INGEST_SCOPE_CHANGED", task.trace_id)
