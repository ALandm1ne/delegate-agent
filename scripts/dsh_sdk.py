#!/usr/bin/env python3
"""Zero-dependency DeepSeek Harness (`dsh --profile sdk`) JSON-RPC 2.0 client.

Provides bidirectional stdio JSON-RPC framing, programmatic approval handling
(fail-closed default + confined-mode hard ceiling + explicit tool allowlist +
external approval hook), append-only JSONL ledger recording, atomic live
status/heartbeat snapshots, optional compact stderr progress streaming, and
runtime `--patch` generation for `--add-dir` sandbox roots.
"""
from __future__ import annotations

from collections import deque
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
from typing import Any, Callable
import uuid

DEFAULT_DSH_PROVIDER = "deepseek-official"
DEFAULT_DSH_MODEL = "deepseek-flash"
VALID_APPROVAL_OUTCOMES = frozenset({"allowed-once", "rejected", "cancelled"})
GOAL_CONTROL_TOKENS = frozenset({"clear", "pause", "resume", "edit", "status"})

# Tools whose approval requests can expand sandbox boundaries or persist host/profile
# changes; blocked under confined modes (read-only / workspace-write) even if listed
# in --dsh-approve-tools or approved by --approval-hook.
CONFINED_DISALLOWED_APPROVAL_TOOLS = frozenset({
    "plugin_manager",
    "bash",
    "powershell",
    "pwsh",
    "cmd",
    "sh",
    "zsh",
    "shell",
})

MAX_INCOMING_QUEUE_ITEMS = 4096
MAX_FRAME_BYTES = 16 * 1024 * 1024
MAX_RETAINED_STDERR_LINES = 2000
MAX_SUMMARY_APPROVALS = 200
MAX_SUMMARY_WARNINGS = 50


def format_dsh_goal_query(spec_text: str) -> str:
    """Wrap an Execution Spec as a DSH native `/goal <objective>` command safely.

    Rejects control invocations such as `/goal clear`, `/goal pause`, or `/goal resume`
    so a spec cannot accidentally execute native goal lifecycle controls.
    """
    stripped = spec_text.strip()
    if not stripped:
        raise ValueError("Execution Spec is empty for --dsh-goal.")
    lower = stripped.lower()
    if lower.startswith("/goal") and (len(stripped) == 5 or stripped[5].isspace()):
        rest = stripped[5:].strip()
        if not rest:
            raise ValueError("--dsh-goal spec cannot be a bare '/goal' command.")
        first_rest = rest.lower().split(None, 1)[0]
        if first_rest in GOAL_CONTROL_TOKENS:
            raise ValueError(
                f"--dsh-goal spec must describe an objective, not a native goal control command ('/goal {first_rest}')."
            )
        return stripped
    first_word = lower.split(None, 1)[0] if lower else ""
    if first_word in GOAL_CONTROL_TOKENS:
        stripped = f"Objective:\n{stripped}"
    return f"/goal {stripped}"


class DshProtocolError(RuntimeError):
    """Raised when the DSH SDK JSON-RPC handshake or session call fails."""

    def __init__(self, message: str, *, structured_error: bool = True, protocol_error: bool = False) -> None:
        super().__init__(message)
        self.structured_error = structured_error
        self.protocol_error = protocol_error


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _atomic_write_json(path: Path, payload: dict[str, Any], *, retries: int = 5) -> None:
    """Atomically write JSON with bounded Windows sharing-violation retries and temp cleanup."""
    tmp_path = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    try:
        tmp_path.write_text(text, encoding="utf-8")
        last_err: OSError | None = None
        for attempt in range(max(1, retries)):
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError as exc:
                last_err = exc
                if attempt + 1 < retries:
                    time.sleep(0.01 * (attempt + 1))
        assert last_err is not None
        raise last_err
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _strip_yaml_scalar(raw_val: str) -> str:
    """Extract a simple single-line YAML scalar, ignoring mappings/sequences/comments."""
    val = raw_val.strip()
    if not val:
        return ""
    if val[0] in ("'", '"'):
        quote = val[0]
        end = val.find(quote, 1)
        if end != -1:
            return val[1:end].strip()
        return val.strip(quote).strip()
    # Ignore inline YAML comment preceded by whitespace
    for idx, ch in enumerate(val):
        if ch == "#" and idx > 0 and val[idx - 1].isspace():
            val = val[:idx].strip()
            break
    if val.startswith(("{", "[", "|", ">")):
        return ""
    return val


def parse_default_model_from_dump_config(dump_text: str) -> tuple[str | None, str | None]:
    """Extract top-level (provider, model) under `agent-default-model.config` without PyYAML."""
    lines = dump_text.splitlines()
    in_entry = False
    entry_indent = -1
    in_config = False
    config_indent = -1
    child_indent: int | None = None
    provider: str | None = None
    model: str | None = None

    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))

        if stripped.startswith("- "):
            if in_entry and indent <= entry_indent:
                break
            if not in_entry:
                entry_rest = stripped[2:].strip()
                if entry_rest in ("id: agent-default-model", "id: 'agent-default-model'", 'id: "agent-default-model"'):
                    in_entry = True
                    entry_indent = indent
                    in_config = False
                    config_indent = -1
                    child_indent = None
            continue

        if not in_entry:
            continue

        if indent <= entry_indent:
            break

        if not in_config:
            if stripped == "config:":
                in_config = True
                config_indent = indent
                child_indent = None
            continue

        if indent <= config_indent:
            break

        if child_indent is None:
            child_indent = indent
        if indent != child_indent:
            # Skip nested objects under config keys (e.g. `model:\n  name: ...`)
            continue

        if ":" in stripped:
            key, _, val_part = stripped.partition(":")
            key = key.strip()
            val = _strip_yaml_scalar(val_part)
            if key == "provider" and val:
                provider = val
            elif key == "model" and val:
                model = val

    return provider, model


def discover_default_model_config_detailed(
    executable: str,
    *,
    cwd: Path,
    patches: list[Path] | None = None,
    timeout: int = 15,
    env: dict[str, str] | None = None,
) -> tuple[str, str, bool]:
    """Read-only probe of default (provider, model, used_fallback) via `--dump-config`."""
    cmd = [executable, "--profile", "sdk"]
    for patch in patches or []:
        cmd.extend(["--patch", str(patch)])
    cmd.append("--dump-config")
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if proc.returncode == 0 and proc.stdout:
            provider, model = parse_default_model_from_dump_config(proc.stdout)
            if provider and model:
                return provider, model, False
            return provider or DEFAULT_DSH_PROVIDER, model or DEFAULT_DSH_MODEL, True
    except (OSError, subprocess.TimeoutExpired):
        pass
    return DEFAULT_DSH_PROVIDER, DEFAULT_DSH_MODEL, True


