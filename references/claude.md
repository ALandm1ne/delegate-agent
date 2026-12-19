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

# Resume in place or branch the session
python3 "$DELEGATE_PY" resume --receipt /abs/receipt.json --spec-text "Verify the fix."
python3 "$DELEGATE_PY" fork --receipt /abs/receipt.json --spec-file /tmp/alternative.md
```

The receipt supplies the backend, cwd and session ID. Any explicit values must match. Inherited unsafe access requires `--confirm-unsafe` or an explicit downgrade such as `--mode read-only`. Reconfirm inherited high tiers. `fork` maps to `--resume ID --fork-session`. The older `resume --fork-session` form still works.

### Optional controls

- `--output-schema FILE` reads a JSON object and passes compact JSON through `--json-schema`. Dry runs redact the schema. It remains visible in the worker process arguments. The final file contains JSON from `structured_output`. Missing or null values fail the turn even if the result contains prose.
- `--max-budget-usd 2.50` sets a positive spending limit. `--fallback-model NAME,NAME` accepts a chain of authorized models. Any high-cost entry requires `--confirm-high-tier` and marks the receipt as high-cost.
- `--claude-restricted` passes `--restricted` and conflicts with full access. `--ephemeral` passes `--no-session-persistence`. Local logs and receipts remain available.
- `--stream-progress` emits changes and a quiet keepalive every 30 seconds on stderr. Inspect `status --running-only --cwd /abs/project` for live activity. The runner reads init, assistant and result events from `claude-stdout.jsonl` and also accepts a legacy single JSON result. Interrupted turns may leave partial output.
- Standalone runs use `claude-status.json`, `claude-receipt.json` and `claude-final.md`. Batch jobs use `status.json`, `receipt.json` and `final.md` in each job directory. Choose distinct named worktrees in the same repository. Worktrees still share `--add-dir` roots.
- The default timeout is 1,800 seconds. Use `--timeout 0` for unlimited execution.
- On Windows the runner checks for `node_modules/@anthropic-ai/claude-code/bin/claude.exe` beside an automatically discovered `claude.cmd` or `claude.bat`. Explicit `--binary` wrappers stay intact. Batch shims retain argument safety checks.

## 4. Raw CLI Patterns (Fallback Without Runner)

Pipe the UTF-8 Execution Spec via stdin and prefer `--output-format stream-json --verbose` so you can capture structured metadata (`session_id`, `result`, `is_error`) alongside the final text.

### macOS / Linux (POSIX)

```bash
(
  cd "<abs_working_dir>" &&
  claude -p --permission-mode acceptEdits --permission-prompts none \
    --output-format stream-json --verbose < "<scratch_dir>/claude-prompt.md" \
    > "<scratch_dir>/claude-stdout.jsonl"
)

# Stateful rework
(
  cd "<abs_working_dir>" &&
  claude -p --resume "<session_id>" --permission-mode acceptEdits \
    --permission-prompts none --output-format stream-json --verbose \
    < "<scratch_dir>/claude-followup.md" > "<scratch_dir>/claude-stdout.jsonl"
)
```

### Windows (PowerShell)

```powershell
Set-Location "<abs_working_dir>"
Get-Content -Raw -Encoding UTF8 "<scratch_dir>/claude-prompt.md" |
  claude -p --permission-mode acceptEdits --permission-prompts none --output-format stream-json --verbose > "<scratch_dir>/claude-stdout.jsonl"

# Stateful rework
Set-Location "<abs_working_dir>"
Get-Content -Raw -Encoding UTF8 "<scratch_dir>/claude-followup.md" |
  claude -p --resume "<session_id>" --permission-mode acceptEdits --permission-prompts none --output-format stream-json --verbose > "<scratch_dir>/claude-stdout.jsonl"
```

- Always inspect `is_error`, process exit code, `stderr`, `git diff`, and test results independently before reporting back to the user.
