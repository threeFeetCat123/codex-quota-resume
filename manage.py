"""Local installer and control commands for Codex Quota Resume. Python 3.10+."""

import argparse
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import types
import uuid
import time

SOURCE = Path(__file__).resolve().parent
HOME = Path.home().resolve()
BASE = HOME / ".codex-quota-resume"
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or HOME / ".codex")
PY = [sys.executable, "-I", "-B", "-S", "-X", "utf8"]
RESULT = {}
PIN = {
    "runner.py": "b93b752b907d7b5c11ccbf23d7fbc375a4e8edc1c2b45fc278d8beb9814bb93e",
    "auto_resume.py": "482776f8bc7df0a191d08fc937ce2d6e932520ed850b22e783d819777cfa8b66",
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def inspect_path(path, directory=False, private=False):
    info = path.lstat()
    require(
        not getattr(info, "st_file_attributes", 0) & 0x400,
        f"Refusing Windows reparse point at {path}",
    )
    regular = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    require(
        stat.S_ISDIR(info.st_mode) if directory else regular,
        f"Expected a plain {'directory' if directory else 'file'} at {path}",
    )
    if os.name == "posix":
        mode = stat.S_IMODE(info.st_mode)
        require(
            info.st_uid == os.geteuid() and not mode & (0o077 if private else 0o022),
            f"Check owner and permissions on {path} (uid={info.st_uid}, mode={mode:04o}). "
            "No permissions were changed.",
        )
    return info


def pinned(path):
    content = path.read_bytes()
    require(
        hashlib.sha256(content).hexdigest() == PIN[path.name],
        f"Unexpected {path.name}. Use the matching release and LF line endings.",
    )
    return content


def load_runtime(folder):
    script = folder / "auto_resume.py"
    code = pinned(script)
    pinned(folder / "runner.py")
    mod = types.ModuleType("quota_hook")
    mod.__file__ = str(script)
    exec(compile(code, str(script), "exec"), mod.__dict__)
    return mod


def load_installed():
    inspect_path(BASE, True, True)
    inspect_path(BASE / "auto", True, True)
    for name in PIN:
        inspect_path(BASE / name, private=True)
    return load_runtime(BASE)


def get_cli(custom):
    binary = "codex.exe" if os.name == "nt" else "codex"
    if custom:
        path = Path(custom).expanduser()
        require(path.is_absolute(), "--codex must be an absolute path.")
        options = [path]
    else:
        options = []
        if os.name == "nt":
            options.append(HOME / "AppData/Local/Programs/OpenAI/Codex/bin" / binary)
        options.extend(Path(d) / binary for d in os.get_exec_path() if d and Path(d).is_absolute())
        options.append(HOME / ".local/bin" / binary)
    for path in options:
        if not path.is_file() or not os.access(path, os.X_OK):
            continue
        real = path.resolve()
        require(
            not real.is_relative_to(SOURCE)
            and not real.is_relative_to(BASE)
            and (custom or real.parent != Path.cwd().resolve())
            and (os.name != "nt" or real.suffix.lower() == ".exe"),
            "Refusing an unsafe CLI location. Specify a trusted absolute --codex path.",
        )
        return path
    raise RuntimeError("Install the official Codex CLI or supply its absolute path with --codex.")


def unique(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, "Duplicate key in hooks.json. Leaving it untouched.")
        obj[key] = value
    return obj


def current(path):
    if not path.is_symlink() and not path.exists():
        return None
    info = inspect_path(path)
    require(info.st_size <= 2 * 1024 * 1024, f"{path.name} is unexpectedly large.")
    return path.read_bytes()


def merge(before, group, remove=False, created=False):
    obj = (
        json.loads(before.decode("utf-8-sig"), object_pairs_hook=unique)
        if before is not None
        else {}
    )
    require(isinstance(obj, dict), "hooks.json must contain an object.")
    hooks = obj.setdefault("hooks", {})
    require(isinstance(hooks, dict), "Invalid hooks section.")
    items = hooks.setdefault("PostModelRequest", [])
    require(isinstance(items, list), "Invalid PostModelRequest section.")
    same = items.count(group)
    require(same <= 1, "Duplicate quota hooks. Check /hooks.")
    if remove:
        if not same:
            require(
                "auto_resume.py" not in json.dumps(items),
                "The quota hook was edited. Review hooks.json before removal.",
            )
            return before
        items.remove(group)
        if not items:
            del hooks["PostModelRequest"]
        if not hooks and created and list(obj) == ["hooks"]:
            return None
    elif same:
        return before
    else:
        require(
            "auto_resume.py" not in json.dumps(items),
            "Another auto_resume.py hook is present. Remove it before installing.",
        )
        items.append(group)
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def replace_hook(path, before, after):
    if before == after:
        return
    require(current(path) == before, "hooks.json changed during setup.")
    if after is None:
        path.unlink()
        return
    tmp = path.with_name(".quota-hook-" + uuid.uuid4().hex)
    try:
        with tmp.open("xb") as out:
            out.write(after)
            out.flush()
            os.fsync(out.fileno())
        if os.name == "posix" and before is not None:
            tmp.chmod(stat.S_IMODE(inspect_path(path).st_mode) & 0o777)
        require(current(path) == before, "hooks.json changed during setup.")
        if before is None:
            os.link(tmp, path)
        else:
            os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def configure(a, cfg, path):
    before = current(path)
    group = a.hook_group()
    after = merge(before, group)
    if a.SETTINGS.exists():
        inspect_path(a.SETTINGS, private=True)
        old = a.read(a.SETTINGS)
        require(
            all(old.get(k) == v for k, v in cfg.items()),
            "Existing settings differ. Uninstall with the original release before changing mode or CLI.",
        )
        cfg = old
    else:
        cfg.update(key=uuid.uuid4().hex, since=int(time.time()), new_file=before is None)
    replace_hook(path, before, after)
    try:
        with a.connection(cfg) as srv:
            trust = a.trust(srv)
        require(
            trust in ("trusted", "untrusted", "modified"),
            "Codex did not recognize the hook. Restoring the previous file.",
        )
        if not a.SETTINGS.exists():
            a.write(a.SETTINGS, cfg)
    except Exception:
        replace_hook(path, after, before)
        raise
    print("Installed for new local threads. Mode", cfg["quota_mode"])
    RESULT.update(
        mode=cfg["quota_mode"],
        hook_command=group["hooks"][0]["command"],
        changed=before != after,
        state="INSTALLED",
        next="status",
    )
    if trust != "trusted":
        RESULT.update(state="NEEDS_TRUST", next="user_review_hooks")
        print("NEEDS_TRUST  Run codex, open /hooks and review this PostModelRequest command.")
        print(group["hooks"][0]["command"])
    else:
        print("Hook is trusted. Run status to check the shared server.")


def plan(mode, custom):
    """Check files and paths without launching Codex or mutating the host."""
    cli = get_cli(custom)
    a = load_runtime(SOURCE)
    a.HERE = BASE
    group = a.hook_group()
    hook_path = CODEX_HOME / "hooks.json"
    before = current(hook_path)
    after = merge(before, group)
    already = BASE.exists()
    if already:
        installed = load_installed()
        inspect_path(installed.SETTINGS, private=True)
        cfg = installed.read(installed.SETTINGS)
        require(
            cfg.get("quota_mode") == mode
            and cfg.get("codex") == str(cli)
            and cfg.get("codex_home") == str(CODEX_HOME.resolve())
            and cfg.get("cli_hash") == installed.r.digest(cli),
            "Existing installation differs. Inspect status before changing anything.",
        )
    command = group["hooks"][0]["command"]
    change = before != after or not already
    RESULT.update(
        state="PLAN",
        next="install" if change else "status",
        mode=mode,
        would_change=change,
        hook_command=command,
        directory=str(BASE),
        hook_file=str(hook_path),
        cli=str(cli),
    )
    print("Dry run. No account query or changes.")
    print("Mode", mode, "CLI", cli)
    print("Hook file", hook_path)
    print("PostModelRequest", command)
    print("Ready to install." if change else "Already configured. Run status to verify.")


def install(mode, custom):
    cli = get_cli(custom)
    blobs = {name: pinned(SOURCE / name) for name in PIN}
    created = []
    try:
        if BASE.exists():
            require(
                (BASE / "auto/settings.json").is_file(),
                "Installation folder already exists. Inspect it first.",
            )
        for folder in (BASE, BASE / "auto"):
            if not folder.exists():
                folder.mkdir(mode=0o700 if os.name == "posix" else 0o777)
                created.append(folder)
            inspect_path(folder, True, True)
        for name, data in blobs.items():
            target = BASE / name
            if not target.exists():
                with target.open("xb") as out:
                    created.append(target)
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
        a = load_installed()
        cfg = dict(
            codex=str(cli),
            codex_home=str(CODEX_HOME.resolve()),
            cli_hash=a.r.digest(cli),
            script_hash=PIN["auto_resume.py"],
            quota_mode=mode,
        )
        with a.connection(cfg) as srv:
            tag, snap = a.r.read_account(srv)
            print(a.r.quota_display(snap, mode, time.time()))
        cfg["account"] = tag
        configure(a, cfg, CODEX_HOME / "hooks.json")
    except Exception:
        for p in reversed(created):
            if p.is_dir():
                if not any(p.iterdir()):
                    p.rmdir()
            elif not p.is_symlink() and p.is_file() and p.read_bytes() == blobs[p.name]:
                p.unlink()
        raise


def status(a, cfg):
    print("Mode", cfg["quota_mode"])
    RESULT.update(mode=cfg["quota_mode"], jobs=[])
    for tid, job in a.records().items():
        waiting = job["phase"] == "waiting"
        RESULT["jobs"].append(
            dict(
                thread_id=tid,
                phase=job["phase"],
                blocked_minutes=job.get("blocked_windows", []),
                recheck_at=job.get("due") if waiting else None,
                server_missing=bool(waiting and job.get("server_missing")),
            )
        )
        windows = {300: "5h", 10080: "weekly"}
        blocked = "+".join(windows.get(n, "?") for n in job.get("blocked_windows", []))
        print(
            tid,
            job["phase"],
            blocked,
            a.r.iso(job["due"]) if waiting else "",
            "(waiting for shared server)" if waiting and job.get("server_missing") else "",
        )
    if (a.ROOT / "error.json").exists():
        err = a.read(a.ROOT / "error.json")
        RESULT["last_error"] = {"kind": err["kind"], "time": err["time"]}
        print("Last observer error", err["kind"], a.r.iso(err["time"]))
    if not cfg.get("key"):
        RESULT.update(state="OFF", next="inspect_installation")
        print("OFF  New submissions are disabled.")
        return 1
    with a.connection(cfg) as srv:
        state = a.trust(srv)
    if state != "trusted":
        RESULT.update(
            state="NEEDS_TRUST",
            next="user_review_hooks",
            trust=state,
            hook_command=a.hook_group()["hooks"][0]["command"],
        )
        print("NEEDS_TRUST", state, "Open /hooks in Codex and review PostModelRequest.")
        print(a.hook_group()["hooks"][0]["command"])
        return 1
    if not a.shared(cfg):
        RESULT.update(state="WAIT_SERVER", next="open_local_codex")
        print("WAIT_SERVER  Open Codex on this machine, then check again.")
        return 1
    with a.live(cfg) as srv:
        require(a.trust(srv) == "trusted", "The shared server has not loaded the trusted hook yet.")
        tag, snap = a.r.read_account(srv)
        require(tag == cfg["account"], "Account or workspace changed.")
        now = time.time()
        print(a.r.quota_display(snap, cfg["quota_mode"], now))
        due = a.r.quota(snap, now, cfg["quota_mode"])
        RESULT.update(
            state="READY",
            next="none",
            quota_available=not due,
            recheck_at=due or None,
            windows=[
                {
                    "minutes": w["windowDurationMins"],
                    "used_percent": w["usedPercent"],
                    "resets_at": (
                        w["resetsAt"]
                        if type(w.get("resetsAt")) in (int, float)
                        and 0 < w["resetsAt"] < now + 366 * 86400
                        else None
                    ),
                }
                for w in a.r.windows_for(snap, cfg["quota_mode"])[1]
            ],
        )
    print("READY  Trusted hook and shared server verified. No task was sent.")
    return 0


def uninstall(a, cfg):
    path = CODEX_HOME / "hooks.json"
    before = current(path)
    after = merge(before, a.hook_group(), remove=True, created=cfg["new_file"])
    with a.locked():
        cfg["key"] = ""
        a.write(a.SETTINGS, cfg)
        replace_hook(path, before, after)
    for name in ("jobs.json", "error.json", "settings.json", "lock"):
        p = a.ROOT / name
        if p.exists():
            inspect_path(p, private=True)
            p.unlink()
    if not any(a.ROOT.iterdir()):
        a.ROOT.rmdir()
    for name in PIN:
        p = BASE / name
        pinned(p)
        p.unlink()
    if not any(BASE.iterdir()):
        BASE.rmdir()
    print("Hook removed. Already queued messages remain in Codex.")
    RESULT.update(state="REMOVED", next="none", changed=True)


def check():
    for name in PIN:
        pinned(SOURCE / name)
    total = skipped = 0
    for test in ("test_runner.py", "test_auto.py", "test_manage.py"):
        proc = subprocess.run(
            [*PY, str(SOURCE / test)], cwd=SOURCE, capture_output=True, timeout=120
        )
        summary = proc.stderr.decode("utf-8", errors="replace")
        print(summary.rstrip())
        found = re.search(r"Ran (\d+) tests", summary)
        require(
            proc.returncode == 0 and found and int(found[1]) > 0,
            f"Tests failed in {test}. Run check without --json for details.",
        )
        total += int(found[1])
        skip = re.search(r"skipped=(\d+)", summary)
        skipped += int(skip[1]) if skip else 0
    RESULT.update(
        state="CHECKED", next="none", tests=total, skipped=skipped, passed=total - skipped
    )
    print("Offline checks passed. No Codex login or model calls required.")


def demo():
    """Exercise the real decision functions on a deterministic, synthetic timeline."""
    source = SOURCE / "runner.py"
    r = types.ModuleType("quota_demo")
    r.__file__ = str(source)
    exec(compile(pinned(source), str(source), "exec"), r.__dict__)
    start, short_reset, week_reset = 9 * 3600, 12 * 3600, 17 * 3600

    def hhmm(t):
        return time.strftime("%H:%M", time.gmtime(t))

    print(f"Offline example at {hhmm(start)}. No messages sent.")
    RESULT.update(
        state="DEMO",
        next="none",
        simulated_at=hhmm(start),
        resets={"5h": hhmm(short_reset), "weekly": hhmm(week_reset)},
        scenarios=[],
    )
    for label, short, week in [
        ("5h full", 100, 40),
        ("Weekly full", 10, 100),
        ("Both full", 100, 100),
    ]:
        snap = {
            "rateLimits": {
                "primary": {
                    "windowDurationMins": 300,
                    "usedPercent": short,
                    "resetsAt": short_reset,
                },
                "secondary": {
                    "windowDurationMins": 10080,
                    "usedPercent": week,
                    "resetsAt": week_reset,
                },
            }
        }
        due, full = r.quota_state(snap, start)
        RESULT["scenarios"].append({"case": label, "blocked_minutes": full, "recheck": hhmm(due)})
        print(f"{label:16}check again at {hhmm(due)}")
    for label, state in [("Task finished", "completed"), ("User stopped", "interrupted")]:
        require(not r.exhausted({"status": state}), "Invalid terminal decision.")
        RESULT["scenarios"].append({"case": label, "blocked_minutes": [], "recheck": None})
        print(f"{label:16}leave the thread alone")


def main(argv):
    parser = argparse.ArgumentParser(
        description="Resume Codex tasks after a confirmed quota reset.",
        epilog="Append --json to any command for a single machine-readable response.",
    )
    commands = parser.add_subparsers(dest="cmd", required=True)
    setup = commands.add_parser("install", help="Register the local PostModelRequest hook")
    setup.add_argument("--mode", choices=("auto", "weekly"), default="auto")
    setup.add_argument("--codex", help="Trusted absolute path to the official CLI")
    setup.add_argument(
        "--dry-run", action="store_true", help="Inspect setup without writing or launching Codex"
    )
    commands.add_parser("status", help="Read hook, queue and account status")
    commands.add_parser("cancel", help="Cancel an unsent wait").add_argument(
        "thread_id", type=uuid.UUID
    )
    commands.add_parser("uninstall", help="Cancel waits and remove this hook and its files")
    commands.add_parser("check", help="Run isolated offline checks without installing")
    commands.add_parser("demo", help="Preview five outcomes without installing or signing in")
    args = parser.parse_args(argv)
    RESULT["command"] = args.cmd
    if args.cmd == "demo":
        demo()
        return 0
    if args.cmd == "check":
        check()
        return 0
    if os.name == "posix":
        require(os.geteuid() != 0, "Run as your ordinary Codex user.")
        os.umask(0o077)
    require(CODEX_HOME.is_absolute(), "CODEX_HOME must be an absolute path.")
    inspect_path(HOME, True)
    inspect_path(CODEX_HOME, True)
    if args.cmd == "install":
        if args.dry_run:
            plan(args.mode, args.codex)
        else:
            install(args.mode, args.codex)
        return 0
    if not BASE.exists():
        RESULT.update(
            state="OFF", next="none" if args.cmd == "uninstall" else "install", changed=False
        )
        print("OFF  No installation found.")
        return 0 if args.cmd == "uninstall" else 1
    a = load_installed()
    inspect_path(a.SETTINGS, private=True)
    cfg = a.read(a.SETTINGS)
    require(Path(cfg["codex_home"]) == CODEX_HOME.resolve(), "Use the original CODEX_HOME.")
    if args.cmd == "status":
        return status(a, cfg)
    if args.cmd == "cancel":
        tid = str(args.thread_id)
        with a.locked():
            jobs = a.records()
            require(jobs.get(tid, {}).get("phase") == "waiting", "No pending wait for that thread.")
            jobs[tid]["phase"] = "cancelled"
            a.write(a.ROOT / "jobs.json", jobs)
        print("Cancelled the pending wait for", tid)
        RESULT.update(state="CANCELLED", thread_id=tid, next="none")
    if args.cmd == "uninstall":
        uninstall(a, cfg)
    return 0


def cli(argv):
    machine = "--json" in argv and not set(argv).intersection({"-h", "--help"})
    RESULT.clear()
    RESULT.update(schema_version=1)
    try:
        with contextlib.ExitStack() as stack:
            if machine:
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            code = main([x for x in argv if x != "--json"])
    except SystemExit as exc:
        if not machine:
            raise
        code = exc.code or 0
        RESULT.update(state="USAGE", next="read_help")
    except Exception as exc:
        code = 1
        error = str(exc) or type(exc).__name__
        RESULT.update(state="ERROR", next="inspect_error", error=error)
        if not machine:
            print(error, file=sys.stderr)
    if machine:
        print(json.dumps(dict(RESULT, exit_code=code), ensure_ascii=True))
    return code


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))
