import io
import os
import re
import socket
import ssl
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.dingtalk.employee import network_check, preflight
from app.migrate import load_migrations, migration_tables
from deploy.k8s.render_release import FILES, SOURCE, render


class DwsNetworkTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))

    def test_default_does_not_probe_and_failure_stops_cli(self):
        with patch.object(preflight, "check_device"), patch.object(network_check, "check_network", return_value=False) as check:
            with patch("sys.argv", ["preflight"]):
                preflight.main()
                check.assert_not_called()
            with patch("sys.argv", ["preflight", "--network"]), self.assertRaises(SystemExit) as raised:
                preflight.main()
            self.assertEqual(raised.exception.code, 1)
            check.assert_called_once_with()

    def test_https_only_head_without_login_or_redirect(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(network_check, "HTTPSConnection") as connect:
            conn = connect.return_value
            conn.getresponse.return_value.__enter__.return_value.status = 302
            self.assertTrue(network_check.check_network())
            self.assertEqual([call.args[0] for call in connect.call_args_list], list(network_check.HOSTS))
            self.assertEqual(conn.request.call_count, 3)
            conn.request.assert_called_with("HEAD", "/", headers={"Connection": "close"})
            self.assertEqual(conn.close.call_count, 3)

    def test_proxy_bypass_and_tls_errors_are_sanitized(self):
        env = {"DWS_PROXY": "http://user:private@proxy.invalid:8080", "DWS_NO_PROXY": "login.dingtalk.com"}
        output = io.StringIO()
        with patch.dict(os.environ, env, clear=True), redirect_stdout(output), patch.object(
            network_check, "_probe", side_effect=[socket.gaierror(), ssl.SSLError("private"), TimeoutError()]
        ) as probe:
            self.assertFalse(network_check.check_network())
        self.assertEqual(probe.call_args_list[0].args[1], "")
        self.assertEqual(probe.call_args_list[1].args[1], env["DWS_PROXY"])
        for word in ("域名解析", "TLS", "超时"):
            self.assertIn(word, output.getvalue())
        self.assertNotIn("private", output.getvalue())
        self.assertNotIn("proxy.invalid", output.getvalue())

    def test_gateway_error_fails(self):
        with patch.object(network_check, "_probe", side_effect=[200, 502, 404]):
            self.assertFalse(network_check.check_network())


class ProductionReleaseTests(unittest.TestCase):
    def test_ledger_and_grants_match_the_shipped_migrations(self):
        migrations = load_migrations()
        self.assertEqual(len(migrations), 39)
        sql = (SOURCE / "03-runtime-grants.sql").read_text(encoding="utf-8")
        grants = sql.split("GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE")[1].split("TO kb_app;")[0]
        tables = re.findall(r"scai_market_kb\.(\w+)", grants)
        self.assertCountEqual(tables, migration_tables(migrations) - {"schema_migrations"})
        self.assertIn("GRANT SELECT ON TABLE scai_market_kb.schema_migrations TO kb_app;", sql)
        self.assertEqual(sql.count(f"<> {len(migrations)}"), 2)

    def test_release_uses_same_tag_and_shared_volume(self):
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "release"
            with redirect_stdout(io.StringIO()):
                render("prod.test-39", "432", output)
            self.assertEqual(set(FILES), {p.name for p in output.iterdir()})
            for name, count in FILES.items():
                data = (output / name).read_text(encoding="utf-8")
                self.assertNotIn("__KB_", data)
                if name.endswith(".yaml"):
                    self.assertEqual(data.count("/scai-ai/scai-market-kb:prod.test-39"), count)
                    if "kind: Job" in data:
                        self.assertIn("-432\n", data)
            pvc = (output / "00-employee-dws-pvc.yaml").read_text(encoding="utf-8")
            self.assertIn("name: scai-market-kb-employee-dws", pvc)
            self.assertIn("ReadWriteMany", pvc)
            services = (output / "scai-market-kb.yaml").read_text(encoding="utf-8")
            self.assertEqual(services.count("claimName: scai-market-kb-employee-dws"), 2)
            with self.assertRaises(FileExistsError):
                render("other", "433", output)
            with self.assertRaises(ValueError):
                render("bad\nimage: unexpected", "434", output)
