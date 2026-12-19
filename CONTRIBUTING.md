# Contributing

Start with a failing offline test. A useful bug report gives the OS, Python and Codex versions, quota mode, expected transition and actual transition. Replace thread IDs, user paths, timestamps and messages with synthetic examples. Never attach credentials or raw chat logs.

## Local checks

```sh
python -I -B -S -X utf8 manage.py check
python -I -B -S -X utf8 manage.py demo --json
git diff --check
```

All runtime and test modules use the Python standard library. Keep source as UTF-8 with LF line endings. Use isolated fixture directories for account responses, job storage and hook registration. Do not start a real task to prove a retry path.

## Changing the runtime

1. Edit `runner.py` and its tests. Recompute its SHA-256 and update `RUNNER_SHA` in `auto_resume.py`.
2. After editing the hook, recompute both runtime hashes and update `PIN` in `manage.py`. Review the diff before accepting any checksum change.
3. Run the checks again. Update `SHA256SUMS` for a release, then repeat and date any scan you report. A previous scan covers only its listed file hashes.

```sh
python -I -B -S -X utf8 -c "import hashlib,pathlib; print(*(hashlib.sha256(p.read_bytes()).hexdigest()+'  '+p.name for p in sorted(pathlib.Path('.').glob('*.py'))),sep='\n')"
```

Preserve the distinction between a completed task, an interrupted turn and a usage-limit failure. Keep the last-turn check and the durable pre-send record. Do not retry an unacknowledged queue write. Document any changes to stored data, required permissions or the [agent interface](AGENTS.md).

For security reports, see [SECURITY.md](SECURITY.md).
