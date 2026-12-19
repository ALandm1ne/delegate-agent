# DeepSeek Harness Backend (`dsh --profile sdk`)

Use this reference when delegating tasks to the local DeepSeek Harness CLI (`dsh`).

## 1. Binary & Environment Prerequisite

- `scripts/delegate.py` checks trusted absolute `PATH` directories for `dsh` first. On Windows, if the desktop app's PATH toggle is not enabled yet, it automatically falls back to the official DeepSeek Harness Desktop launcher:
  `%LOCALAPPDATA%\Programs\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd`
  Pass `--binary "<abs_path>"` to override explicitly.
- Never read `$DSH_HOME/.credentials.yaml` or mutate user `PATH`, profiles (`~/.dsh/profiles/`), or global config implicitly.
- If `dsh` is not installed or fails with an authentication/network error, **stop immediately** and report the root cause—do not probe undocumented credential paths or switch backends silently.

## 2. Protocol & Permission Model (`dsh --profile sdk`)

`scripts/delegate.py` drives `dsh --profile sdk` over newline-delimited **JSON-RPC 2.0 stdio** (implemented with Python standard library only in `scripts/dsh_sdk.py`):

1. **`initialize`**: Sends `{ cwd, provider, model, approvalRequests: true }` (plus optional `reasoningEffort`) and waits for runtime readiness.
2. **`session/resume` + `session/working-directory/get` + `/permission`** (on `resume` only): Attaches to the persisted `sessionId`, verifies via `session/working-directory/get` that the resumed session's actual working directory matches `--cwd`, and fail-closed synchronizes the durable permission preset (`read-only` / `workspace-write` / `danger-full-access`) via `session/query` (`/permission <preset>`)—awaiting the matching command completion before sending work.
3. **`session/prompt`** (or **`session/query` `/goal`** when `--dsh-goal` is set) → **`session/wait`**: Enqueues the UTF-8 Execution Spec as structured `contentBlocks`, waits for multi-round goal completion (`session.query.completed`) when `--dsh-goal` is enabled, and waits until the root agent and all managed subagent descendants reach quiescence while streaming `session.event` / `session.status` notifications and handling `approval/request` calls.
4. **`shutdown`** + process-tree cleanup: Closes the runtime cleanly without leaving lingering desktop-wrapper processes.

### Workspace & Sandbox Modes

- **Read-only review / extraction (default)**: `--mode read-only` (`DSH_PERMISSION_MODE=read-only`, `sandbox_enforcement: "workspace_sandbox"`).
- **Scoped implementation / artifact generation**: `--mode workspace-write` (`DSH_PERMISSION_MODE=workspace-write`).
  - Pass repeatable `--add-dir "<extra_abs_dir>"` for explicitly authorized additional writable roots. Because `dsh --profile sdk` configures extra roots via `@deepseek-ai/dsh-sandbox-policy`, the runner writes an isolated runtime overlay (`dsh-runtime-patch.yml`) inside the run's scratch directory and passes it via `--patch` (retained on disk for audit after execution, and cleaned up automatically if pre-flight validation, tier gating, or process spawn fails).
  - `workspace-write` confines enforced file writes to `--cwd` (plus `--add-dir` and platform temp areas); it is not read isolation or full network isolation. Keep parallel write tasks in separate worker directories or isolated Git worktrees.
- **Full autonomous permissions (`danger-full-access`)**: `--unsafe-full-access --confirm-unsafe` maps to `DSH_PERMISSION_MODE=danger-full-access` (`sandbox: danger-full-access`, `approval: never`, plus automatic `"allowed-once"` fallback on any custom plugin `approval/request`).
  - **Selection & ceiling rule**: The main agent chooses between `read-only`, `workspace-write`, and full access (`--unsafe-full-access --confirm-unsafe`)—or asks the user when ambiguous. When choosing autonomously without asking, the permission level **must not exceed the main agent's own active permission ceiling** (or any narrower project `AGENTS.md` rule). When the main agent itself already runs with full host permissions, it may pass `--unsafe-full-access --confirm-unsafe` directly so `dsh` can execute hands-off while the main agent simply waits for the final result.
  - **Long-running & multi-round tasks**: Pass `--timeout 0` to disable the runner's 1,800-second deadline (recommended when `dsh` spawns subagents, runs full test suites, or calls long MCP tools), and optionally add `--dsh-goal` to drive DSH's native `/goal` multi-round self-checking loop until completion.

### Programmatic Approval Policy (`approval/request`)

