---
name: codex-quota-resume
description: Install, inspect, cancel a pending wait, or remove the local Codex Quota Resume hook for 5-hour and weekly usage limits. Use for managing this tool or setting up quota recovery on a requested host.
---

# Codex Quota Resume

Use the checkout containing this file. Run `python -I -B -S -X utf8 manage.py COMMAND --json` from that directory. Substitute `python3` on Linux. Use the same interpreter during setup, verification and removal. The CLI returns one JSON object. Read `state` even if the exit code is nonzero.

## Installation

- Work on the host the user named, under that person's ordinary Codex account. If asked for an evaluation only, run `demo` or `check` and stop. The hook is user-wide. It applies to new eligible local chats across projects.
- Review the installer, hook and runtime. Run `check` and `install --dry-run`. A plan reads local paths and checks for conflicts. It makes no account request. If another hook, unexpected hash or unsafe directory appears, preserve it and explain the conflict.
- For an authorized install, use `install` if the plan requires changes. Default `auto` covers both supported windows. Use `--mode weekly` on both planning and installation only for a weekly-only preference. Keep the checkout for later management.
- At `NEEDS_TRUST`, show the user the exact `hook_command` locally. Ask them to open `/hooks` in Codex on that host and review only the matching `PostModelRequest`. Never edit trust records, auto-approve prompts or use bypass flags. Stop there until the user has reviewed it.
- Run `status` after approval. Only `READY` confirms the hook is trusted and the shared server responded with the expected account. Report the host, mode and usable windows. Read `quota_available` separately. If false, convert `recheck_at` from Unix seconds to the host's local time and describe it as a recheck. Do not schedule a second agent to send a continuation.

## Other requests

For status-only requests run `status`. If `WAIT_SERVER` appears, ask the user to open the local Codex client. Do not restart a daemon with active work. If the user requests a cancellation, run `cancel THREAD_ID` only against the requested waiting thread. Never resend a message to test an uncertain queue. For authorized removal, run `uninstall` from the matching release and check for `OFF` with `status`. A message already in the Codex queue must be managed in Codex.

Keep paths and thread IDs local. Do not read credentials, export session history, grant permissions, switch accounts or run a paid model task for verification. See [security notes](SECURITY.md) for the files involved.
