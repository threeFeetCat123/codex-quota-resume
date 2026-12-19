"""Offline regression checks. Uses a synthetic server, never the real Codex executable."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import shutil
import uuid
import time
import unittest
from unittest.mock import patch

SRC = Path(__file__).resolve().with_name("runner.py")
spec = importlib.util.spec_from_file_location("test_subject", SRC)
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


def usage(a=0, b=0, **more):
    return dict(
        accountId="example",
        rateLimits={
            "limitId": "codex",
            "primary": {"usedPercent": a, "resetsAt": 1000, "windowDurationMins": 300},
            "secondary": {"usedPercent": b, "resetsAt": 500000, "windowDurationMins": 10080},
        },
        **more,
    )


def pro(percent, slot="primary", **more):
    w = usage(0, percent)["rateLimits"]["secondary"]
    return dict(accountId="example", rateLimitsByLimitId={"codex": {slot: w}}, **more)


def failed(code="usageLimitExceeded"):
    return dict(id="first", status="failed", error={"codexErrorInfo": code})


class Fake:
    def __init__(self, project, steps):
        self.steps = iter(steps)
        self.thread = {
            "id": "t1",
            "cwd": str(project),
            "modelProvider": "openai",
            "status": {"type": "idle"},
        }
        self.last = failed()
        self.snapshots = iter([])
        self.texts = []
        self.methods = []
        self.t = 500
        self.policy = {"type": "readOnly", "networkAccess": False}

    def rpc(self, method, **params):
        self.methods.append(method)
        if method == "account/read":
            return {"account": {"type": "chatgpt"}}
        if method == "account/rateLimits/read":
            item = next(self.snapshots, usage())
            if isinstance(item, Exception):
                raise item
            return item
        if method in ("thread/start", "thread/resume", "thread/read"):
            return dict(thread=self.thread, sandbox=self.policy, modelProvider="openai", model="m")
        if method == "thread/turns/list":
            return {"data": [self.last]}
        raise AssertionError(method)

    def run_turn(self, text):
        self.texts.append(text)
        item = next(self.steps)
        if isinstance(item, Exception):
            raise item
        return item, "done"

    def advance(self, _):
        self.t = max(self.t + 1, r.load().get("wake", 0))


class Cases(unittest.TestCase):
    def setUp(self):
        path = SRC.parent / ("check-" + uuid.uuid4().hex)
        path.mkdir(mode=0o777 if os.name == "nt" else 0o700)
        self.addCleanup(shutil.rmtree, path)
        scope = patch.multiple(
            r, STATE=path, JOB=path / "job.json", STOP=path / "stop", LOCK=path / "lock"
        )
        scope.start()
        self.addCleanup(scope.stop)
        root = path / "project"
        root.mkdir()
        s = root.stat()
        self.j = dict(
            id="id",
            project=str(root),
            directory=[s.st_dev, s.st_ino],
            write=False,
            prompt="initial",
            resumes=0,
            limit=3,
        )
        self.f = Fake(root, [failed(), {"id": "second", "status": "completed"}])

    def play(self):
        r.loop(self.f, self.j, lambda: self.f.t, self.f.advance)

    def test_two_windows(self):
        for a, b, want in [(0, 0, 0), (100, 1, 1060), (1, 100, 500060), (100, 100, 500060)]:
            with self.subTest(a=a, b=b):
                self.assertEqual(r.quota(usage(a, b), 500), want)

    def test_missing_reset_and_denied(self):
        data = usage(100)
        data["rateLimits"]["primary"]["resetsAt"] = None
        self.assertEqual(r.quota(data, 500), 800)
        self.assertEqual(r.quota(usage(ordinaryUsageAllowed=False), 500), 800)

    def test_malformed(self):
        for d in [{}, usage("unknown"), usage(-1), usage(101), usage(None), usage(float("nan"))]:
            with self.assertRaises(r.Halt):
                r.quota(d, 100)

    def test_spend_controls(self):
        for field, val in (
            ("spendControlReached", True),
            ("rateLimitReachedType", "workspace_member_credits_depleted"),
        ):
            d = usage()
            d["rateLimits"][field] = val
            with self.assertRaises(r.Halt):
                r.quota(d, 500)

    def test_5h_then_week(self):
        self.f.snapshots = iter([usage(), usage(100, 20), usage(5, 100), usage()])
        self.play()
        self.assertEqual(self.f.t, 500060)
        self.assertEqual(self.f.texts, ["initial", r.CONTINUE])
        self.assertEqual(self.f.methods.count("thread/start"), 1)
        self.assertEqual(r.load()["phase"], "finished")

    def test_start_blocked(self):
        self.f.snapshots = iter([usage(100, 100), usage()])
        self.f.steps = iter([{"status": "completed"}])
        self.play()
        self.assertEqual(self.f.texts, ["initial"])
        self.assertEqual(self.f.t, 500060)

    def test_ignore_other_failures(self):
        for code in (
            "unauthorized",
            "sandboxError",
            "rateLimitExceeded",
            "sessionBudgetExceeded",
            None,
        ):
            self.f = Fake(self.j["project"], [failed(code)])
            with self.assertRaises(r.Halt):
                self.play()
            self.assertEqual(len(self.f.texts), 1)

    def test_interrupt(self):
        self.f.steps = iter([{"status": "interrupted"}])
        self.play()
        self.assertEqual(r.load()["phase"], "stopped")
        self.assertEqual(r.load()["reason"], "interrupted")
        self.assertEqual(len(self.f.texts), 1)

    def test_week_only_either_slot(self):
        for slot in ("primary", "secondary"):
            self.assertEqual(r.quota(pro(100, slot), 500, "weekly"), 500060)
            self.assertEqual(r.quota(pro(72, slot), 500, "weekly"), 0)
        self.assertEqual(r.quota(usage(100, 1), 500, "weekly"), 0)
        self.assertEqual(r.quota(usage(100, 1, ordinaryUsageAllowed=False), 500, "weekly"), 800)

    def test_no_week_no_guess(self):
        only_short = usage()
        only_short["rateLimits"].pop("secondary")
        unknown = pro(70)
        unknown["rateLimitsByLimitId"]["codex"]["primary"]["windowDurationMins"] = None
        duplicate = usage()
        duplicate["rateLimits"]["primary"]["windowDurationMins"] = 10080
        for d in (only_short, unknown, duplicate):
            with self.assertRaises(r.Halt):
                r.quota(d, 500, "weekly")

    def test_quota_report_private(self):
        value = r.quota_display(pro(65), "weekly", 500)
        self.assertIn("Weekly quota 35% remaining", value)
        self.assertNotIn("example", value)
        self.assertNotIn("5-hour", value)

    def test_finished_even_if_last_message_mentions_limit(self):
        self.j["quota_mode"] = "weekly"
        self.f.snapshots = iter([pro(99), pro(100)])
        self.f.run_turn = lambda text: ({"status": "completed"}, "usageLimitExceeded")
        self.play()
        self.assertEqual(r.load()["reason"], "completed")
        self.assertEqual(self.f.methods.count("account/rateLimits/read"), 1)
        self.assertEqual(self.j["resumes"], 0)

    def test_unconfirmed_weekly_error_stops(self):
        self.j["quota_mode"] = "weekly"
        self.f.snapshots = iter([pro(20), pro(20), pro(20)])
        with self.assertRaisesRegex(r.Halt, "No supported quota window reached"):
            self.play()
        self.assertEqual(self.f.texts, ["initial"])

    def test_weekly_at_capacity_then_resumed_once(self):
        self.j["quota_mode"] = "weekly"
        self.f.snapshots = iter([pro(90), pro(100), pro(3)])
        self.play()
        self.assertEqual(self.f.t, 500060)
        self.assertEqual(self.f.texts, ["initial", r.CONTINUE])
        self.assertEqual(self.j["resumes"], 1)
        self.assertEqual(r.load()["phase"], "finished")

    def test_initial_wait_is_not_a_resume(self):
        self.j["quota_mode"] = "weekly"
        self.f.snapshots = iter([pro(100), pro(0)])
        self.f.steps = iter([{"status": "completed"}])
        self.play()
        self.assertEqual(self.f.texts, ["initial"])
        self.assertEqual(self.j["resumes"], 0)
        self.assertNotIn("failed_turn", self.j)

    def test_ambiguous_completion_not_a_limit(self):
        self.f.steps = iter([dict(failed(), status="completed")])
        with self.assertRaises(r.Halt):
            self.play()
        self.assertEqual(self.f.texts, ["initial"])

    def test_replaced_turn(self):
        self.f.snapshots = iter([usage(), usage(100), usage()])
        self.f.last = dict(failed(), id="manual")
        with self.assertRaises(r.Halt):
            self.play()
        self.assertEqual(len(self.f.texts), 1)

    def test_cancel_wait(self):
        self.f.advance = lambda _: r.STOP.write_text("id", "ascii")
        with self.assertRaises(r.Cancelled):
            self.play()
        self.assertEqual(len(self.f.texts), 1)

    def test_account_changed(self):
        self.f.snapshots = iter([usage(), dict(usage(), accountId="another")])
        with self.assertRaises(r.Halt):
            self.play()
        self.assertEqual(len(self.f.texts), 1)

    def test_read_outage_does_not_replay(self):
        self.f.snapshots = iter([usage(), r.ReadUnavailable(), usage(100, 100), usage()])
        self.play()
        self.assertEqual(self.f.texts, ["initial", r.CONTINUE])
        self.assertEqual(self.f.t, 500060)

    def test_persistent_read_failure_stops(self):
        self.f.snapshots = iter([r.ReadUnavailable()] * 7)
        with self.assertRaises(r.ReadUnavailable):
            self.play()
        self.assertFalse(self.f.texts)

    def test_no_silent_permission_or_model_change(self):
        self.j.update(model="other", thread="t1", failed_turn="first", blocked_windows=[300])
        with self.assertRaises(r.Halt):
            self.play()
        self.assertFalse(self.f.texts)

    def test_escalated_sandbox(self):
        self.f.policy = {"type": "dangerFullAccess", "networkAccess": True}
        with self.assertRaises(r.Halt):
            self.play()
        self.assertFalse(self.f.texts)

    def test_limit(self):
        self.f.snapshots = iter([usage(), usage(100), usage()])
        self.j["limit"] = 1
        self.f.steps = iter([failed(), failed()])
        with self.assertRaises(r.Halt):
            self.play()
        self.assertEqual(len(self.f.texts), 2)

    def test_cold_resume(self):
        self.j.update(model="m", thread="t1", failed_turn="first", blocked_windows=[300])
        self.f.steps = iter([{"status": "completed"}])
        self.play()
        self.assertIn("thread/resume", self.f.methods)
        self.assertNotIn("thread/start", self.f.methods)
        self.assertEqual(self.f.texts, [r.CONTINUE])

    def test_evicted_thread_reopened_after_wait(self):
        self.f.snapshots = iter([usage(), usage(100), usage()])
        original = self.f.rpc
        first_read = True

        def evicted(method, **kwargs):
            nonlocal first_read
            if method == "thread/read" and first_read:
                first_read = False
                return {"thread": dict(self.f.thread, status={"type": "notLoaded"})}
            return original(method, **kwargs)

        self.f.rpc = evicted
        self.play()
        self.assertEqual(self.f.methods.count("thread/resume"), 1)
        self.assertEqual(self.f.texts, ["initial", r.CONTINUE])

    def test_no_resume_when_no_window_was_exhausted(self):
        self.f.snapshots = iter([usage(), usage(99, 99), usage()])
        with self.assertRaisesRegex(r.Halt, "No supported quota window reached"):
            self.play()
        self.assertEqual(self.f.texts, ["initial"])

    def test_five_hour_only(self):
        limited = usage(100)
        limited["rateLimits"].pop("secondary")
        available = usage()
        available["rateLimits"].pop("secondary")
        self.f.snapshots = iter([available, limited, available])
        self.play()
        self.assertEqual(self.f.t, 1060)
        self.assertEqual(self.f.texts, ["initial", r.CONTINUE])

    def test_unrecognized_window_cannot_trigger(self):
        d = usage(100, 10)
        d["rateLimits"]["primary"]["windowDurationMins"] = 60
        self.assertEqual(r.quota(d, 500), 0)
        self.assertEqual(r.quota_state(d, 500), (0, []))
        d["rateLimits"].pop("secondary")
        for bad in (None, False, 300.0, "300", 60):
            d["rateLimits"]["primary"]["windowDurationMins"] = bad
            with self.assertRaises(r.Halt):
                r.quota(d, 500)

    def test_duplicate_windows_fail_closed(self):
        d = usage(100, 10)
        d["rateLimits"]["secondary"]["windowDurationMins"] = 300
        with self.assertRaises(r.Halt):
            r.quota(d, 500)

    def test_changed_window_cannot_confirm_refresh(self):
        self.f.snapshots = iter([usage(), usage(100), pro(5)])
        with self.assertRaisesRegex(r.Halt, "disappeared"):
            self.play()
        self.assertEqual(self.f.texts, ["initial"])

    def test_both_windows_displayed_in_either_slot(self):
        d = usage(80, 20)
        b = d["rateLimits"]
        b["primary"], b["secondary"] = b["secondary"], b["primary"]
        text = r.quota_display(d, "auto", 500)
        self.assertIn("5-hour quota 20% remaining", text)
        self.assertIn("Weekly quota 80% remaining", text)

    def test_trusted_cli_path(self):
        project = Path(self.j["project"])
        name = "codex.exe" if os.name == "nt" else "codex"
        (project / name).write_text("fixture")
        (project / name).chmod(0o700)
        with patch.dict(os.environ, PATH=os.pathsep.join([".", str(project), ""])):
            with self.assertRaises(r.Halt):
                r.executable(None, project)
            with self.assertRaises(r.Halt):
                r.executable(str(project / name), project)
            with self.assertRaises(r.Halt):
                r.executable(name, project)
        self.assertEqual(r.executable(sys.executable, project), Path(sys.executable).resolve())

    def test_state_writes_do_not_follow_hardlinks(self):
        other = r.STATE / "other"
        other.write_text("sentinel")
        os.link(other, r.STOP)
        with self.assertRaises(r.Halt):
            r.atomic_text(r.STOP, "unexpected")
        self.assertEqual(other.read_text(), "sentinel")

    def test_stdio(self):
        s = r.Server([sys.executable, "-I", "-S", "-B", __file__, "fake"], self.j)
        try:
            s.initialize()
            r.loop(s, self.j)
        finally:
            s.close()
        self.assertEqual(r.load()["result"], "ok")
        self.assertNotIn("prompt", r.load())

    def test_approval_and_lost_ack(self):
        self.j["thread"] = "t1"
        for mode in ("approval", "lost"):
            s = r.Server([sys.executable, "-I", "-S", "-B", __file__, mode], self.j)
            try:
                with self.assertRaises(r.Halt):
                    s.run_turn("initial")
                self.assertEqual(r.load()["phase"], "running" if mode == "approval" else "sending")
            finally:
                s.close()

    def test_detached_worker_and_one_job(self):
        # A throwaway copy points only at a fake Python process.
        folder = r.STATE / "tool"
        folder.mkdir()
        src = SRC.read_text(encoding="utf-8")
        target = '[job["codex"], "app-server", "--listen", "stdio://"]'
        self.assertEqual(src.count(target), 1)
        src = src.replace(
            target, repr([sys.executable, "-I", "-B", "-S", str(Path(__file__).resolve()), "fake"])
        )
        entry = folder / "runner.py"
        entry.write_text(src, encoding="utf-8")

        def run(*args):
            return subprocess.run(
                [sys.executable, "-I", "-S", "-B", "-X", "utf8", str(entry), *args],
                capture_output=True,
                timeout=15,
            )

        args = ["start", "--codex", sys.executable, "--project", self.j["project"], "testing"]
        result = run(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        state = folder / "data/job.json"
        for _ in range(120):
            if json.loads(r.retry_file(lambda: state.read_text("utf-8")))["phase"] == "finished":
                break
            time.sleep(0.1)
        self.assertEqual(json.loads(state.read_text("utf-8"))["phase"], "finished")
        self.assertNotEqual(run(*args).returncode, 0)
        self.assertEqual(run("clear").returncode, 0)
        self.assertFalse(state.exists())


def fake(mode):
    def emit(**data):
        print(json.dumps(data), flush=True)

    for line in sys.stdin:
        m = json.loads(line)
        op = m["method"]
        if "id" not in m:
            continue
        result = {}
        if op == "account/read":
            result = {"account": {"type": "chatgpt"}}
        elif op == "account/rateLimits/read":
            result = usage()
        elif op == "thread/start":
            result = Fake(Path.cwd(), []).rpc(op)
        elif op == "turn/start":
            if mode == "lost":
                return
            turn = {"id": "x", "status": "inProgress"}
            emit(method="turn/started", params={"threadId": "t1", "turn": turn})
            emit(id=m["id"], result={"turn": turn})
            if mode == "approval":
                emit(id=100, method="item/commandExecution/requestApproval", params={})
                continue
            emit(
                method="item/completed",
                params={
                    "threadId": "t1",
                    "turnId": "x",
                    "item": {"type": "agentMessage", "text": "ok"},
                },
            )
            emit(
                method="turn/completed",
                params={"threadId": "t1", "turn": {"id": "x", "status": "completed"}},
            )
            continue
        emit(id=m["id"], result=result)


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] in {"fake", "approval", "lost"}:
        fake(sys.argv[1])
    else:
        unittest.main()
