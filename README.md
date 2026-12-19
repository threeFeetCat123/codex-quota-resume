# Codex Quota Resume

**Keep working in the same Codex thread after a 5-hour or weekly quota reset.**

[简体中文](README.zh-CN.md) · [Agent instructions](AGENTS.md) · [Security and scan notes](SECURITY.md) · [MIT](LICENSE)

Start a task in Codex as usual. If a quota limit interrupts it, this local hook waits for the reset, checks the original thread again, then queues one visible continuation. If you already took over, the hook steps aside.

Windows and Linux · Python 3.10+ · Standard library only · No auto-updater

## Give this to your coding agent

```text
Install https://github.com/threeFeetCat123/codex-quota-resume on this machine.
Review the code, follow AGENTS.md, run the offline checks and preview the changes.
Use auto mode for 5-hour and weekly limits. Leave hook trust to me.
After I approve it, verify READY without sending a model task.
```

You only need to review one hook in Codex. Then start new tasks the way you normally do. For a preview alone, ask the agent to run `manage.py demo --json`. The repository also ships a [reusable skill](SKILL.md).

## Try it without a Codex account

```sh
git clone https://github.com/threeFeetCat123/codex-quota-resume.git
cd codex-quota-resume
python -I -B -S -X utf8 manage.py demo
```

Use `python3` on Linux if needed. The demo runs the quota logic on a simulated day with reset times of noon and 5 pm.

```text
Offline example at 09:00. No messages sent.
5h full         check again at 12:01
Weekly full     check again at 17:01
Both full       check again at 17:01
Task finished   leave the thread alone
User stopped    leave the thread alone
```

The times come from the server in real use. A reset time triggers a **fresh check**, never an unconditional send.

## Install once on each machine

You need the official [Codex CLI](https://learn.chatgpt.com/docs/developer-commands), ChatGPT sign-in, local hooks and a running Codex shared server. This project targets the app-server protocol in **Codex 0.179.0**. The queue API is experimental. Other versions can change the protocol.

1. Review [what runs](auto_resume.py) and [what gets installed](manage.py). Keep this checkout outside the project you ask Codex to edit.
2. Run the offline tests and install from your ordinary user account.

   ```sh
   python -I -B -S -X utf8 manage.py check
   python -I -B -S -X utf8 manage.py install --dry-run
   python -I -B -S -X utf8 manage.py install
   ```

3. Start `codex`, enter `/hooks` and review the user-level `PostModelRequest` command. Trust it only if it points to your Python executable and `~/.codex-quota-resume/auto_resume.py event`. [Codex records your approval](https://learn.chatgpt.com/docs/hooks#review-and-trust-hooks).
4. Run `python -I -B -S -X utf8 manage.py status`. Look for `READY`, then **start a new conversation**. The hook does not take over old threads.

The installer merges a single entry into `$CODEX_HOME/hooks.json` (normally `~/.codex/hooks.json`). It uses the CLI to read your account and limits. There is no package download, background service installation, SSH dependency or automatic approval.

For a [remote project](https://learn.chatgpt.com/docs/remote-connections), run setup on the host where Codex runs. Each machine handles only its own threads, even if both use the same account. Do not sync the state directories.

### Choose the limits to watch

| Install option | When a quota failure qualifies |
| --- | --- |
| `install` or `install --mode auto` | A reported 300-minute **or** 10,080-minute window reaches 100%. If both are full, wait for the later reset. |
| `install --mode weekly` | Only a full 10,080-minute window qualifies. |

A weekly-only account works with the default. No plan names or primary/secondary slot order are assumed. If the CLI is outside your PATH, use `install --codex /absolute/path/to/codex`. On Windows, use the path to `codex.exe` and a Python executable path without spaces.

## When will it send a message?

The [post-request hook](https://learn.chatgpt.com/docs/hooks) can fire for an internal retry. The worker checks all of the following before continuing.

- The original main thread belongs to the current local account. The last turn has the same ID, status `failed` and error code `usageLimitExceeded`.
- A supported quota window was actually full. After waiting, every previously exhausted window is visible again, no monitored window is full and ordinary usage is allowed.
- The account, project, model and goal still match. The thread is idle or otherwise eligible, with no new turn and no queued user message. The shared server still trusts this hook.

The worker records the attempt before writing to the [Codex queue](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/tui/src/session_queue_commands.rs). It asks Codex to check work already done, avoid duplicate external actions and reply in your language. An ambiguous acknowledgement stops automatic retries for that failure.

**It will not continue** a normal completion, manual interruption, archived conversation, subagent, fork, unrelated error or unsupported limit. A request blocked before Codex creates a failed model event may never reach the hook.

## Control a pending wait

Run these commands from the checkout. Use the thread ID printed by `status`.

```sh
python -I -B -S -X utf8 manage.py status
python -I -B -S -X utf8 manage.py cancel THREAD_ID
python -I -B -S -X utf8 manage.py uninstall
```

| Status | What to do |
| --- | --- |
| `NEEDS_TRUST` | Inspect the exact command under `/hooks`. |
| `WAIT_SERVER` | Open Codex on this machine and check again. |
| `waiting` | The worker recorded a limit. You can cancel before submission. |
| `skipped` or `cancelled` | No continuation was sent for that wait. |
| `queued` | Codex accepted the message. Check the thread for progress. |
| `sending`, `queued_check` or `review` | Inspect the original queue and thread before trying again. |

Uninstall removes this hook and its local records. It cannot recall an accepted message. To change modes or update, finish or cancel waits, uninstall **with the original checkout and interpreter**, then install the reviewed version.

## Limits and verification

- Keep the host and worker alive. A reboot, process cleanup at logout or a killed worker can leave a stale `waiting` record. No boot service is installed.
- The worker adds 60 seconds to a valid reset time and waits at least 90 seconds after confirmation. Missing or stale reset times cause a five-minute recheck. Each retained thread record allows up to eight continuation attempts.
- A continuation starts a new turn under Codex's current permissions. It can consume quota or credits. There is a small race between the final check and enqueueing. Use resumable tasks and verify external effects yourself.
- The [offline tests](test_auto.py) simulate reset boundaries and interruption scenarios. In an isolated Windows test, Codex 0.179.0 recorded a simulated quota failure and completed a new turn in the same thread after a queued continuation. A real exhausted account crossing a reset has **not** been verified end to end.
- On 2026-12-19 Microsoft Defender reported no threats in the six Python files in [SHA256SUMS](SHA256SUMS). See [scan scope and reproduction steps](SECURITY.md#scan-record). There has been no independent security audit.
- For an explicit single job, see the [optional manual runner](MANUAL.md).

Independent community project. Not affiliated with, sponsored by or endorsed by OpenAI. No account switching or quota bypass. The [MIT license](LICENSE) includes the warranty disclaimer.

If this saved you a late-night quota check, a star helps other Codex users find it.