`dsh --profile sdk` routes tool approval requests to the runner as `approval/request(sessionId, toolName, callId, reason)`. Every request must supply a non-empty `toolName` and a `sessionId` belonging to the active session or a verified managed subagent descendant (`subagent.started`); malformed or foreign-session requests always fail closed as `"rejected"` regardless of mode. Valid requests are evaluated in deterministic order:

1. **Confined hard permission ceiling (`read-only` / `workspace-write`)**: Under confined modes, wildcard `--dsh-approve-tools "*"` and privilege-expanding/sandbox-escape tools (`plugin_manager`, `bash`, `powershell`, `pwsh`, `cmd`, `sh`, `zsh`, `shell`) are **hard-blocked** both pre-flight and after `--approval-hook` evaluation (`source: "ceiling_enforced"`). When unrestricted tool execution is needed, use `--unsafe-full-access --confirm-unsafe` (`danger-full-access`) explicitly.
2. **Explicit tool allowlist (`--dsh-approve-tools`)**: Comma-separated tool names (e.g., `--dsh-approve-tools read_file,glob`; `*` is only permitted under `--unsafe-full-access --confirm-unsafe`) receive `"allowed-once"` and are recorded in the audit ledger.
3. **External approval hook (`--approval-hook`)**: An explicit absolute path to an executable or `.py` script (invoked with `shell=False`, timeout controlled by `--approval-hook-timeout`, default `15s`, capped by the remaining runner deadline with full process-tree cleanup).
   - **Stdin JSON**: `{ "run_id", "backend", "cwd", "mode", "backend_permission_mode", "session_id", "tool_name", "call_id", "reason", "raw_params" }`.
   - **Stdout JSON**: `{ "outcome": "allowed-once" | "rejected" | "cancelled", "note": "optional explanation" }`.
   - Any non-zero exit, timeout, invalid JSON, or unsupported outcome **fails closed** as `"rejected"`. Under confined modes, hook approvals remain capped by the hard permission ceiling above.
4. **Full-access auto-grant (`danger-full-access`)**: When `--unsafe-full-access --confirm-unsafe` is active, DSH disables sandbox restrictions and approval prompts natively (`approval: never`), and any valid custom plugin `approval/request` for the active session/subagents reaching the runner is automatically granted `"allowed-once"` (`source: "full_access"`).
5. **Confined default (fail-closed)**: Under `read-only` and `workspace-write` with no matching allowlist or hook, every `approval/request` is deterministically **rejected** (`"rejected"`), recorded in `approvals` and `dsh-events.jsonl`, and surfaced in `soft_denied_warnings`.
6. Unsupported interactive server requests (such as interactive user-question prompts) always fail closed immediately so headless runs never hang.

## 3. Model, Effort & Patch Overlays

- **Default**: When `--model` and `--dsh-provider` are omitted, the runner probes `dsh --profile sdk --dump-config` (read-only) to inherit the profile's configured `agent-default-model` (`provider` and `model`), falling back to `deepseek-official` / `deepseek-flash`.
- **Explicit overrides**:
  - `--model <model_slug>` and optional `--dsh-provider <provider>` override the `initialize` route.
  - `--effort <off|low|medium|high|xhigh|max>` passes `reasoningEffort` in `initialize`. Explicit `xhigh` / `max` tiers require `--confirm-high-tier`.
  - `--dsh-patch <path>` (repeatable) forwards explicit Cordis YAML/JSON patch overlays to `dsh --patch` and records them in the run receipt. Because arbitrary custom patches can modify DSH plugin/sandbox composition beyond what the runner can independently verify, passing `--dsh-patch` under confined modes degrades the reported `sandbox_enforcement` to `"unverified_custom_patch"`—the caller is responsible for vetting custom patch contents.
  - Note on `resume --receipt`: Omitting `--mode` while passing `--receipt` inherits the prior run's permission mode and effort (inheriting `unsafe-full-access` still requires `--confirm-unsafe`; pass an explicit `--mode read-only` to downgrade).

## 4. Preferred Launch (`scripts/delegate.py`)

Resolve `scripts/delegate.py` relative to the installed `delegate-agent` skill directory (not the target project):

