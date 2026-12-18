import io
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from deploy import install_dws
from deploy.build import apt


ROOT = Path(__file__).resolve().parents[1]


class BuildSourcesTests(unittest.TestCase):
    def test_debian_security_and_main_are_independent(self):
        original = ("URIs: http://deb.debian.org/debian\nSuites: trixie trixie-updates\n"
                    "URIs: http://deb.debian.org/debian-security\nSuites: trixie-security\n")
        self.assertEqual(apt.sources(original, "", ""), original)
        main = apt.sources(original, "https://mirror.test/os/", "")
        self.assertIn("URIs: https://mirror.test/os\n", main)
        self.assertIn("http://deb.debian.org/debian-security", main)
        both = apt.sources(original, "https://mirror.test/main", "https://mirror.test/security")
        self.assertNotIn("deb.debian.org", both)
        self.assertIn("https://mirror.test/security\n", both)
        with self.assertRaises(ValueError):
            apt.sources(original, "https://mirror.test/path\nTrusted: yes", "")

    def test_debian_gateway_retry_but_not_signature_errors(self):
        with patch.object(apt.time, "sleep") as delay, redirect_stdout(io.StringIO()):
            with self.assertRaises(subprocess.CalledProcessError):
                apt.fetch([sys.executable, "-c", "print('  502 Bad Gateway'); exit(1)"], 2)
            self.assertEqual(delay.call_count, 2)
            delay.reset_mock()
            with self.assertRaises(subprocess.CalledProcessError):
                apt.fetch([sys.executable, "-c", "print('E: Repository not signed'); exit(1)"], 3)
            delay.assert_not_called()

    def test_dws_retry_truncates_partial_file_and_preserves_version(self):
        short = io.BytesIO(b"partial")
        short.headers = {"Content-Length": "100"}
        complete = io.BytesIO(b"ok")
        complete.headers = {"Content-Length": "2"}
        with tempfile.TemporaryDirectory() as tmp, patch.object(install_dws, "urlopen",
                side_effect=[URLError("timeout"), short, complete]) as request, \
                patch.object(install_dws.time, "sleep") as wait, redirect_stdout(io.StringIO()):
            archive = Path(tmp) / "test"
            install_dws.download("test", archive, "https://mirror.test/releases/", 2, 17)
            self.assertEqual(archive.read_bytes(), b"ok")
            request.assert_called_with(f"https://mirror.test/releases/v{install_dws.VERSION}/test", timeout=17)
            self.assertEqual(wait.call_count, 2)

    def test_dws_permanent_errors_and_offline_hash_mismatch_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(install_dws, "urlopen") as request:
            directory = Path(tmp)
            archive = directory / "test"
            request.side_effect = HTTPError("https://mirror.test", 404, "missing", {}, None)
            with self.assertRaises(HTTPError):
                install_dws.download("test", archive, "", 4, 20)
            request.assert_called_once()
            request.reset_mock()
            archive.write_bytes(b"corrupt")
            with patch.object(install_dws.platform, "system", return_value="Linux"), \
                    patch.object(install_dws.platform, "machine", return_value="amd64"), \
                    self.assertRaisesRegex(SystemExit, "SHA-256"):
                install_dws.install(directory, archive)
            request.assert_not_called()
            self.assertFalse((directory / "dws").exists())

    def test_editable_mirror_defaults_in_both_pipelines(self):
        expected = {
            "KB_DEBIAN_MIRROR": "https://mirrors.tuna.tsinghua.edu.cn/debian",
            "KB_DEBIAN_SECURITY_MIRROR": "https://mirrors.tuna.tsinghua.edu.cn/debian-security",
            "KB_PYPI_INDEX": "https://pypi.tuna.tsinghua.edu.cn/simple",
            "KB_DEPENDENCY_INDEX": "",
        }
        for name in ("Jenkinsfile", "Jenkinsfile.test"):
            with self.subTest(pipeline=name):
                script = (ROOT / name).read_text(encoding="utf-8")
                defaults = dict(re.findall(r"string\(name: '(KB_\w+)', defaultValue: '([^']*)'", script))
                self.assertEqual({key: defaults[key] for key in expected}, expected)

    def test_pipeline_parameters_match_and_lock_export_stays_pinned(self):
        params = []
        for name in ("Jenkinsfile", "Jenkinsfile.test"):
            script = (ROOT / name).read_text(encoding="utf-8")
            params.append(re.findall(r"string\(name: '(KB_\w+)'", script))
            self.assertIn("bash deploy/build/jenkins.sh image", script)
        self.assertEqual(params[0], params[1])
        self.assertIn("KB_PYPI_INDEX", params[0])
        sync = (ROOT / "deploy/build/sync.sh").read_text(encoding="utf-8")
        self.assertIn("uv export --locked --offline", sync)
        self.assertIn("--require-hashes", sync)
        self.assertIn("uv sync --locked", sync)
