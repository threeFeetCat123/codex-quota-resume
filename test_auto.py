"""Offline tests for default registration. Never touch the user's account, hooks or running daemon."""

import contextlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
import uuid

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("test_auto_subject", HERE / "auto_resume.py")
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)
T, X, Y = [str(uuid.uuid4()) for _ in range(3)]


def event(**fields):
    return dict(
        {
            "hook_event_name": "PostModelRequest",
            "kind": "sampling",
            "status": "failed",
            "thread_id": T,
            "session_id": T,
            "turn_id": X,
            "error": "ignored",
        },
        **fields,
    )


def snapshot(percent):
    return {
        "rateLimitsByLimitId": {
            "codex": {
                "primary": {
                    "windowDurationMins": 10080,
                    "usedPercent": percent,
                    "resetsAt": 750000,
                },
                "secondary": None,
            }
        }
    }


def dual(short, week, reset=205000):
    quota = snapshot(week)
    bucket = quota["rateLimitsByLimitId"]["codex"]
    bucket["secondary"] = {"windowDurationMins": 300, "usedPercent": short, "resetsAt": reset}
    return quota


class Fixture:
    def __init__(self, wd):
        self.t = dict(
            id=T,
            sessionId=T,
            source="vscode",
            threadSource=None,
            modelProvider="openai",
            model="local",
            status={"type": "notLoaded"},
            createdAt=200,
            cwd=str(wd),
            ephemeral=False,
            originator="codex_desktop",
        )
        self.turn = dict(id=X, status="failed", error={"codexErrorInfo": "usageLimitExceeded"})
        self.queue = []
        self.goal = None
        self.trust = "trusted"
        self.calls = []
        self.times = 0
        self.tags = ["ok", "ok"]
        self.quotas = [snapshot(100), snapshot(5)]
        self.before = None

    def rpc(self, method, **params):
        self.calls.append(method)
        if method == "thread/list":
            assert params["includedThreadIds"] == [T] and params["currentAccountOnly"]
            assert params["useStateDbOnly"] and params["archived"] is False
            return {"data": [self.t] if self.t else []}
        if method == "thread/turns/list":
            assert params == {
                "threadId": T,
                "itemsView": "notLoaded",
                "limit": 1,
                "sortDirection": "desc",
            }
            return {"data": [self.turn]}
        if method == "thread/goal/get":
            return {"goal": self.goal}
        if method == "thread/read":
            return {
                "thread": (
                    dict(self.t, status={"type": "active"})
                    if getattr(self, "active", False)
                    else self.t
                )
            }
        if method == "thread/queue/list":
            return {"data": self.queue}
        if method == "hooks/list":
            return {
                "data": [
                    {
                        "hooks": [
                            dict(
                                eventName="postModelRequest",
                                source="user",
                                command=a.hook_group()["hooks"][0]["command"],
                                enabled=True,
                                trustStatus=self.trust,
                            )
                        ]
                    }
                ]
            }
        raise AssertionError(method)

    def account(self, srv):
        assert srv is self
        self.times += 1
        data = self.quotas.pop(0) if len(self.quotas) > 1 else self.quotas[0]
        if isinstance(data, Exception):
            raise data
        return self.tags.pop(0) if len(self.tags) > 1 else self.tags[0], data


