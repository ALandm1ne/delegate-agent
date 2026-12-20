---
name: delegate-agent
description: >-
  Orchestrate user-authorized task delegation to external coding agents (Codex CLI,
  Claude Code CLI, Antigravity CLI / agy, or DeepSeek Harness / dsh, plus optional
  local custom backends): clarify requirements and write a scoped execution spec in
  the main agent, enforce workspace/sandbox and cost-tier boundaries, dispatch
  single jobs or parallel batches, monitor and resume sessions, verify diffs/tests,
  handle targeted rework, report the backend/model/tier and task purpose used, and
  deliver results in clear human language. Discussion or configuration alone never
  authorizes a model call.
---

# Delegate Agent Workflow

Use this skill when the user asks to delegate coding, review, refactoring, or bounded artifact work to an external coding agent CLI—or when an explicit project `AGENTS.md` rule authorizes standing delegation.

Keep planning and verification with the main agent.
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
- Local proxy/gateway prerequisites or model aliases (resolve aliases in the main agent and pass concrete flags explicitly—the runner does not read local.md).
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

### Dispatch with the Python 3.10+ standard library runner

Resolve `scripts/delegate.py` relative to this skill. Use `python` on Windows and `python3` on POSIX. Run `doctor` for a local CLI probe. Add `--dry-run` for a sanitized plan with no worker launch or scratch files.

- **Report model, tier, and task purpose**: Whenever dispatching a worker (or starting a parallel `batch`), explicitly tell the user which **backend**, **model**, and **reasoning effort/tier** are being used and **what concrete task** each worker is doing. If `--model` or `--effort` is left unset, state the verified backend default or label it explicitly as `backend default`—never guess or omit it.

```bash
runner="$HOME/.agents/skills/delegate-agent/scripts/delegate.py"
python3 "$runner" doctor
python3 "$runner" run --backend codex --cwd /abs/project --mode workspace-write \
  --spec-file /tmp/task.md --stream-progress
python3 "$runner" review --cwd /abs/project --uncommitted
python3 "$runner" status --running-only --cwd /abs/project
python3 "$runner" resume --receipt /abs/receipt.json --spec-text "Cover the missed timeout case."
```

Choose one input per turn. Use `--spec-text` for short, non-sensitive instructions or `--spec-file` for UTF-8 files (`-` reads stdin). Prefer files for multiline text, shell metacharacters and private details. Antigravity sends the prompt in the worker's process arguments.

- `run` defaults to `read-only`. Codex uses an OS sandbox, Claude enforces tool permissions, Antigravity's sandbox depends on host support, and DSH combines workspace policy with audited approvals. Check `sandbox_enforcement` in the plan.
- Codex uses `exec -c approval_policy="never"` by default. Reserve `--codex-approve-for-me` for authorized `workspace-write` runs. Read `soft_denied_warnings` even on exit 0.
- Codex `review` explicitly sets `-s read-only` unless full access is authorized. Choose a diff target (`--uncommitted`, `--base`, or `--commit`) or a custom spec. Use `run --mode read-only` for both or for other backends.
- `resume` continues a session. `fork` branches a Codex or Claude session. Prefer `--receipt` from `artifacts.receipt`. It supplies the backend, cwd and session ID. Explicit values must match. Without it, supply all three.
- On Codex `resume` and `fork`, `receipt_verified` confirms local receipt provenance only. The runner enforces the launch directory and confined sandbox with `-C` and `-s` before the subcommand. Choose `--mode`, inherit a safe receipt mode or default to read-only.
- Reconfirm high tiers and inherited full access. Use `--mode read-only` for a downgrade. Omit `--add-dir` on Codex continuations. Codex worktrees require a persistent run or fork.
- Use `--ephemeral` on Codex or Claude only when no follow-up is needed. Local logs and receipts remain on disk.

### Independent parallel work

Use `batch` for independent, individually authorized jobs. Keep dependent steps sequential. Write a JSON array or a `jobs` object with CLI option names in snake_case.

```json
{
  "max_concurrency": 2,
  "jobs": [
    {"id": "diff", "action": "review", "cwd": "/abs/project", "base": "main"},
    {"id": "audit", "backend": "claude", "cwd": "/abs/project", "spec_text": "Check test coverage."}
  ]
}
```

```bash
python3 "$runner" batch --manifest /tmp/jobs.json --dry-run
python3 "$runner" batch --manifest /tmp/jobs.json --fail-fast --stream-progress
```

All jobs pass preflight before launch. Use disjoint write roots or isolated worktrees. Shared `--add-dir` roots and duplicate named worktrees can still collide. Unsafe reviews and writable resumes count as writers. Use `--allow-shared-write-cwd` only for safe overlap.

Authorize privileged jobs on the batch CLI. Use `--confirm-unsafe` for full access, `--confirm-high-tier` for high tiers and `--allow-manifest-overrides` for vetted binaries, hooks or patches. Manifest confirmations grant no authority. `--fail-fast` skips queued jobs. Ctrl+C cancels active workers.

The runner blocks nested dispatch by default. Use `--allow-nested` only for explicitly authorized multi-hop work. Batch siblings share one depth level.

### Monitor and recover

- Allow 1,800 seconds per worker by default. Use `--timeout 0` for an authorized unlimited wait. Prefer background completion notifications for long jobs.
- Keep stdout for the JSON summary. `--stream-progress` reports changes and quiet keepalives on stderr. Use `status --cwd DIR`, `--run-id ID`, `--run-dir DIR` or `--status-file FILE` to inspect progress.
- On a timeout, cancellation or upstream failure, check `activity_summary`, `final_message_preview` and the actual working tree. Workers can edit files before failing. A recovered message can be partial.
- Check `resumable` and `artifacts.receipt` before proposing recovery. A session ID alone cannot guarantee that the backend still retains the session.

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
   - Explicitly report each delegated turn/job's **backend**, **model**, **reasoning effort/tier** (verified default or explicit `backend default` when unset), and **what it was used for**, alongside what changed (with clickable file links), key technical choices, verification results, and any open items needing the user's decision.
