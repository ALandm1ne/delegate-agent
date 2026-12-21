# delegate-agent

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](./LICENSE)

[简体中文](./README.zh-CN.md)

A lightweight, **single-entry, guardrail-first Agent Skill** with an optional **zero-dependency Python runner** for bidirectional, user-authorized task delegation across local coding agent CLIs:

- **Codex CLI** (`run`, `resume`, `fork`, `review`)
- **Claude Code CLI** (`run`, `resume`, `fork`)
- **Antigravity CLI** (`agy -p` / `agy -p --conversation`)
- **DeepSeek Harness** (`dsh --profile sdk` over bidirectional stdio JSON-RPC 2.0, with programmatic approval allowlist/hooks and live ledger/heartbeat)
- **Custom local backends** via `~/.config/delegate-agent/` (for private, niche, or internal CLIs)

## Why `delegate-agent`?

- **Single-entry & token-efficient**: Unlike multi-skill packs that register one skill per backend (or dump verbose JSON/JSONL transcripts back into chat), `delegate-agent` keeps a single frontmatter entry in ambient context, loads only the target backend reference on demand, and returns a compact JSON summary with artifact paths.
- **Bidirectional & client-neutral**: Works symmetrically across Codex, Claude Code, Antigravity, and DeepSeek Harness (`dsh`)—not locked to one host plugin or one direction (e.g., Claude → Codex only).
- **Deterministic pre-flight guardrails & fail-closed parsing**: Prompt-only runbooks rely on model compliance alone. `scripts/delegate.py` enforces hard checks in code: requires explicit absolute `--cwd` paths (blocking roots/`$HOME`/relative paths), resolves CLIs from trusted absolute `PATH` directories only (never implicit CWD), defaults to `read-only`, gates explicit `xhigh`/`max`/`ultra` tiers (`--confirm-high-tier`) and sandbox relaxation (`--confirm-unsafe`), isolates per-run scratch artifacts, fails closed on malformed structured output, and surfaces heuristic `stderr` soft-denial warnings.
- **Native CLI over MCP or heavy daemons**: Inherits each CLI's existing authentication, sandbox, and Git worktree support with zero background daemons or deprecated MCP bridges.
- **Public skill, private overrides**: Keep local proxies, personal model aliases, and internal CLIs in `~/.config/delegate-agent/` without forking the repo.

## Core Contract

**Main Agent Plans, Verifies, and Communicates; Worker Executes Within Scope.**

1. **Authorization, cost, reporting & permission ceiling**: Discussion or setup never authorizes a model call. High-consumption reasoning tiers (`xhigh` / `max` / `ultra`) require explicit user confirmation (`--confirm-high-tier`). Execution permission level (`read-only`, `workspace-write`, or full access `--unsafe-full-access --confirm-unsafe`) is chosen by the main agent or by asking the user—and when chosen autonomously, **never exceeds the main agent's own active permission ceiling**. No silent model switching or automatic paid retries. On dispatch and delivery, the main agent explicitly reports each worker's backend, concrete model, reasoning tier, and task purpose.
2. **Progressive disclosure & low token overhead**: Only the `name` + `description` frontmatter stays in ambient context. When triggered, the main agent loads `SKILL.md` plus **only** the single target backend reference.
3. **Deterministic execution & compact summaries (`scripts/delegate.py`)**: Instead of hand-writing shell pipelines and pulling huge JSON/JSONL logs back into context, the optional zero-dependency Python 3.10+ runner passes UTF-8 specs via stdin/direct `argv` (keeping spec prose out of shell interpolation), blocks unsafe directories (relative paths, drive roots, `$HOME`), resolves binaries from trusted `PATH` directories only, terminates the full process tree on timeout, fails closed on broken structured envelopes, extracts `session_id` / `conversation_id`, and returns a compact JSON summary with isolated per-run artifact paths.
4. **Stateful multi-turn rework**: When independent verification (`git diff`, tests, lints) finds bounded issues, resume the exact worker session by ID rather than starting from scratch.

## Repository Layout

This repository uses a **root-as-skill** layout so it works directly with skill managers, `git clone`, and symlinks:

```text
delegate-agent/
├── SKILL.md                       # Core orchestration protocol (loaded on trigger)
├── references/
│   ├── codex.md                   # Codex CLI reference (runner + POSIX/PowerShell)
│   ├── claude.md                  # Claude Code CLI reference (runner + POSIX/PowerShell)
│   ├── antigravity.md             # Antigravity CLI reference (runner + raw Python/stream-json)
│   ├── dsh.md                     # DeepSeek Harness reference (SDK JSON-RPC runner + headless fallback)
│   └── _template.md               # Template for custom local or community backends
├── scripts/
│   ├── delegate.py                # Optional zero-dependency Python 3.10+ runner
│   ├── stream_monitor.py          # Live status, NDJSON capture and recent runs
│   └── dsh_sdk.py                 # Zero-dependency DSH stdio JSON-RPC client, approval policy/hook & ledger
├── examples/
│   ├── local.example.md           # Template for ~/.config/delegate-agent/local.md
│   └── agents-standing-rule.md    # Example AGENTS.md standing delegation rule
└── tests/
    └── test_delegate.py           # Offline unit tests (unittest, no paid calls)
```

