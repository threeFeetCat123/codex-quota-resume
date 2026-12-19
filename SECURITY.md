# Security and privacy

This tool can queue another turn in an existing Codex conversation. Review the code before trusting its hook. Choose a user account, interpreter, Codex installation and workspace you control. Do not use unattended continuation for tasks with irreversible effects unless the task can safely resume and you can verify the outcome.

## What changes

| Location | Contents |
| --- | --- |
| `$CODEX_HOME/hooks.json` | One user-level `PostModelRequest` command. The default location is `~/.codex/hooks.json`. The installer retains other entries, though formatting can change. |
| `~/.codex-quota-resume/` | Pinned copies of `runner.py` and `auto_resume.py`. |
| `~/.codex-quota-resume/auto/` | Local settings, CLI and script hashes, an account fingerprint, thread and turn identifiers, timing, quota windows, a project and goal fingerprint, state and error categories. |
| `data/` in the source checkout | Only used by the optional manual runner. May include prompts and responses. |

The hook receives model-attempt events from Codex. The automatic workflow does not copy the user prompt or retain raw error text. It requests metadata for a specific thread, the latest turn with items omitted, the goal and queue state. Those API responses may contain private data in memory. Treat the state directory and CLI output as private, including JSON fields such as local paths and thread IDs.

The Python code uses the official local Codex CLI, its stdio API and its shared control socket. It does not read `auth.json`, run a public listener, send telemetry to this project, install packages, grant approvals or fetch updates. Codex still contacts its service and can use the plugins, tools, credentials and permissions configured by the user. A continuation can consume paid usage and can write to a workspace under the session's policy.

## Failure boundaries

- The worker verifies an eligible failed turn, a full quota window and an unchanged account before it waits. It checks again after the reset and records its intent before writing to the shared queue. Concurrent user input can still arrive between the last check and the write.
- A stopped worker can leave stale records. Old records are pruned on later writes after 35 days. At most eight submissions are attempted per retained thread record. There is no automatic restart after reboot.
- Hash checks help detect accidental changes and version drift. They cannot protect a user who runs a modified installer or grants another process write access to the interpreter, scripts, configuration or parent directories. Local SHA-256 values are not a publisher signature.
- Review `/hooks` on every machine. The hook runs for the user across projects. Do not copy trust records or bypass hook review. A stopped goal, a changed task or an uncertain write should be inspected in Codex.

## Scan record

On 2026-12-19, a local Microsoft Defender Antivirus custom scan reported **no threats found** for the six Python files in [SHA256SUMS](SHA256SUMS). The command-line utility reported file version `4.18.25080.5`. The security intelligence version was unavailable. This result covers those files at the time of the scan. It does not cover the Python or Codex binaries, local settings, CI infrastructure or future commits. There has been no independent security audit.

To repeat on Windows PowerShell from a clean checkout, review the manifest, then run the following.

```powershell
$scanner = Join-Path $env:ProgramFiles 'Windows Defender\MpCmdRun.exe'
Get-Content -LiteralPath .\SHA256SUMS | ForEach-Object {
    $hash, $file = $_ -split '  ', 2
    if ($file -notmatch '^[a-z_]+\.py$') { throw 'Unexpected filename' }
    if ((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $hash) { throw "Changed file $file" }
    & $scanner -Scan -ScanType 3 -File (Resolve-Path -LiteralPath $file).Path -DisableRemediation
    if ($LASTEXITCODE -ne 0) { throw "Review the scan result for $file" }
}
```

On Linux run `sha256sum -c SHA256SUMS` to check the file hashes. A matching hash only verifies the bytes against this manifest. A test run checks behavior using synthetic data. Neither guarantees safety or a successful live reset.

## Reporting a concern

If GitHub shows **Report a vulnerability** on this repository's Security tab, use it for private disclosure. Otherwise open an issue requesting a private contact channel without posting sensitive details. Never include account identifiers, tokens, chat history, private paths or working credentials.