def discover_default_model_config(
    executable: str,
    *,
    cwd: Path,
    patches: list[Path] | None = None,
    timeout: int = 15,
) -> tuple[str, str]:
    """Read-only probe of configured default provider/model via `--dump-config`."""
    provider, model, _ = discover_default_model_config_detailed(
        executable,
        cwd=cwd,
        patches=patches,
        timeout=timeout,
    )
    return provider, model


def build_runtime_patch_payload(
    *,
    backend_permission_mode: str,
    cwd: Path,
    add_dirs: list[Path],
) -> list[dict[str, Any]]:
    """Build a schema-valid Cordis patchList overlay for additional writable roots."""
    if not add_dirs:
        return []
    return [
        {
            "id": "sandbox-policy",
            "name": "@deepseek-ai/dsh-sandbox-policy",
            "config": {
                "mode": backend_permission_mode,
                "workspaceRoot": str(cwd),
                "additionalWritableRoots": [str(d) for d in add_dirs],
            },
        }
    ]


def write_runtime_patch_file(
    patch_path: Path,
    *,
    backend_permission_mode: str,
    cwd: Path,
    add_dirs: list[Path],
) -> Path | None:
    """Write JSON-as-YAML patch overlay for `dsh --patch` when `--add-dir` is used."""
    payload = build_runtime_patch_payload(
        backend_permission_mode=backend_permission_mode,
        cwd=cwd,
        add_dirs=add_dirs,
    )
    if not payload:
        return None
    patch_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return patch_path


def parse_tool_allowlist(raw: str | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


@contextmanager
def _managed_child(cmd, kwargs, cancellation, terminate):
    proc = subprocess.Popen(cmd, **kwargs)
    try:
        if cancellation:
            cancellation.add(proc)
        yield proc
    finally:
        if cancellation:
            cancellation.discard(proc)
        if proc.poll() is None:
            if terminate:
                terminate(proc)
            else:
                with suppress(OSError, subprocess.TimeoutExpired):
                    proc.kill()
                    proc.wait(timeout=3)
        if kwargs.get("text"):
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                with suppress(OSError):
                    pipe.close()


def run_approval_hook(
    hook_path: Path,
    payload: dict[str, Any],
    *,
    cwd: Path,
    timeout: float = 15.0,
    env: dict[str, str] | None = None,
    cancellation=None,
    terminate_tree_fn: Callable[[subprocess.Popen[Any]], bool] | None = None,
) -> tuple[str, str, str | None]:
    """Invoke external approval hook safely (no shell=True); fail closed on any error."""
    if timeout <= 0:
        return "rejected", "hook_timeout", "Approval hook skipped because runner deadline expired"

    if hook_path.suffix.lower() == ".py":
        cmd = [sys.executable, str(hook_path)]
    else:
        cmd = [str(hook_path)]

    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    try:
        with _managed_child(cmd, popen_kwargs, cancellation, terminate_tree_fn) as proc:
            stdout_text, stderr_text = proc.communicate(
                input=json.dumps(payload, ensure_ascii=False),
                timeout=timeout,
            )
    except subprocess.TimeoutExpired:
        return "rejected", "hook_timeout", f"Approval hook timed out after {timeout:.1f}s"
    except OSError as exc:
        return "rejected", "hook_error", f"Failed to execute approval hook: {exc}"

    if proc.returncode != 0:
        err_detail = (stderr_text or stdout_text or "").strip()[:300]
        return (
            "rejected",
            "hook_error",
            f"Approval hook exited {proc.returncode}" + (f": {err_detail}" if err_detail else ""),
        )

    raw_out = (stdout_text or "").strip()
    if not raw_out:
        return "rejected", "hook_invalid_output", "Approval hook returned empty stdout"

    try:
        data = json.loads(raw_out)
    except json.JSONDecodeError as exc:
        return "rejected", "hook_invalid_output", f"Approval hook returned invalid JSON: {exc}"

    if not isinstance(data, dict):
        return "rejected", "hook_invalid_output", "Approval hook output must be a JSON object"

    outcome = data.get("outcome")
    note = data.get("note")
    note_str = str(note).strip()[:300] if isinstance(note, str) and note.strip() else None
    if not isinstance(outcome, str) or outcome not in VALID_APPROVAL_OUTCOMES:
        return (
            "rejected",
            "hook_invalid_output",
            f"Approval hook returned unsupported outcome {outcome!r}",
        )
    return outcome, "hook", note_str


def evaluate_approval_request(
    params: Any,
    *,
    run_id: str,
    cwd: Path,
    mode: str,
    backend_permission_mode: str = "read-only",
    allowlist: frozenset[str],
    approval_hook: Path | None,
    approval_hook_timeout: int,
    allowed_session_ids: frozenset[str] | None = None,
    remaining_deadline: float | None = None,
    env: dict[str, str] | None = None,
    cancellation=None,
    terminate_tree_fn: Callable[[subprocess.Popen[Any]], bool] | None = None,
) -> dict[str, Any]:
    """Evaluate a server->client `approval/request` deterministically and fail-closed."""
    if not isinstance(params, dict):
        return {
            "timestamp": _utc_now_iso(),
            "session_id": None,
            "tool_name": None,
            "call_id": None,
            "reason": None,
            "outcome": "rejected",
            "source": "invalid_request",
            "note": "Malformed approval/request params (expected JSON object).",
        }

    raw_tool = params.get("toolName") if "toolName" in params else params.get("tool_name")
    raw_sid = params.get("sessionId") if "sessionId" in params else params.get("session_id")
    call_id = params.get("callId") if "callId" in params else params.get("call_id")
    reason = params.get("reason")
    reason_str = str(reason).strip() if isinstance(reason, str) and reason.strip() else None

    tool_name = raw_tool.strip() if isinstance(raw_tool, str) else ""
    session_id = raw_sid.strip() if isinstance(raw_sid, str) else ""

    if not session_id or not tool_name:
        return {
            "timestamp": _utc_now_iso(),
            "session_id": session_id or None,
            "tool_name": tool_name or None,
            "call_id": call_id,
            "reason": reason_str,
            "outcome": "rejected",
            "source": "invalid_request",
            "note": "Missing required non-empty sessionId or toolName in approval/request.",
        }

    if allowed_session_ids is not None and session_id not in allowed_session_ids:
        return {
            "timestamp": _utc_now_iso(),
            "session_id": session_id,
            "tool_name": tool_name,
            "call_id": call_id,
            "reason": reason_str,
            "outcome": "rejected",
            "source": "foreign_session",
            "note": f"Rejected approval/request for unrelated session '{session_id}'.",
        }

    is_confined = backend_permission_mode != "danger-full-access"
    is_disallowed_confined_tool = is_confined and (tool_name.lower() in CONFINED_DISALLOWED_APPROVAL_TOOLS)

    if is_disallowed_confined_tool:
        outcome = "rejected"
        source = "ceiling_enforced"
        note: str | None = (
            f"Hard permission ceiling: tool '{tool_name}' cannot be approved under confined mode "
            f"'{backend_permission_mode}' (use --unsafe-full-access --confirm-unsafe instead)."
        )
    elif (not is_confined and "*" in allowlist) or (tool_name in allowlist):
        outcome = "allowed-once"
        source = "allowlist"
        matched = "*" if (not is_confined and "*" in allowlist and tool_name not in allowlist) else tool_name
        note = f"Matched --dsh-approve-tools allowlist ({matched})"
    elif approval_hook is not None:
        eff_timeout: float = float(approval_hook_timeout)
        if remaining_deadline is not None:
            rem = remaining_deadline - time.monotonic()
            eff_timeout = min(eff_timeout, rem)
        hook_payload = {
            "run_id": run_id,
            "backend": "dsh",
            "cwd": str(cwd),
            "mode": mode,
            "backend_permission_mode": backend_permission_mode,
            "session_id": session_id,
            "tool_name": tool_name,
            "call_id": call_id,
            "reason": reason_str,
            "raw_params": params,
        }
        outcome, source, note = run_approval_hook(
            approval_hook,
            hook_payload,
            cwd=cwd,
            timeout=eff_timeout, env=env, cancellation=cancellation,
            terminate_tree_fn=terminate_tree_fn,
        )
        if is_confined and outcome == "allowed-once" and tool_name.lower() in CONFINED_DISALLOWED_APPROVAL_TOOLS:
            outcome = "rejected"
            source = "ceiling_enforced"
            note = (
                f"Hard permission ceiling overrode hook approval for '{tool_name}' "
                f"under confined mode '{backend_permission_mode}'."
            )
    elif backend_permission_mode == "danger-full-access":
        outcome = "allowed-once"
        source = "full_access"
        note = "Auto-approved under danger-full-access mode"
    else:
        outcome = "rejected"
        source = "default_deny"
        note = "Fail-closed default policy (not in allowlist and no --approval-hook)"

    return {
        "timestamp": _utc_now_iso(),
        "session_id": session_id,
        "tool_name": tool_name,
        "call_id": call_id,
        "reason": reason_str,
        "outcome": outcome,
        "source": source,
        "note": note,
    }


def _extract_text_from_blocks(blocks: Any) -> str:
    if isinstance(blocks, str):
        return blocks
    if not isinstance(blocks, list):
        return ""
    parts: list[str] = []
    for block in blocks:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            btype = str(block.get("type") or "").lower()
            if btype in ("text", "output_text", "markdown", "") and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block.get("content"), str) and btype in ("text", "output_text", ""):
                parts.append(block["content"])
    return "".join(parts)


