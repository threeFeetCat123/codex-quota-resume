"""One local Codex job. Python 3.10+, stdio only, no package or update server."""

import argparse
import contextlib
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import stat
import subprocess
import sys
import threading
import time
import uuid

HERE = Path(__file__).resolve().parent
STATE = HERE / "data"
JOB = STATE / "job.json"
STOP = STATE / "stop"
LOCK = STATE / "lock"
QUIET = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
FIVE_HOUR_MINS = 5 * 60
WEEK_MINS = 7 * 24 * 60
QUOTA_MODES = ("auto", "weekly")
CONTINUE = (
    "A usage limit stopped the previous turn. Continue the original task within its scope "
    "and permissions. First check existing files, running processes and completed actions. "
    "Do not repeat external actions. If an outcome is uncertain, approval is needed or the "
    "task is complete, stop and explain. Verify the original requirements. Reply in the user's language."
)


class Halt(Exception):
    """Non-retryable, sanitized explanation."""


class Cancelled(Exception):
    pass


class ReadUnavailable(Halt):
    pass


def check(ok, why):
    if not ok:
        raise Halt(why)


def iso(t):
    return time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(t))


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def is_reparse_point(info):
    return os.name == "nt" and bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def check_state(path):
    """Refuse linked state and shared POSIX state before opening any job files."""
    info = path.lstat()
    check(
        stat.S_ISDIR(info.st_mode) and not is_reparse_point(info),
        "Use a regular state directory.",
    )
    if os.name == "posix":
        check(
            info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            "Use a private, owner-only state directory (0700).",
        )


