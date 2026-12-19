"""Private local Codex post-model hook. No prompt logging, package installs or polling of other chats."""

import json
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
RUNNER = HERE / "runner.py"
RUNNER_SHA = "b93b752b907d7b5c11ccbf23d7fbc375a4e8edc1c2b45fc278d8beb9814bb93e"
ROOT = HERE / "auto"
SETTINGS = ROOT / "settings.json"
PY = [sys.executable, "-I", "-B", "-S", "-X", "utf8"]


def candidate(event):
    """Filter locally. Ignore everything except failed requests in a root thread."""
    if not isinstance(event, dict) or event.get("hook_event_name") != "PostModelRequest":
        return None
    if (
        event.get("status") != "failed"
        or event.get("kind") != "sampling"
        or event.get("agent_id")
        or event.get("agent_type")
        or event.get("session_id") != event.get("thread_id")
    ):
        return None
    import uuid

    ids = event.get("thread_id"), event.get("turn_id")
    try:
        if not all(isinstance(i, str) and str(uuid.UUID(i)) == i for i in ids):
            return None
    except ValueError:
        return None
    return ids


# Most requests finish here. No disk writes, background process or account query for normal turns.
if __name__ == "__main__" and sys.argv[1:] == ["event"]:
    try:
        event_ids = candidate(json.loads(sys.stdin.buffer.read(131073)))
        if not event_ids or not SETTINGS.is_file():
            sys.exit(0)
    except (ValueError, OSError, RecursionError):
        sys.exit(0)

import base64
import contextlib
import hashlib
import types
import shlex
import threading
import subprocess
import time
import uuid


def load_runner():
    if RUNNER.is_symlink():
        raise RuntimeError("Expected a regular runner.py file.")
    source = RUNNER.read_bytes()
    if hashlib.sha256(source).hexdigest() != RUNNER_SHA:
        raise RuntimeError("The pinned runner.py checksum does not match.")
    # Load precisely the bytes we verified, without reading cached bytecode.
    module = types.ModuleType("local_runner")
    module.__file__ = str(RUNNER)
    exec(compile(source, str(RUNNER), "exec"), module.__dict__)
    return module


r = load_runner()
check = r.check
Halt = r.Halt
SOURCES = ["cli", "vscode", "appServer"]
LIMIT = 8


def read(path):
    r.check_state(path.parent)
    r.check_file(path)
    return r.retry_file(lambda: json.loads(path.read_text("utf-8")))


def write(path, data):
    r.atomic_text(path, json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2))


def hook_group():
    argv = [*PY, str(HERE / "auto_resume.py"), "event"]
    if os.name == "nt":
        # Both cmd /C and PowerShell can run this form with an unquoted absolute executable.
        check(
            not any(c in " ".join(argv) for c in "%!^&|<>\"\r\n`$()'{};,#")
            and not any(c.isspace() for c in argv[0]),
            "Use a Windows Python path without spaces and avoid shell metacharacters.",
        )
        command = subprocess.list2cmdline(argv)
    else:
        command = shlex.join(argv)
    return {"hooks": [{"type": "command", "timeout": 8, "command": command}]}


def self_check(cfg):
    for path, expected in [
        (cfg["codex"], cfg["cli_hash"]),
        (RUNNER, RUNNER_SHA),
        (HERE / "auto_resume.py", cfg["script_hash"]),
    ]:
        check(
            Path(path).is_absolute() and r.digest(path) == expected,
            "A pinned executable or script changed. Review it before reinstalling.",
        )
    check(
        Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
        == Path(cfg["codex_home"]),
        "The Codex home directory changed.",
    )
    directory = str(Path(cfg["codex"]).parent)
    if os.environ.get("PATH", "").split(os.pathsep)[0] != directory:
        os.environ["PATH"] = directory + os.pathsep + os.environ.get("PATH", "")


@contextlib.contextmanager
def connection(cfg):
    # Inspect state using stdio. Only the native shared server queues a continuation.
    self_check(cfg)
    srv = r.Server(
        [cfg["codex"], "app-server", "--listen", "stdio://"],
        {"id": uuid.uuid4().hex, "project": str(HERE)},
    )
    try:
        srv.rpc(
            "initialize",
            clientInfo={
                "name": "codex_quota_resume",
                "title": "Codex Quota Resume",
                "version": "1.0.0",
            },
            capabilities={"experimentalApi": True},
        )
        srv.send("initialized", {}, False)
        yield srv
    finally:
        srv.close()


