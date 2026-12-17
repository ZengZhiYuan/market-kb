import logging
from dataclasses import replace
from uuid import uuid4

import psycopg
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.database import connect_database
from app.agent_actions import register_agent_actions
from app.catalog import register_catalog
from app.catalog_mutations import register_catalog_mutations
from app.config import require_database_url
from app.dingtalk import DingTalkClient
from app.dingtalk.employee.auth import register_employee_auth
from app.dingtalk.employee.routes import register_employee_content
from app.dingtalk.login import configured_scan_client, register_dingtalk_login, scan_admin_ready
from app.dingtalk.settings import validate_settings
from app.file_gateway import register_file_gateway
from app.ingest_routes import register_ingest
from app.item_lifecycle import register_item_lifecycle
from app.local_accounts import register_local_accounts
from app.local_auth import register_local_auth, scan_only
from app.local_storage import LocalStorage
from app.local_source_links import register_local_source_links
from app.local_spaces import register_local_spaces
from app.mcp_api import register_mcp
from app.migrate import MigrationError, load_migrations, verify_schema
from app.module_permissions import register_module_permissions
from app.naming_extraction import register_naming_extraction
from app.workbuddy_local_naming import register_local_naming
from app.workbuddy_local_client import LocalAssistant
from app.object_storage import configured_storage, ObjectStore
from app.policy_routes import register_policy_routes
from app.publications import register_publications
from app.public_paths import public_prefix
from app.search import register_search
from app.source_acl import register_source_acl
from app.source_scopes import register_source_scopes
from app.space_access import register_space_access
from app.uploads import register_uploads
from app.naming_rules import register_naming_rules
from app.tag_routes import register_tag_settings
from app.web_auth import register_web_auth
from app.web_routes import register_web
from app.workbuddy_auth import CodexConfig, WorkBuddyConfig, register_workbuddy_auth

LOGGER = logging.getLogger("uvicorn.error")


def create_app(
    *,
    database_url: str | None = None,
    dingtalk: DingTalkClient | None = None,
    dingtalk_login: DingTalkClient | None = None,
    storage: ObjectStore | None = None,
    workbuddy: WorkBuddyConfig | None = None,
    codex: CodexConfig | None = None,
    local_assistant: LocalAssistant | None = None,
) -> FastAPI:
    validate_settings()
    prefix = public_prefix()
    if database_url is None:
        database_url = require_database_url()
    migrations = load_migrations()
    app = FastAPI(title="宋城企业知识库", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.public_prefix = prefix
    app.state.agent_upload_operations = {}
    objects = storage if storage is not None else configured_storage()
    if isinstance(objects, LocalStorage):
        objects.register(app)
    scan_client = None
    if dingtalk is None:
        register_local_auth(app, database_url)
        register_local_accounts(app, database_url)
        register_employee_auth(app, database_url)
        register_employee_content(app, database_url)
        scan_client = dingtalk_login if dingtalk_login is not None else configured_scan_client()
        register_dingtalk_login(app, database_url, scan_client)
        register_local_source_links(app, database_url)
        register_local_spaces(app, database_url)
        register_module_permissions(app, database_url)
        register_tag_settings(app, database_url)
        register_naming_rules(app, database_url)
        register_naming_extraction(app, database_url, objects)
        register_local_naming(app, database_url, objects, local_assistant or LocalAssistant.configured(app.state.local_public_origin, prefix))
    else:
        # An explicitly injected adapter exercises the legacy 0013 fixtures.
        migrations = migrations[:13]
        register_web_auth(app, database_url, dingtalk)
        register_space_access(app, database_url, dingtalk)
    register_source_scopes(app, database_url, dingtalk)
    register_ingest(app, database_url, dingtalk)
    connector = workbuddy if workbuddy is not None else WorkBuddyConfig.from_env()
    if connector is not None:
        connector = replace(connector, mount_path=prefix)
    register_workbuddy_auth(app, database_url, dingtalk, connector)
    register_mcp(app, database_url, dingtalk, connector, storage=objects)
    if dingtalk is None and connector is not None:
        register_uploads(app, database_url, None, objects, agent=connector)
    if dingtalk is None:
        codex_connector = codex if codex is not None else CodexConfig.from_env()
        if codex_connector is not None:
            if prefix:
                raise ValueError("Codex OAuth discovery requires root well-known routes; use a dedicated origin for Codex")
            register_workbuddy_auth(app, database_url, None, codex_connector)
            register_mcp(app, database_url, None, codex_connector, storage=objects)
            register_uploads(app, database_url, None, objects, agent=codex_connector)
    register_policy_routes(app, database_url, dingtalk)
    register_source_acl(app, database_url, dingtalk)
    register_catalog(app, database_url, dingtalk)
    register_catalog_mutations(app, database_url, dingtalk)
    register_agent_actions(app, database_url, dingtalk)
    register_uploads(app, database_url, dingtalk, objects)
    register_item_lifecycle(app, database_url, dingtalk)
    register_publications(app, database_url, dingtalk)
    register_file_gateway(app, database_url, dingtalk, objects)
    register_search(app, database_url, dingtalk)
    register_web(app, local_identity=dingtalk is None)

    @app.get("/healthz")
    def health() -> JSONResponse:
        trace_id = uuid4().hex
        try:
            with connect_database(database_url, connect_timeout=3, options="-c statement_timeout=3000") as connection:
                verify_schema(connection, migrations)
                if scan_client is not None and scan_only() and not scan_admin_ready(connection, scan_client.config.corp_id):
                    LOGGER.error("health_dingtalk_admin_not_ready trace_id=%s", trace_id)
                    return JSONResponse(status_code=503, content={
                        "status": "unavailable", "code": "DINGTALK_ADMIN_NOT_READY", "traceId": trace_id,
                    })
        except MigrationError as error:
            LOGGER.error("health_schema_not_ready trace_id=%s reason=%s", trace_id, error)
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "code": "DATABASE_SCHEMA_NOT_READY", "traceId": trace_id},
            )
        except psycopg.Error as error:
            LOGGER.error(
                "health_database_unavailable trace_id=%s error=%s sqlstate=%s",
                trace_id,
                type(error).__name__,
                error.sqlstate,
            )
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "code": "DATABASE_UNAVAILABLE", "traceId": trace_id},
            )
        return JSONResponse(
            status_code=200,
            content={"status": "ok", "database": "ready", "schemaVersion": migrations[-1].version},
        )

    if not prefix:
        return app
    gateway_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    gateway_app.mount(prefix, app)
    return gateway_app
