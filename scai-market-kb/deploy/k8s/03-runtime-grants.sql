-- 02 迁移完成后，在 DMS 用 kb_migrate 连接 songcheng-new，完整执行本文件。
-- DBA 已按 README.md 第 1 节授予库连接和 Schema 权限。本文件仅授权项目表。
-- 适用版本 0001 至 0039。运行账号 kb_app 只读迁移记录，可读写下列 55 张业务表。
DO $kb_grant$
BEGIN
    IF current_database() <> 'songcheng-new' OR current_user <> 'kb_migrate' THEN
        RAISE EXCEPTION 'Unexpected database or migration user';
    END IF;
    IF NOT has_database_privilege('kb_app', current_database(), 'CONNECT')
       OR NOT has_schema_privilege('kb_app', 'scai_market_kb', 'USAGE')
       OR has_schema_privilege('kb_app', 'scai_market_kb', 'CREATE') THEN
        RAISE EXCEPTION 'Check kb_app database and schema privileges (README step 1)';
    END IF;
    IF (SELECT count(*) FROM scai_market_kb.schema_migrations) <> 39
       OR (SELECT max(version) FROM scai_market_kb.schema_migrations) <> 39 THEN
        RAISE EXCEPTION 'Expected migrations 0001 through 0039';
    END IF;
    IF has_table_privilege('kb_app', 'scai_market_kb.schema_migrations', 'INSERT, UPDATE, DELETE, TRUNCATE') THEN
        RAISE EXCEPTION 'kb_app must not have write access to the migration ledger';
    END IF;
    GRANT SELECT ON TABLE scai_market_kb.schema_migrations TO kb_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
        scai_market_kb.agent_action_approval,
        scai_market_kb.api_idempotency,
        scai_market_kb.audit_event,
        scai_market_kb.auth_attempt_bucket,
        scai_market_kb.auth_enrollment,
        scai_market_kb.auth_request,
        scai_market_kb.auth_session,
        scai_market_kb.dws_archive,
        scai_market_kb.dws_archive_output,
        scai_market_kb.dws_archive_selection,
        scai_market_kb.dws_employee_attempt,
        scai_market_kb.dws_employee_grant,
        scai_market_kb.ingest_alert,
        scai_market_kb.ingest_item,
        scai_market_kb.ingest_run,
        scai_market_kb.ingest_scope_check,
        scai_market_kb.kb_blob,
        scai_market_kb.kb_conversation,
        scai_market_kb.kb_item,
        scai_market_kb.kb_item_grant,
        scai_market_kb.kb_login_identity,
        scai_market_kb.kb_meeting,
        scai_market_kb.kb_message,
        scai_market_kb.kb_naming_rule,
        scai_market_kb.kb_permission_module,
        scai_market_kb.kb_permission_role_member,
        scai_market_kb.kb_permission_template,
        scai_market_kb.kb_permission_template_module,
        scai_market_kb.kb_preview,
        scai_market_kb.kb_search_chunk,
        scai_market_kb.kb_space,
        scai_market_kb.kb_space_role,
        scai_market_kb.kb_system_admin,
        scai_market_kb.kb_tag,
        scai_market_kb.kb_tag_category,
        scai_market_kb.kb_tag_suggestion,
        scai_market_kb.kb_transcript_segment,
        scai_market_kb.kb_user,
        scai_market_kb.kb_user_module,
        scai_market_kb.kb_user_module_policy,
        scai_market_kb.kb_version,
        scai_market_kb.kb_version_tag,
        scai_market_kb.org_membership,
        scai_market_kb.org_sync_state,
        scai_market_kb.org_unit,
        scai_market_kb.org_user,
        scai_market_kb.outbox_event,
        scai_market_kb.source_connection,
        scai_market_kb.source_object,
        scai_market_kb.source_scope,
        scai_market_kb.source_user_link,
        scai_market_kb.source_user_revocation,
        scai_market_kb.upload_session,
        scai_market_kb.wb_naming_connection,
        scai_market_kb.wb_naming_job
        TO kb_app;
END;
$kb_grant$;

-- 下列检查应返回 39、39、true、false、true、true、true。
WITH rights(privilege) AS (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('DELETE'))
SELECT count(*) AS applied, max(version) AS latest_version,
       has_table_privilege('kb_app', 'scai_market_kb.schema_migrations', 'SELECT') AS ledger_read,
       has_table_privilege('kb_app', 'scai_market_kb.schema_migrations', 'INSERT, UPDATE, DELETE, TRUNCATE') AS ledger_write,
       has_table_privilege('kb_app', 'scai_market_kb.kb_user', 'INSERT') AS user_insert,
       (SELECT bool_and(has_table_privilege('kb_app', 'scai_market_kb.ingest_scope_check', privilege)) FROM rights) AS scope_crud,
       (SELECT bool_and(has_table_privilege('kb_app', 'scai_market_kb.agent_action_approval', privilege)) FROM rights) AS approval_crud
FROM scai_market_kb.schema_migrations;
