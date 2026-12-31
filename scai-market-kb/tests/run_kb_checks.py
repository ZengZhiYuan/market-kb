"""组合回归检查入口：输出发现/通过/失败/错误/跳过和意外成功数。

默认要求关键数据库集成用例实际执行；未配置隔离测试库或关键用例被跳过时返回非零，
避免“全跳过”被当作发布通过。仅做无库静态验证时显式传 --static-only。
"""

from __future__ import annotations

import argparse
import sys
import unittest

from tests.kb_fixture import ADMIN_DATABASE_URL_ENV, database_available
from tests.test_kb_current_suite import MODULES


STATIC_MODULES = ("test_dws_login_diagnostics.DeviceDiagnosticTests", "test_build_sources", "test_production_release",
                  "test_space_naming_rules", "test_mcp_capabilities",
                  "test_agent_document_read", "test_agent_actions")


class CountingResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.unexpected_success_count = len(self.unexpectedSuccesses)

    def addSuccess(self, test):
        super().addSuccess(test)
        self.unexpected_success_count = len(self.unexpectedSuccesses)


def selected_modules(static_only: bool) -> tuple[str, ...]:
    if static_only:
        return STATIC_MODULES
    return MODULES


def load_suite(static_only: bool) -> unittest.TestSuite:
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for name in selected_modules(static_only):
        suite.addTests(loader.loadTestsFromName(f"tests.{name}"))
    return suite


def run_checks(static_only: bool = False) -> int:
    suite = load_suite(static_only)
    discovered = suite.countTestCases()
    runner = unittest.TextTestRunner(verbosity=2, resultclass=CountingResult)
    result = runner.run(suite)
    passed = result.testsRun - len(result.failures) - len(result.errors) - len(result.skipped)
    unexpected = len(result.unexpectedSuccesses)
    print(
        "kb_checks summary "
        f"discovered={discovered} run={result.testsRun} passed={passed} "
        f"failed={len(result.failures)} errors={len(result.errors)} skipped={len(result.skipped)} "
        f"unexpected_successes={unexpected} static_only={static_only} "
        f"database_configured={database_available()}"
    )
    for test, reason in result.skipped:
        print(f"kb_checks skipped {test.id()}: {reason}")
    if discovered == 0 or result.testsRun == 0:
        print("kb_checks failed: 未发现任何用例", file=sys.stderr)
        return 1
    if result.failures or result.errors or unexpected:
        return 1
    if static_only:
        return 0
    if result.skipped:
        print(
            f"kb_checks failed: 关键集成用例仍有 {len(result.skipped)} 条未执行；"
            f"请配置 {ADMIN_DATABASE_URL_ENV} 后重跑",
            file=sys.stderr,
        )
        return 1
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Run current-account knowledge-base test suite.")
    parser.add_argument(
        "--static-only", action="store_true",
        help="只运行不依赖数据库的用例；数据库集成用例记为未验收，不作为发布通过依据。",
    )
    args = parser.parse_args()
    raise SystemExit(run_checks(static_only=args.static_only))


if __name__ == "__main__":
    main()