## Installation

### Option 1: Skills CLI (`npx skills`)

```bash
# Install into the current project, or add -g for cross-project global installation
npx skills add ALandm1ne/delegate-agent -g
```

### Option 2: Direct `git clone` / Symlink

Clone directly into your agent's skills directory (or clone once and symlink across clients):

```bash
git clone https://github.com/ALandm1ne/delegate-agent.git ~/.agents/skills/delegate-agent
```

Common client skill paths:
- Shared / cross-client: `~/.agents/skills/delegate-agent`
- Codex: `~/.codex/skills/delegate-agent`
- Claude Code: `~/.claude/skills/delegate-agent`
- Antigravity: `~/.gemini/config/skills/delegate-agent`

## Runner Quickstart (`scripts/delegate.py`)

`scripts/delegate.py` requires only Python 3.10+ (standard library only, no `pip install`). Always reference `scripts/delegate.py` relative to your installed **skill directory** (e.g. `~/.agents/skills/delegate-agent/scripts/delegate.py`), while pointing `--cwd` to the **target project directory**.

### macOS / Linux (POSIX)

```bash
DELEGATE_PY="$HOME/.agents/skills/delegate-agent/scripts/delegate.py"

# 1. Read-only environment check (no model call, never reads credentials)
python3 "$DELEGATE_PY" doctor

# 2. Preview the exact sanitized command without creating files or executing
python3 "$DELEGATE_PY" run \
  --backend codex \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --spec-file /tmp/spec.md \
  --dry-run

# 3. Run a scoped delegation task (default --mode is read-only)
python3 "$DELEGATE_PY" run \
  --backend claude \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --spec-file /tmp/spec.md

# 4. Continue using the path in artifacts.receipt
python3 "$DELEGATE_PY" resume --receipt /abs/receipt.json --spec-text "Verify the fix."
```

### Windows (PowerShell)

```powershell
$DelegatePy = "$env:USERPROFILE\.agents\skills\delegate-agent\scripts\delegate.py"

python -B $DelegatePy doctor

python -B $DelegatePy run `
  --backend codex `
  --cwd "D:\path\to\repo" `
  --mode read-only `
  --spec-file "$env:TEMP\spec.md" `
  --dry-run
