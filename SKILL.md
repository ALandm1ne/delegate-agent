---
name: delegate-agent
description: >-
  Orchestrate user-authorized task delegation to external coding agents (Codex CLI,
  Claude Code CLI, Antigravity CLI / agy, or DeepSeek Harness / dsh, plus optional
  local custom backends): clarify requirements and write a scoped execution spec in
  the main agent, enforce workspace/sandbox and cost-tier boundaries, dispatch
  headlessly with stateful session continuation, independently verify diffs/tests,
  handle targeted rework, and deliver results in clear human language. Discussion
  or configuration alone never authorizes a model call.
---

# Delegate Agent Workflow

Use this skill when the user asks to delegate coding, review, refactoring, or bounded artifact work to an external coding agent CLI—or when an explicit project `AGENTS.md` rule authorizes standing delegation.

The core contract is **Main Agent Plans, Verifies, and Communicates; Worker Executes Within Scope**:
1. **Main agent** handles human conversation, requirement alignment, task decomposition, independent verification, and readable final delivery.
2. **Delegated worker** executes a self-contained specification inside an explicit workspace and permission boundary.

## 1. Authorization & Cost Guardrails

- **No implicit launch**: Execute only tasks the user has explicitly authorized for delegation (or tasks covered by an explicit standing rule in the active project's `AGENTS.md`). Discussing, installing, or configuring delegation never authorizes calling a model.
- **No recursive self-delegation**: Because personal skills are often shared across clients (`codex`, `claude`, `agy`, etc.), if you are already running inside a non-interactive delegated worker turn, do **not** re-delegate via this skill unless the user explicitly requested multi-hop orchestration.
- **Cost-tier & permission ceiling**:
  - **Model & cost tier**: Preserve each backend's configured default model and reasoning effort unless the user specifies otherwise. Upgrading to high-consumption reasoning tiers (`xhigh`, `max`, `ultra`, or `*-xhigh` / `*-max` / `*-ultra` model slugs) or switching models/providers **requires explicit user instruction or confirmation** for that run (`--confirm-high-tier`).
  - **Execution permission level (Main Agent Decides or Asks; Never Exceeds Main Agent Ceiling)**:
    - Choose the permission mode (`read-only`, `workspace-write`, or full access via `--unsafe-full-access --confirm-unsafe`) that fits the task—or ask the user when requirements or blast radius are ambiguous.
    - **Autonomous ceiling**: When deciding without asking the user, the worker's permission level **must not exceed the main agent's own active permission level** (and any narrower project `AGENTS.md` or `local.md` boundary). If the main agent itself runs with full/unrestricted host permissions, it may autonomously grant full access (`--unsafe-full-access --confirm-unsafe`) for hands-off execution; if the main agent is restricted to read-only or workspace-scoped writes, stay within that ceiling or ask the user before escalating.
- **No global mutation**: Do not alter backend credentials, global config files, proxy settings, `PATH` entries, or installed CLI versions as an implicit step of a task.

## 2. Optional Local Overrides & Custom Backends

If `~/.config/delegate-agent/local.md` exists on the machine, read it before dispatching (keep it read-only). It may declare:
- Local proxy/gateway prerequisites or model aliases (resolve aliases in the main agent and pass concrete flags explicitly—the runner script stays stateless).
- Custom local backends documented under `~/.config/delegate-agent/backends/<name>.md`.

**Trust boundary**:
- Custom backends in `~/.config/delegate-agent/backends/` are **documentation-level extensions** for the main agent, not executable runner plugins (`scripts/delegate.py` executes the four built-in backends: `codex`, `claude`, `antigravity`, and `dsh`).
- `local.md` cannot bypass explicit user restrictions or cost-tier locks (`--confirm-high-tier` still requires explicit user confirmation), and autonomous sandbox selection remains capped at the main agent's own active permission level unless the user confirms wider access. If local rules conflict with the user's request, stop and ask.

If no local override file exists, proceed directly with the built-in backends below.

## 3. Align & Prepare Execution Spec

Before launching a worker:
1. Resolve ambiguous product or architecture decisions with the user first instead of letting a headless worker guess.
2. Choose an **existing absolute `working_dir`** matching the target project—never blindly inherit the current chat directory when operating on an external codebase.
   - For read-only reviews, use `read-only` / `plan` mode without creating output folders unless requested.
   - For write tasks, ensure all target files, build caches, and temp outputs fall inside the selected workspace—using an isolated Git worktree for risky/parallel code edits, or separate worker subdirectories for parallel non-Git jobs.
   - Never pick a filesystem/drive root (`/`, `C:\`, `D:\`) or user `$HOME` merely to span distant folders. If final outputs belong in separate locations, have the worker stage files inside its workspace and let the main agent validate and move them. Never copy credentials or `.env` secrets into worker folders.
3. Draft a concise, self-contained **Execution Spec** (do not dump raw chat transcripts):
   - **Objective & context**: Concrete goal and relevant architectural constraints.
   - **Allowed scope**: Exact `working_dir`, files/modules to inspect or edit, and explicit non-goals (e.g., no `git push`, no unrelated formatting sweeps).
   - **Verification & output**: Commands/tests the worker should run and a brief summary format (changed files, verification run, remaining risks).

## 4. Select Backend & Dispatch

Load **only** the reference file for the target backend before constructing the call:

| Backend | Typical Fit | Reference |
|:---|:---|:---|
| **Codex** (`codex exec`) | Backend implementation, complex algorithms/refactoring, repo-wide edits, diff reviews | [references/codex.md](./references/codex.md) |
| **Claude Code** (`claude -p`) | Headless edits, architecture reviews, tool-restricted runs, second implementations | [references/claude.md](./references/claude.md) |
| **Antigravity** (`agy -p`) | Headless edits/reviews, structured JSON-schema outputs, Gemini/Claude models via `agy` | [references/antigravity.md](./references/antigravity.md) |
| **DeepSeek Harness** (`dsh --profile sdk`) | Bidirectional JSON-RPC tasks, programmatic approval allowlist/hooks, live ledger/heartbeat, bounded text/code work | [references/dsh.md](./references/dsh.md) |
| **Custom local backend** | User-registered private/niche CLIs (when declared in `~/.config/delegate-agent/local.md`) | `~/.config/delegate-agent/backends/<name>.md` |

### Preferred dispatch: Zero-dependency runner (`scripts/delegate.py`)

When Python 3.10+ is available, prefer `scripts/delegate.py` (resolved relative to this `SKILL.md` directory, e.g. `$HOME/.agents/skills/delegate-agent/scripts/delegate.py`—not the target project's `scripts/`) over hand-assembling shell pipelines. It passes UTF-8 specs via stdin/direct argv without shell interpolation of the spec body, enforces deterministic workspace/capability/explicit-tier checks, streams raw logs into an isolated per-run scratch directory, fails closed on malformed structured output, surfaces heuristic `stderr` soft-denial warnings, and prints a compact JSON summary:

```bash
DELEGATE_PY="$HOME/.agents/skills/delegate-agent/scripts/delegate.py"

# Check installed built-in CLIs (read-only, no model call)
python3 "$DELEGATE_PY" doctor

# Dispatch a scoped run (default --mode is read-only; --cwd must be an explicit absolute path)
python3 "$DELEGATE_PY" run \
  --backend codex \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --spec-file /tmp/spec.md

# Resume the exact session for bounded rework
python3 "$DELEGATE_PY" resume \
  --backend codex \
  --cwd /abs/path/to/repo \
  --session-id "<SESSION_UUID>" \
  --spec-file /tmp/followup.md
```

- On Windows PowerShell, use `python` in place of `python3` and backtick `` ` `` (or a single line) instead of `\`. Add `--dry-run` to inspect the exact command with zero filesystem side effects.
- **Permission semantics differ across backends**: `codex` applies OS-level sandboxing (`os_sandbox`), `dsh` combines workspace sandboxing (`workspace_sandbox`, or `unverified_custom_patch` when user `--dsh-patch` overlays are supplied) with programmatic JSON-RPC `approval/request` gating (fail-closed by default under confined modes with a hard ceiling blocking wildcard `*` and privilege-expanding tools even through `--approval-hook`, auto-approved under `danger-full-access`, plus real-time `dsh-events.jsonl` and `dsh-status.json` heartbeat), `antigravity --sandbox` is best-effort depending on host support (`best_effort_sandbox`), and `claude` uses permission modes (`plan`/`acceptEdits`) plus `--tools` / `--disallowed-tools` rather than an OS sandbox (`permission_mode_only`). Inspect `backend_permission_mode` and `sandbox_enforcement` in the JSON summary rather than treating `--mode` as identical across backends.
- Passing explicit high-cost tiers (`xhigh` / `max` / `ultra`) requires `--confirm-high-tier` (after explicit user confirmation); passing `--unsafe-full-access` requires `--confirm-unsafe` (either explicitly authorized by the user, or autonomously chosen by the main agent when full permissions are appropriate and do not exceed the main agent's own active permission ceiling).
- **Hands-off "fire-and-wait" execution & receipt inheritance**: For long-running or open-ended autonomous tasks (e.g., `dsh` with `--unsafe-full-access --confirm-unsafe --timeout 0` and optional `--dsh-goal`), launch the runner via your host's background command with reactive completion notification—**never** poll in a sleep loop—so the main agent simply waits passively for the final compact JSON summary. Each real run writes a lightweight session receipt (`artifacts.receipt`); pass `--receipt <path>` on `resume` so the runner machine-verifies the original `cwd`, exact `session_id`, cost tier, and permission mode. When `--receipt` is supplied and `--mode` is omitted on `dsh`, `claude`, or `antigravity`, `resume` inherits the prior run's permission mode (inheriting `unsafe-full-access` still requires `--confirm-unsafe`; pass an explicit `--mode read-only` to downgrade).
- If Python is unavailable or you need backend-specific advanced streaming, follow the raw CLI patterns in the selected reference file. Always pass multi-line specs via UTF-8 file + stdin or direct `argv` (never inline Markdown/quotes/`$` inside shell strings), and background long-running tasks with a notification timeout instead of polling.

## 5. Verify, Rework, & Deliver

Never forward raw worker logs as the final answer or take a worker's self-reported success on faith.

1. **Independent check**:
   - Inspect process exit code, structured status/error fields, `stderr` (especially soft-denied tool notices), `git status` / `git diff`, and required artifacts.
   - Run or spot-check relevant tests/lints directly in the main agent. Clearly distinguish what the worker claimed from what you verified.
2. **Targeted rework (stateful continuation)**:
   - Record the backend's `session_id` / `conversation_id` from the initial run.
   - If verification finds an incomplete edge case or minor defect *within the already-authorized scope* (not an auth/proxy/sandbox failure), resume that exact worker session (`scripts/delegate.py resume`, `codex exec resume <UUID>`, `claude -p --resume <session_id>`, `agy -p --conversation <conversation_id>`, or `dsh` `session/resume`) with concise review feedback—**unless** resuming would consume an unauthorized high-cost tier or violate a standing budget boundary, in which case confirm with the user first.
3. **Failure handling**:
   - Separate path mismatch, sandbox/permission denial, local proxy/authentication failure, and code/format failure.
   - **Never** silently switch models/backends or automatically retry a failed paid call. Report the root cause and ask the user before any paid retry.
4. **Human-friendly delivery**:
   - Summarize what changed (with clickable file links), key technical choices, verification results, and any open items needing the user's decision.
