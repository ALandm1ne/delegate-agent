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

## 3. Workspace & Sandbox Flags

Always bind the target directory explicitly via `-C "<abs_working_dir>"`:

- **Read-only review / audit (default)**:
  `-C "<abs_working_dir>" -s read-only` (or `codex exec review` for repository diff review).
- **Scoped implementation (default for edits)**:
  `-C "<abs_working_dir>" -s workspace-write`
  - Add `--add-dir "<extra_dir>"` only for explicitly authorized sibling directories.
  - Add `--worktree` when changes should be isolated in a managed Git worktree rather than modifying the active checkout in place.
  - Add `--skip-git-repo-check` only when the authorized target directory is legitimately outside a Git repository.
- **Restricted flags**: Never pass `-s danger-full-access` or `--dangerously-bypass-approvals-and-sandbox` without explicit user authorization for that specific run.

## 4. Preferred Launch (`scripts/delegate.py`)

Resolve `scripts/delegate.py` relative to the installed `delegate-agent` skill directory (not the target repo):

```bash
DELEGATE_PY="$HOME/.agents/skills/delegate-agent/scripts/delegate.py"

# Initial run (runner passes --json for structured thread_id/error capture plus -o for final prose)
python3 "$DELEGATE_PY" run \
  --backend codex \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --spec-file /tmp/codex-spec.md

# With user-confirmed high reasoning tier
python3 "$DELEGATE_PY" run \
  --backend codex \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --model "<model_slug>" \
  --effort xhigh \
  --confirm-high-tier \
  --spec-file /tmp/codex-spec.md

# Multi-turn rework using the returned UUID session_id (pass --receipt to verify inherited cwd/sandbox/tier)
python3 "$DELEGATE_PY" resume \
  --backend codex \
  --cwd /abs/path/to/repo \
  --session-id "<SESSION_UUID>" \
  --receipt "<PRIOR_RECEIPT_JSON>" \
  --spec-file /tmp/codex-followup.md
```

(On Windows PowerShell, use `python` and put the command on one line or use backtick `` ` `` for line continuation. Note that `--worktree` on Codex takes no custom name, and `resume` requires an explicit UUID—flag-like values such as `--last` are rejected.)

## 5. Raw CLI Patterns (Fallback Without Runner)

Write the Execution Spec to a UTF-8 scratch file (`<scratch_dir>/codex-prompt.md`) and pipe it via stdin (`-`) so quotes, `$`, and code fences are never mangled by the shell.

### macOS / Linux (POSIX)

```bash
codex exec -C "<abs_working_dir>" -s workspace-write \
  -o "<scratch_dir>/codex-last.md" - < "<scratch_dir>/codex-prompt.md"

# Stateful rework
codex exec resume "<SESSION_UUID>" \
  -o "<scratch_dir>/codex-last.md" - < "<scratch_dir>/codex-followup.md"
```

### Windows (PowerShell)

```powershell
Get-Content -Raw -Encoding UTF8 "<scratch_dir>/codex-prompt.md" |
  codex exec -C "<abs_working_dir>" -s workspace-write -o "<scratch_dir>/codex-last.md" -

# Stateful rework
Get-Content -Raw -Encoding UTF8 "<scratch_dir>/codex-followup.md" |
  codex exec resume "<SESSION_UUID>" -o "<scratch_dir>/codex-last.md" -
```

- For **manual/raw CLI** calls, omit `--json` if you only want clean human logs and read `<scratch_dir>/codex-last.md`; `scripts/delegate.py` passes `--json` automatically so it can parse `thread.started`, `turn.completed`, and `turn.failed` JSONL events reliably while keeping raw logs out of main-agent context.
- Prefer an explicit `<SESSION_UUID>` over `--last` so parallel or manual user sessions in the same repository are never mixed up.
- `codex exec resume` reuses the original session's workspace and sandbox (`inherited_unverified` in runner summary); if `-C` or `-s` must change, start a fresh `codex exec` session instead.
- Background long-running tasks with a notification timeout (e.g., `300`–`600` seconds) instead of polling in a loop.
