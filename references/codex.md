# Codex Backend (`codex exec`)

Use this reference when delegating tasks to the local OpenAI Codex CLI (`codex`).

## 1. Environment & Endpoint Prerequisite

- User configuration lives in `~/.codex/config.toml` (and any custom local notes in `~/.config/delegate-agent/local.md`, if present).
- If `~/.codex/config.toml` routes requests through a local proxy or custom gateway, verify that the service is running before attributing failures to Codex itself.
- Never print or read auth tokens/credentials. If `codex exec` fails with a connection refusal or upstream auth error, **stop immediately** and report the error to the user—do not edit `config.toml` or switch models on your own.

## 2. Model & Reasoning Effort Tiers

- **Default**: Omit `--model` (`-m`) and `--effort` (`-c model_reasoning_effort=...`) so Codex inherits `~/.codex/config.toml` defaults.
- **Explicit override** (only when requested or confirmed by the user):
  - Model flag: `-m <model_slug>`
  - Reasoning effort flag: `-c 'model_reasoning_effort="<effort>"'` (`low`, `medium`, `high`, `xhigh`, `max`, `ultra`, depending on what the selected model supports).
  - If the user references a personal alias, resolve it from `~/.config/delegate-agent/local.md` (if present) and pass the concrete model/effort flags explicitly.
- **Confirmation gate**: Using `xhigh`, `max`, or `ultra` requires explicit user instruction or confirmation before launch (and before any `resume` turn that would inherit or re-apply those tiers).

## 3. Choose the action and permission boundary

The runner targets the Codex 0.177.4 command surface. Use `--dry-run` to check the plan and inspect local CLI help before using newer flags with an older install.

| Action | Workspace and prompt |
| --- | --- |
| `run` | Passes `-C` and `-s read-only` by default. Choose `--mode workspace-write` for edits. Add authorized roots with repeated `--add-dir`. |
| `resume` | Continue a UUID session with an explicit launch directory and sandbox. Omit `--add-dir` and `--worktree`. |
| `fork` | Branch a UUID under a fresh launch policy. Omit `--add-dir`. Check the new session ID before continuing. |
| `review` | Launch with `-s read-only` from the target checkout. Choose `--uncommitted`, `--base BRANCH`, `--commit SHA` (optional `--title`), or a custom prompt. Omit `--worktree`. |

- The runner sets `-c approval_policy="never"` on `codex exec` for unattended work. Check `soft_denied_warnings` for sandbox provisioning, trust and approval errors even on exit 0.
- For a workspace-write `run`, `--codex-approve-for-me` selects `exec --approve-for-me`. Its preset supplies the sandbox and approval routing. Omit `-s` and the approval override. Full access conflicts with this preset.
- `--unsafe-full-access --confirm-unsafe` disables confinement. A fresh run uses `-s danger-full-access` with the approval override. Other unsafe actions use `--dangerously-bypass-approvals-and-sandbox` without `-s` or the approval override. An unsafe receipt requires renewed confirmation to inherit full access. Select an explicit safe `--mode` to downgrade.
- Only `run` and `fork` accept an unnamed `--worktree`. It conflicts with `--ephemeral`. Each action accepts `--ephemeral` and `--skip-git-repo-check`. Use the Git exception only for an authorized directory. Ephemeral runs leave local artifacts and no resumable session.
- `run`, `resume` and `fork` accept repeated `-i FILE` and `--output-schema FILE`. Image paths cannot contain commas. Put image flags before `--json` so the prompt stays separate. To combine custom review instructions with a diff target, use `run --mode read-only`.

## 4. Runner examples

```bash
runner="$HOME/.agents/skills/delegate-agent/scripts/delegate.py"
python3 "$runner" run --backend codex --cwd /abs/project --mode workspace-write \
  --spec-file /tmp/task.md --stream-progress
python3 "$runner" status --running-only
python3 "$runner" resume --receipt /abs/receipt.json --spec-text "Check the error path."
python3 "$runner" fork --receipt /abs/receipt.json --spec-file /tmp/alternative.md
python3 "$runner" review --cwd /abs/project --base main
python3 "$runner" review --cwd /abs/project --spec-text "Review timeout handling."
```

Use the exact `artifacts.receipt` path. A receipt supplies backend, cwd and session ID, checks explicit values and carries forward `--skip-git-repo-check`. Reconfirm inherited high tiers. Without a receipt, pass all three identifiers. A targeted review receives no stdin. A custom review reads the spec from stdin.

For resume and fork, `receipt_verified` records local receipt validation. It cannot prove where the server saved a session. The runner enforces the launch directory with `-C` and the confined sandbox with `-s`, both before the subcommand. An explicit `--mode` takes precedence over the receipt. Otherwise a safe receipt mode is used, defaulting to `read-only` when no mode is known.

Use `status --cwd /abs/project --running-only` during long turns. Batch requires caller flags `--confirm-unsafe` and `--confirm-high-tier` for the corresponding privileges and `--allow-manifest-overrides` for custom binaries, hooks or patches. Unsafe reviews and writable resumes count as writers.

The 1,800-second timeout applies per job (`--timeout 0` disables it). Inspect `status --run-id ID` for the last command, message and up to 50 distinct changed paths. On timeout, cancellation or a nonzero exit such as an upstream 503, check `activity_summary`, `artifacts.final_message` and `git diff` before any authorized retry. The last recovered message may describe unfinished work.

## 5. Raw CLI Patterns (Fallback Without Runner)

Write the Execution Spec to a UTF-8 scratch file (`<scratch_dir>/codex-prompt.md`) and pipe it via stdin (`-`) so quotes, `$`, and code fences are never mangled by the shell.

### macOS / Linux (POSIX)

```bash
codex exec -C "<abs_working_dir>" -s workspace-write -c 'approval_policy="never"' \
  -o "<scratch_dir>/codex-last.md" - < "<scratch_dir>/codex-prompt.md"

# Stateful rework
codex exec -C "<abs_working_dir>" -s workspace-write -c 'approval_policy="never"' resume -o "<scratch_dir>/codex-last.md" "<SESSION_UUID>" - < "<scratch_dir>/codex-followup.md"
```

### Windows (PowerShell)

```powershell
Get-Content -Raw -Encoding UTF8 "<scratch_dir>/codex-prompt.md" |
  codex exec -C "<abs_working_dir>" -s workspace-write -c 'approval_policy="never"' -o "<scratch_dir>/codex-last.md" -

# Stateful rework
Get-Content -Raw -Encoding UTF8 "<scratch_dir>/codex-followup.md" |
  codex exec -C "<abs_working_dir>" -s workspace-write -c 'approval_policy="never"' resume -o "<scratch_dir>/codex-last.md" "<SESSION_UUID>" -
```

- For **manual/raw CLI** calls, omit `--json` if you only want clean human logs and read `<scratch_dir>/codex-last.md`; `scripts/delegate.py` passes `--json` automatically so it can parse `thread.started`, `turn.completed`, and `turn.failed` JSONL events reliably while keeping raw logs out of main-agent context.
- Prefer an explicit `<SESSION_UUID>` over `--last` so parallel or manual user sessions in the same repository are never mixed up.
