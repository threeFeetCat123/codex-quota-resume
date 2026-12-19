"""Exercise installation against a fake home. Never use the user's home, CLI or account."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import time
import unittest
from unittest.mock import patch
import uuid

SRC = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("quota_manage", SRC / "manage.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class Management(unittest.TestCase):
    def response(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = m.cli([*args, "--json"])
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        obj = json.loads(out.getvalue())
        self.assertEqual(obj["schema_version"], 1)
        self.assertEqual(code, obj["exit_code"])
        return obj

    def test_json_plan_and_agent_flow(self):
        if os.name == "posix" and os.geteuid() == 0:
            self.skipTest("The installer rejects root")
        initial = self.response("status")
        self.assertEqual(initial["state"], "OFF")
        plan = self.response("install", "--dry-run")
        self.assertEqual(plan["state"], "PLAN")
        self.assertTrue(plan["would_change"])
        self.assertFalse(self.file.exists() or self.base.exists())
        created = self.response("install")
        self.assertEqual(created["state"], "NEEDS_TRUST")
        self.assertEqual(created["hook_command"], plan["hook_command"])
        self.assertFalse(self.response("install")["changed"])
        self.assertFalse(self.response("install", "--dry-run")["would_change"])
        self.assertEqual(self.response("status")["next"], "user_review_hooks")
        self.state = "trusted"
        ready = self.response("status")
        self.assertEqual(ready["state"], "READY")
        self.assertEqual(
            ready["windows"], [{"minutes": 10080, "used_percent": 23, "resets_at": None}]
        )
        self.assertTrue(ready["quota_available"])
        self.assertIsNone(ready["recheck_at"])
        self.assertNotIn("account", ready)
        self.assertNotIn("key", ready)
        self.assertEqual(self.response("uninstall")["state"], "REMOVED")
        self.assertEqual(self.response("uninstall")["state"], "OFF")

    def test_json_usage(self):
        self.assertEqual(self.response("cancel", "bad")["exit_code"], 2)

    def test_json_demo(self):
        demo = self.response("demo")
        self.assertEqual(demo["simulated_at"], "09:00")
        self.assertEqual(demo["resets"], {"5h": "12:00", "weekly": "17:00"})
        self.assertEqual(
            [x["blocked_minutes"] for x in demo["scenarios"]],
            [[300], [10080], [300, 10080], [], []],
        )
        self.assertEqual(
            [x["recheck"] for x in demo["scenarios"]], ["12:01", "17:01", "17:01", None, None]
        )

    def test_ready_during_quota_wait(self):
        if os.name == "posix" and os.geteuid() == 0:
            self.skipTest("The installer rejects root")
        self.state = "trusted"
        self.assertEqual(self.response("install")["state"], "INSTALLED")
        reset = int(time.time()) + 3600
        self.primary = {"windowDurationMins": 300, "usedPercent": 100, "resetsAt": reset}
        status = self.response("status")
        self.assertEqual(status["state"], "READY")
        self.assertFalse(status["quota_available"])
        self.assertEqual(
            status["windows"], [{"minutes": 300, "used_percent": 100, "resets_at": reset}]
        )
        self.assertEqual(status["recheck_at"], reset + 60)

    def setUp(self):
        self.home = SRC / ("check-" + uuid.uuid4().hex)
        self.home.mkdir(mode=0o700 if os.name == "posix" else 0o777)
        self.addCleanup(shutil.rmtree, self.home)
        if os.name == "posix":
            old = os.umask(0o077)
            self.addCleanup(os.umask, old)
        self.location = self.home / ".codex"
        self.location.mkdir()
        self.file = self.location / "hooks.json"
        self.base = self.home / ".codex-quota-resume"
        self.state = "untrusted"
        self.account = "test"
        self.primary = {"usedPercent": 23, "windowDurationMins": 10080}
        self.srv = object()
        self.initial = {
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo keep"}]}]}
        }
        load = m.load_installed

        def subject():
            a = load()
            a.connection = lambda cfg: contextlib.nullcontext(self.srv)
            a.live = a.connection
            a.shared = lambda cfg: True
            a.trust = lambda srv: self.state
            a.r.read_account = lambda srv: (
                self.account,
                {"rateLimits": {"primary": self.primary}},
            )
            return a

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(
            patch.multiple(
                m, HOME=self.home, BASE=self.base, CODEX_HOME=self.location, load_installed=subject
            )
        )
        stack.enter_context(patch.object(m, "get_cli", return_value=Path(sys.executable)))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def test_lifecycle(self):
        self.file.write_text(json.dumps(self.initial), encoding="utf-8")
        m.install("auto", None)
        a = m.load_installed()
        cfg = a.read(a.SETTINGS)
        self.assertEqual(cfg["quota_mode"], "auto")
        self.assertEqual(m.status(a, cfg), 1)
        self.state = "trusted"
        self.assertEqual(m.status(a, cfg), 0)
        m.install("auto", None)
        self.assertEqual(cfg, a.read(a.SETTINGS))
        self.assertEqual(len(a.read(self.file)["hooks"]["PostModelRequest"]), 1)
        self.account = "other"
        with self.assertRaises(RuntimeError):
            m.status(a, cfg)
        m.uninstall(a, cfg)
        self.assertEqual(a.read(self.file), self.initial)
        self.assertFalse(self.base.exists())

    def test_new_file_removed(self):
        m.install("weekly", None)
        a = m.load_installed()
        cfg = a.read(a.SETTINGS)
        self.assertEqual(cfg["quota_mode"], "weekly")
        m.uninstall(a, cfg)
        self.assertFalse(self.file.exists())

    def test_preserves_later_addition(self):
        m.install("auto", None)
        a = m.load_installed()
        obj = a.read(self.file)
        obj["hooks"].update(self.initial["hooks"])
        a.write(self.file, obj)
        m.uninstall(a, a.read(a.SETTINGS))
        self.assertEqual(a.read(self.file), self.initial)

    def test_unknown_folder(self):
        self.base.mkdir()
        sentinel = self.base / "sentinel"
        sentinel.write_bytes(b"keep")
        with self.assertRaises(RuntimeError):
            m.install("auto", None)
        self.assertEqual(sentinel.read_bytes(), b"keep")
        self.assertFalse(self.file.exists())

    def test_invalid_settings_rolled_back(self):
        for before in (b"{", b'{"hooks":{},"hooks":{}}', b'{"hooks":{"PostModelRequest":{}}}'):
            self.file.write_bytes(before)
            with self.assertRaises((RuntimeError, ValueError)):
                m.install("auto", None)
            self.assertEqual(self.file.read_bytes(), before)
            self.assertFalse(self.base.exists())

    def test_disabled_discovery_rolled_back(self):
        self.state = "disabled"
        before = b'{"hooks":{}}\n'
        self.file.write_bytes(before)
        with self.assertRaises(RuntimeError):
            m.install("auto", None)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertFalse(self.base.exists())

    def test_external_edit_during_install(self):
        self.file.write_bytes(b'{"hooks":{}}')
        with self.assertRaises(RuntimeError):
            m.replace_hook(self.file, b"{}", b'{"changed":true}')
        self.assertEqual(self.file.read_bytes(), b'{"hooks":{}}')

    def test_custom_hook_conflict(self):
        before = b'{"hooks":{"PostModelRequest":[{"hooks":[{"command":"python auto_resume.py event"}]}]}}'
        self.file.write_bytes(before)
        with self.assertRaises(RuntimeError):
            m.install("auto", None)
        self.assertEqual(self.file.read_bytes(), before)

    def test_changed_script(self):
        m.install("auto", None)
        s = self.base / "auto_resume.py"
        s.write_bytes(b"raise AssertionError()")
        with self.assertRaises(RuntimeError):
            m.load_installed()

    def test_reject_hardlinked_config(self):
        src = self.home / "existing"
        src.write_bytes(b"{}")
        os.link(src, self.file)
        with self.assertRaises(RuntimeError):
            m.install("auto", None)
        self.assertEqual(src.read_bytes(), b"{}")

    @unittest.skipUnless(os.name == "posix", "POSIX ownership and mode")
    def test_group_writable_directory(self):
        self.location.chmod(0o775)
        with self.assertRaises(RuntimeError):
            m.inspect_path(self.location, True)
        self.assertEqual(stat.S_IMODE(self.location.stat().st_mode), 0o775)


if __name__ == "__main__":
    unittest.main()