@dataclass
class DshStreamState:
    """Mutable state accumulated from DSH SDK notifications during a run."""

    run_id: str
    session_id: str
    action: str
    cwd: str
    mode: str
    provider: str
    model: str
    phase: str = "starting"
    turn: int = 0
    active_tool: str | None = None
    last_event_type: str | None = None
    event_count: int = 0
    delta_chunks: list[str] = field(default_factory=list)
    last_assistant_message: str = ""
    usage: Any = None
    structured_error: bool = False
    error_text: str | None = None
    approvals: list[dict[str, Any]] = field(default_factory=list)
    approvals_total: int = 0
    approvals_allowed: int = 0
    approvals_denied: int = 0
    approval_warnings: list[str] = field(default_factory=list)
    managed_session_ids: set[str] = field(default_factory=set)
    completed_queries: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    completed_queries_no_id: list[dict[str, Any]] = field(default_factory=list)
    active_query_command_id: str | None = None
    capture_assistant_output: bool = True

    def __post_init__(self) -> None:
        if self.session_id:
            self.managed_session_ids.add(self.session_id)

    def record_approval(self, decision: dict[str, Any]) -> None:
        self.approvals_total += 1
        if decision.get("outcome") == "allowed-once":
            self.approvals_allowed += 1
        else:
            self.approvals_denied += 1
        if len(self.approvals) < MAX_SUMMARY_APPROVALS:
            self.approvals.append(decision)

    def add_warning(self, message: str) -> None:
        if len(self.approval_warnings) < MAX_SUMMARY_WARNINGS:
            self.approval_warnings.append(message)

    def final_message(self) -> str:
        if self.last_assistant_message.strip():
            return self.last_assistant_message.strip()
        joined = "".join(self.delta_chunks).strip()
        return joined

    def reset_for_new_turn(self) -> None:
        """Clear replayed assistant output/usage from session/resume before sending a new prompt."""
        self.last_assistant_message = ""
        self.delta_chunks = []
        self.usage = None
        self.structured_error = False
        self.error_text = None
        self.active_tool = None
        self.active_query_command_id = None

    def to_heartbeat(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "run_id": self.run_id,
            "backend": "dsh",
            "action": self.action,
            "session_id": self.session_id,
            "cwd": self.cwd,
            "mode": self.mode,
            "provider": self.provider,
            "model": self.model,
            "phase": self.phase,
            "turn": self.turn,
            "active_tool": self.active_tool,
            "last_event_type": self.last_event_type,
            "event_count": self.event_count,
            "approvals": {
                "total": self.approvals_total,
                "allowed": self.approvals_allowed,
                "denied": self.approvals_denied,
            },
            "updated_at": _utc_now_iso(),
        }

    def ingest_notification(self, method: str, params: dict[str, Any]) -> str | None:
        """Update streaming state from a JSON-RPC notification; return optional progress line."""
        norm_method = method.replace("/", ".")

        # Track subagent lifecycle first so descendant session IDs are recognized
        if norm_method == "subagent.started":
            parent_sid = params.get("parentSessionId")
            if isinstance(parent_sid, str) and parent_sid.strip():
                if parent_sid.strip() not in self.managed_session_ids:
                    return None
            child_sid = params.get("childSessionId")
            if isinstance(child_sid, str) and child_sid.strip():
                self.managed_session_ids.add(child_sid.strip())
            self.event_count += 1
            self.last_event_type = norm_method
            return f"[dsh] subagent started: {child_sid or 'subagent'}"

        if norm_method == "subagent.finished":
            parent_sid = params.get("parentSessionId")
            if isinstance(parent_sid, str) and parent_sid.strip():
                if parent_sid.strip() not in self.managed_session_ids:
                    return None
            self.event_count += 1
            self.last_event_type = norm_method
            child_sid = params.get("childSessionId") or params.get("agentId") or "subagent"
            sub_status = params.get("status") or params.get("stopReason") or "done"
            return f"[dsh] subagent finished: {child_sid} ({sub_status})"

        ev_sid = params.get("sessionId")
        if isinstance(ev_sid, str) and ev_sid.strip() and ev_sid.strip() != self.session_id:
            return None

        self.event_count += 1

        if norm_method in ("session.status", "agent.status"):
            agent_obj = params.get("agent")
            agent_status = agent_obj.get("status") if isinstance(agent_obj, dict) else None
            status_val = (
                params.get("status")
                or params.get("phase")
                or params.get("state")
                or agent_status
            )
            if isinstance(status_val, str) and status_val.strip():
                self.phase = status_val.strip()
                self.last_event_type = norm_method
                if self.phase in ("idle", "completed"):
                    self.active_tool = None
                return f"[dsh] status={self.phase} turn={self.turn}"
            return None

        if norm_method == "session.created":
            sid = params.get("sessionId")
            if isinstance(sid, str) and sid.strip():
                self.session_id = sid.strip()
                self.managed_session_ids.add(self.session_id)
            self.last_event_type = norm_method
            return f"[dsh] session created: {self.session_id}"

        if norm_method in ("session.query.completed", "session.command.completed"):
            self.last_event_type = norm_method
            sid_key = ev_sid.strip() if isinstance(ev_sid, str) and ev_sid.strip() else self.session_id
            raw_cmd_id = params.get("commandId")
            cmd_id = raw_cmd_id.strip() if isinstance(raw_cmd_id, str) and raw_cmd_id.strip() else None
            record = dict(params)
            if cmd_id is not None:
                self.completed_queries[(sid_key, cmd_id)] = record
            else:
                self.completed_queries_no_id.append(record)

            finish_reason = str(params.get("finishReason") or "").strip()
            is_active_user_query = self.capture_assistant_output and (
                self.active_query_command_id is None
                or (cmd_id is not None and cmd_id == self.active_query_command_id)
            )
            if is_active_user_query:
                final_resp = params.get("finalResponse")
                if isinstance(final_resp, str) and final_resp.strip():
                    self.last_assistant_message = final_resp.strip()
                    self.delta_chunks = []
                if finish_reason and finish_reason.lower() not in ("completed", "ok"):
                    self.structured_error = True
                    if isinstance(final_resp, str) and final_resp.strip():
                        self.error_text = final_resp.strip()
                    else:
                        self.error_text = f"DSH query finished with reason '{finish_reason}'"
            return f"[dsh] query completed reason={finish_reason or 'completed'}"

        if norm_method != "session.event":
            self.last_event_type = method
            return None

        # Unwrap nested event payload (`params.event` and `event.data`)
        event = params.get("event") if isinstance(params.get("event"), dict) else params
        data = event.get("data") if isinstance(event.get("data"), dict) else event
        ev_type = str(event.get("type") or event.get("kind") or "").strip()
        self.last_event_type = ev_type or "session.event"

        # Ignore historical replay events if explicitly marked as replay during resume
        if params.get("replay") is True or event.get("replay") is True:
            return None

        ev_lower = ev_type.lower()

        if ev_lower in ("goal/change", "goal.change"):
            goal = data.get("goal") if isinstance(data.get("goal"), dict) else {}
            g_phase = goal.get("phase") or data.get("operation") or "updated"
            rounds = goal.get("roundsStarted")
            max_rounds = goal.get("maxGoalRounds")
            round_info = f" round={rounds}/{max_rounds}" if (rounds is not None and max_rounds is not None) else ""
            return f"[dsh] goal phase={g_phase}{round_info}"

        # Turn / lifecycle tracking
        if ev_lower in ("turn_start", "turn/start", "turn.start", "turn.started"):
            raw_turn = data.get("turn")
            turn_num = raw_turn if (isinstance(raw_turn, int) and not isinstance(raw_turn, bool)) else None
            self.turn = turn_num if turn_num is not None else (self.turn + 1)
            self.phase = "running"
            if self.capture_assistant_output:
                self.delta_chunks = []
            return f"[dsh] turn {self.turn} started"

        if ev_lower in ("turn_end", "turn/end", "turn.end", "turn.completed"):
            if self.capture_assistant_output and self.delta_chunks:
                candidate = "".join(self.delta_chunks).strip()
                if candidate:
                    self.last_assistant_message = candidate
            self.active_tool = None
            reason = data.get("reason") or event.get("reason")
            if isinstance(reason, dict):
                rkind = str(reason.get("kind") or "").lower()
                if rkind in ("error", "failed", "aborted"):
                    self.structured_error = True
                    self.error_text = str(reason.get("message") or reason.get("error") or f"DSH turn ended with {rkind}")
            usage = data.get("usage") or event.get("usage") or (
                data.get("metrics") if isinstance(data.get("metrics"), dict) else None
            )
            if usage is not None:
                self.usage = usage
            return f"[dsh] turn {self.turn or 1} ended"

        # Usage / token meter events (either on `data.usage` or `event.usage`)
        raw_usage = data.get("usage") if isinstance(data.get("usage"), dict) else event.get("usage")
        if isinstance(raw_usage, dict):
            self.usage = raw_usage

        # Tool call / tool result progress
        if any(tok in ev_lower for tok in ("tool_call", "tool/call", "tool.call", "tool.start", "tool_use")):
            tool = (
                data.get("toolName")
                or data.get("tool_name")
                or data.get("name")
                or event.get("toolName")
                or event.get("name")
            )
            if isinstance(tool, str) and tool.strip():
                self.active_tool = tool.strip()
                return f"[dsh] tool call: {self.active_tool}"
            return None

        if any(tok in ev_lower for tok in ("tool_result", "tool/result", "tool.result", "tool.end")):
            finished = self.active_tool
            self.active_tool = None
            if finished:
                return f"[dsh] tool done: {finished}"
            return None

        # Error events
        if ev_lower in ("error", "turn.failed", "turn/error", "agent.error", "session.error", "llm.error"):
            self.structured_error = True
            err = data.get("error") or data.get("message") or event.get("error") or event.get("message")
            if isinstance(err, dict):
                self.error_text = str(err.get("message") or json.dumps(err, ensure_ascii=False))
            elif err:
                self.error_text = str(err)
            else:
                self.error_text = f"DSH emitted error event: {ev_type}"
            return f"[dsh] error: {self.error_text}"

        if not self.capture_assistant_output:
            return None

        # Assistant text delta events
        if any(tok in ev_lower for tok in ("delta", "chunk")):
            if "reason" in ev_lower or "think" in ev_lower:
                return None
            delta = data.get("delta") or data.get("text") or data.get("content") or event.get("delta") or event.get("text")
            if isinstance(delta, str) and delta:
                self.delta_chunks.append(delta)
            return None

        # Complete assistant message / final events (`assistant/message` has `data.message.content`)
        msg_obj = data.get("message") if isinstance(data.get("message"), dict) else (
            event.get("message") if isinstance(event.get("message"), dict) else None
        )
        role = str(
            (msg_obj.get("role") if msg_obj else None)
            or data.get("role")
            or event.get("role")
            or ""
        ).lower()
        is_assistant_msg = (
            role == "assistant"
            or ev_lower in (
                "assistant",
                "assistant_message",
                "assistant.message",
                "assistant/message",
                "message.completed",
                "final",
            )
            or (ev_lower in ("message", "message/append", "message.appended") and role == "assistant")
        )
        if is_assistant_msg:
            text = ""
            if msg_obj is not None:
                if isinstance(msg_obj.get("text"), str) and msg_obj["text"].strip():
                    text = msg_obj["text"].strip()
                elif msg_obj.get("contentBlocks") is not None:
                    text = _extract_text_from_blocks(msg_obj.get("contentBlocks")).strip()
                elif msg_obj.get("content") is not None:
                    text = _extract_text_from_blocks(msg_obj.get("content")).strip()
            if not text:
                if isinstance(data.get("text"), str) and data["text"].strip():
                    text = data["text"].strip()
                elif data.get("contentBlocks") is not None:
                    text = _extract_text_from_blocks(data.get("contentBlocks")).strip()
                elif data.get("content") is not None:
                    text = _extract_text_from_blocks(data.get("content")).strip()
                elif isinstance(event.get("text"), str) and event["text"].strip():
                    text = event["text"].strip()
            if text:
                self.last_assistant_message = text
                self.delta_chunks = []

        return None