```bash
DELEGATE_PY="$HOME/.agents/skills/delegate-agent/scripts/delegate.py"

# Fresh scoped run (default --mode is read-only; stdout prints compact JSON summary)
python3 "$DELEGATE_PY" run \
  --backend dsh \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --stream-progress \
  --spec-file /tmp/dsh-spec.md

# Hands-off full-access autonomous run (no runner timeout; main agent waits passively for completion)
python3 "$DELEGATE_PY" run \
  --backend dsh \
  --cwd /abs/path/to/repo \
  --unsafe-full-access --confirm-unsafe \
  --timeout 0 \
  --spec-file /tmp/dsh-spec.md

# Hands-off multi-round autonomous `/goal` loop (drives rounds until goal completes)
python3 "$DELEGATE_PY" run \
  --backend dsh \
  --cwd /abs/path/to/repo \
  --unsafe-full-access --confirm-unsafe \
  --dsh-goal \
  --timeout 0 \
  --spec-file /tmp/dsh-goal.md

# With confined workspace-write, explicit tool allowlist, and external approval hook
python3 "$DELEGATE_PY" run \
  --backend dsh \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --add-dir /abs/path/to/shared-cache \
  --dsh-approve-tools read_file,glob \
  --approval-hook /abs/path/to/policy_hook.py \
  --spec-file /tmp/dsh-spec.md

# Resume using the prior artifacts.receipt path
python3 "$DELEGATE_PY" resume --receipt /abs/receipt.json --spec-text "Verify the fix."
```

The receipt fills backend, cwd and session ID. Explicit values must match. Reconfirm inherited high tiers. Without a receipt, supply all three identifiers. DSH supports `run` and `resume` in a batch. Use disjoint working directories for parallel writes. Use `run --mode read-only` for review. Native `fork`, images, worktrees and ephemeral sessions are unavailable.

(On Windows PowerShell, use `python -B` and backtick `` ` `` for line continuation.)

### Live Observability & Run Ledger Artifacts

While keeping `stdout` strictly limited to the compact final JSON summary, every `dsh` run writes real-time artifacts into its isolated `scratch_dir`:

- `artifacts.events_ledger` (`dsh-events.jsonl`): Append-only JSONL ledger of all JSON-RPC frames, notifications, and approval decisions.
- `artifacts.status_file` (`dsh-status.json`): Atomically updated live heartbeat snapshot (`phase`, `turn`, `active_tool`, `event_count`, `approvals`, `updated_at`).
- `artifacts.runtime_patch` (`dsh-runtime-patch.yml`): Generated runtime overlay when `--add-dir` is passed (retained in the run's isolated scratch directory after execution for audit; automatically cleaned up on pre-flight validation, tier-gate, or spawn failure).
- `--stream-progress` (alias `--stream-stderr`) mirrors short progress lines to stderr.
- `status --running-only --cwd /abs/project` and `status --run-id ID` include DSH alongside other workers. Batch jobs keep the SDK ledger and use `status.json` inside their job directory. Both the SDK and approval hooks receive the delegation depth, caller run ID and backend environment variables.

## 5. Raw CLI Fallback (`dsh --profile headless`, Without Python Runner)

If Python 3.10+ is unavailable and you only need a single-turn fail-closed run without programmatic approval hooks, invoke `dsh --profile headless --json` directly from the target working directory via UTF-8 stdin (`-`):

### macOS / Linux (POSIX)

```bash
(
  cd "<abs_working_dir>" &&
  dsh --profile headless --permission-mode workspace-write --approval-policy ask --json - \
    < "<scratch_dir>/dsh-prompt.md" > "<scratch_dir>/dsh-events.jsonl"
)

# Hands-off full-access mode (when authorized within the main agent's permission ceiling)
(
  cd "<abs_working_dir>" &&
  dsh --profile headless --permission-mode danger-full-access --approval-policy never --json - \
    < "<scratch_dir>/dsh-prompt.md" > "<scratch_dir>/dsh-events.jsonl"
)

# Stateful rework in the same working directory
(
  cd "<abs_working_dir>" &&
  dsh --profile headless --session-id "<SESSION_ID>" --permission-mode workspace-write --approval-policy ask --json - \
    < "<scratch_dir>/dsh-followup.md" > "<scratch_dir>/dsh-followup.jsonl"
)
```

### Windows (PowerShell)

```powershell
$dshCmd = Get-Command dsh -ErrorAction SilentlyContinue
$dsh = if ($dshCmd) { $dshCmd.Source } else { "$env:LOCALAPPDATA\Programs\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd" }

Set-Location "<abs_working_dir>"
Get-Content -Raw -Encoding UTF8 "<scratch_dir>/dsh-prompt.md" |
  & $dsh --profile headless --permission-mode workspace-write --approval-policy ask --json - > "<scratch_dir>/dsh-events.jsonl"
```

- Unattended approval prompts fail closed under `dsh --profile headless --approval-policy ask`. Use `scripts/delegate.py run --backend dsh` (`--profile sdk`) for structured approval auditing, allowlists, hooks, or live status.
- If `working_dir` changes, start a fresh session rather than resuming across workspaces.
