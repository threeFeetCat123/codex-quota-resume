# Agent entry point

For installing, checking, cancelling or removing this tool, read [SKILL.md](SKILL.md). A request to review the project or fix code does not authorize hook installation.

## CLI contract

Run `python -I -B -S -X utf8 manage.py <command> --json` in this checkout. Python 3.10+ is sufficient. Use `python3` if needed. No pip installation. Each invocation writes one JSON object with `schema_version`, `state`, `next` and `exit_code`. Parse stdout even on a nonzero exit. Help output is human-readable.

| Command | Expected states | Interpretation |
| --- | --- | --- |
| `demo` | `DEMO` | Simulated transitions, no account access |
| `check` | `CHECKED` | Offline test counts in `passed`, `skipped`, `tests` |
| `install --dry-run` | `PLAN` | Read `would_change`, `cli`, `hook_file`, `hook_command` |
| `install` | `NEEDS_TRUST`, `INSTALLED` | Registered only. Verify separately. |
| `status` | `READY`, `OFF`, `NEEDS_TRUST`, `WAIT_SERVER` | Trust, local server, account and windows. Inspect `jobs` if present. |
| `cancel THREAD_ID` | `CANCELLED` | One unsent wait cancelled |
| `uninstall` | `REMOVED`, `OFF` | Local hook removed or already absent |

Exit 0 means the requested operation succeeded. `install` can succeed while user review is pending. Exit 1 signals an error or a status that is not ready. Exit 2 means invalid usage. Treat `ERROR` as a stop signal. Do not retry writes blindly. Never replace user hooks, approve trust or change permissions on your own.

## Reading a status response

`READY` means the hook is operational. Check `quota_available` separately before telling the user that quota is available. In `windows`, each entry reports `minutes`, `used_percent` and `resets_at`. The top-level `recheck_at` is a suggested time for a fresh quota check. A waiting job has its own `recheck_at` and `blocked_minutes`. All status timestamps are Unix seconds or null. The demo uses a simulated clock with HH:MM strings.

If a job is `queued`, the server accepted the message. It may still be working. For `sending`, `queued_check` or `review`, ask the user to inspect the thread before another submission. Never infer task completion from the hook status.

## Development

Use [CONTRIBUTING.md](CONTRIBUTING.md) for source pins and validation. Keep tests offline, including fixtures for quota errors. Never use a real user's Codex home for testing. The supported workflow keeps each host independent. Do not add account rotation, unreviewed hook trust or automatic software updates.