class AutoTests(unittest.TestCase):
    def setUp(self):
        root = HERE / ("test-auto-" + uuid.uuid4().hex)
        root.mkdir(mode=0o777 if os.name == "nt" else 0o700)
        self.addCleanup(shutil.rmtree, root)
        self.cfg = {"since": 100, "key": "enabled", "account": "ok", "codex": "/bin/codex"}
        self.f = Fixture(root)
        self.tm = 200000
        self.sent = []
        self.daemons = [True]
        self.called = 0
        self.result = "queued"

        def sleep(seconds):
            self.tm += seconds
            if seconds >= 14 and self.f.before:
                callback, self.f.before = self.f.before, None
                callback()

        def advance(cfg, tid, state, due):
            if self.f.before:
                callback, self.f.before = self.f.before, None
                callback()
            self.tm = max(self.tm, due)
            return a.enabled(cfg)

        def submit(cfg, tid):
            self.assertEqual(a.records()[tid]["phase"], "sending")
            self.sent.append((tid, self.tm))
            return self.result

        def daemon(cfg):
            return self.daemons.pop(0) if len(self.daemons) > 1 else self.daemons[0]

        self.root = root
        self.wait = a.wait
        for ctx in [
            patch.multiple(
                a,
                ROOT=root,
                SETTINGS=root / "settings.json",
                wait=advance,
                connection=lambda cfg: contextlib.nullcontext(self.f),
                shared=daemon,
                submit=submit,
                self_check=lambda cfg: None,
                live=lambda cfg: contextlib.nullcontext(self.f),
            ),
            patch.multiple(a.r, STATE=root, JOB=root / "manual.json", read_account=self.f.account),
            patch.multiple(time, time=lambda: self.tm, sleep=sleep),
        ]:
            ctx.start()
            self.addCleanup(ctx.stop)
        a.write(a.SETTINGS, self.cfg)

    def run_case(self):
        a.handle(self.cfg, T, X, {})

    def test_five_hour_only_exhausted(self):
        self.f.quotas = [dual(100, 20), dual(2, 23)]
        self.run_case()
        self.assertEqual(self.sent, [(T, 205060)])
        self.assertEqual(a.records()[T]["blocked_windows"], [300])

    def test_week_only_exhausted(self):
        self.f.quotas = [dual(78, 100), dual(2, 1)]
        self.run_case()
        self.assertEqual(self.sent, [(T, 750060)])
        self.assertEqual(a.records()[T]["blocked_windows"], [10080])

    def test_both_exhausted(self):
        self.f.quotas = [dual(100, 100), dual(2, 1)]
        self.run_case()
        self.assertEqual(self.sent, [(T, 750060)])
        self.assertEqual(a.records()[T]["blocked_windows"], [300, 10080])

    def test_reset_postponed(self):
        self.f.quotas = [dual(100, 50), dual(100, 51, 210000), dual(0, 52)]
        self.run_case()
        self.assertEqual(self.sent, [(T, 210060)])
        self.assertEqual(self.f.times, 3)

    def test_week_fills_after_short_window(self):
        self.f.quotas = [dual(100, 90), dual(1, 100), dual(1, 2)]
        self.run_case()
        self.assertEqual(self.sent, [(T, 750060)])
        self.assertEqual(a.records()[T]["blocked_windows"], [300, 10080])

    def test_window_disappeared(self):
        self.f.quotas = [dual(100, 20), snapshot(3)]
        a.worker(self.cfg, T, X, "enabled")
        self.assertEqual(a.records()[T]["phase"], "review")
        self.assertFalse(self.sent)

    def test_weekly_ignores_full_short_window(self):
        self.cfg["quota_mode"] = "weekly"
        a.write(a.SETTINGS, self.cfg)
        self.f.quotas = [dual(100, 50)]
        self.run_case()
        self.assertFalse(self.sent or a.records())

    def test_unrecognized_window(self):
        data = dual(100, 50)
        data["rateLimitsByLimitId"]["codex"]["secondary"]["windowDurationMins"] = 60
        self.f.quotas = [data]
        self.run_case()
        self.assertFalse(self.sent or a.records())

    def test_five_hour_account_with_no_weekly_window(self):
        self.f.quotas = [dual(100, 0), dual(0, 0)]
        for item in self.f.quotas:
            item["rateLimitsByLimitId"]["codex"]["primary"] = None
        self.run_case()
        self.assertEqual(self.sent, [(T, 205060)])

    def test_event_scope(self):
        self.assertEqual(a.candidate(event()), (T, X))
        for field, value in [
            ("session_id", Y),
            ("turn_id", "bad"),
            ("kind", "background_compaction"),
            ("agent_type", "worker"),
            ("agent_id", "sub"),
            ("status", "completed"),
            ("hook_event_name", "UserPromptSubmit"),
            ("status", "cancelled"),
        ]:
            self.assertIsNone(a.candidate(event(**{field: value})))
        for obj in [None, [], {}, dict(session_id=T), event(session_id="../", thread_id="../")]:
            self.assertIsNone(a.candidate(obj))

    def test_normal_hook_exits_no_state(self):
        script = HERE / "auto_resume.py"
        for data in [event(status="completed"), event(status="cancelled"), event(agent_id=X)]:
            p = subprocess.run(
                [*a.PY, str(script), "event"],
                input=json.dumps(data).encode(),
                capture_output=True,
                timeout=10,
            )
            self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"", b""))

    def test_scope(self):
        for k, v in [
            ("originator", "single_job_runner"),
            ("threadSource", "guardian_review"),
            ("source", "exec"),
            ("forkedFromId", T),
            ("parentThreadId", X),
            ("sessionId", Y),
            ("createdAt", 100),
            ("ephemeral", True),
            ("source", {"subAgent": "review"}),
            ("modelProvider", "local"),
            ("status", {"type": "active"}),
            ("id", Y),
        ]:
            self.assertFalse(a.eligible(dict(self.f.t, **{k: v}), self.cfg, T), k)

    def test_existing_manual_job(self):
        a.write(a.r.JOB, {"thread": T})
        self.run_case()
        self.assertFalse(self.sent or a.records() or self.f.times)

    def test_confirm_once(self):
        self.run_case()
        self.assertEqual(self.sent, [(T, 750060)])
        self.assertEqual(a.records()[T]["phase"], "queued")
        for op in ("thread/start", "thread/resume", "turn/start"):
            self.assertNotIn(op, self.f.calls)
        self.assertNotIn(str(self.root), (self.root / "jobs.json").read_text("utf-8"))

    def test_non_terminal_request(self):
        for status in ("completed", "interrupted", "inProgress"):
            self.f.turn["status"] = status
            self.run_case()
        self.f.turn["status"] = "failed"
        self.f.turn["error"] = {
            "codexErrorInfo": "rateLimitExceeded",
            "message": "usageLimitExceeded",
        }
        self.run_case()
        self.assertFalse(self.sent or a.records() or self.f.times)

    def test_no_confirmed_weekly_quota(self):
        self.f.quotas = [snapshot(99)]
        self.run_case()
        self.assertFalse(self.sent or a.records())

    def test_manual_turn_during_wait(self):
        self.f.before = lambda: self.f.turn.update(id=Y)
        self.run_case()
        self.assertFalse(self.sent)
        self.assertEqual(a.records()[T]["phase"], "skipped")

    def test_cancel_pending(self):
        self.f.before = lambda: self.f.queue.append({"id": Y})
        self.run_case()
        self.assertFalse(self.sent)

    def test_archive(self):
        self.f.before = lambda: setattr(self.f, "t", None)
        self.run_case()
        self.assertFalse(self.sent)

    def test_paused_or_completed_goal(self):
        for status in ("paused", "complete", "blocked", "budgetLimited"):
            self.f.goal = {"status": status}
            self.run_case()
        self.assertFalse(self.sent or self.f.times)

    def test_changed_model(self):
        self.f.before = lambda: self.f.t.update(model="other")
        self.run_case()
        self.assertFalse(self.sent)

    def test_disable_while_waiting(self):
        self.f.before = lambda: a.write(a.SETTINGS, dict(self.cfg, key=""))
        self.run_case()
        self.assertFalse(self.sent)

    def test_account_change(self):
        self.f.tags = ["ok", "wrong"]
        with self.assertRaises(a.Halt):
            self.run_case()
        self.assertFalse(self.sent)

    def test_ambiguous_send_never_replayed(self):
        self.result = "review"
        self.run_case()
        self.f.quotas = [snapshot(100), snapshot(3)]
        self.run_case()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(a.records()[T]["phase"], "review")

    def test_concurrent_duplicate_claim(self):
        self.assertTrue(a.record(self.cfg, T, X, {}, "waiting"))
        self.assertFalse(a.record(self.cfg, T, X, {}, "waiting"))

    def test_only_latest_worker(self):
        first = {}
        self.assertTrue(a.record(self.cfg, T, X, first, "waiting"))
        self.assertTrue(a.record(self.cfg, T, Y, {}, "waiting"))
        self.assertFalse(a.record(self.cfg, T, X, first, "sending"))
        self.assertFalse(a.record(self.cfg, T, X, {}, "waiting"))

    def test_wait_rechecks(self):
        self.f.quotas = [snapshot(100), snapshot(100), a.r.ReadUnavailable("offline"), snapshot(0)]
        self.daemons = [True, True, False, True]
        self.run_case()
        self.assertEqual(len(self.sent), 1)
        self.assertGreater(self.tm, 750060)
        self.assertEqual(self.f.times, 5)

    def test_untrusted(self):
        self.f.trust = "untrusted"
        self.run_case()
        self.assertFalse(self.sent or self.f.times)

    def test_real_wait_honors_stop(self):
        state = {}
        a.record(self.cfg, T, X, state, "waiting")
        self.f.before = lambda: a.write(a.SETTINGS, dict(self.cfg, key=""))
        self.assertFalse(self.wait(self.cfg, T, state, self.tm + 100))

    def test_end_to_end_offline(self):
        self.f.goal = {"status": "usageLimited"}
        a.worker(self.cfg, T, X, "enabled")
        self.assertEqual(self.sent, [(T, 750060)])
        self.assertEqual(a.records()[T]["count"], 1)

    def test_goal_removed_while_waiting(self):
        self.f.goal = {"status": "usageLimited", "objective": "local goal"}
        self.f.before = lambda: setattr(self.f, "goal", None)
        self.run_case()
        self.assertFalse(self.sent)
        self.assertNotIn("local goal", (self.root / "jobs.json").read_text())

    def test_initial_quota_outage(self):
        self.f.quotas.insert(0, a.r.ReadUnavailable("offline"))
        self.run_case()
        self.assertEqual(self.sent, [(T, 750060)])

    def test_active_at_last_check(self):
        self.f.active = True
        self.run_case()
        self.assertFalse(self.sent)

    def test_permanent_daemon_outage(self):
        self.daemons = [False]
        a.worker(self.cfg, T, X, "enabled")
        self.assertEqual(a.records()[T]["phase"], "review")
        self.assertFalse(self.sent)


