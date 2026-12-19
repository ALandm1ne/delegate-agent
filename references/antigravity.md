# Antigravity Backend (`agy -p`)

Use this reference when an external agent (such as Codex or Claude Code) delegates a user-authorized task to the local Antigravity CLI (`agy`).

## 1. Environment & Authentication Prerequisite

- Antigravity CLI (`agy`) uses cached credentials from a prior interactive `agy` login (or `GEMINI_API_KEY` when `modelProvider` is set to `"gemini"`). User settings live in `~/.gemini/antigravity-cli/settings.json`.
- Never read auth credentials or edit `~/.gemini/antigravity-cli/settings.json` implicitly.
- If `agy -p` fails with `authentication required` or an upstream/model error, stop immediately and ask the user to authenticate or check settings—never silently switch models or backends.

## 2. Permission & Workspace Controls

Run from the target project's absolute directory (`cwd`) so Antigravity resolves project context and confines workspace edits accurately:

- **Read-only review / research / architecture audit (default)**:
  `--mode plan --sandbox --disable-slash-commands`
- **Scoped file edits (default for coding)**:
  `--mode accept-edits --sandbox --disable-slash-commands`
  - Add `--add-dir "<extra_abs_dir>"` (repeatable) only for explicitly authorized additional directories.
  - `--mode auto --sandbox` is also workspace-scoped (auto-approves workspace edits and safe/sandboxed commands while requiring approval for outside-workspace writes and irreversible commands), when supported by the installed `agy` version.
  - Always pass `--disable-slash-commands` unless the user specifically wants a slash command or skill expanded from a prompt starting with `/`.
- **Restricted flags**: Never pass `--dangerously-skip-permissions` without explicit user authorization for that specific run.
- **Sandbox & soft-denied caveats**:
  - `--sandbox` is **best-effort** (`best_effort_sandbox`): on hosts that do not support Antigravity's terminal sandbox, passing `--sandbox` does not guarantee OS-level isolation.
  - In headless mode, any tool action requiring interactive approval that cannot be granted is **soft-denied**—the run may still exit `0` while printing a permission notice to `stderr`. Always inspect `stderr` alongside `stdout` so a soft-denied action is never mistaken for completed work.
- **Argv length / privacy note**: `scripts/delegate.py` invokes `agy -p <spec>` via direct `argv` (no shell). On Windows, specs larger than 24,000 characters (or `.cmd`/`.bat` shims) are rejected pre-flight—use the `stream-json` stdin protocol below for very large prompts or when avoiding process-list visibility.

## 3. Model & Effort Tiers

- **Default**: Omit `--model` and `--effort` so `agy` inherits the user's configured defaults in `~/.gemini/antigravity-cli/settings.json`.
- **Explicit override** (only when requested or confirmed by the user):
  - Check live available slugs first with `agy models` (do not guess outdated slugs).
  - Pass `--model <slug>` and/or `--effort <low|medium|high|xhigh|max>`.
  - Unknown `--model` slugs fail loudly with exit code `1` and `status: "ERROR"` instead of silently falling back.
- **Confirmation gate**: Upgrading to `xhigh` or `max` (including `*-xhigh` / `*-max` model slugs) or switching to a higher-cost model tier requires explicit user instruction or confirmation before launch (and before any resumed turn that inherits that tier).

## 4. Preferred Launch (`scripts/delegate.py`)

Resolve `scripts/delegate.py` relative to the installed `delegate-agent` skill directory (not the target repo):

```bash
DELEGATE_PY="$HOME/.agents/skills/delegate-agent/scripts/delegate.py"

# Initial run
python3 "$DELEGATE_PY" run \
  --backend antigravity \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --spec-file /tmp/agy-spec.md

# With strict structured output schema
python3 "$DELEGATE_PY" run \
  --backend antigravity \
  --cwd /abs/path/to/repo \
  --mode read-only \
  --output-schema /tmp/schema.json \
  --spec-file /tmp/agy-spec.md

# Use artifacts.receipt to continue the exact conversation
python3 "$DELEGATE_PY" resume --receipt /abs/receipt.json --spec-text "Verify the fix."
```

A receipt supplies backend, cwd and conversation ID. Any explicit values must match. Reconfirm high tiers and inherited full access or downgrade permissions with `--mode read-only`. Without a receipt, pass `--backend antigravity --cwd /abs/project --session-id ID`.

Use `status --running-only` or `status --run-dir DIR` to see process state. Antigravity delivers its result in one JSON envelope at exit. The runner timeout defaults to 1,800 seconds (`--timeout 0` disables the outer deadline). Keep specs short on Windows because the CLI takes the prompt in argv.

For a review, use `run --mode read-only`. Antigravity supports batch run/resume jobs. Use separate working directories for parallel writes. Native `fork`, `--ephemeral`, `--worktree` and image attachments are unavailable.

## 5. Raw CLI Patterns (Fallback Without Runner)

### Standard headless call (`--output-format json`)

Write the Execution Spec to a UTF-8 scratch file (`<scratch_dir>/agy-prompt.md`) and invoke `agy -p` **without shell string interpolation** (prefer Python `subprocess.run` so quotes, `$`, newlines, and code fences pass intact). Use `--output-format json` to capture `conversation_id`, `status`, `response`, `error`, and `usage`:

```python
import pathlib, subprocess

prompt = pathlib.Path("<scratch_dir>/agy-prompt.md").read_text(encoding="utf-8")
res = subprocess.run(
    [
        "agy", "-p", prompt,
        "--mode", "accept-edits",
        "--sandbox",
        "--disable-slash-commands",
        "--output-format", "json",
        "--print-timeout", "10m",
    ],
    cwd="<abs_working_dir>",
    capture_output=True,
    text=True,
    encoding="utf-8",
)
pathlib.Path("<scratch_dir>/agy-result.json").write_text(res.stdout, encoding="utf-8")
pathlib.Path("<scratch_dir>/agy-stderr.log").write_text(res.stderr, encoding="utf-8")
```

For stateful rework, add `"--conversation", conversation_id` to the argument list (prefer `--conversation` / `-r` over `-c` / `--continue` so parallel or manual user sessions are never mixed up).

### Multi-turn single-process stream (`stream-json`, optional)

When orchestrating several rapid follow-ups programmatically without process-startup overhead, use `--input-format stream-json --output-format stream-json` (do **not** pass `-p` alongside it):
- Write one NDJSON line per turn to `stdin`: `{"event":"user","message":{"content":"<prompt>"}}`.
- Read NDJSON lines from `stdout` until the turn's `"event": "result"` object arrives (`result.response` is per-turn; `num_turns`, `usage`, and `duration_seconds` are cumulative).
- Close `stdin` to end the session cleanly.

## 6. Verification & Failures

- Verify all four signals before trusting the result:
  1. Process exit code is `0`.
  2. JSON `status` is `"SUCCESS"` and `error` is absent/empty.
  3. `stderr` contains no soft-denied permission notices for required tools.
  4. Independent `git status` / `git diff` and test/lint checks in the main agent confirm the work.
- Separate path mismatch, soft-denied/sandbox permission refusal, auth/network failure, unknown-model error, and code/format failure. Never automatically retry a failed paid call or switch models silently.