def trust(srv):
    data = srv.rpc("hooks/list", cwds=[str(HERE)])["data"]
    command = hook_group()["hooks"][0]["command"]
    matches = [
        h
        for layer in data
        for h in layer["hooks"]
        if h.get("eventName") == "postModelRequest"
        and h.get("source") == "user"
        and h.get("command") == command
    ]
    if len(matches) != 1:
        return "missing" if not matches else "duplicate"
    hook = matches[0]
    return hook["trustStatus"] if hook.get("enabled") else "disabled"


def shared(cfg):
    proc = subprocess.run(
        [cfg["codex"], "app-server", "daemon", "version"],
        cwd=HERE,
        capture_output=True,
        timeout=25,
        **r.QUIET,
    )
    if proc.returncode:
        return False
    data = json.loads(proc.stdout)
    return data.get("status") == "running" and bool(data.get("appServerVersion"))


def eligible(t, cfg, tid):
    return (
        t.get("id") == tid == t.get("sessionId")
        and not t.get("forkedFromId")
        and not t.get("parentThreadId")
        and t.get("ephemeral") is False
        and t.get("modelProvider") == "openai"
        and t.get("source") in SOURCES
        and t.get("threadSource") in (None, "user")
        and t.get("originator") != "single_job_runner"
        and t.get("createdAt", 0) > cfg["since"]
        and (t.get("status") or {}).get("type") in ("idle", "systemError", "notLoaded")
    )


def inspect(srv, cfg, tid, turn):
    """Use the server's exact ID filter. Never scan logs, parse messages or attach to someone else's chat."""
    listing = srv.rpc(
        "thread/list",
        includedThreadIds=[tid],
        currentAccountOnly=True,
        limit=1,
        useStateDbOnly=True,
        archived=False,
        sourceKinds=SOURCES,
        modelProviders=["openai"],
    )
    if not listing["data"]:
        return None
    t = listing["data"][0]
    if not eligible(t, cfg, tid):
        return False
    if r.JOB.exists() and r.load().get("thread") == tid:
        return False
    path = Path(t["cwd"])
    if not path.is_absolute() or not path.is_dir() or not t.get("model"):
        return False
    path = path.resolve()
    info = path.stat()
    latest = srv.rpc(
        "thread/turns/list", threadId=tid, limit=1, sortDirection="desc", itemsView="notLoaded"
    )["data"]
    if not latest or latest[0].get("id") != turn or latest[0].get("status") == "inProgress":
        return None
    if not r.same_failure({"failed_turn": turn}, latest):
        return False
    goal = srv.rpc("thread/goal/get", threadId=tid)["goal"]
    if goal and goal["status"] not in ("active", "usageLimited"):
        return False
    if srv.rpc("thread/queue/list", threadId=tid, limit=1)["data"]:
        return False
    return [str(path), info.st_dev, info.st_ino, t.get("model"), t.get("createdAt"), goal]


def quota_due(srv, cfg, blocked=None):
    """Track every window that reached 100% across this wait."""
    tag, data = r.read_account(srv)
    check(tag == cfg["account"], "The account or workspace changed.")
    mode = cfg.get("quota_mode", "auto")
    due, full = r.quota_state(data, time.time(), mode, previous=blocked or ())
    if blocked is not None:
        blocked.update(full)
    return due, bool(full)


