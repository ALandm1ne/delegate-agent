# Claude Code Backend (`claude -p`)

Use this reference when delegating tasks to the local Claude Code CLI (`claude` non-interactive `--print` mode).

## 1. Permission & Workspace Controls

- Run from the target project's absolute directory (`cwd`) so Claude Code resolves project context and confines workspace edits accurately. Note that `-p` skips the interactive trust dialog—only run in user-authorized project directories.
- **Isolation note**: `--permission-mode plan` / `acceptEdits` enforces Claude Code's permission policy (`permission_mode_only`), not an OS-level filesystem sandbox.
- Always pair `-p` with `--permission-prompts none` (requires Claude Code `v2.1.259+`) so unattended runs fail closed instead of hanging on an unanswered interactive permission prompt:
  - **Read-only review / architecture audit (default)**:
    `--permission-mode plan --permission-prompts none`
  - **Scoped file edits (default for coding)**:
    `--permission-mode acceptEdits --permission-prompts none`
    - **Tool availability vs. auto-allow rules**: Use `--tools` to restrict which built-in tools are *available* at all (e.g. `--tools "Read,Grep,Glob"` or `--tools ""` for none). Use `--allowedTools` / `--disallowedTools` for permission allow/deny rules (e.g. `--disallowedTools "Bash(git push *)"`). Do not mistake `--allowedTools` for a tool-availability allowlist.
    - Add `--add-dir "<extra_dir>"` only for explicitly authorized additional directories.
    - Add `-w "<branch_or_slug>"` (`--worktree`) to isolate modifications in a dedicated Git worktree.
- **Restricted flags**: Never pass `--dangerously-skip-permissions` or `--permission-mode bypassPermissions` without explicit user authorization for that run.

## 2. Model & Effort Tiers

- **Default**: Omit `--model` and `--effort` to inherit the user's configured Claude Code defaults unless specified.
- **Explicit override** (only when requested or confirmed by the user):
  - `--model <alias_or_name>` (e.g., `sonnet`, `opus`, or full model ID).
  - `--effort <level>` (`low`, `medium`, `high`, `xhigh`, `max`).
  - Elevating to `xhigh` / `max` or switching to a higher-cost model tier without user instruction requires prior user confirmation.

## 3. Preferred Launch (`scripts/delegate.py`)

Resolve `scripts/delegate.py` relative to the installed `delegate-agent` skill directory (not the target repo):

```bash
DELEGATE_PY="$HOME/.agents/skills/delegate-agent/scripts/delegate.py"

# Initial run
python3 "$DELEGATE_PY" run \
  --backend claude \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --spec-file /tmp/claude-spec.md

# With tool restrictions and isolated worktree
python3 "$DELEGATE_PY" run \
  --backend claude \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --worktree feat-refactor \
  --tools "Read,Edit,Write,Bash" \
  --disallowed-tools "Bash(git push *)" \
  --spec-file /tmp/claude-spec.md

# Stateful rework using the returned session_id
python3 "$DELEGATE_PY" resume \
  --backend claude \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --session-id "<SESSION_ID>" \
  --spec-file /tmp/claude-followup.md
```

(On Windows PowerShell, use `python` and backtick `` ` `` or a single line. Pass `--fork-session` on `resume` only if you want to branch a retry without modifying the prior checkpoint. When passing `--receipt` on `resume` without `--mode`, the runner inherits the prior run's permission mode—inheriting `unsafe-full-access` still requires `--confirm-unsafe`, and passing `--mode read-only` downgrades explicitly. Note: `claude --effort` supports `low`, `medium`, `high`, `xhigh`, `max`—not `ultra`.)

## 4. Raw CLI Patterns (Fallback Without Runner)

Pipe the UTF-8 Execution Spec via stdin and prefer `--output-format json` so you can capture structured metadata (`session_id`, `result`, `is_error`) alongside the final text.

### macOS / Linux (POSIX)

```bash
(
  cd "<abs_working_dir>" &&
  claude -p --permission-mode acceptEdits --permission-prompts none \
    --output-format json < "<scratch_dir>/claude-prompt.md" \
    > "<scratch_dir>/claude-result.json"
)

# Stateful rework
(
  cd "<abs_working_dir>" &&
  claude -p --resume "<session_id>" --permission-mode acceptEdits \
    --permission-prompts none --output-format json \
    < "<scratch_dir>/claude-followup.md" > "<scratch_dir>/claude-result.json"
)
```

### Windows (PowerShell)

```powershell
Set-Location "<abs_working_dir>"
Get-Content -Raw -Encoding UTF8 "<scratch_dir>/claude-prompt.md" |
  claude -p --permission-mode acceptEdits --permission-prompts none --output-format json > "<scratch_dir>/claude-result.json"

# Stateful rework
Set-Location "<abs_working_dir>"
Get-Content -Raw -Encoding UTF8 "<scratch_dir>/claude-followup.md" |
  claude -p --resume "<session_id>" --permission-mode acceptEdits --permission-prompts none --output-format json > "<scratch_dir>/claude-result.json"
```

- Always inspect `is_error`, process exit code, `stderr`, `git diff`, and test results independently before reporting back to the user.