def _build_dsh_env(backend_permission_mode: str, base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    env["DSH_PERMISSION_MODE"] = backend_permission_mode
    return env


def _same_directory(a: Path, b: Path) -> bool:
    if a == b:
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _validate_rpc_response_envelope(msg: dict[str, Any], method: str) -> dict[str, Any]:
    """Enforce JSON-RPC 2.0 response validity (fail closed on malformed envelopes)."""
    if msg.get("jsonrpc") != "2.0":
        raise DshProtocolError(
            f"DSH RPC '{method}' response has invalid jsonrpc version: {msg.get('jsonrpc')!r}",
            structured_error=False,
            protocol_error=True,
        )
    has_result = "result" in msg
    has_error = "error" in msg and msg["error"] is not None
    if has_error and has_result and msg["result"] is not None:
        raise DshProtocolError(
            f"DSH RPC '{method}' response contains both 'result' and 'error'.",
            structured_error=False,
            protocol_error=True,
        )
    if has_error:
        err = msg["error"]
        if isinstance(err, dict):
            emsg = str(err.get("message") or json.dumps(err, ensure_ascii=False))
        else:
            emsg = str(err)
        raise DshProtocolError(f"DSH RPC '{method}' error: {emsg}", structured_error=True)
    if not has_result:
        raise DshProtocolError(
            f"DSH RPC '{method}' response is missing both 'result' and 'error'.",
            structured_error=False,
            protocol_error=True,
        )
    result = msg["result"]
    if result is None:
        return {}
    if isinstance(result, dict):
        return result
    return {"value": result}


def run_dsh_sdk_session(
    *,
    cmd: list[str],
    cwd: Path,
    run_id: str,
    action: str,
    spec_text: str,
    backend_permission_mode: str,
    requested_mode: str,
    provider: str,
    model: str,
    effort: str | None,
    session_id: str | None,
    allowlist: frozenset[str],
    approval_hook: Path | None,
    approval_hook_timeout: int,
    raw_stdout_path: Path,
    raw_stderr_path: Path,
    events_ledger_path: Path,
    status_path: Path,
    final_message_path: Path,
    timeout: int,
    stream_stderr: bool,
    dsh_goal: bool = False,
    on_start: Callable[[int, str], None] | None = None,
    env: dict[str, str] | None = None,
    cancellation=None,
    terminate_tree_fn: Callable[[subprocess.Popen[Any]], bool],
) -> dict[str, Any]:
    """Execute one `run` or `resume` turn against `dsh --profile sdk` over stdio JSON-RPC."""
    target_session_id = session_id if (action == "resume" and session_id) else f"session-{uuid.uuid4()}"
    state = DshStreamState(
        run_id=run_id,
        session_id=target_session_id,
        action=action,
        cwd=str(cwd),
        mode=requested_mode,
        provider=provider,
        model=model,
    )

    def emit_progress(line: str | None) -> None:
        if stream_stderr and line:
            try:
                sys.stderr.write(line + "\n")
                sys.stderr.flush()
            except OSError:
                pass

    def write_heartbeat(*, critical: bool = False) -> None:
        try:
            heartbeat = state.to_heartbeat()
            heartbeat["pid"] = worker_pid
            heartbeat["state"] = state.phase if state.phase in ("completed", "timeout", "cancelled", "error") else "running"
            _atomic_write_json(status_path, heartbeat)
        except OSError as exc:
            if critical:
                state.add_warning(f"Failed to update DSH heartbeat status file: {exc}")

    def append_ledger(ledger_f: Any, direction: str, payload: dict[str, Any]) -> None:
        record = {
            "ts": _utc_now_iso(),
            "direction": direction,
            "payload": payload,
        }
        ledger_f.write(json.dumps(record, ensure_ascii=False) + "\n")
        ledger_f.flush()

    worker_pid = os.getpid()
    write_heartbeat()
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": _build_dsh_env(backend_permission_mode, env),
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    deadline: float | None = (time.monotonic() + timeout) if timeout > 0 else None
    incoming: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=MAX_INCOMING_QUEUE_ITEMS)
    stderr_lines: deque[str] = deque(maxlen=MAX_RETAINED_STDERR_LINES)
    write_queue: queue.Queue[tuple[bytes, threading.Event, list[BaseException | None]] | None] = queue.Queue()
    stop_readers = threading.Event()
    rpc_seq = 0
    timed_out = False
    cancelled = False
    tree_terminated = False
    protocol_error = False
    structured_error = False
    error_text: str | None = None
    exit_code: int | None = None
    shutdown_ack = False
    clean_shutdown_forced = False

    with (
        raw_stdout_path.open("w", encoding="utf-8", errors="replace") as raw_out_f,
        raw_stderr_path.open("w", encoding="utf-8", errors="replace") as raw_err_f,
        events_ledger_path.open("w", encoding="utf-8", errors="replace") as ledger_f,
        ExitStack() as startup,
        _managed_child(cmd, popen_kwargs, cancellation, terminate_tree_fn) as proc,
    ):
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            startup.callback(pipe.close)
        worker_pid = proc.pid
        if on_start:
            on_start(worker_pid, state.session_id)
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        def _put_incoming(item: tuple[str, Any]) -> None:
            while not stop_readers.is_set():
                try:
                    incoming.put(item, timeout=0.2)
                    return
                except queue.Full:
                    continue

        def _stdout_worker() -> None:
            try:
                while not stop_readers.is_set():
                    raw_bytes = proc.stdout.readline(MAX_FRAME_BYTES + 1)
                    if not raw_bytes:
                        break
                    if len(raw_bytes) > MAX_FRAME_BYTES and not raw_bytes.endswith(b"\n"):
                        # Drain remainder of oversized line to disk safely, then flag protocol error
                        raw_out_f.write(raw_bytes[:4096].decode("utf-8", errors="replace") + "\n")
                        raw_out_f.flush()
                        while True:
                            chunk = proc.stdout.readline(65536)
                            if not chunk or chunk.endswith(b"\n"):
                                break
                        _put_incoming(("oversized", len(raw_bytes)))
                        continue
                    line = raw_bytes.decode("utf-8", errors="replace")
                    raw_out_f.write(line)
                    raw_out_f.flush()
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        msg = json.loads(stripped)
                    except json.JSONDecodeError:
                        _put_incoming(("malformed", stripped[:500]))
                        continue
                    if isinstance(msg, dict):
                        _put_incoming(("json", msg))
                    else:
                        _put_incoming(("malformed", stripped[:500]))
            except (OSError, ValueError):
                pass
            finally:
                _put_incoming(("eof", None))

        def _stderr_worker() -> None:
            try:
                for raw_bytes in iter(lambda: proc.stderr.readline(65536), b""):
                    line = raw_bytes.decode("utf-8", errors="replace")
                    raw_err_f.write(line)
                    raw_err_f.flush()
                    stderr_lines.append(line.rstrip("\r\n")[-1024:])
            except (OSError, ValueError):
                pass

        def _stdin_writer() -> None:
            while True:
                item = write_queue.get()
                if item is None:
                    return
                encoded, done_ev, err_box = item
                try:
                    proc.stdin.write(encoded)
                    proc.stdin.flush()
                except BaseException as exc:
                    err_box[0] = exc
                finally:
                    done_ev.set()

        t_out = threading.Thread(target=_stdout_worker, daemon=True)
        t_err = threading.Thread(target=_stderr_worker, daemon=True)
        t_in = threading.Thread(target=_stdin_writer, daemon=True)
        t_out.start()
        t_err.start()
        t_in.start()
        startup.pop_all()  # SDK reader threads now own their pipes.

        def check_cancel():
            if cancellation and cancellation.event.is_set():
                raise KeyboardInterrupt

        def send_frame(frame: dict[str, Any], *, write_deadline: float | None = None) -> None:
            append_ledger(ledger_f, "client->server", frame)
            encoded = (json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8")
            done_ev = threading.Event()
            err_box: list[BaseException | None] = [None]
            write_queue.put((encoded, done_ev, err_box))
            eff_deadline = write_deadline if write_deadline is not None else deadline
            while not done_ev.is_set():
                check_cancel()
                if eff_deadline is not None:
                    rem = eff_deadline - time.monotonic()
                    if rem <= 0:
                        raise TimeoutError("Timed out writing JSON-RPC frame to DSH stdin")
                    wait_slice = min(0.2, rem)
                else:
                    wait_slice = 0.2
                done_ev.wait(timeout=wait_slice)
            if err_box[0] is not None:
                raise err_box[0]

        def handle_server_request(msg: dict[str, Any]) -> None:
            req_id = msg.get("id")
            method = str(msg.get("method") or "")
            raw_params = msg.get("params")

            if method == "approval/request":
                decision = evaluate_approval_request(
                    raw_params,
                    run_id=run_id,
                    cwd=cwd,
                    mode=requested_mode,
                    backend_permission_mode=backend_permission_mode,
                    allowlist=allowlist,
                    approval_hook=approval_hook,
                    approval_hook_timeout=approval_hook_timeout,
                    allowed_session_ids=frozenset(state.managed_session_ids),
                    remaining_deadline=deadline, env=env, cancellation=cancellation,
                    terminate_tree_fn=terminate_tree_fn,
                )
                state.record_approval(decision)
                append_ledger(ledger_f, "approval_decision", decision)
                if decision["outcome"] != "allowed-once":
                    tool_label = decision["tool_name"] or "unknown_tool"
                    reason_part = f" ({decision['reason']})" if decision["reason"] else ""
                    state.add_warning(
                        f"DSH approval {decision['outcome']} for tool '{tool_label}' "
                        f"[{decision['source']}]{reason_part}"
                    )
                emit_progress(
                    f"[dsh] approval {decision['outcome']} tool={decision['tool_name'] or 'unknown'} "
                    f"source={decision['source']}"
                )
                write_heartbeat()
                send_frame({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"outcome": decision["outcome"]},
                })
                return

            # Fail closed on any unsupported interactive server->client request (e.g. ask_user)
            warn = f"DSH server requested interactive method '{method}' which is fail-closed in headless delegate."
            state.add_warning(warn)
            append_ledger(ledger_f, "server_request_rejected", {"method": method, "id": req_id, "params": raw_params})
            emit_progress(f"[dsh] rejected unsupported server request: {method}")
            write_heartbeat()
            send_frame({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32601,
                    "message": f"Unsupported interactive client request in headless runner: {method}",
                },
            })

        def _pump_next_frame(wait_deadline: float | None, context_label: str) -> tuple[str, Any]:
            check_cancel()
            if wait_deadline is not None:
                remaining = wait_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Timed out waiting for {context_label}")
                poll_timeout = min(0.2, remaining)
            else:
                poll_timeout = 0.2
            try:
                kind, payload = incoming.get(timeout=poll_timeout)
            except queue.Empty:
                return ("empty", None)

            if kind == "eof":
                raise DshProtocolError(
                    f"DSH SDK server closed stdout unexpectedly while waiting for {context_label}.",
                    structured_error=False,
                    protocol_error=True,
                )
            if kind == "oversized":
                raise DshProtocolError(
                    f"DSH SDK server emitted an oversized frame exceeding {MAX_FRAME_BYTES} bytes.",
                    structured_error=False,
                    protocol_error=True,
                )
            if kind == "malformed":
                append_ledger(ledger_f, "server_malformed", {"line": payload})
                return ("malformed", payload)

            msg = payload
            append_ledger(ledger_f, "server->client", msg)
            if "method" in msg and "id" in msg:
                handle_server_request(msg)
                return ("server_request", msg)
            if "method" in msg and "id" not in msg:
                n_method = str(msg.get("method") or "")
                n_params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                prog = state.ingest_notification(n_method, n_params)
                write_heartbeat()
                emit_progress(prog)
                return ("notification", msg)
            return ("response", msg)

        def rpc_call(method: str, params: dict[str, Any], *, call_timeout: float | None = None) -> dict[str, Any]:
            nonlocal rpc_seq
            rpc_seq += 1
            req_id = rpc_seq
            if deadline is None and call_timeout is None:
                call_deadline: float | None = None
            elif deadline is None:
                assert call_timeout is not None
                call_deadline = time.monotonic() + call_timeout
            elif call_timeout is None:
                call_deadline = deadline
            else:
                call_deadline = min(deadline, time.monotonic() + call_timeout)

            send_frame({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}, write_deadline=call_deadline)

            while True:
                frame_kind, msg = _pump_next_frame(call_deadline, f"JSON-RPC response to '{method}'")
                if frame_kind != "response":
                    continue

                resp_id = msg.get("id")
                if type(resp_id) is type(req_id) and resp_id == req_id:
                    return _validate_rpc_response_envelope(msg, method)

        def wait_for_query_completed(
            expected_sid: str,
            expected_command_id: str,
            *,
            context_label: str = "DSH session/query/completed notification",
        ) -> dict[str, Any]:
            key = (expected_sid, expected_command_id)
            while True:
                if key in state.completed_queries:
                    return state.completed_queries.pop(key)
                _pump_next_frame(deadline, context_label)

        try:
            # 1. Process-wide initialize handshake
            state.phase = "initializing"
            write_heartbeat()
            init_params: dict[str, Any] = {
                "cwd": str(cwd),
                "provider": provider,
                "model": model,
                "approvalRequests": True,
            }
            if effort:
                init_params["reasoningEffort"] = effort
            init_res = rpc_call("initialize", init_params)
            server_info = init_res.get("serverInfo") if isinstance(init_res.get("serverInfo"), dict) else {}
            emit_progress(
                f"[dsh] initialized server={server_info.get('name', 'dsh-sdk')} "
                f"provider={provider} model={model}"
            )

            # 2. Resume persisted session: verify effective working directory & synchronize permission preset
            if action == "resume":
                state.phase = "resuming"
                state.capture_assistant_output = False
                write_heartbeat()
                try:
                    rpc_call("session/resume", {"sessionId": target_session_id})

                    # P1-2: Verify persisted session's effective working directory matches --cwd
                    wd_res = rpc_call("session/working-directory/get", {"sessionId": target_session_id})
                    raw_wd = wd_res.get("workingDirectory") or wd_res.get("cwd") or wd_res.get("path")
                    if not isinstance(raw_wd, str) or not raw_wd.strip():
                        raise DshProtocolError(
                            "DSH session/working-directory/get did not return a valid working directory for resumed session.",
                            structured_error=False,
                            protocol_error=True,
                        )
                    try:
                        actual_wd = Path(raw_wd.strip()).expanduser().resolve(strict=True)
                    except OSError as exc:
                        raise DshProtocolError(
                            f"Resumed DSH session working directory cannot be resolved: {raw_wd!r} ({exc})",
                            structured_error=True,
                        ) from exc
                    if not _same_directory(actual_wd, cwd):
                        raise DshProtocolError(
                            f"Resumed DSH session working directory mismatch: session belongs to {actual_wd}, "
                            f"but --cwd is {cwd}.",
                            structured_error=True,
                        )

                    # P1-1: Fail-closed permission synchronization via /permission command
                    perm_res = rpc_call(
                        "session/query",
                        {
                            "sessionId": target_session_id,
                            "contentBlocks": [{"type": "text", "text": f"/permission {backend_permission_mode}"}],
                        },
                    )
                    if perm_res.get("kind") != "command":
                        raise DshProtocolError(
                            f"Failed to synchronize DSH resumed session permission to '{backend_permission_mode}': "
                            f"expected command result, got kind={perm_res.get('kind')!r}.",
                            structured_error=False,
                            protocol_error=True,
                        )
                    exec_obj = perm_res.get("execution")
                    if not isinstance(exec_obj, dict):
                        raise DshProtocolError(
                            "DSH /permission response is missing 'execution' metadata.",
                            structured_error=False,
                            protocol_error=True,
                        )
                    perm_cmd_id = exec_obj.get("commandId")
                    if not isinstance(perm_cmd_id, str) or not perm_cmd_id.strip():
                        raise DshProtocolError(
                            "DSH /permission response is missing a valid 'commandId'.",
                            structured_error=False,
                            protocol_error=True,
                        )
                    res_obj = exec_obj.get("result")
                    if not isinstance(res_obj, dict):
                        raise DshProtocolError(
                            "DSH /permission response is missing 'execution.result'.",
                            structured_error=False,
                            protocol_error=True,
                        )
                    res_kind = str(res_obj.get("kind") or "").lower()
                    if res_kind == "error" or (res_kind and res_kind not in ("ok", "success", "output", "completed", "text")):
                        raise DshProtocolError(
                            f"Failed to switch resumed DSH session permission to '{backend_permission_mode}': "
                            f"{res_obj.get('text') or res_kind or 'unknown error'}",
                            structured_error=True,
                        )
                    perm_done = wait_for_query_completed(
                        target_session_id,
                        perm_cmd_id.strip(),
                        context_label="DSH /permission command completion",
                    )
                    perm_finish = str(perm_done.get("finishReason") or "").strip().lower()
                    if perm_finish and perm_finish not in ("completed", "ok"):
                        raise DshProtocolError(
                            f"DSH /permission command did not complete cleanly (finishReason={perm_finish!r}).",
                            structured_error=True,
                        )
                finally:
                    state.reset_for_new_turn()
                    state.capture_assistant_output = True

                emit_progress(f"[dsh] resumed session={target_session_id} mode={backend_permission_mode}")

            # 3. Enqueue prompt or multi-round native `/goal` query
            state.phase = "running"
            write_heartbeat()
            if dsh_goal:
                goal_query = format_dsh_goal_query(spec_text)
                q_res = rpc_call(
                    "session/query",
                    {
                        "sessionId": target_session_id,
                        "contentBlocks": [{"type": "text", "text": goal_query}],
                    },
                )
                emit_progress(f"[dsh] goal query submitted session={target_session_id}")
                if q_res.get("kind") != "command":
                    raise DshProtocolError(
                        f"DSH --dsh-goal expected command execution result, got kind={q_res.get('kind')!r}.",
                        structured_error=False,
                        protocol_error=True,
                    )
                exec_obj = q_res.get("execution")
                if not isinstance(exec_obj, dict):
                    raise DshProtocolError(
                        "DSH /goal response is missing 'execution' metadata.",
                        structured_error=False,
                        protocol_error=True,
                    )
                cmd_id = exec_obj.get("commandId")
                if not isinstance(cmd_id, str) or not cmd_id.strip():
                    raise DshProtocolError(
                        "DSH /goal response is missing a valid 'commandId'.",
                        structured_error=False,
                        protocol_error=True,
                    )
                res_obj = exec_obj.get("result")
                if isinstance(res_obj, dict) and str(res_obj.get("kind") or "").lower() == "error":
                    raise DshProtocolError(
                        f"DSH /goal command error: {res_obj.get('text') or 'unknown error'}",
                        structured_error=True,
                    )
                state.active_query_command_id = cmd_id.strip()
                goal_done = wait_for_query_completed(
                    target_session_id,
                    state.active_query_command_id,
                    context_label="DSH /goal completion notification",
                )
                goal_resp = goal_done.get("finalResponse")
                if isinstance(goal_resp, str) and goal_resp.strip():
                    state.last_assistant_message = goal_resp.strip()
                    state.delta_chunks = []
                goal_finish = str(goal_done.get("finishReason") or "").strip()
                if goal_finish and goal_finish.lower() not in ("completed", "ok"):
                    state.structured_error = True
                    state.error_text = (
                        goal_resp.strip()
                        if isinstance(goal_resp, str) and goal_resp.strip()
                        else f"DSH /goal finished with reason '{goal_finish}'"
                    )
            else:
                rpc_call(
                    "session/prompt",
                    {
                        "sessionId": target_session_id,
                        "contentBlocks": [{"type": "text", "text": spec_text}],
                    },
                )
                emit_progress(f"[dsh] prompt queued session={target_session_id}")

            # 4. Wait until root agent and managed descendants finish
            rpc_call("session/wait", {"sessionId": target_session_id})
            state.phase = "completed"
            write_heartbeat(critical=True)
            emit_progress(f"[dsh] session completed session={state.session_id}")

            # 5. Best-effort graceful shutdown
            try:
                rpc_call("shutdown", {}, call_timeout=3.0)
                shutdown_ack = True
            except (TimeoutError, DshProtocolError, OSError):
                shutdown_ack = False
        except TimeoutError as exc:
            timed_out = True
            state.phase = "timeout"
            error_text = str(exc)
            write_heartbeat(critical=True)
            emit_progress(f"[dsh] timeout: {error_text}")
        except KeyboardInterrupt:
            cancelled = True
            state.phase = "cancelled"
            error_text = "Cancelled by user interrupt."
            write_heartbeat(critical=True)
        except DshProtocolError as exc:
            state.phase = "error"
            structured_error = exc.structured_error
            protocol_error = exc.protocol_error
            error_text = str(exc)
            write_heartbeat(critical=True)
            emit_progress(f"[dsh] error: {error_text}")
        except (BrokenPipeError, OSError) as exc:
            state.phase = "error"
            protocol_error = True
            error_text = f"DSH SDK stdio pipe error: {exc}"
            write_heartbeat(critical=True)
        finally:
            stop_readers.set()
            write_queue.put(None)
            if cancellation and cancellation.event.is_set():
                cancelled = True
                state.phase = "cancelled"
                error_text = "Cancelled by batch interrupt."
            force_kill_first = timed_out or cancelled or protocol_error or structured_error
            if force_kill_first:
                tree_terminated = proc.poll() is not None if cancelled and cancellation else terminate_tree_fn(proc)
            else:
                t_in.join(timeout=1.0)
                if not t_in.is_alive():
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    clean_shutdown_forced = shutdown_ack
                    tree_terminated = terminate_tree_fn(proc)

            exit_code = proc.returncode
            t_in.join(timeout=1.0)
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
            # Only close buffered pipes if their owning threads have exited to prevent lock deadlocks
            if not t_in.is_alive():
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if not t_out.is_alive():
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            if not t_err.is_alive():
                try:
                    proc.stderr.close()
                except OSError:
                    pass

    # Combine notification-level structured errors with RPC-level errors
    if state.structured_error and not error_text:
        structured_error = True
        error_text = state.error_text

    final_message = state.final_message()
    if (
        not timed_out
        and not cancelled
        and not structured_error
        and not protocol_error
        and not final_message
        and state.event_count == 0
    ):
        protocol_error = True
        error_text = "DSH SDK session finished with zero events and no assistant output."

    final_message_path.write_text(final_message, encoding="utf-8")

    # Only normalize exit code when an acknowledged clean shutdown required terminating
    # a lingering wrapper process; never mask unexpected backend crashes.
    effective_exit_code = exit_code
    if (
        not timed_out
        and not cancelled
        and not structured_error
        and not protocol_error
        and state.phase == "completed"
        and clean_shutdown_forced
        and tree_terminated
    ):
        effective_exit_code = 0

    return {
        "heartbeat": state.to_heartbeat(),
        "exit_code": effective_exit_code,
        "timed_out": timed_out,
        "cancelled": cancelled,
        "tree_terminated": tree_terminated,
        "session_id": state.session_id,
        "final_message": final_message,
        "structured_error": structured_error,
        "protocol_error": protocol_error,
        "error_text": error_text,
        "usage": state.usage,
        "stderr_text": "\n".join(stderr_lines),
        "approvals": state.approvals,
        "approvals_summary": {
            "total": state.approvals_total,
            "allowed": state.approvals_allowed,
            "denied": state.approvals_denied,
            "truncated": state.approvals_total > len(state.approvals),
        },
        "approval_warnings": state.approval_warnings,
        "event_count": state.event_count,
        "provider": provider,
        "model": model,
    }