def check_file(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    check(
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not is_reparse_point(info),
        "State must use regular files without links.",
    )


def load():
    check_state(STATE)
    check_file(JOB)
    return retry_file(lambda: json.loads(JOB.read_text("utf-8")))


def retry_file(action):
    # Windows may briefly deny a reader/replace while another process has the file open.
    for attempt in range(15):
        try:
            return action()
        except (PermissionError, FileNotFoundError):
            if attempt == 14:
                raise
            time.sleep(0.03)


def atomic_text(path, text):
    check_state(path.parent)
    check_file(path)
    tmp = path.with_name(".tmp-" + uuid.uuid4().hex)
    out = tmp.open("x", encoding="utf-8")
    try:
        with out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        retry_file(lambda: os.replace(tmp, path))
    finally:
        tmp.unlink(missing_ok=True)


def save(job, phase, message="", **fields):
    job.update(fields, phase=phase, message=message, updated=iso(time.time()))
    atomic_text(JOB, json.dumps(job, ensure_ascii=False, indent=2))


@contextlib.contextmanager
def lock():
    # Windows inherits the user's folder ACL. Python's special 0700 ACL can
    # exclude a restricted worker token. POSIX state is owner-only.
    STATE.mkdir(mode=0o777 if os.name == "nt" else 0o700, exist_ok=True)
    check_state(STATE)
    check_file(LOCK)
    with LOCK.open("a+b") as f:
        try:
            if os.name == "nt":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise Halt("A job is running or the state directory could not be locked.") from exc
        yield  # closing the file releases the OS lock


def stopped(job):
    if not STOP.exists():
        return False
    check_state(STATE)
    check_file(STOP)
    return STOP.read_text("ascii").strip() == job["id"]


def windows_for(data, mode):
    """The week can be primary or secondary. Never infer it from a slot name."""
    check(mode in QUOTA_MODES, "Unknown quota mode.")
    check(isinstance(data, dict), "Malformed quota snapshot.")
    buckets = data.get("rateLimitsByLimitId") or {}
    check(isinstance(buckets, dict), "Malformed quota buckets.")
    b = buckets.get("codex", data.get("rateLimits"))
    check(isinstance(b, dict), "Missing main Codex quota bucket.")
    check(b.get("limitId") in (None, "codex"), "Expected the main Codex quota bucket.")
    check(
        b.get("rateLimitReachedType") in (None, "rate_limit_reached")
        and b.get("spendControlReached") in (None, False),
        "Other account restrictions require your attention.",
    )
    durations = (WEEK_MINS,) if mode == "weekly" else (FIVE_HOUR_MINS, WEEK_MINS)
    windows = {}
    for slot in ("primary", "secondary"):
        window = b.get(slot)
        if window is None:
            continue
        check(isinstance(window, dict), "Malformed quota window.")
        duration = window.get("windowDurationMins")
        if type(duration) is not int or duration not in durations:
            continue
        check(duration not in windows, "Duplicate quota window. Review the account limits.")
        used = window.get("usedPercent")
        check(type(used) in (int, float) and 0 <= used <= 100, "Invalid quota percentage.")
        windows[duration] = window
    check(windows, "No supported quota window found for the selected mode.")
    return b, [windows[length] for length in durations if length in windows]


def quota_state(data, now, mode="auto", *, previous=()):
    """Require a fresh observation of every window that blocked this job."""
    bucket, windows = windows_for(data, mode)
    check(
        set(previous).issubset(w["windowDurationMins"] for w in windows),
        "A previously exhausted quota window disappeared.",
    )
    full = []
    waits = []
    for w in windows:
        if w["usedPercent"] >= 100:
            full.append(w["windowDurationMins"])
            at = w.get("resetsAt")
            if type(at) in (int, float) and now < at <= now + 8 * 86400:
                waits.append(math.ceil(at) + 60)
            else:
                waits.append(now + 300)
    allowed = data.get("ordinaryUsageAllowed")
    check(
        allowed is None or type(allowed) is bool,
        "Cannot determine whether ordinary usage is allowed.",
    )
    if waits:
        return max(waits), full
    if allowed is False or bucket.get("rateLimitReachedType"):
        return now + 300, full
    return 0, full


def quota(data, now, mode="auto"):
    """Return zero for available quota or an absolute timestamp for the next check."""
    return quota_state(data, now, mode)[0]


def read_account(server):
    account = server.rpc("account/read", refreshToken=False).get("account") or {}
    check(account.get("type") == "chatgpt", "Sign in to Codex with a ChatGPT account first.")
    snap = server.rpc("account/rateLimits/read", excludeResetCreditDetails=True)
    identity = [snap.get("accountId"), account.get("email"), account.get("workspaceName")]
    check(identity[0] or identity[1], "Cannot verify the account.")
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest(), snap


def quota_display(snap, mode, now):
    due = quota(snap, now, mode)
    _, windows = windows_for(snap, mode)
    lines = []
    for w in windows:
        length = w.get("windowDurationMins")
        label = {WEEK_MINS: "Weekly quota", FIVE_HOUR_MINS: "5-hour quota"}[length]
        when = w.get("resetsAt")
        reset = (
            iso(when) if type(when) in (int, float) and 0 < when < now + 366 * 86400 else "unknown"
        )
        lines.append(f"{label} {100 - w['usedPercent']:g}% remaining, resets {reset}")
    lines.append("Next check " + iso(due) if due else "Quota available")
    return "\n".join(lines)


def exhausted(turn):
    return (
        turn.get("status") == "failed"
        and (turn.get("error") or {}).get("codexErrorInfo") == "usageLimitExceeded"
    )


def same_failure(job, turns):
    return bool(turns and turns[0].get("id") == job["failed_turn"] and exhausted(turns[0]))


class Server:
    """Sequential JSON-RPC client. Never grants a server-initiated request."""

    def __init__(self, cmd, job):
        self.job, self.seq = job, 0
        self.inbox = queue.Queue(maxsize=256)
        self.p = subprocess.Popen(
            cmd,
            cwd=job["project"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            shell=False,
            **QUIET,
        )
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        try:
            for line in self.p.stdout:
                self.inbox.put(json.loads(line))
        except (ValueError, OSError):
            pass
        finally:
            self.inbox.put(None)

    def close(self):
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(timeout=6)
        except subprocess.TimeoutExpired:
            self.p.terminate()
            try:
                self.p.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait()
        self.p.stdout.close()

    def send(self, method, params, request=True):
        packet = {"method": method, "params": params}
        if request:
            self.seq += 1
            packet["id"] = self.seq
        self.p.stdin.write((json.dumps(packet, ensure_ascii=False) + "\n").encode("utf-8"))
        self.p.stdin.flush()
        return self.seq

    def receive(self, deadline=None):
        while True:
            if stopped(self.job):
                raise Cancelled()
            check(
                deadline is None or time.monotonic() < deadline,
                "Timed out waiting for Codex. Nothing was resent.",
            )
            try:
                msg = self.inbox.get(timeout=0.5)
            except queue.Empty:
                continue
            check(
                isinstance(msg, dict),
                "Codex exited or returned invalid output. Nothing was resent.",
            )
            if "id" in msg and "method" in msg:
                raise Halt("Codex needs input or approval. Stopped without granting permission.")
            return msg

    def rpc(self, method, **params):
        if stopped(self.job):
            raise Cancelled()
        mid = self.send(method, params)
        deadline = time.monotonic() + 90
        while True:
            try:
                msg = self.receive(deadline)
            except Halt as exc:
                if (
                    method in ("account/read", "account/rateLimits/read")
                    and time.monotonic() >= deadline
                ):
                    raise ReadUnavailable("The account check timed out.") from exc
                raise
            if msg.get("id") == mid:
                if method in ("account/read", "account/rateLimits/read") and "error" in msg:
                    raise ReadUnavailable("Cannot read account status.")
                check("result" in msg, method + " failed. Nothing was resent.")
                return msg["result"]
            check(
                msg.get("method") not in ("turn/started", "turn/completed"),
                "Unexpected thread activity. Stopped to avoid duplicates.",
            )

    def initialize(self):
        self.rpc(
            "initialize",
            clientInfo={"name": "single_job_runner", "title": "Single Job", "version": "1.0.0"},
        )
        self.send("initialized", {}, False)

    def run_turn(self, text):
        job = self.job
        tid = job["thread"]
        # Record the intent before the write. Unknown delivery must never be replayed.
        save(
            job,
            "sending",
            "Sending the message. If delivery is uncertain, check the thread before continuing.",
        )
        mid = self.send("turn/start", {"threadId": tid, "input": [{"type": "text", "text": text}]})
        deadline, current, early, final = time.monotonic() + 90, None, [], ""
        try:
            while True:
                m = early.pop(0) if current and early else self.receive(deadline)
                if m.get("id") == mid:
                    current = (m.get("result") or {}).get("turn", {}).get("id")
                    check(current, "Could not confirm delivery. Nothing was resent.")
                    deadline = None  # no wall-clock cutoff while Codex works
                    job.pop("prompt", None)
                    save(job, "running", turn=current)
                    continue
                params = m.get("params") or {}
                if params.get("threadId") != tid:
                    continue
                event = m.get("method")
                if event not in ("turn/started", "turn/completed", "item/completed"):
                    continue
                if not current:
                    early.append(m)
                    check(len(early) <= 200, "No acknowledgement from Codex.")
                    continue
                if event == "item/completed":
                    item = params.get("item") or {}
                    if params.get("turnId") == current and item.get("type") == "agentMessage":
                        final = item.get("text", "")[-50000:]
                    continue
                turn = params["turn"]
                check(turn.get("id") == current, "The turn changed.")
                if event == "turn/completed":
                    return turn, final
        except (Halt, Cancelled, KeyboardInterrupt):
            if current:
                with contextlib.suppress(OSError):
                    self.send("turn/interrupt", {"threadId": tid, "turnId": current})
            raise


def check_location(job):
    root = Path(job["project"])
    stat = root.stat()
    check(
        root.resolve() == root and [stat.st_dev, stat.st_ino] == job["directory"],
        "The project directory changed.",
    )


def check_thread(job, thread):
    check(
        thread["id"] == job["thread"]
        and Path(thread["cwd"]).resolve() == Path(job["project"])
        and thread.get("modelProvider") == "openai",
        "The thread, project or model provider changed.",
    )
    check(thread["status"]["type"] in ("idle", "systemError"), "The thread is busy or unloaded.")


def bind(server, job):
    params = dict(cwd=job["project"], sandbox="workspace-write" if job["write"] else "read-only")
    if job.get("model"):
        params["model"] = job["model"]
    if job.get("thread"):
        r = server.rpc("thread/resume", threadId=job["thread"], excludeTurns=True, **params)
    else:
        r = server.rpc("thread/start", ephemeral=False, **params)
        job["thread"] = r["thread"]["id"]
    check_thread(job, r["thread"])
    policy = r.get("sandbox") or {}
    expected = "workspaceWrite" if job["write"] else "readOnly"
    check(
        r.get("modelProvider") == "openai"
        and policy.get("type") == expected
        and policy.get("networkAccess") is False,
        "Codex did not apply the requested sandbox.",
    )
    check(not job.get("failed_turn") or r["model"] == job["model"], "The selected model changed.")
    job["model"] = r["model"]


def loop(server, job, now=time.time, sleep=time.sleep):
    attached = False
    read_errors = 0
    mode = job.get("quota_mode", "auto")
    while True:
        if stopped(job):
            raise Cancelled()
        check_location(job)
        try:
            tag, snap = read_account(server)
            read_errors = 0
        except ReadUnavailable:
            read_errors += 1
            if read_errors > 6:
                raise
            due = now() + min(60 * 2 ** (read_errors - 1), 900)
            save(
                job,
                "waiting",
                "Quota temporarily unavailable. Next check " + iso(due),
                wake=due,
                reason="quota_read_error",
            )
            wait_until(server, job, due, now, sleep)
            continue
        check(job.setdefault("account", tag) == tag, "The account or workspace changed.")
        previous = job.get("blocked_windows", [])
        due, full = quota_state(snap, now(), mode, previous=previous)
        job["blocked_windows"] = sorted(set(previous).union(full))
        if due or job.get("not_before", 0) > now():
            due = max(due, job.get("not_before", 0))
            reason = "usageLimitExceeded" if job.get("failed_turn") else "before_start"
            msg = (
                "Usage limit reached. Next check "
                if job.get("failed_turn")
                else "Waiting to start. Next quota check "
            )
            save(job, "waiting", msg + iso(due), wake=due, reason=reason)
            wait_until(server, job, due, now, sleep)
            continue
        if job.get("failed_turn"):
            check(
                job["blocked_windows"],
                "No supported quota window reached 100%. Check the original thread.",
            )
        if not attached:
            bind(server, job)
            attached = True
        if job.get("failed_turn"):
            t = server.rpc("thread/read", threadId=job["thread"])["thread"]
            # A long quota wait can outlive the server's in-memory thread.
            # Reopen only the exact saved ID, then require the same failure below.
            if t["id"] == job["thread"] and t["status"]["type"] == "notLoaded":
                bind(server, job)
                t = server.rpc("thread/read", threadId=job["thread"])["thread"]
            check_thread(job, t)
            history = server.rpc(
                "thread/turns/list",
                threadId=job["thread"],
                sortDirection="desc",
                limit=1,
                itemsView="notLoaded",
            )
            check(
                same_failure(job, history.get("data")),
                "The latest turn no longer matches the quota failure.",
            )
            text = CONTINUE
            job["resumes"] += 1
        else:
            text = job["prompt"]
        if stopped(job):
            raise Cancelled()
        turn, final = server.run_turn(text)
        if turn["status"] == "completed" and not turn.get("error"):
            save(
                job,
                "finished",
                "Turn completed. Review the result.",
                result=final,
                reason="completed",
            )
            return
        if turn["status"] == "interrupted":
            save(
                job,
                "stopped",
                "Turn interrupted. No continuation will be sent.",
                reason="interrupted",
            )
            return
        check(exhausted(turn), "Unexpected failure. Review the original thread.")
        check(job["resumes"] < job["limit"], "The configured continuation limit was reached.")
        # Protect against an outdated account snapshot just after the turn failed.
        save(
            job,
            "waiting",
            "Codex reported a usage limit. Checking quota.",
            failed_turn=turn["id"],
            blocked_windows=[],
            not_before=now() + 90,
            reason="usageLimitExceeded",
        )


def wait_until(server, job, due, now, sleep):
    # No model calls or repeated continuation prompts during the wait.
    while now() < due:
        if stopped(job):
            raise Cancelled()
        if getattr(server, "p", None) is not None:
            check(server.p.poll() is None, "Codex exited while waiting.")
        sleep(min(2.0, max(0.0, due - now())))


def work(job):
    server = None
    try:
        check(
            job["runner_hash"] == digest(__file__) and job["codex_hash"] == digest(job["codex"]),
            "A pinned program changed. Review it before continuing.",
        )
        if stopped(job):
            raise Cancelled()
        server = Server([job["codex"], "app-server", "--listen", "stdio://"], job)
        server.initialize()
        loop(server, job)
    except (Cancelled, KeyboardInterrupt):
        save(job, "stopped", "Stopped by the user.", reason="cancelled")
    except Halt as exc:
        save(job, "review", str(exc), reason="needs_review")
    except Exception as exc:
        save(
            job,
            "review",
            type(exc).__name__ + ". The original thread was retained. Nothing was resent.",
            reason="needs_review",
        )
    finally:
        if server:
            server.close()


def executable(custom, root):
    """Search absolute PATH entries only. Windows may otherwise prefer a binary in the working directory."""
    if custom:
        paths = [Path(custom)]
    else:
        name = "codex.exe" if os.name == "nt" else "codex"
        paths = [
            Path(item) / name
            for item in os.environ.get("PATH", "").split(os.pathsep)
            if Path(item).is_absolute()
        ]
    for path in paths:
        if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
            continue
        exe = path.resolve(strict=True)
        if path.is_relative_to(root) or exe.is_relative_to(root):
            continue
        if not custom and (path.parent.resolve() == Path.cwd() or exe.parent == Path.cwd()):
            continue
        if os.name == "nt" and exe.suffix.lower() != ".exe":
            continue
        return exe
    raise Halt("Pass --codex with a trusted absolute executable path outside the project.")


def report_quota(args):
    # Read-only account check. No thread is created, and no identifiers are printed.
    exe = executable(args.codex, HERE)
    probe = {"project": str(HERE), "id": uuid.uuid4().hex}
    server = Server([str(exe), "app-server", "--listen", "stdio://"], probe)
    try:
        server.initialize()
        _, snap = read_account(server)
        print(quota_display(snap, args.quota_mode, time.time()))
    finally:
        server.close()


def fresh(args):
    root = Path(args.project).expanduser().resolve(strict=True)
    check(
        root.is_dir() and root.parent != root and root != Path.home().resolve(),
        "Specify a project directory other than your home or filesystem root.",
    )
    check(
        not (HERE.is_relative_to(root) or root.is_relative_to(HERE)),
        "Keep the project directory separate from the runner directory.",
    )
    prompt = Path(args.file).read_text("utf-8-sig") if args.file else args.task
    check(
        prompt and prompt.strip() and len(prompt) <= 60000,
        "Provide a nonempty task of at most 60,000 characters.",
    )
    exe = executable(args.codex, root)
    check(1 <= args.limit <= 100, "Choose a continuation limit from 1 to 100.")
    stat = root.stat()
    return dict(
        id=uuid.uuid4().hex,
        codex=str(exe),
        codex_hash=digest(exe),
        runner_hash=digest(__file__),
        directory=[stat.st_dev, stat.st_ino],
        project=str(root),
        write=args.write,
        model=args.model,
        prompt=prompt,
        resumes=0,
        limit=args.limit,
        quota_mode=args.quota_mode,
    )


def launch(job, foreground):
    if foreground:
        work(job)
        show(job)
        return 0 if job["phase"] == "finished" else 2
    opts = (
        {"start_new_session": True}
        if os.name != "nt"
        else {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
    )
    child = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            "-S",
            "-X",
            "utf8",
            str(Path(__file__).resolve()),
            "_worker",
            job["id"],
        ],
        cwd=HERE,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        shell=False,
        **opts,
    )
    print("Started worker", child.pid, "Run status to check progress.")
    return 0


def show(job):
    print(job["phase"], job["updated"], job.get("message", ""))
    print(
        "Project",
        job["project"],
        "Thread",
        job.get("thread", "pending"),
        "Continuations",
        job["resumes"],
        "/",
        job["limit"],
        "Quota mode",
        job.get("quota_mode", "auto"),
    )
    if job.get("result"):
        # Do not allow control characters in a model response to operate the terminal.
        print("".join(c for c in job["result"] if c.isprintable() or c in "\n\t"))


def main():
    if os.name != "nt":
        os.umask(0o077)
    parser = argparse.ArgumentParser(
        description="Run one local Codex job and wait for quota resets."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    start = sub.add_parser("start", help="start a new job with read-only access by default")
    start.add_argument("task", nargs="?", help="task instructions")
    start.add_argument("--file", help="read the task from a UTF-8 file")
    start.add_argument("--project", required=True)
    probe = sub.add_parser("quota", help="check quota without opening a conversation")
    for p in (start, probe):
        p.add_argument("--codex", help="absolute path to a trusted Codex executable")
        p.add_argument(
            "--quota-mode",
            choices=QUOTA_MODES,
            default=os.environ.get("CODEX_RUNNER_QUOTA", "auto"),
        )
    start.add_argument("--model")
    start.add_argument(
        "--limit",
        type=int,
        default=8,
        help="maximum number of continuations after confirmed quota failures",
    )
    start.add_argument("--write", action="store_true", help="allow writes in the project workspace")
    for sp in (
        start,
        sub.add_parser("recover", help="recover a job that exited while waiting for quota"),
    ):
        sp.add_argument("--foreground", action="store_true")
    sub.add_parser("status", help="show the job state and latest result")
    sub.add_parser("stop", help="request cancellation of this job and any continuations")
    sub.add_parser("clear", help="clear local job state and results while preserving Codex history")
    sub.add_parser("_worker").add_argument("job_id")
    args = parser.parse_args()
    if args.cmd == "quota":
        report_quota(args)
        return 0
    if args.cmd in ("status", "stop"):
        if not JOB.exists():
            print("No job.")
            return 0
        job = load()
        if args.cmd == "stop":
            atomic_text(STOP, job["id"])
            print("Stop requested. No further continuations will be scheduled.")
        else:
            show(job)
            if job["phase"] in {"waiting", "running", "sending", "queued"}:
                try:
                    with lock():
                        print("Worker not detected. Only waiting jobs can be recovered.")
                except Halt:
                    pass
        return 0
    if args.cmd == "_worker":
        for _ in range(100):
            try:
                with lock():
                    job = load()
                    if job["id"] == args.job_id and job["phase"] in ("queued", "waiting"):
                        work(job)
                    return 0
            except Halt:
                time.sleep(0.1)
        return 1
    with lock():
        if args.cmd == "clear":
            for f in (JOB, STOP):
                f.unlink(missing_ok=True)
            print("Local job state cleared.")
            return 0
        if args.cmd == "start":
            check(
                not JOB.exists(),
                "A job already exists. Review it with status and run clear before starting another.",
            )
            check(not (args.file and args.task), "Choose either a task argument or --file.")
            job = fresh(args)
            save(job, "queued", "Waiting for the worker.")
        else:
            check(JOB.exists(), "No job to recover.")
            job = load()
            check(
                job["phase"] == "waiting" and not stopped(job),
                "Only waiting jobs without a stop request can be recovered.",
            )
        return launch(job, args.foreground)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Halt, OSError, ValueError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)