```

> **Note**: PowerShell uses backtick `` ` `` (not `\`) for line continuation. Passing UTF-8 specs via `--spec-file` avoids PowerShell 5.1 vs. PowerShell 7 pipeline encoding differences.

### Follow a run or recover a session

```bash
python3 "$DELEGATE_PY" run --backend codex --cwd /abs/project --spec-text "Check test coverage." --stream-progress
python3 "$DELEGATE_PY" status --running-only --cwd /abs/project
python3 "$DELEGATE_PY" status --run-id RUN_ID
python3 "$DELEGATE_PY" fork --receipt /abs/receipt.json --spec-file /tmp/alternative.md
python3 "$DELEGATE_PY" review --cwd /abs/project --uncommitted
```

Use one of `--spec-text`, `--spec-file FILE` or `--spec-file -` (stdin). Prefer a UTF-8 file for multiline or private prompts. Each worker defaults to 1,800 seconds. `--timeout 0` waits indefinitely. The maximum finite timeout is 365 days. Codex and Claude report changes and a 30-second quiet keepalive on stderr with `--stream-progress`. Stdout stays machine-readable.

- `status` lists ten recent runs by default. Use `--limit N` or inspect one via `--run-dir DIR`, `--status-file FILE` or `--run-id ID`. The runner keeps 30 entries in `delegate-agent-runs.json` under `DELEGATE_AGENT_STATE_DIR` or the system temp directory. Set a private state directory on shared hosts. Registry writes are best effort. Protect logs and snapshots because they may contain prompts, commands and output.
- After a timeout, cancellation or failed turn, inspect `activity_summary` and the working tree before retrying. The last message may be partial. `resumable` means a non-ephemeral session ID was captured. Backend retention still applies.
- `resume` works across all four backends. `fork` branches a Codex or Claude session. A receipt supplies backend, cwd and session ID. Explicit values must match. Without a receipt, specify all three. Reconfirm high tiers and inherited full access. Codex and Claude `--ephemeral` sessions leave local artifacts and cannot be resumed.
- [Codex](references/codex.md) uses `-c approval_policy="never"` by default. `--codex-approve-for-me` selects the workspace-write preset for a new run. Native review explicitly selects read-only unless full access is authorized. Choose one target (`--uncommitted`, `--base` or `--commit` with optional `--title`) or a custom prompt. For both, use `run --mode read-only`. Repeat `-i FILE` for images on run, resume or fork.
- [Claude](references/claude.md) streams JSONL and accepts `--output-schema`, `--max-budget-usd`, `--fallback-model` and `--claude-restricted`. [DSH](references/dsh.md) keeps its SDK approval ledger. [Antigravity](references/antigravity.md) returns its JSON result at exit.

### Run independent jobs in parallel

Save a JSON array or an object like this as `jobs.json`. Replace placeholder paths with existing absolute directories.

```json
{
  "max_concurrency": 2,
  "jobs": [
    {"id": "diff", "action": "review", "cwd": "/abs/project", "base": "main"},
    {"id": "tests", "backend": "claude", "cwd": "/abs/project", "spec_text": "Find untested cases."}
  ]
}
```

```bash
python3 "$DELEGATE_PY" batch --manifest jobs.json --dry-run
python3 "$DELEGATE_PY" batch --manifest jobs.json --fail-fast --stream-progress
```

- `--manifest -` reads stdin. `--max-concurrency N` overrides the manifest (default 3). Job fields use snake_case CLI names. Use arrays for repeated options, JSON booleans for switches, and `"worktree": true` for a bare flag. Omitted IDs become `job-1`, `job-2` and so on. The default action is `run`.
- All jobs pass preflight before launch. Unknown keys, overlapping writable directories and duplicate named worktrees in the same checkout block the batch. Worktrees isolate the cwd. Shared `--add-dir` roots still count. Unsafe reviews and writable resumes participate in conflict checks. Use `--allow-shared-write-cwd` only for intentional overlap.
- Authorize full access with `batch --confirm-unsafe` and high tiers with `batch --confirm-high-tier`, including inherited privileges, costly fallbacks and discovered DSH models. Manifest confirmation fields grant no authority. Inspect `binary`, `approval_hook` and `dsh_patch` before permitting them with `--allow-manifest-overrides`.
- `--fail-fast` skips queued jobs and lets active jobs finish. Ctrl+C cancels workers and exits 130. Other exits are 0 for success, 1 for job failures and 2 for preflight blocks.
- Read `batch-status.json` and the ordered `jobs` summaries. Each job directory uses `status.json`, `receipt.json` and `final.md`. Standalone runs use `<backend>-status.json`, `<backend>-receipt.json` and `<backend>-final.md`.
- Children receive `DELEGATE_AGENT_DEPTH`, `DELEGATE_AGENT_CALLER_RUN_ID` and `DELEGATE_AGENT_BACKEND`. The depth limit defaults to one. Use `DELEGATE_AGENT_MAX_DEPTH` or `--allow-nested` for explicitly authorized multi-hop work. Batch siblings occupy the same level.

### Compact JSON Output

Each worker streams raw logs into an isolated per-run scratch subdirectory and prints a small, predictable JSON summary to `stdout`:

```json
{
  "ok": true,
  "run_id": "a1b2c3d4e5f6",
  "backend": "antigravity",
  "action": "run",
  "status": "completed_with_warnings",
  "failure_category": null,
  "exit_code": 0,
  "process_tree_terminated": null,
  "session_id": "conv-1234",
  "resumable": true,
  "activity_summary": {"event_count": 1, "command_count": 0, "files_changed": [], "files_changed_count": 0},
  "cwd": "/abs/path/to/repo",
  "resolved_binary": "/usr/local/bin/agy",
  "model": null,
  "effort": null,
  "mode": "workspace-write",
  "requested_mode": "workspace-write",
  "backend_permission_mode": "accept-edits",
  "unsafe_full_access": false,
  "sandbox_enforcement": "best_effort_sandbox",
  "receipt_verified": false,
  "duration_sec": 18.42,
  "soft_denied_warnings": [
    "WARN: Tool shell_exec was soft-denied because approval required in headless mode."
  ],
  "error": null,
  "usage": null,
  "final_message_preview": "...",
  "final_message_truncated": false,
  "artifacts": {
    "scratch_dir": "/tmp/delegate-antigravity-a1b2c3d4e5f6-...",
    "final_message": "/tmp/delegate-antigravity-.../antigravity-final.md",
    "raw_stdout": "/tmp/delegate-antigravity-.../antigravity-stdout.json",
    "raw_stderr": "/tmp/delegate-antigravity-.../antigravity-stderr.log",
    "status_file": "/tmp/delegate-antigravity-.../antigravity-status.json",
    "receipt": "/tmp/delegate-antigravity-.../antigravity-receipt.json"
  }
}
```

### Deterministic Guardrails & Known Boundaries

- **Workspace & binary safety**: Rejects relative paths (`.`, `..`), non-existent paths, filesystem/drive/UNC roots (`/`, `C:\`), and `$HOME` for `--cwd` and `--add-dir`. Resolves executables from trusted absolute `PATH` entries only (never searches implicit CWD on Windows Python 3.10/3.11), prefers native `.exe` over `.cmd`/`.bat` shims, and on Windows falls back to the official DeepSeek Harness Desktop launcher for `dsh` when not yet added to `PATH`.
- **Explicit-tier & permission gates**: Defaults to `--mode read-only` on `run`. Blocks explicit high-cost tiers (`xhigh`, `max`, `ultra`, or matching model suffixes) unless `--confirm-high-tier` is passed, and blocks `--unsafe-full-access` unless `--confirm-unsafe` is passed. Reports `requested_mode`, `backend_permission_mode`, `unsafe_full_access`, and `sandbox_enforcement` consistently in `dry-run` and final summaries.
- **DSH autonomous & programmatic controls**: For `--backend dsh`, `dsh --profile sdk` supports both confined programmatic approval gating (fail-closed default under `read-only` / `workspace-write`, opt-in `--dsh-approve-tools` allowlist or dynamic `--approval-hook`) and hands-off full-access execution (`--unsafe-full-access --confirm-unsafe` → `danger-full-access`, `--timeout 0` no wall-clock kill, and optional `--dsh-goal` native multi-round `/goal` loop). Every run streams an append-only `dsh-events.jsonl` ledger + atomic `dsh-status.json` heartbeat in `scratch_dir` while keeping `stdout` strictly limited to the compact final JSON summary.
- **Per-backend capability & resume checks**: Validates supported `--effort` levels per backend (`ultra` is Codex-only; `off` is DSH-only), rejects flag-like `--session-id` values (enforcing strict UUIDs for `codex resume`), rejects `--fork-session` on `run`, and rejects named `--worktree` on Codex.
- **Fail-closed parsing & artifact isolation**: `--dry-run` creates zero files/directories. Real runs allocate an isolated subdirectory per `run_id` so stale outputs are never reused. Malformed/empty JSON envelopes fail closed with `invalid_backend_output`.
- **Known limitations**:
  - Isolation strength varies by CLI: Codex uses OS sandboxing (`os_sandbox`), DeepSeek Harness combines workspace sandboxing with approval gating (`workspace_sandbox`), Antigravity `--sandbox` is best-effort (`best_effort_sandbox`), and Claude Code enforces permission modes (`permission_mode_only`) plus `--tools` / `--disallowed-tools`.
  - On Codex resume and fork, `receipt_verified` confirms local receipt matching only. `-C` and `-s` enforce the launch directory and confined sandbox. Choose `--mode`, inherit a safe receipt mode or default to read-only.
  - Windows prefers the native Claude executable beside an auto-discovered npm launcher and preserves explicit `--binary` wrappers. Batch shims reject shell metacharacters. Antigravity requires a native executable and a prompt of at most 24,000 characters on Windows.
  - `soft_denied_warnings` is a best-effort `stderr` heuristic; always verify `git diff` and tests independently.

## Local Overrides & Custom Backends

Keep machine-specific proxies, model aliases, and private CLIs out of Git by placing them under `~/.config/delegate-agent/`:

- `~/.config/delegate-agent/local.md` — personal model aliases, local proxy notes, and custom backend registry (see [examples/local.example.md](./examples/local.example.md)).
- `~/.config/delegate-agent/backends/<name>.md` — reference doc for any additional CLI (see [references/_template.md](./references/_template.md)).

**Trust boundary**: Custom backends are documentation-level extensions for the main agent, not executable runner plugins (`scripts/delegate.py` executes the built-in `codex`, `claude`, `antigravity`, and `dsh` backends). The runner never reads `local.md` and local aliases cannot bypass user confirmation gates.

## Compatibility & Tested Versions

- **Runner**: Python 3.10+ (standard library only; verified in CI on Ubuntu and Windows).
- **Codex CLI**: targets `0.177.4` for native fork and review. Check your installed CLI's help for flag support.
- **Claude Code CLI**: requires `v2.1.259+` for `--permission-prompts none` (tested against `2.1.332`).
- **Antigravity CLI**: tested against `1.5.x` (`agy -p --output-format json --sandbox`).
- **DeepSeek Harness CLI (`dsh`)**: tested against `0.2.2-rc.5` (`dsh --profile sdk` JSON-RPC 2.0 stdio).

## Running Tests

```bash
python3 -B -m unittest discover -s tests -v
```

The suite uses mocks and local subprocesses. It runs offline without model calls.

## License

[MITNC-1.0](./LICENSE) (`LicenseRef-MITNC-1.0`)