class LocalServer(r.Server):
    """JSON-RPC over Codex's own user control socket. No sockets or network listeners created here."""

    def __init__(self, cfg):
        self.guard = threading.Lock()
        super().__init__(
            [cfg["codex"], "app-server", "proxy"], {"id": uuid.uuid4().hex, "project": str(HERE)}
        )

    def _read(self, n):
        data = self.p.stdout.read(n)
        check(len(data) == n, "The local Codex service closed the connection.")
        return data

    def _frame(self, payload, opcode=1):
        size = len(payload)
        check(size < 65536, "Outgoing message too large.")
        head = bytes([128 | opcode, 128 | min(size, 126)])
        if size >= 126:
            head += size.to_bytes(2, "big")
        mask = os.urandom(4)
        with self.guard:
            self.p.stdin.write(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
            self.p.stdin.flush()

    def _pump(self):
        try:
            key = base64.b64encode(os.urandom(16))
            self.p.stdin.write(
                b"GET /rpc HTTP/1.1\r\nHost: localhost\r\nConnection: Upgrade\r\n"
                b"Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: "
                + key
                + b"\r\n\r\n"
            )
            self.p.stdin.flush()
            head = bytearray()
            while not head.endswith(b"\r\n\r\n"):
                check(len(head) < 16384, "Invalid handshake from the local Codex service.")
                head.extend(self._read(1))
            lines = bytes(head).split(b"\r\n")
            headers = {
                h.split(b":", 1)[0].lower(): h.split(b":", 1)[1].strip()
                for h in lines[1:]
                if b":" in h
            }
            expected = base64.b64encode(
                hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()
            )
            check(
                lines[0].startswith(b"HTTP/1.1 101 ")
                and headers.get(b"sec-websocket-accept") == expected
                and headers.get(b"upgrade", b"").lower() == b"websocket",
                "The local WebSocket handshake failed validation.",
            )
            self.inbox.put({"ready": True})
            data = bytearray()
            more = False
            while True:
                flags, length = self._read(2)
                opcode = flags & 15
                check(not flags & 112 and length < 128, "Unsupported WebSocket frame.")
                if length >= 126:
                    length = int.from_bytes(self._read(2 if length == 126 else 8), "big")
                check(length + len(data) <= 8 * 1024 * 1024, "Incoming message too large.")
                chunk = self._read(length)
                if opcode == 8:
                    return
                if opcode in (9, 10):
                    check(length <= 125 and flags & 128, "Malformed WebSocket control frame.")
                    if opcode == 9:
                        self._frame(chunk, 10)
                    continue
                check(opcode == (0 if more else 1), "Unexpected WebSocket message type.")
                data.extend(chunk)
                more = not flags & 128
                if not more:
                    msg = json.loads(data)
                    data.clear()
                    if isinstance(msg, dict) and "id" in msg:
                        self.inbox.put(msg)
        except (ValueError, OSError, Halt):
            pass
        finally:
            self.inbox.put(None)

    def send(self, method, params, request=True):
        msg = {"method": method, "params": params}
        if request:
            self.seq += 1
            msg["id"] = self.seq
        self._frame(json.dumps(msg, ensure_ascii=False).encode("utf-8"))
        return self.seq

    def close(self):
        with contextlib.suppress(OSError, ValueError):
            self._frame(b"\x03\xe8", 8)
        super().close()


@contextlib.contextmanager
def live(cfg):
    with contextlib.closing(LocalServer(cfg)) as srv:
        check(
            srv.receive(time.monotonic() + 10).get("ready"),
            "No handshake from the local shared service.",
        )
        srv.rpc(
            "initialize",
            clientInfo={
                "name": "codex_quota_resume",
                "title": "Codex Quota Resume",
                "version": "1.0.0",
            },
            capabilities={"experimentalApi": True},
        )
        srv.send("initialized", {}, False)
        yield srv


def submit(srv, tid):
    # Same queue and resume operations as codex queue --resume, reusing the checked connection.
    try:
        msg = srv.rpc(
            "thread/queue/add",
            threadId=tid,
            clientUserMessageId=str(uuid.uuid4()),
            input=[{"type": "text", "text": r.CONTINUE, "text_elements": []}],
        )
        if not msg.get("queuedSubmission", {}).get("id"):
            return "review"
    except Exception:
        return "review"
    try:
        if srv.rpc("thread/read", threadId=tid)["thread"]["status"]["type"] == "notLoaded":
            srv.rpc("thread/resume", threadId=tid, excludeTurns=True)
    except Exception:
        return "queued_check"
    return "queued"


def anchor(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def enabled(cfg):
    return bool(cfg.get("key")) and SETTINGS.is_file() and read(SETTINGS) == cfg


@contextlib.contextmanager
def locked():
    # Serialize local claims. Release the lock before any sleep or network access.
    r.check_state(ROOT)
    r.check_file(ROOT / "lock")
    with (ROOT / "lock").open("a+b") as f:
        if os.name == "nt":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX)
        yield


def records():
    path = ROOT / "jobs.json"
    return read(path) if path.exists() else {}


def record(cfg, tid, turn, state, phase, **fields):
    with locked():
        if not enabled(cfg):
            return False
        jobs = records()
        old = jobs.get(tid, {})
        if not state:
            recent = old.get("recent", [])
            if old.get("turn") == turn or turn in recent or old.get("count", 0) >= LIMIT:
                return False
            state.update(
                turn=turn,
                worker=uuid.uuid4().hex,
                count=old.get("count", 0),
                recent=(recent + [turn])[-LIMIT:],
            )
        elif old.get("worker") != state["worker"] or old.get("phase") == "cancelled":
            return False
        state.update(phase=phase, changed=int(time.time()), **fields)
        jobs[tid] = state
        # Records contain no messages. Retain deduplication for the whole active window.
        jobs = {k: v for k, v in jobs.items() if v["changed"] >= time.time() - 35 * 86400}
        write(ROOT / "jobs.json", jobs)
        return True


def wait(cfg, tid, state, due):
    while time.time() < due:
        if not enabled(cfg):
            return False
        old = records().get(tid, {})
        if old.get("worker") != state["worker"] or old["phase"] == "cancelled":
            return False
        time.sleep(min(15, max(0, due - time.time())))
    return True


def handle(cfg, tid, turn, state):
    # The hook can arrive before the terminal turn has been committed to local history.
    delay = 2
    blocked = set()
    for step in range(7):
        time.sleep(delay)
        if not enabled(cfg):
            return
        with connection(cfg) as srv:
            scope = inspect(srv, cfg, tid, turn)
            if scope is False:
                return
            if scope:
                if trust(srv) != "trusted":
                    return
                try:
                    due, full = quota_due(srv, cfg, blocked)
                except r.ReadUnavailable:
                    if step == 6:
                        raise
                    delay = min(300, 15 * 2**step)
                    continue
                if full:
                    break
            if step >= 4:
                return
        delay *= 2
    else:
        return
    due = max(due, time.time() + 90)
    marker = anchor(scope)
    if not record(
        cfg, tid, turn, state, "waiting", due=due, marker=marker, blocked_windows=sorted(blocked)
    ):
        return
    resume_wait(cfg, tid, turn, state)


def resume_wait(cfg, tid, turn, state):
    errors = 0
    missing = 0
    blocked = set(state["blocked_windows"])
    while wait(cfg, tid, state, state["due"]):
        try:
            self_check(cfg)
            available = shared(cfg)
            with live(cfg) if available else connection(cfg) as srv:
                # Validate the exact thread once again immediately before enqueueing.
                check(trust(srv) == "trusted", "Codex no longer trusts this hook.")
                due, _ = quota_due(srv, cfg, blocked)
                scope = inspect(srv, cfg, tid, turn)
                if not scope or anchor(scope) != state["marker"]:
                    record(cfg, tid, turn, state, "skipped")
                    return
                if not available:
                    missing += 1
                    check(missing <= 24, "The local Codex service stayed unavailable.")
                    due = max(due, time.time() + min(300 * missing, 3600))
                elif not due:
                    current = srv.rpc("thread/read", threadId=tid)["thread"]
                    current_path = Path(current["cwd"])
                    if (
                        not eligible(current, cfg, tid)
                        or current.get("model") != scope[3]
                        or not current_path.is_absolute()
                        or current_path.resolve() != Path(scope[0])
                    ):
                        record(cfg, tid, turn, state, "skipped")
                        return
                    if not record(cfg, tid, turn, state, "sending", count=state["count"] + 1):
                        return
                    result = submit(srv, tid)
                    record(cfg, tid, turn, state, result)
                    return
            errors = 0
        except r.ReadUnavailable:
            errors += 1
            if errors > 6:
                raise
            due = time.time() + min(900, 60 * 2 ** (errors - 1))
        if not record(
            cfg,
            tid,
            turn,
            state,
            "waiting",
            due=due,
            server_missing=not available,
            blocked_windows=sorted(blocked),
        ):
            return


def spawn(cfg, ids):
    if not cfg.get("key"):
        return
    p = [*PY, str(HERE / "auto_resume.py"), "worker", *ids, cfg["key"]]
    opts = (
        {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    subprocess.Popen(
        p,
        cwd=HERE,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        **opts,
    )


def worker(cfg, tid, turn, key):
    if not key or cfg["key"] != key:
        return
    if not all(str(uuid.UUID(value)) == value for value in (tid, turn)):
        return
    state = {}
    try:
        handle(cfg, tid, turn, state)
    except Exception as exc:
        # No error strings from external tools or transcripts are saved.
        if state:
            record(cfg, tid, turn, state, "review", error=type(exc).__name__)
        elif enabled(cfg):
            write(ROOT / "error.json", {"time": int(time.time()), "kind": type(exc).__name__})


def main():
    os.umask(0o077)
    args = sys.argv[1:]
    cfg = read(SETTINGS)
    if not cfg.get("key"):
        return
    if args == ["event"]:
        spawn(cfg, event_ids)
    elif len(args) == 4 and args[0] == "worker":
        worker(cfg, *args[1:])
    else:
        raise SystemExit(
            "This script accepts local Codex hook events. Use the installer for setup."
        )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        if sys.argv[1:] != ["event"]:
            raise
