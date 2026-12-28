"""当前自建账号体系的组合回归入口。

每新增一个 Python 测试模块，必须同步登记到 MODULES；避免误跑依赖旧 0013 结构的旧库用例。
"""

import importlib
import unittest

MODULES = (
    "test_dws_login_diagnostics",
    "test_build_sources",
    "test_production_release",
    "test_space_admin",
    "test_kb_baseline",
    "test_space_naming_rules",
    "test_write_replay",
    "test_upload_recovery",
    "test_source_acl_snapshot",
    "test_access_lifecycle",
    "test_worker_registry",
    "test_storage_recovery",
    "test_local_storage",
    "test_search_period",
    "test_workbuddy_local_naming",
    "test_version_processing",
    "test_dws_archive_review",
    "test_item_policy_editor",
    "test_ingest_alert_flow",
    "test_mcp_capabilities",
    "test_agent_document_read",
    "test_agent_actions",
    "test_personal_tags",
)


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    for name in MODULES:
        try:
            module = importlib.import_module(f"tests.{name}")
        except ModuleNotFoundError:
            module = importlib.import_module(name)
        suite.addTests(loader.loadTestsFromModule(module))
    return suite
