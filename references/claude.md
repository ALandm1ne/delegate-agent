# Claude Code Backend (`claude -p`)

Use this reference when delegating tasks to the local Claude Code CLI (`claude` non-interactive `--print` mode).

## 1. Permission & Workspace Controls

- Run from the target project's absolute directory (`cwd`) so Claude Code resolves project context and confines workspace edits accurately. Note that `-p` skips the interactive trust dialog—only run in user-authorized project directories.
- Always pair `-p` with `--permission-prompts none` so unattended runs fail closed instead of hanging on an unanswered interactive permission prompt:
  - **Read-only review / architecture audit (default)**:
    `--permission-mode plan --permission-prompts none`
  - **Scoped file edits (default for coding)**:
    `--permission-mode acceptEdits --permission-prompts none`
    - Restrict shell/tool surface explicitly with `--allowedTools` / `--disallowedTools` when appropriate (for example `--allowedTools "Read Edit Bash(pytest *)"` or `--disallowedTools "Bash(git push *)"`).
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

```bash
# Initial run
python3 scripts/delegate.py run \
  --backend claude \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --spec-file /tmp/claude-spec.md

# With tool restrictions and isolated worktree
python3 scripts/delegate.py run \
  --backend claude \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --worktree feat-refactor \
  --disallowed-tools "Bash(git push *)" \
  --spec-file /tmp/claude-spec.md

# Stateful rework using the returned session_id
python3 scripts/delegate.py resume \
  --backend claude \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --session-id "<SESSION_ID>" \
  --spec-file /tmp/claude-followup.md
```

(On Windows PowerShell, replace `python3` with `python`. Pass `--fork-session` on `resume` if you want to keep the prior checkpoint intact while branching a retry.)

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
