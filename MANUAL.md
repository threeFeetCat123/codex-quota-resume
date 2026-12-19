# Running one explicit job

Use this separate entry point if you want to submit one task from a terminal. It can wait **before** submitting when the account is already exhausted. The automatic hook is optional. It ignores threads that identify themselves as manual runner jobs.

Use a private checkout outside your project. Run commands from that checkout with Python 3.10 or newer. On Linux substitute `python3` if needed.

```sh
python -I -B -S -X utf8 runner.py quota
python -I -B -S -X utf8 runner.py start --project /path/to/project "Review the tests and list gaps"
python -I -B -S -X utf8 runner.py status
```

Replace the example project path. Start defaults to read-only and checks the sandbox returned by Codex. Add `--write` to request workspace writes. This can change files. Codex must report the requested sandbox with shell network access off. Codex itself still needs network access to the service.

| Option | Use |
| --- | --- |
| `--file task.txt` | Supply UTF-8 instructions instead of putting them in shell history. |
| `--quota-mode auto` | Monitor supported 5-hour and weekly windows. The environment variable `CODEX_RUNNER_QUOTA` can change the manual default. |
| `--quota-mode weekly` | Require the weekly window. |
| `--model NAME` | Ask for a specific model. |
| `--codex PATH` | Select a trusted absolute path to the CLI. |
| `--limit 8` | Limit continuations. The range is 1 through 100. |
| `--foreground` | Keep the worker attached for use inside a process manager. |

## Job lifecycle

1. Run `status` after starting. The detached worker must stay alive on the same machine.
2. Run `stop` to request termination. It cannot undo completed operations.
3. Use `recover` only for a waiting job whose worker exited. It checks file hashes and identity before attempting to continue. Inspect the original thread for a worker lost during submission or execution.
4. After checking results and confirming the worker exited, run `clear` to delete the manual job record and allow a new job. It leaves a lock file and does not delete Codex history.

The checkout's `data/job.json` can contain the prompt before acknowledgement, project path, account fingerprint, thread IDs and latest response. Keep it private. The hook uninstaller does not clear this directory.

A completed turn tells you that Codex stopped normally. Verify that the project itself meets your requirements.
