import unittest
from unittest.mock import Mock, patch

from app.dingtalk.employee import preflight
from tests.kb_fixture import KbTestApp, SKIP_REASON, database_available


class StartupTests(unittest.TestCase):
    def test_warning_or_strict_failure(self):
        with patch.object(preflight, "check_device", side_effect=preflight.DeviceConfigurationError("DWS unavailable")):
            for required in ("true", "false"):
                with patch.dict("os.environ", KB_DWS_REQUIRED=required):
                    if required == "true":
                        with self.assertRaises(preflight.DeviceConfigurationError):
                            preflight.startup_check(Mock())
                    else:
                        self.assertEqual(preflight.startup_check(Mock()), "DWS unavailable")

    def test_isolated_slot_and_incompatible_cli(self):
        import sys
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as root, patch.dict("os.environ", DWS_EXECUTABLE=sys.executable,
                                                       DWS_EMPLOYEE_STATE_DIR=root):
            with patch.object(preflight.subprocess, "run") as run:
                run.return_value = Mock(returncode=0, stdout=b"--device --no-browser")
                preflight.check_device()
                self.assertEqual(run.call_args.args[0][1:], ["auth", "login", "--help"])
                self.assertFalse(Path(run.call_args.kwargs["cwd"]).exists())
                run.return_value.stdout = b"unexpected client"
                with self.assertRaises(preflight.DeviceConfigurationError):
                    preflight.check_device()
                self.assertEqual(list((Path(root) / "employees").iterdir()), [])


@unittest.skipUnless(database_available(), SKIP_REASON)
class SpaceAdminTests(unittest.TestCase):
    def test_manage_space_and_members(self):
        with KbTestApp() as app:
            admin = app.admin_client()
            other, me = app.create_user(admin, "reader", "测试员工", modules=["browse", "personal"])
            base = "/api/v1/admin/spaces"
            spec = {"code": "new-park", "name": "新景区", "kind": "PARK"}
            self.assertEqual(other.idempotent("POST", base, spec).status, 403)
            self.assertEqual(admin.idempotent("POST", base, dict(spec, kind="PERSONAL")).status, 400)
            created = admin.idempotent("POST", base, spec, key="new")
            self.assertEqual(created.status, 200, created.body)
            self.assertEqual(created.data, admin.idempotent("POST", base, spec, key="new").data)
            self.assertEqual(admin.idempotent("POST", base, spec).status, 422)
            space = created.data["id"]
            path = f"{base}/{space}"
            self.assertEqual(admin.get("/api/v1/me").data["spaces"][0]["role"], "SPACE_ADMIN")
            self.assertEqual(other.get(path + "/members").status, 403)
            self.assertEqual(len(admin.get(path + "/members").data["items"]), 1)
            candidate, = admin.get(path + "/members?q=reader").data["items"]
            role = {"subjectType": "USER", "subjectId": me["userId"], "role": "VIEWER"}
            granted = admin.idempotent("PUT", path + "/roles", role, revision=candidate["revision"])
            self.assertEqual(granted.status, 200, granted.body)
            self.assertEqual(other.get("/api/v1/me").data["spaces"][0]["id"], space)
            rev = created.data["revision"]
            change = {"name": "更新名称", "active": False}
            self.assertEqual(other.idempotent("PATCH", path, change, revision=rev).status, 403)
            disabled = admin.idempotent("PATCH", path, change, revision=rev)
            self.assertEqual(disabled.status, 200, disabled.body)
            self.assertEqual(other.get("/api/v1/me").data["spaces"], [])
            self.assertEqual(admin.idempotent("PATCH", path, change, revision=rev).status, 409)
            app.set_space_roles(admin, me["userId"], {app.space_id("group-g"): "VIEWER"})
            enabled = admin.idempotent("PATCH", path, dict(change, active=True), revision=disabled.data["revision"])
            self.assertEqual(enabled.status, 200, enabled.body)
            self.assertIn("更新名称", [s["name"] for s in other.get("/api/v1/me").data["spaces"]])
            reader, = admin.get(path + "/members?q=reader").data["items"]
            removed = admin.idempotent("DELETE", path + "/roles/" + reader["bindingId"], revision=reader["revision"])
            self.assertEqual(removed.status, 200, removed.body)
            self.assertEqual([s["code"] for s in other.get("/api/v1/me").data["spaces"]], ["group-g"])
            personal = other.post("/api/v1/me/personal-space").data["id"]
            self.assertEqual(admin.idempotent("PATCH", base + "/" + personal, change, revision=1).status, 404)
            self.assertEqual(admin.get(base + "/" + personal + "/members").status, 404)
            self.assertEqual(app.query("SELECT count(*) FROM audit_event WHERE space_id=%s AND action='SPACE_UPDATE'",
                                       (space,))[0][0], 2)
