# delegate-agent

[简体中文](./README.zh-CN.md)

A lightweight, **single-entry, guardrail-first Agent Skill** with an optional **zero-dependency Python runner** for bidirectional, user-authorized task delegation across local coding agent CLIs:

- **Codex CLI** (`codex exec` / `codex exec resume`)
- **Claude Code CLI** (`claude -p` / `claude -p --resume`)
- **Antigravity CLI** (`agy -p` / `agy -p --conversation`)
- **Custom local backends** via `~/.config/delegate-agent/` (for private, niche, or internal CLIs)

## Why `delegate-agent`?

- **Single-entry & token-efficient**: Unlike multi-skill packs that register one skill per backend (or dump verbose JSON/JSONL transcripts back into chat), `delegate-agent` keeps a single frontmatter entry in ambient context, loads only the target backend reference on demand, and returns a compact JSON summary with artifact paths.
- **Bidirectional & client-neutral**: Works symmetrically across Codex, Claude Code, and Antigravity—not locked to one host plugin or one direction (e.g., Claude → Codex only).
- **Deterministic cost & sandbox guardrails**: Prompt-only runbooks rely on model compliance alone. `scripts/delegate.py` enforces hard checks in code: defaults to `read-only`, blocks filesystem roots/`$HOME`, gates `xhigh`/`max`/`ultra` tiers (`--confirm-high-tier`) and sandbox relaxation (`--confirm-unsafe`), and surfaces silent exit-`0` `stderr` soft-denials.
- **Native CLI over MCP or heavy daemons**: Inherits each CLI's existing authentication, sandbox, and Git worktree support with zero background daemons or deprecated MCP bridges.
- **Public skill, private overrides**: Keep local proxies, personal model aliases, and internal CLIs in `~/.config/delegate-agent/` without forking the repo.

## Core Contract

**Main Agent Plans, Verifies, and Communicates; Worker Executes Within Scope.**

1. **Authorization & cost guardrails**: Discussion or setup never authorizes a model call. High-consumption reasoning tiers (`xhigh` / `max` / `ultra`) and relaxed sandboxes require explicit user confirmation. No silent model switching or automatic paid retries.
2. **Progressive disclosure & low token overhead**: Only the `name` + `description` frontmatter stays in ambient context. When triggered, the main agent loads `SKILL.md` plus **only** the single target backend reference.
3. **Deterministic execution & compact summaries (`scripts/delegate.py`)**: Instead of hand-writing shell pipelines and pulling huge JSON/JSONL logs back into context, the optional zero-dependency Python 3.10+ runner passes UTF-8 specs with zero shell interpolation, blocks unsafe directories (drive roots / `$HOME`), detects silent `stderr` soft-denials, extracts `session_id` / `conversation_id`, and returns a compact JSON summary with artifact paths.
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
│   └── _template.md               # Template for custom local or community backends
├── scripts/
│   └── delegate.py                # Optional zero-dependency Python 3.10+ runner
├── examples/
│   ├── local.example.md           # Template for ~/.config/delegate-agent/local.md
│   └── agents-standing-rule.md    # Example AGENTS.md standing delegation rule
└── tests/
    └── test_delegate.py           # Offline unit tests (unittest, no paid calls)
```

## Installation

### Option 1: Skills CLI (`npx skills`)

```bash
npx skills add ALandm1ne/delegate-agent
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

`scripts/delegate.py` requires only Python 3.10+ (standard library only, no `pip install`).

```bash
# 1. Read-only environment check (no model call, never reads credentials)
python3 scripts/delegate.py doctor

# 2. Preview the exact sanitized command without executing
python3 scripts/delegate.py run \
  --backend codex \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --spec-file /tmp/spec.md \
  --dry-run

# 3. Run a scoped delegation task (default --mode is read-only)
python3 scripts/delegate.py run \
  --backend claude \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --spec-file /tmp/spec.md

# 4. Resume the exact session for bounded rework
python3 scripts/delegate.py resume \
  --backend claude \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --session-id "<SESSION_ID>" \
  --spec-file /tmp/followup.md
```

On Windows PowerShell, use `python` instead of `python3`.

### Compact JSON Output

Every `run` / `resume` invocation writes full raw logs to a scratch directory and prints a small, predictable JSON summary to `stdout`:

```json
{
  "ok": true,
  "backend": "antigravity",
  "action": "run",
  "status": "completed_with_warnings",
  "failure_category": null,
  "exit_code": 0,
  "session_id": "conv-1234",
  "cwd": "/abs/path/to/repo",
  "mode": "workspace-write",
  "duration_sec": 18.42,
  "soft_denied_warnings": [
    "WARN: Tool shell_exec was soft-denied because approval required in headless mode."
  ],
  "final_message_preview": "...",
  "final_message_truncated": false,
  "artifacts": {
    "scratch_dir": "/tmp/delegate-antigravity-...",
    "final_message": "/tmp/delegate-antigravity-.../antigravity-final.md",
    "raw_stdout": "/tmp/delegate-antigravity-.../antigravity-stdout.json",
    "raw_stderr": "/tmp/delegate-antigravity-.../antigravity-stderr.log"
  }
}
```

### Deterministic Guardrails

- Rejects non-existent paths, filesystem/drive roots (`/`, `C:\`), and `$HOME` for `--cwd` and `--add-dir`.
- Defaults to `--mode read-only` on `run`.
- Blocks high-cost reasoning tiers (`xhigh`, `max`, `ultra`, or `*-xhigh`/`*-max`/`*-ultra` slugs) unless `--confirm-high-tier` is explicitly passed.
- Blocks sandbox relaxation (`--unsafe-full-access`) unless `--confirm-unsafe` is explicitly passed.
- Rejects unsupported flag combinations loudly (e.g., passing `--mode` or `--worktree` to `codex exec resume`, or `--worktree` to `antigravity`).

## Local Overrides & Custom Backends

Keep machine-specific proxies, model aliases, and private CLIs out of Git by placing them under `~/.config/delegate-agent/`:

- `~/.config/delegate-agent/local.md` — personal model aliases, local proxy notes, and custom backend registry (see [examples/local.example.md](./examples/local.example.md)).
- `~/.config/delegate-agent/backends/<name>.md` — reference doc for any additional CLI (see [references/_template.md](./references/_template.md)).

The runner script itself stays stateless and never reads hidden config files; the main agent resolves any personal aliases from `local.md` and passes concrete flags explicitly.

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

All tests run completely offline using mocks—zero network requests or paid API calls.

## License

[MIT](./LICENSE)