class Submission(unittest.TestCase):
    def test_api(self):
        class Service:
            def __init__(self, mode):
                self.mode = mode
                self.ops = []

            def rpc(self, method, **args):
                assert args["threadId"] == T
                self.ops.append(method)
                if method == "thread/queue/add":
                    assert args["input"][0]["text"] == a.r.CONTINUE
                    if self.mode == "timeout":
                        raise TimeoutError()
                    return {"queuedSubmission": {"id": X}}
                if method == "thread/read":
                    return {
                        "thread": {
                            "status": {"type": "idle" if self.mode == "idle" else "notLoaded"}
                        }
                    }
                if method == "thread/resume":
                    if self.mode == "lost":
                        raise TimeoutError()
                    assert args == dict(threadId=T, excludeTurns=True)
                    return {}
                raise AssertionError(method)

        for mode, want in [
            ("normal", "queued"),
            ("lost", "queued_check"),
            ("timeout", "review"),
            ("idle", "queued"),
        ]:
            server = Service(mode)
            self.assertEqual(a.submit(server, T), want)
            self.assertEqual(server.ops.count("thread/queue/add"), 1)
            self.assertEqual("thread/resume" in server.ops, mode in ("normal", "lost"))

    def test_local_frame(self):
        import io, threading, types

        server = object.__new__(a.LocalServer)
        server.guard = threading.Lock()
        for payload in [b"z", b"x" * 550]:
            server.p = types.SimpleNamespace(stdin=io.BytesIO())
            server._frame(payload)
            data = server.p.stdin.getvalue()
            self.assertEqual(data[0], 129)
            self.assertTrue(data[1] & 128)
            index = 4 if len(payload) >= 126 else 2
            mask = data[index : index + 4]
            plain = bytes(v ^ mask[i % 4] for i, v in enumerate(data[index + 4 :]))
            self.assertEqual(payload, plain)


if __name__ == "__main__":
    unittest.main()
