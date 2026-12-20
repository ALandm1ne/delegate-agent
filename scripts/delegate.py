#!/usr/bin/env python3
"""Zero-dependency headless runner for the delegate-agent skill (Python 3.10+).

Wraps Codex CLI (`codex`), Claude Code CLI (`claude`), Antigravity CLI (`agy`),
and DeepSeek Harness (`dsh --profile sdk`) with deterministic workspace/cost-tier
guardrails, safe UTF-8 spec passing, isolated per-run scratch artifacts,
process-tree timeout cleanup, fail-closed structured output parsing, programmatic
approval policy/hook auditing, and a compact JSON summary for main-agent context
efficiency.
"""
from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, TimeoutError as FutureTimeout, wait
from dataclasses import dataclass
import math
import json
import os
from pathlib import Path, PureWindowsPath
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import uuid

if __name__ == "__main__":
    sys.dont_write_bytecode = True  # Even dry runs should leave the skill directory untouched.

import dsh_sdk
import stream_monitor

BUILT_IN_BACKENDS: dict[str, str] = {
    "codex": "codex",
    "claude": "claude",
    "antigravity": "agy",
    "dsh": "dsh",
}

BACKEND_CAPABILITIES: dict[str, dict[str, Any]] = {
    "codex": {
        "efforts": frozenset({"low", "medium", "high", "xhigh", "max", "ultra"}),
        "supports_worktree": True,
        "worktree_accepts_name": False,
        "supports_output_schema": True,
        "supports_skip_git_repo_check": True,
        "supports_claude_tools": False,
        "supports_dsh_controls": False,
    },
    "claude": {
        "efforts": frozenset({"low", "medium", "high", "xhigh", "max"}),
        "supports_worktree": True,
        "worktree_accepts_name": True,
        "supports_output_schema": True,
        "supports_skip_git_repo_check": False,
        "supports_claude_tools": True,
        "supports_dsh_controls": False,
    },
    "antigravity": {
        "efforts": frozenset({"low", "medium", "high", "xhigh", "max"}),
        "supports_worktree": False,
        "worktree_accepts_name": False,
        "supports_output_schema": True,
        "supports_skip_git_repo_check": False,
        "supports_claude_tools": False,
        "supports_dsh_controls": False,
    },
    "dsh": {
        "efforts": frozenset({"off", "low", "medium", "high", "xhigh", "max"}),
        "supports_worktree": False,
        "worktree_accepts_name": False,
        "supports_output_schema": False,
        "supports_skip_git_repo_check": False,
        "supports_claude_tools": False,
        "supports_dsh_controls": True,
    },
}

MAX_TIMEOUT = 365 * 86400
UNSAFE_MODES = {
    "codex": "danger-full-access", "claude": "bypassPermissions",
    "antigravity": "dangerously-skip-permissions", "dsh": "danger-full-access",
}
HIGH_COST_EFFORTS: frozenset[str] = frozenset({"xhigh", "max", "ultra"})
HIGH_COST_MODEL_RE = re.compile(r"(?:^|[-_:])(xhigh|max|ultra)$", re.IGNORECASE)
UUID_SESSION_RE = re.compile(
    r"(?:session|thread)[ _-]?id\s*[:=]\s*([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
    re.IGNORECASE,
)

SOFT_DENIED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"configured to ask a human for approval", re.IGNORECASE),
    re.compile(r"immediately rejects approval requests", re.IGNORECASE),
    re.compile(r"sandbox provisioning", re.IGNORECASE),
    re.compile(r"not inside a trusted directory", re.IGNORECASE),
    re.compile(r"\bsoft[- ]?denied\b", re.IGNORECASE),
    re.compile(r"\bpermission\s+(?:denied|refused|required)\b", re.IGNORECASE),
    re.compile(r"\brequires?\s+(?:interactive\s+)?approval\b", re.IGNORECASE),
    re.compile(r"\bapproval\s+(?:required|denied)\b", re.IGNORECASE),
    re.compile(r"\bdenied\s+by\s+sandbox\b", re.IGNORECASE),
    re.compile(r"\baccess\s+(?:is\s+)?denied\b", re.IGNORECASE),
    re.compile(r"\boperation\s+not\s+permitted\b", re.IGNORECASE),
    re.compile(r"\btool\s+\S+\s+(?:was\s+)?blocked\b", re.IGNORECASE),
)

# Heuristic filter to avoid flagging quoted markdown tables / source grep lines echoed to stderr
SOFT_DENIED_NOISE_RE = re.compile(
    r"^(?:\|.*\|$|\d+\s{2,}|[^\s:]+:\d+:)",
)

AUTH_OR_PROXY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"authentication\s+required", re.IGNORECASE),
    re.compile(r"not\s+authenticated|unauthenticated|unauthorized", re.IGNORECASE),
    re.compile(r"invalid\s+api\s+key|api\s+key\s+(?:missing|invalid)", re.IGNORECASE),
    re.compile(r"connection\s+refused|econnrefused|failed\s+to\s+connect", re.IGNORECASE),
    re.compile(r"status\s*[:=]?\s*(?:401|403)\b", re.IGNORECASE),
)

UNKNOWN_MODEL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"unknown\s+model", re.IGNORECASE),
    re.compile(r"model\s+.*?\s+not\s+found", re.IGNORECASE),
    re.compile(r"invalid\s+model", re.IGNORECASE),
)

# Windows cmd.exe metacharacters that must not appear in argv when invoking a .cmd/.bat shim
WINDOWS_CMD_UNSAFE_RE = re.compile(r'[\r\n\x00&|<>^%!]')
# Conservative limit for Antigravity argv prompt on Windows (CreateProcessW limit is 32,767 chars)
WINDOWS_MAX_ARGV_SPEC_CHARS = 24000
MAX_WARNING_LINE_CHARS = 240
MAX_ERROR_TEXT_CHARS = 1000


class GuardrailError(ValueError):
    """Raised when a deterministic safety, workspace, or cost-tier check fails."""

    def __init__(self, message: str, *, category: str = "guardrail_blocked") -> None:
        super().__init__(message)
        self.category = category


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _emit_json(payload: dict[str, Any]) -> None:
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    try:
        sys.stdout.write(text)
    except UnicodeEncodeError:
        sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=True) + "\n")


def _truncate_text(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit] + "... [truncated]"


def validate_directory(raw_path: str, *, label: str = "--cwd") -> Path:
    """Ensure a workspace/add-dir path is explicitly absolute, exists, and is not root or $HOME."""
    if not raw_path or not raw_path.strip() or "\x00" in raw_path:
        raise GuardrailError(f"{label} must be a non-empty absolute directory path.")

    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        raise GuardrailError(
            f"{label} must be an explicit absolute path (relative paths are rejected): {raw_path}"
        )

    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise GuardrailError(f"{label} does not exist or cannot be resolved: {candidate} ({exc})") from exc

    if not resolved.is_dir():
        raise GuardrailError(f"{label} is not a directory: {resolved}")

    if resolved == resolved.parent:
        raise GuardrailError(f"{label} must not be a filesystem, drive, or UNC share root: {resolved}")

    home = Path.home().resolve()
    same_as_home = resolved == home
    if not same_as_home:
        try:
            same_as_home = os.path.samefile(resolved, home)
        except OSError:
            same_as_home = False
    if same_as_home:
        raise GuardrailError(f"{label} must not be the user home directory: {resolved}")

    return resolved


def validate_session_id(backend: str, raw_session_id: str | None) -> str:
    """Validate explicit session/conversation IDs to prevent option injection (e.g. '--last')."""
    if not isinstance(raw_session_id, str) or not raw_session_id.strip():
        raise GuardrailError("Continuation requires a non-empty --session-id.")
    sid = raw_session_id.strip()

    if sid.startswith("-"):
        raise GuardrailError(
            f"--session-id must not start with '-' (refusing flag-like value: {sid!r})."
        )
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in sid):
        raise GuardrailError("--session-id must not contain whitespace or control characters.")

    if backend == "codex":
        try:
            parsed = uuid.UUID(sid)
        except ValueError as exc:
            raise GuardrailError(
                f"Codex continuation requires an explicit UUID --session-id (got: {sid!r})."
            ) from exc
        return str(parsed)

    return sid


def is_high_cost_tier(model: str | None, effort: str | None) -> bool:
    if effort and effort.lower() in HIGH_COST_EFFORTS:
        return True
    if model and HIGH_COST_MODEL_RE.search(model.strip()):
        return True
    return False


def load_and_validate_receipt(args: argparse.Namespace) -> dict[str, Any]:
    """Load and verify a prior run's receipt.json against the current resume target."""
    path = Path(args.receipt).expanduser()
    if not path.is_file():
        raise GuardrailError(f"--receipt file does not exist: {path}", category="invalid_receipt")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GuardrailError(f"Failed to parse --receipt JSON: {exc}", category="invalid_receipt") from exc
    if not isinstance(data, dict):
        raise GuardrailError("--receipt must contain a JSON object.", category="invalid_receipt")

    rec_backend = data.get("backend")
    if not isinstance(rec_backend, str) or rec_backend not in BUILT_IN_BACKENDS:
        raise GuardrailError("Invalid --receipt backend.", category="invalid_receipt")
    if args.backend is not None and args.backend != rec_backend:
        raise GuardrailError("--receipt backend mismatch.")
    rec_sid = data.get("session_id")
    rec_cwd = data.get("cwd")
    if not isinstance(rec_sid, str) or not isinstance(rec_cwd, str):
        raise GuardrailError("Invalid --receipt session_id or cwd.", category="invalid_receipt")
    try:
        sid = validate_session_id(rec_backend, rec_sid)
        cwd = validate_directory(rec_cwd, label="--receipt cwd")
    except GuardrailError as exc:
        raise GuardrailError(str(exc), category="invalid_receipt") from exc
    if args.session_id is not None and validate_session_id(rec_backend, args.session_id) != sid:
        raise GuardrailError("--receipt session_id mismatch.")
    if args.cwd is not None and not os.path.samefile(validate_directory(args.cwd), cwd):
        raise GuardrailError("--receipt cwd mismatch.")

    for bool_field in ("unsafe_full_access", "high_cost_tier", "skip_git_repo_check",
                       "ephemeral", "codex_approve_for_me", "resumable"):
        if bool_field in data and not isinstance(data[bool_field], bool):
            raise GuardrailError(
                f"--receipt field '{bool_field}' must be a boolean.",
                category="invalid_receipt",
            )
    if data.get("ephemeral") or data.get("resumable") is False:
        raise GuardrailError("This receipt is explicitly non-resumable.", category="invalid_receipt")
    for opt_str_field in (
        "fallback_model",
        "requested_mode",
        "backend_permission_mode",
        "sandbox_enforcement",
        "model",
        "effort",
        "dsh_provider",
    ):
        val = data.get(opt_str_field)
        if val is not None and not isinstance(val, str):
            raise GuardrailError(
                f"--receipt field '{opt_str_field}' must be a string or null.",
                category="invalid_receipt",
            )
    rec_mode = data.get("requested_mode")
    if rec_mode is not None and rec_mode not in ("read-only", "workspace-write", "inherited_unverified"):
        raise GuardrailError(
            f"--receipt contains unrecognized 'requested_mode': {rec_mode!r}.",
            category="invalid_receipt",
        )

    unsafe = data.get("unsafe_full_access", False)
    permission = data.get("backend_permission_mode")
    disabled = data.get("sandbox_enforcement") == "disabled_unsafe"
    if unsafe != disabled or (unsafe and permission not in (None, UNSAFE_MODES[rec_backend])) or (
        not unsafe and permission in UNSAFE_MODES.values()
    ):
        raise GuardrailError("Contradictory permission fields in --receipt.", category="invalid_receipt")
    if rec_backend == "codex" and permission in ("read-only", "workspace-write"):
        if rec_mode is None:
            data["requested_mode"] = permission
        elif rec_mode != permission:
            raise GuardrailError("Contradictory Codex modes in --receipt.", category="invalid_receipt")
    if data.get("fallback_model") is not None:
        names = validate_fallback(data["fallback_model"], args.confirm_high_tier)
        if any(is_high_cost_tier(name, None) for name in names.split(",")):
            data["high_cost_tier"] = True

    args.backend, args.cwd, args.session_id = rec_backend, str(cwd), sid
    if rec_backend == "codex" and data.get("skip_git_repo_check"):
        args.skip_git_repo_check = True
    return data


def resolve_permission_plan(
    args: argparse.Namespace,
    *,
    receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Single source of truth for permissions shared by argv, dry-run, and summary."""
    backend = args.backend
    # Continuations inherit a requested mode, never an old sandbox enforcement claim.
    inherited_unsafe = (
        args.action in ("resume", "fork")
        and receipt is not None
        and args.mode is None
        and not args.unsafe_full_access
        and bool(receipt.get("unsafe_full_access"))
    )
    rec_req_mode = str(receipt.get("requested_mode") or "") if receipt is not None else ""
    if args.mode is not None:
        requested_mode = args.mode
    elif args.action in ("resume", "fork") and rec_req_mode in ("read-only", "workspace-write"):
        requested_mode = rec_req_mode
    else:
        requested_mode = "read-only"

    if args.unsafe_full_access or inherited_unsafe:
        backend_perm = UNSAFE_MODES[backend]
        return {
            "effective_mode": "unsafe-full-access",
            "requested_mode": requested_mode,
            "backend_permission_mode": backend_perm,
            "unsafe_full_access": True,
            "sandbox_enforcement": "disabled_unsafe",
            "receipt_verified": receipt is not None,
        }

    if backend == "codex":
        backend_perm = "workspace-write" if requested_mode == "workspace-write" else "read-only"
        enforcement = "os_sandbox"
    elif backend == "claude":
        backend_perm = "acceptEdits" if requested_mode == "workspace-write" else "plan"
        enforcement = "permission_mode_only"
    elif backend == "antigravity":
        backend_perm = "accept-edits" if requested_mode == "workspace-write" else "plan"
        enforcement = "best_effort_sandbox"
    elif backend == "dsh":
        backend_perm = "workspace-write" if requested_mode == "workspace-write" else "read-only"
        enforcement = "unverified_custom_patch" if bool(args.dsh_patch) else "workspace_sandbox"
    else:
        raise GuardrailError(f"Unsupported backend: {backend}")

    return {
        "effective_mode": requested_mode,
        "requested_mode": requested_mode,
        "backend_permission_mode": backend_perm,
        "unsafe_full_access": False,
        "sandbox_enforcement": enforcement,
        "receipt_verified": receipt is not None,
    }


def validate_fallback(raw: str, confirmed: bool) -> str:
    names = [part.strip() for part in raw.split(",")]
    if any(not item or item.startswith("-") or any(c.isspace() for c in item) for item in names):
        raise GuardrailError("--fallback-model requires a non-empty name at every position.")
    if not confirmed and any(is_high_cost_tier(item, None) for item in names):
        raise GuardrailError("High-consumption fallback requires --confirm-high-tier.")
    return ",".join(names)


def enforce_guardrails(
    args: argparse.Namespace,
) -> tuple[Path, list[Path], str | None, dict[str, Any] | None, Path | None]:
    """Run all deterministic workspace, capability, sandbox, receipt, and cost-tier guardrails."""
    continuing = args.action in ("resume", "fork")
    receipt = load_and_validate_receipt(args) if continuing and args.receipt is not None else None
    if args.backend is None or args.cwd is None or (continuing and args.session_id is None):
        raise GuardrailError("Supply --receipt or all of --backend, --cwd and --session-id."
                             if continuing else "An explicit --cwd and backend are required.")
    caps = BACKEND_CAPABILITIES[args.backend]
    cwd = validate_directory(args.cwd, label="--cwd")
    add_dirs = [validate_directory(d, label="--add-dir") for d in (args.add_dir or [])]

    if not 0 <= args.timeout <= MAX_TIMEOUT:
        raise GuardrailError(f"--timeout must be between 0 and {MAX_TIMEOUT} seconds.")
    if args.preview_chars < 0:
        raise GuardrailError("--preview-chars must be >= 0.")

    if args.model is not None and (not args.model.strip() or args.model.startswith("-")):
        raise GuardrailError("--model must be a non-empty model slug (omit to inherit default).")
    if args.dsh_provider is not None and not args.dsh_provider.strip():
        raise GuardrailError("--dsh-provider must be a non-empty provider name (omit to inherit default).")

    if args.effort and args.effort.lower() not in caps["efforts"]:
        supported = ", ".join(sorted(caps["efforts"]))
        raise GuardrailError(
            f"--effort '{args.effort}' is not supported for backend '{args.backend}' "
            f"(supported: {supported})."
        )

    if is_high_cost_tier(args.model, args.effort) and not args.confirm_high_tier:
        raise GuardrailError(
            "Explicit high-consumption reasoning tier (xhigh/max/ultra) requires user "
            "confirmation and --confirm-high-tier."
        )

    if args.unsafe_full_access and not args.confirm_unsafe:
        raise GuardrailError(
            "Relaxing the workspace sandbox (--unsafe-full-access) requires explicit "
            "per-run user authorization and --confirm-unsafe."
        )

    validated_sid = validate_session_id(args.backend, args.session_id) if continuing else None
    if args.action == "fork" and args.backend not in ("codex", "claude"):
        raise GuardrailError("Only Codex and Claude support fork.", category="unsupported_capability")
    if args.backend == "codex":
        if continuing and args.add_dir:
            raise GuardrailError("Codex resume/fork cannot set --add-dir. Start a fresh run.")
        if args.worktree is not None and (args.action in ("resume", "review") or args.ephemeral):
            raise GuardrailError("Codex --worktree is incompatible with resume, review and --ephemeral.")
    if args.fork_session and args.action != "resume":
        raise GuardrailError("--fork-session is only valid with resume.")

    inherited_unsafe = bool(receipt and receipt.get("unsafe_full_access") and args.mode is None)
    if receipt and (receipt.get("high_cost_tier") or is_high_cost_tier(
        receipt.get("model"), receipt.get("effort")
    )) and not args.confirm_high_tier:
        raise GuardrailError("A high-consumption --receipt requires --confirm-high-tier.")
    if inherited_unsafe and not args.confirm_unsafe:
        raise GuardrailError("Unsafe --receipt requires --confirm-unsafe or an explicit --mode downgrade.")

    if args.action == "review":
        if args.backend != "codex":
            raise GuardrailError("Native review requires Codex. Use run --mode read-only for this backend.")
        if args.mode is not None or args.add_dir or args.output_schema is not None or args.image:
            raise GuardrailError("Review does not support --mode, --add-dir, --output-schema or --image.")
        targets = [value for value in (args.base, args.commit) if value is not None]
        target_count = len(targets) + int(args.uncommitted)
        if target_count > 1 or any(not v.strip() or v.startswith("-") for v in targets):
            raise GuardrailError("Select one valid target from --uncommitted, --base or --commit.")
        if args.title is not None and (
            not args.commit or not args.title.strip() or args.title.lstrip().startswith("-")
            or not args.title.isprintable()
        ):
            raise GuardrailError("Use --title with --commit and a printable title that does not start with a dash.")
        custom = args.spec_file is not None or args.spec_text is not None
        if custom and target_count:
            raise GuardrailError("codex exec review treats a diff target and custom prompt as mutually exclusive. "
                                 "Use run --mode read-only for both.")
        if not custom and not target_count:
            raise GuardrailError("Review requires --uncommitted, --base, --commit or a custom spec.")

    if args.codex_approve_for_me and not (
        args.backend == "codex" and args.action == "run" and args.mode == "workspace-write"
        and not args.unsafe_full_access
    ):
        raise GuardrailError("--codex-approve-for-me requires a confined Codex run with --mode workspace-write.")
    if args.ephemeral and args.backend not in ("codex", "claude"):
        raise GuardrailError("--ephemeral requires Codex or Claude.")
    if args.image and args.backend != "codex":
        raise GuardrailError("--image requires Codex.")
    for image in args.image:
        if "," in image or "," in str(Path(image).expanduser().resolve()):
            raise GuardrailError("Codex splits image paths at commas. Choose a path without commas.")
        if not Path(image).expanduser().is_file():
            raise GuardrailError(f"--image must be a regular file: {image}")
    if args.max_budget_usd is not None and (not math.isfinite(args.max_budget_usd) or args.max_budget_usd <= 0):
        raise GuardrailError("--max-budget-usd must be positive and finite.")
    if args.fallback_model is not None:
        args.fallback_model = validate_fallback(args.fallback_model, args.confirm_high_tier)
    if args.claude_restricted and (args.unsafe_full_access or inherited_unsafe):
        raise GuardrailError("--claude-restricted conflicts with unsafe full access.")

    if args.worktree is not None:
        if args.worktree.startswith("-"):
            raise GuardrailError("Worktree names cannot be flags.")
        if not caps["supports_worktree"]:
            raise GuardrailError(
                f"Backend '{args.backend}' does not expose a native --worktree flag; create a "
                "Git worktree first and pass its path via --cwd."
            )
        if args.worktree != "" and not caps["worktree_accepts_name"]:
            raise GuardrailError(
                f"Backend '{args.backend}' --worktree does not accept a custom name "
                f"(got {args.worktree!r}); pass --worktree without a value."
            )

    if not caps["supports_claude_tools"] and (
        args.tools is not None or args.allowed_tools is not None or args.disallowed_tools is not None
        or args.fork_session or args.max_budget_usd is not None or args.fallback_model is not None
        or args.claude_restricted
    ):
        raise GuardrailError(
            "Tool controls, --fork-session, --max-budget-usd, --fallback-model and "
            "--claude-restricted are only supported for --backend claude."
        )

    if not caps["supports_dsh_controls"] and (
        args.dsh_provider is not None
        or args.dsh_patch
        or args.dsh_approve_tools is not None
        or args.approval_hook is not None
        or args.approval_hook_timeout is not None
        or args.dsh_goal
    ):
        raise GuardrailError(
            "--dsh-provider, --dsh-patch, --dsh-approve-tools, --approval-hook, "
            "--approval-hook-timeout, and --dsh-goal are only supported for --backend dsh."
        )

    if args.approval_hook_timeout is not None and not 0 < args.approval_hook_timeout <= MAX_TIMEOUT:
        raise GuardrailError(f"--approval-hook-timeout must be between 1 and {MAX_TIMEOUT} seconds.")

    if args.backend == "dsh" and args.dsh_approve_tools is not None:
        effective_unsafe = bool(args.unsafe_full_access or inherited_unsafe)
        if not effective_unsafe:
            allowlist = dsh_sdk.parse_tool_allowlist(args.dsh_approve_tools)
            if "*" in allowlist:
                raise GuardrailError(
                    "Wildcard --dsh-approve-tools '*' is blocked under confined modes (read-only / workspace-write); "
                    "use --unsafe-full-access --confirm-unsafe for unrestricted execution."
                )
            disallowed = sorted(
                t for t in allowlist if t.lower() in dsh_sdk.CONFINED_DISALLOWED_APPROVAL_TOOLS
            )
            if disallowed:
                raise GuardrailError(
                    f"Hard permission ceiling: --dsh-approve-tools cannot pre-approve privilege-expanding tool(s) "
                    f"{', '.join(disallowed)} under confined modes; use --unsafe-full-access --confirm-unsafe instead."
                )

    for raw_patch in (args.dsh_patch or []):
        if not raw_patch or not raw_patch.strip() or "\x00" in raw_patch or "\n" in raw_patch or "\r" in raw_patch:
            raise GuardrailError("--dsh-patch must be a valid file path.")
        patch_path = Path(raw_patch).expanduser()
        if not patch_path.is_file():
            raise GuardrailError(f"--dsh-patch file does not exist: {patch_path}")

    approval_hook_path: Path | None = None
    if args.approval_hook is not None:
        raw_hook = args.approval_hook.strip()
        if not raw_hook or "\x00" in raw_hook or "\n" in raw_hook or "\r" in raw_hook:
            raise GuardrailError("--approval-hook must be a valid absolute executable or script path.")
        hook_candidate = Path(raw_hook).expanduser()
        if not hook_candidate.is_absolute():
            raise GuardrailError(
                f"--approval-hook must be an explicit absolute path (got: {raw_hook!r})."
            )
        try:
            approval_hook_path = hook_candidate.resolve(strict=True)
        except OSError as exc:
            raise GuardrailError(f"--approval-hook file does not exist: {hook_candidate} ({exc})") from exc
        if not approval_hook_path.is_file():
            raise GuardrailError(f"--approval-hook is not a regular file: {approval_hook_path}")
        if os.name != "nt" and approval_hook_path.suffix.lower() != ".py" and not os.access(approval_hook_path, os.X_OK):
            raise GuardrailError(f"--approval-hook is not executable: {approval_hook_path}")
        if os.name == "nt" and _is_windows_batch_shim(str(approval_hook_path)) and WINDOWS_CMD_UNSAFE_RE.search(str(approval_hook_path)):
            raise GuardrailError(f"--approval-hook path contains shell-unsafe characters for batch shim: {approval_hook_path}")

    if not caps["supports_skip_git_repo_check"] and args.skip_git_repo_check:
        raise GuardrailError("--skip-git-repo-check is only supported for --backend codex.")

    if args.output_schema is not None:
        if not caps["supports_output_schema"]:
            raise GuardrailError(
                f"--output-schema is not supported by this runner for backend '{args.backend}'."
            )
        schema_path = Path(args.output_schema).expanduser()
        if not schema_path.is_file():
            raise GuardrailError(f"--output-schema file does not exist: {schema_path}")

        if args.backend == "claude":
            try:
                schema = json.loads(schema_path.read_text(encoding="utf-8-sig"))
                if not isinstance(schema, dict):
                    raise ValueError("expected an object")
                args.claude_schema = json.dumps(schema, separators=(",", ":"), allow_nan=False)
            except (OSError, ValueError) as exc:
                raise GuardrailError(f"Invalid --output-schema JSON object: {exc}") from exc

    return cwd, add_dirs, validated_sid, receipt, approval_hook_path


def read_spec(spec_file: str) -> str:
    try:
        if spec_file == "-":
            text = sys.stdin.read()
        else:
            path = Path(spec_file).expanduser()
            if not path.is_file():
                raise GuardrailError(f"--spec-file does not exist: {path}", category="invalid_spec")
            text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise GuardrailError(
            f"Execution Spec is not valid UTF-8: {exc}", category="invalid_spec"
        ) from exc
    except OSError as exc:
        raise GuardrailError(
            f"Failed to read Execution Spec: {exc}", category="invalid_spec"
        ) from exc

    if not text.strip():
        raise GuardrailError("Execution Spec is empty.", category="invalid_spec")
    return text


def _is_windows_batch_shim(executable: str) -> bool:
    return PureWindowsPath(executable).suffix.lower() in (".cmd", ".bat")


def _trusted_path_dirs(path_env: str | None = None) -> list[Path]:
    raw = os.environ.get("PATH", "") if path_env is None else path_env
    dirs: list[Path] = []
    seen: set[str] = set()
    for entry in raw.split(os.pathsep):
        cleaned = entry.strip().strip('"')
        if not cleaned:
            # Never search implicit CWD via empty PATH entries
            continue
        p = Path(cleaned)
        if not p.is_absolute():
            # Never search relative PATH entries such as '.'
            continue
        key = str(p).lower() if os.name == "nt" else str(p)
        if key in seen:
            continue
        seen.add(key)
        if os.path.isdir(p):
            dirs.append(p)
    return dirs


def _windows_ordered_exts(pathext: str | None = None) -> list[str]:
    raw = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD") if pathext is None else pathext
    # Always split Windows PATHEXT with ';' regardless of host OS (so cross-platform tests work on POSIX)
    exts = [e.strip().lower() for e in raw.split(";") if e.strip().startswith(".")]
    if not exts:
        exts = [".com", ".exe", ".bat", ".cmd"]
    # Prefer native executables (.exe/.com) over shell shims (.cmd/.bat)
    native = [e for e in exts if e in (".exe", ".com")]
    others = [e for e in exts if e not in (".exe", ".com")]
    return native + others


def _native_binary(path: Path, backend: str, is_windows: bool) -> str:
    if is_windows and backend == "claude" and path.name.lower() in ("claude.cmd", "claude.bat"):
        native = path.parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        if os.path.isfile(native):
            return str(native)
    return str(path)


def resolve_binary(
    backend: str,
    override: str | None = None,
    *,
    path_env: str | None = None,
    pathext: str | None = None,
    localappdata: str | None = None,
    is_windows: bool | None = None,
) -> str | None:
    """Resolve CLI binary from explicit absolute path or trusted absolute PATH dirs only.

    Never searches the current working directory (fixing Windows Python 3.10/3.11
    shutil.which CWD lookup). On Windows, falls back to the official DeepSeek Harness
    Desktop bundled CLI for backend 'dsh' when not on PATH.
    """
    on_windows = (os.name == "nt") if is_windows is None else is_windows
    name = (override if override is not None else BUILT_IN_BACKENDS[backend]).strip()
    if not name or "\x00" in name or "\n" in name or "\r" in name:
        raise GuardrailError("--binary must be a valid executable name or absolute path.")

    has_sep = ("/" in name) or ("\\" in name) or (on_windows and ":" in name)
    if has_sep:
        candidate = Path(name).expanduser()
        if not candidate.is_absolute():
            raise GuardrailError(
                f"--binary with path separators must be an absolute path (got: {name!r})."
            )
        if candidate.is_file() and (on_windows or os.access(candidate, os.X_OK)):
            return str(candidate)
        return None

    dirs = _trusted_path_dirs(path_env)
    if on_windows:
        exts = _windows_ordered_exts(pathext)
        suffix = Path(name).suffix.lower()
        candidate_names = [name] if suffix else [name + ext for ext in exts]
        # Prefer native executables across PATH before falling back to .cmd/.bat if same dir
        for directory in dirs:
            for cand_name in candidate_names:
                cand = directory / cand_name
                if os.path.isfile(cand):
                    return str(cand) if override is not None else _native_binary(cand, backend, on_windows)
        if override is None and backend == "dsh":
            raw_local = os.environ.get("LOCALAPPDATA", "") if localappdata is None else localappdata
            if raw_local and raw_local.strip():
                local_root = Path(raw_local.strip())
                if local_root.is_absolute():
                    bundled = (
                        local_root
                        / "Programs"
                        / "DeepSeek Harness"
                        / "resources"
                        / "runtime"
                        / "cli"
                        / "bin"
                        / "dsh.cmd"
                    )
                    if os.path.isfile(bundled):
                        return str(bundled)
        return None

    for directory in dirs:
        cand = directory / name
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return str(cand)
    return None


def validate_argv_for_executable(
    executable: str,
    cmd: list[str],
    *,
    backend: str,
    spec_text: str,
    is_windows: bool | None = None,
) -> None:
    """Enforce platform/shim safety on final argv before spawn."""
    on_windows = (os.name == "nt") if is_windows is None else is_windows
    if on_windows and backend == "antigravity":
        if len(spec_text) > WINDOWS_MAX_ARGV_SPEC_CHARS:
            raise GuardrailError(
                f"Execution Spec is too large ({len(spec_text)} chars) to pass via Antigravity "
                f"-p argv on Windows (limit {WINDOWS_MAX_ARGV_SPEC_CHARS} chars). Shorten the "
                "spec or use Antigravity's stream-json stdin mode directly.",
                category="invalid_spec",
            )
        if _is_windows_batch_shim(executable):
            raise GuardrailError(
                f"Refusing to pass full Execution Spec argv through Windows batch shim {executable!r}; "
                "point --binary to a native agy.exe executable."
            )

    if on_windows and _is_windows_batch_shim(executable):
        if WINDOWS_CMD_UNSAFE_RE.search(executable):
            raise GuardrailError(
                f"Refusing to execute Windows batch shim whose path contains shell-sensitive characters: {executable!r}."
            )
        for arg in cmd[1:]:
            if WINDOWS_CMD_UNSAFE_RE.search(arg):
                raise GuardrailError(
                    "Refusing to pass shell-sensitive characters in a command argument "
                    f"to Windows batch shim {executable!r}."
                )


def build_command(
    *,
    args: argparse.Namespace,
    executable: str,
    cwd: Path,
    add_dirs: list[Path],
    spec_text: str,
    final_message_path: Path,
    permission_plan: dict[str, Any],
    validated_session_id: str | None,
    dsh_runtime_patch_path: Path | None = None,
) -> tuple[list[str], str | None]:
    """Build argv list and optional stdin payload (never uses shell=True)."""
    backend = args.backend
    backend_perm = permission_plan["backend_permission_mode"]

    if backend == "codex":
        cmd = [executable, "exec"]
        bypass = permission_plan["unsafe_full_access"] and args.action != "run"
        # The launch directory, sandbox and approval policy belong to exec itself.
        if args.action != "review":
            cmd.extend(["-C", str(cwd)])
        if args.codex_approve_for_me:
            cmd.append("--approve-for-me")
        elif not bypass:
            cmd.extend(["-s", backend_perm, "-c", 'approval_policy="never"'])
        if args.action != "run":
            cmd.append(args.action)
        if bypass:
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        for extra in add_dirs:
            cmd.extend(["--add-dir", str(extra)])
        # A following option terminates the variadic image list before the prompt.
        for image in args.image:
            cmd.extend(["-i", str(Path(image).expanduser().resolve())])
        cmd.extend(["--json", "-o", str(final_message_path)])
        if args.worktree is not None:
            cmd.append("--worktree")
        if args.skip_git_repo_check:
            cmd.append("--skip-git-repo-check")
        if args.ephemeral:
            cmd.append("--ephemeral")
        if args.model:
            cmd.extend(["-m", args.model])
        if args.effort:
            cmd.extend(["-c", f'model_reasoning_effort="{args.effort}"'])
        if args.output_schema:
            cmd.extend(["--output-schema", str(Path(args.output_schema).expanduser().resolve())])
        if args.action == "review" and not spec_text:
            if args.uncommitted:
                cmd.append("--uncommitted")
            elif args.base:
                cmd.extend(["--base", args.base])
            else:
                cmd.extend(["--commit", args.commit])
                if args.title:
                    cmd.extend(["--title", args.title])
            return cmd, None
        if validated_session_id is not None:
            cmd.append(validated_session_id)
        cmd.append("-")
        return cmd, spec_text

    if backend == "claude":
        cmd = [executable, "-p"]
        if args.action in ("resume", "fork"):
            assert validated_session_id is not None
            cmd.extend(["--resume", validated_session_id])
            if args.fork_session or args.action == "fork":
                cmd.append("--fork-session")

        cmd.extend([
            "--permission-mode",
            backend_perm,
            "--permission-prompts",
            "none",
            "--output-format",
            "stream-json",
            "--verbose",
        ])
        if args.output_schema:
            cmd.extend(["--json-schema", args.claude_schema])
        if args.max_budget_usd is not None:
            cmd.extend(["--max-budget-usd", str(args.max_budget_usd)])
        if args.fallback_model:
            cmd.extend(["--fallback-model", args.fallback_model])
        if args.claude_restricted:
            cmd.append("--restricted")
        if args.ephemeral:
            cmd.append("--no-session-persistence")

        for extra in add_dirs:
            cmd.extend(["--add-dir", str(extra)])
        if args.worktree is not None:
            cmd.append("-w")
            if args.worktree != "":
                cmd.append(args.worktree)
        if args.model:
            cmd.extend(["--model", args.model])
        if args.effort:
            cmd.extend(["--effort", args.effort])
        if args.tools is not None:
            cmd.extend(["--tools", args.tools])
        if args.allowed_tools:
            cmd.extend(["--allowedTools", args.allowed_tools])
        if args.disallowed_tools:
            cmd.extend(["--disallowedTools", args.disallowed_tools])
        return cmd, spec_text

    if backend == "antigravity":
        cmd = [executable, "-p", spec_text]
        if args.action == "resume":
            assert validated_session_id is not None
            cmd.extend(["--conversation", validated_session_id])

        if permission_plan["unsafe_full_access"]:
            cmd.append("--dangerously-skip-permissions")
        else:
            cmd.extend(["--mode", backend_perm, "--sandbox"])

        # Leave a brief buffer so agy can emit a JSON timeout before outer process termination
        inner_timeout = max(5, args.timeout - 10) if args.timeout > 15 else args.timeout
        cmd.extend([
            "--disable-slash-commands",
            "--output-format",
            "json",
            "--print-timeout",
            f"{inner_timeout}s",
        ])
        for extra in add_dirs:
            cmd.extend(["--add-dir", str(extra)])
        if args.model:
            cmd.extend(["--model", args.model])
        if args.effort:
            cmd.extend(["--effort", args.effort])
        if args.output_schema:
            cmd.extend(["--json-schema", str(Path(args.output_schema).expanduser().resolve())])
        return cmd, None

    if backend == "dsh":
        cmd = [executable, "--profile", "sdk"]
        for raw_patch in (args.dsh_patch or []):
            cmd.extend(["--patch", str(Path(raw_patch).expanduser().resolve())])
        if dsh_runtime_patch_path is not None:
            cmd.extend(["--patch", str(dsh_runtime_patch_path)])
        return cmd, None

    raise GuardrailError(f"Unsupported backend: {backend}")


def extract_json_objects(text: str) -> list[dict[str, Any]]:
    """Scan all top-level JSON objects in text using raw_decode (handles leading/trailing noise & JSONL)."""
    decoder = json.JSONDecoder()
    objs: list[dict[str, Any]] = []
    idx = 0
    length = len(text)
    while idx < length:
        brace = text.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
        except json.JSONDecodeError:
            idx = brace + 1
            continue
        if isinstance(obj, dict):
            objs.append(obj)
        idx = max(end, brace + 1)
    return objs


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Return the last valid JSON object in text, tolerating both leading and trailing noise."""
    stripped = text.strip()
    if not stripped:
        return None
    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    objs = extract_json_objects(stripped)
    return objs[-1] if objs else None


def extract_soft_denied_warnings(
    stderr: str,
    *,
    max_items: int = 10,
    max_line_chars: int = MAX_WARNING_LINE_CHARS,
) -> list[str]:
    """Best-effort heuristic scan of stderr for soft-denied / sandbox permission notices."""
    warnings: list[str] = []
    seen: set[str] = set()
    for raw_line in stderr.splitlines():
        line = raw_line.strip()
        if not line or SOFT_DENIED_NOISE_RE.match(line):
            continue
        if any(pat.search(line) for pat in SOFT_DENIED_PATTERNS):
            clipped = _truncate_text(line, max_line_chars)
            if clipped not in seen:
                seen.add(clipped)
                warnings.append(clipped)
                if len(warnings) >= max_items:
                    break
    return warnings


def classify_failure(
    *,
    exit_code: int | None,
    timed_out: bool,
    cancelled: bool,
    stderr: str,
    error_text: str | None,
    soft_denied: list[str],
    structured_error: bool,
    protocol_error: bool,
) -> str | None:
    if timed_out:
        return "timeout"
    if cancelled:
        return "cancelled"
    combined = "\n".join(part for part in (error_text or "", stderr) if part)
    if exit_code == 0 and not structured_error and not protocol_error:
        return None
    if any(pat.search(combined) for pat in AUTH_OR_PROXY_PATTERNS):
        return "auth_or_proxy"
    if any(pat.search(combined) for pat in UNKNOWN_MODEL_PATTERNS):
        return "unknown_model"
    if protocol_error and exit_code == 0:
        return "invalid_backend_output"
    if soft_denied or any(pat.search(combined) for pat in SOFT_DENIED_PATTERNS):
        return "sandbox_or_permission"
    if protocol_error:
        return "invalid_backend_output"
    return "execution_error"


def truncate_preview(text: str, limit: int) -> tuple[str, bool]:
    if limit <= 0 or len(text) <= limit:
        return text, False
    return text[:limit] + "\n... [truncated; read artifacts.final_message for full output]", True


def parse_backend_output(
    *,
    backend: str,
    stdout: str,
    stderr: str,
    final_message_path: Path,
    exit_code: int | None,
    activity: stream_monitor.Activity | None = None,
    require_structured: bool = False,
) -> dict[str, Any]:
    """Extract session_id, final message, structured error, protocol validity, and usage."""
    session_id: str | None = None
    final_message = ""
    structured_error = False
    protocol_error = False
    error_text: str | None = None
    usage: Any = None

    if backend in ("codex", "claude"):
        activity = activity or stream_monitor.Activity(backend)
        if not activity.fields["event_count"]:
            for line in stdout.splitlines():
                activity.line(line)
        if backend == "claude" and not activity.result_seen:
            # Older versions may pretty-print a single JSON envelope.
            envelope = extract_json_object(stdout)
            if envelope and envelope.keys() & {"result", "is_error", "structured_output"}:
                activity.event(envelope)
        session_id = activity.fields["session_id"]
        usage = activity.usage
        structured_error = activity.error is not None
        error_text = activity.error
        if backend == "codex" and not session_id:
            match = UUID_SESSION_RE.search(stderr)
            if match:
                session_id = match.group(1)
        if backend == "codex":
            try:
                if final_message_path.is_file():
                    final_message = final_message_path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                if exit_code == 0 and not structured_error:
                    raise
        if not final_message:
            final_message = activity.message
            if backend == "claude" and require_structured and activity.structured_output is None:
                protocol_error = True
                error_text = error_text or "Claude schema response is missing structured_output."
                final_message = ""
            elif activity.structured_output is not None and (require_structured or not final_message):
                final_message = json.dumps(activity.structured_output, ensure_ascii=False)
            try:
                final_message_path.write_text(final_message, encoding="utf-8")
            except OSError:
                if exit_code == 0 and not structured_error:
                    raise
        if backend == "claude" and not activity.result_seen:
            protocol_error = True
            error_text = "Claude output is missing a valid result envelope."
        if backend == "codex" and exit_code == 0 and not final_message and not activity.fields["event_count"]:
            protocol_error = True
            error_text = "Codex exited 0 without a final message or valid JSONL events."

    elif backend == "antigravity":
        data = extract_json_object(stdout)
        if data is None:
            final_message = stdout.strip()
            protocol_error = True
            error_text = (
                "Antigravity returned empty stdout instead of a JSON envelope."
                if not final_message
                else "Failed to parse Antigravity JSON output envelope."
            )
        else:
            raw_cid = data.get("conversation_id") or data.get("session_id")
            if isinstance(raw_cid, str) and raw_cid.strip():
                session_id = raw_cid.strip()
            raw_status = data.get("status")
            status_val = raw_status.strip().upper() if isinstance(raw_status, str) else ""
            err_val = data.get("error")
            if err_val:
                structured_error = True
                error_text = err_val if isinstance(err_val, str) else json.dumps(err_val, ensure_ascii=False)
            if not status_val:
                protocol_error = True
                error_text = error_text or "Antigravity JSON output is missing required 'status' field."
            elif status_val != "SUCCESS":
                structured_error = True
                error_text = error_text or f"Antigravity returned status={status_val}"
            resp_val = data.get("response")
            if isinstance(resp_val, str):
                final_message = resp_val.strip()
            elif data.get("structured_output") is not None:
                final_message = json.dumps(data["structured_output"], ensure_ascii=False, indent=2)
            usage = data.get("usage")
        final_message_path.write_text(final_message, encoding="utf-8")

    return {
        "session_id": session_id,
        "final_message": final_message,
        "structured_error": structured_error,
        "protocol_error": protocol_error,
        "structured_output": activity.structured_output if backend == "claude" else None,
        "error_text": _truncate_text(error_text, MAX_ERROR_TEXT_CHARS) if error_text else None,
        "usage": usage,
    }


def sanitize_cmd_for_preview(backend: str, cmd: list[str]) -> list[str]:
    """Keep inline prompts and schemas out of command previews."""
    if backend == "claude":
        return ["<JSON_SCHEMA>" if i and cmd[i - 1] == "--json-schema" else arg
                for i, arg in enumerate(cmd)]
    if backend == "antigravity":
        sanitized = list(cmd)
        for idx, token in enumerate(sanitized):
            if token == "-p" and idx + 1 < len(sanitized):
                sanitized[idx + 1] = "<SPEC_TEXT>"
                break
        return sanitized
    return list(cmd)


def _posix_pgroup_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_process_tree(proc: subprocess.Popen[Any]) -> bool:
    """Terminate subprocess and its descendants cleanly across POSIX and Windows."""
    if os.name == "nt":
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        taskkill = Path(system_root) / "System32" / "taskkill.exe"
        taskkill_ok = False
        try:
            if taskkill.is_file():
                tk = subprocess.run(
                    [str(taskkill), "/T", "/F", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
                # 0 = terminated; 128 = process already exited
                taskkill_ok = tk.returncode in (0, 128)
        except (OSError, subprocess.TimeoutExpired):
            taskkill_ok = False
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            return taskkill_ok or (proc.poll() is not None)
        except (OSError, subprocess.TimeoutExpired):
            return proc.poll() is not None

    # POSIX: process started in its own session/process group via start_new_session=True.
    # Always signal the process group even if the leader already exited so orphaned
    # descendants do not survive.
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except OSError:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    term_deadline = time.monotonic() + 3.0
    while time.monotonic() < term_deadline:
        if proc.poll() is None:
            try:
                proc.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is not None and not _posix_pgroup_exists(pgid):
            return True
        time.sleep(0.05)

    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    kill_deadline = time.monotonic() + 5.0
    while time.monotonic() < kill_deadline:
        if proc.poll() is None:
            try:
                proc.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is not None and not _posix_pgroup_exists(pgid):
            return True
        time.sleep(0.05)

    return proc.poll() is not None and not _posix_pgroup_exists(pgid)


def _run_subprocess_streaming(
    cmd: list[str],
    *,
    cwd: Path,
    stdin_payload: str | None,
    raw_stdout_path: Path,
    raw_stderr_path: Path,
    timeout: int,
    env: dict[str, str] | None = None,
    monitor: stream_monitor.Heartbeat | None = None,
    cancellation: stream_monitor.Cancellation | None = None,
) -> tuple[int | None, bool, bool, bool]:
    """Run subprocess with streaming log files, OS-backed stdin, and process-tree cleanup."""
    popen_kwargs: dict[str, Any] = {"cwd": str(cwd), "env": env}
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    stdin_handle = None
    try:
        if stdin_payload is not None:
            stdin_handle = tempfile.TemporaryFile(mode="w+b")
            stdin_handle.write(stdin_payload.encode("utf-8"))
            stdin_handle.seek(0)
            popen_kwargs["stdin"] = stdin_handle
        else:
            popen_kwargs["stdin"] = subprocess.DEVNULL

        with raw_stdout_path.open("wb") as out_f, raw_stderr_path.open("wb") as err_f:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **popen_kwargs)
            return stream_monitor.pump(proc, out_f, err_f, timeout, _terminate_process_tree, monitor, cancellation)
    finally:
        if stdin_handle is not None:
            stdin_handle.close()


def run_doctor() -> int:
    """Read-only environment probe: check CLI availability & local override paths."""
    backends_report: dict[str, Any] = {}
    for name, binary in BUILT_IN_BACKENDS.items():
        resolved = resolve_binary(name)
        entry: dict[str, Any] = {
            "binary": binary,
            "installed": bool(resolved),
            "path": resolved,
            "is_windows_shim": bool(resolved and os.name == "nt" and _is_windows_batch_shim(resolved)),
            "version": None,
        }
        if name == "dsh":
            entry["protocol"] = "sdk-jsonrpc"
        if resolved:
            try:
                proc = subprocess.run(
                    [resolved, "--version"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                )
                first_line = (proc.stdout or proc.stderr or "").strip().splitlines()
                entry["version"] = first_line[0] if first_line else None
            except (OSError, subprocess.TimeoutExpired) as exc:
                entry["version_error"] = str(exc)
        backends_report[name] = entry

    config_root = Path.home() / ".config" / "delegate-agent"
    local_md = config_root / "local.md"
    custom_dir = config_root / "backends"
    custom_backends = (
        sorted(p.stem for p in custom_dir.glob("*.md") if not p.name.startswith("_"))
        if os.path.isdir(custom_dir)
        else []
    )

    _emit_json({
        "ok": True,
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "backends": backends_report,
        "local_overrides": {
            "local_md": str(local_md),
            "local_md_exists": os.path.isfile(local_md),
            "custom_backends_dir": str(custom_dir),
            "custom_backends": custom_backends,
            "note": "Custom backends are documentation-level extensions for the main agent, not executable runner plugins.",
        },
    })
    return 0


def env_depth(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    if not re.fullmatch(r"[0-9]+", raw) or len(raw) > 100 or int(raw) < default:
        raise GuardrailError(f"{name} must be an integer >= {default}.", category="recursion_blocked")
    return int(raw)


def check_depth(args: argparse.Namespace) -> None:
    depth = env_depth("DELEGATE_AGENT_DEPTH", 0)
    limit = env_depth("DELEGATE_AGENT_MAX_DEPTH", 1)
    if depth >= limit and not args.allow_nested:
        raise GuardrailError("Delegation depth limit reached. Use --allow-nested to explicitly opt into "
                             "multi-hop orchestration.", category="recursion_blocked")


def child_env(run_id: str, backend: str) -> dict[str, str]:
    return dict(os.environ, DELEGATE_AGENT_DEPTH=str(env_depth("DELEGATE_AGENT_DEPTH", 0) + 1),
                DELEGATE_AGENT_CALLER_RUN_ID=run_id, DELEGATE_AGENT_BACKEND=backend)


def load_spec(args: argparse.Namespace) -> str:
    if args.spec_file is not None:
        return read_spec(args.spec_file)
    if args.spec_text is None and args.action == "review":
        return ""
    if args.spec_text is None or not args.spec_text.strip():
        raise GuardrailError("A non-empty --spec-file or --spec-text is required.", category="invalid_spec")
    try:
        args.spec_text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise GuardrailError("Execution Spec is not valid UTF-8.", category="invalid_spec") from exc
    return args.spec_text


def scratch_parent(args: argparse.Namespace) -> Path:
    return Path(args.scratch_dir or tempfile.gettempdir()).expanduser().resolve()


@dataclass
class RunPlan:
    args: argparse.Namespace
    run_id: str
    cwd: Path
    add_dirs: list[Path]
    session_id: str | None
    receipt: dict
    hook: Path | None
    permissions: dict
    spec: str
    executable: str | None
    cmd: list[str]
    stdin: str | None
    artifacts: dict[str, str]
    model: str | None
    effort: str | None
    provider: str | None
    discovery_fallback: bool = False
    cancellation: stream_monitor.Cancellation | None = None

    def metadata(self) -> dict:
        return dict(run_id=self.run_id, backend=self.args.backend, action=self.args.action, cwd=str(self.cwd),
                    resolved_binary=self.executable, model=self.model, effort=self.effort,
                    mode=self.permissions["effective_mode"],
                    **{k: v for k, v in self.permissions.items() if k != "effective_mode"},
                    ephemeral=self.args.ephemeral, codex_approve_for_me=self.args.codex_approve_for_me,
                    skip_git_repo_check=self.args.skip_git_repo_check)

    def preview(self) -> dict:
        args = self.args
        payload = dict(self.metadata(), ok=True, dry_run=True, timeout=args.timeout,
                       command=sanitize_cmd_for_preview(args.backend, self.cmd),
                       uses_stdin=self.stdin is not None or args.backend == "dsh",
                       spec_chars=len(self.spec), artifacts=dict(self.artifacts, created=False))
        if args.backend == "dsh":
            payload["protocol"] = "sdk-jsonrpc"
            payload["dsh_config"] = dict(
                provider=self.provider, model=self.model, effort=self.effort,
                patches=[str(Path(p).expanduser().resolve()) for p in args.dsh_patch],
                runtime_patch_planned="runtime_patch" in self.artifacts,
                approve_tools=sorted(dsh_sdk.parse_tool_allowlist(args.dsh_approve_tools)),
                approval_hook=str(self.hook) if self.hook else None,
                approval_hook_timeout=args.approval_hook_timeout or 15,
                stream_stderr=args.stream_progress, dsh_goal=args.dsh_goal,
            )
        return payload


def prepare_run(args: argparse.Namespace, job_dir: Path | None = None) -> RunPlan:
    """Freeze the exact validated command and paths before creating any artifacts."""
    check_depth(args)
    cwd, add_dirs, sid, prior, hook = enforce_guardrails(args)
    spec = load_spec(args)
    if args.dsh_goal:
        try:
            dsh_sdk.format_dsh_goal_query(spec)
        except ValueError as exc:
            raise GuardrailError(str(exc), category="invalid_spec") from exc
    backend = args.backend
    executable = resolve_binary(backend, args.binary)
    if not executable and not args.dry_run:
        raise GuardrailError(f"CLI executable not found on trusted PATH: {args.binary or BUILT_IN_BACKENDS[backend]}",
                             category="cli_not_found")
    permissions = resolve_permission_plan(args, receipt=prior)
    run_id = uuid.uuid4().hex[:12]
    root = job_dir or scratch_parent(args) / f"delegate-{backend}-{run_id}-{uuid.uuid4().hex[:8]}"
    prefix = "" if job_dir else f"{backend}-"
    ext = "json" if backend == "antigravity" else "jsonl"
    artifacts = dict(scratch_dir=str(root), final_message=str(root / f"{prefix}final.md"),
                     raw_stdout=str(root / f"{backend}-stdout.{ext}"), raw_stderr=str(root / f"{backend}-stderr.log"),
                     receipt=str(root / f"{prefix}receipt.json"), status_file=str(root / f"{prefix}status.json"))
    patch = None
    if backend == "dsh":
        artifacts["events_ledger"] = str(root / "dsh-events.jsonl")
        if add_dirs:
            patch = root / "dsh-runtime-patch.yml"
            artifacts["runtime_patch"] = str(patch)
    binary = executable or args.binary or BUILT_IN_BACKENDS[backend]
    cmd, stdin = build_command(args=args, executable=binary, cwd=cwd, add_dirs=add_dirs,
                               spec_text=spec, final_message_path=Path(artifacts["final_message"]),
                               permission_plan=permissions, validated_session_id=sid, dsh_runtime_patch_path=patch)
    if any("\x00" in arg for arg in cmd):
        raise GuardrailError("Command arguments must not contain NUL.")
    validate_argv_for_executable(binary, cmd, backend=backend, spec_text=spec)
    prior = prior or {}
    return RunPlan(args, run_id, cwd, add_dirs, sid, prior, hook, permissions, spec, executable, cmd, stdin,
                   artifacts, args.model or prior.get("model"), args.effort or prior.get("effort"),
                   args.dsh_provider or prior.get("dsh_provider"))


def resolve_dsh_config(plan: RunPlan) -> None:
    """Run read-only DSH discovery after static preflight, before any model calls."""
    if plan.args.backend != "dsh":
        return
    plan.provider = (plan.provider or "").strip()
    plan.model = (plan.model or "").strip()
    if not plan.provider or not plan.model:
        provider, model, plan.discovery_fallback = dsh_sdk.discover_default_model_config_detailed(
            plan.executable, cwd=plan.cwd, patches=[Path(p).expanduser().resolve() for p in plan.args.dsh_patch],
            env=child_env(plan.run_id, "dsh"),
        )
        plan.provider = plan.provider or provider
        plan.model = plan.model or model
    if is_high_cost_tier(plan.model, plan.effort) and not plan.args.confirm_high_tier:
        raise GuardrailError("Resolved high-consumption DSH tier requires --confirm-high-tier.")


def run_dsh(plan: RunPlan, monitor: stream_monitor.Heartbeat) -> dict:
    args, paths = plan.args, plan.artifacts
    patch = Path(paths["runtime_patch"]) if "runtime_patch" in paths else None
    if patch:
        dsh_sdk.write_runtime_patch_file(patch, backend_permission_mode=plan.permissions["backend_permission_mode"],
                                        cwd=plan.cwd, add_dirs=plan.add_dirs)
    return dsh_sdk.run_dsh_sdk_session(
        cmd=plan.cmd, cwd=plan.cwd, run_id=plan.run_id, action=args.action, spec_text=plan.spec,
        backend_permission_mode=plan.permissions["backend_permission_mode"],
        requested_mode=plan.permissions["effective_mode"], provider=plan.provider, model=plan.model,
        effort=plan.effort, session_id=plan.session_id, allowlist=dsh_sdk.parse_tool_allowlist(args.dsh_approve_tools),
        approval_hook=plan.hook, approval_hook_timeout=args.approval_hook_timeout or 15,
        raw_stdout_path=Path(paths["raw_stdout"]), raw_stderr_path=Path(paths["raw_stderr"]),
        events_ledger_path=Path(paths["events_ledger"]), status_path=Path(paths["status_file"]),
        final_message_path=Path(paths["final_message"]), timeout=args.timeout,
        stream_stderr=args.stream_progress, dsh_goal=args.dsh_goal, terminate_tree_fn=_terminate_process_tree,
        env=child_env(plan.run_id, "dsh"), cancellation=plan.cancellation,
        on_start=lambda pid, sid: monitor.publish("running", pid=pid, session_id=sid),
    )


def run_stream(plan: RunPlan, monitor: stream_monitor.Heartbeat) -> dict:
    args, paths = plan.args, plan.artifacts
    out, err = Path(paths["raw_stdout"]), Path(paths["raw_stderr"])
    code, timeout, cancelled, terminated = _run_subprocess_streaming(
        plan.cmd, cwd=plan.cwd, stdin_payload=plan.stdin, raw_stdout_path=out, raw_stderr_path=err,
        timeout=args.timeout, env=child_env(plan.run_id, args.backend), monitor=monitor,
        cancellation=plan.cancellation,
    )
    stderr = ""
    if err.is_file():
        with err.open("rb") as diagnostics:
            diagnostics.seek(max(0, err.stat().st_size - stream_monitor.MAX_PARSE_LINE_BYTES))
            stderr = diagnostics.read(stream_monitor.MAX_PARSE_LINE_BYTES).decode("utf-8", errors="replace")
    activity = monitor.activity
    # Replay the raw stream after interruption, including any complete unterminated record.
    if args.backend != "antigravity" and out.is_file() and (
        timeout or cancelled or code != 0 or not activity.fields["event_count"]
    ):
        activity = monitor.activity = stream_monitor.Activity(args.backend)
        with out.open("rb") as log:
            for line in stream_monitor.records(iter(lambda: log.read(65536), b"")):
                activity.line(line)
    stdout = ""
    # Legacy single-object envelopes may span lines. Never parse a clipped envelope.
    if out.is_file() and (args.backend == "antigravity" or (args.backend == "claude" and not activity.result_seen)):
        with out.open("rb") as log:
            raw = log.read(stream_monitor.MAX_PARSE_LINE_BYTES + 1)
        if len(raw) <= stream_monitor.MAX_PARSE_LINE_BYTES:
            stdout = raw.decode("utf-8", errors="replace")
    parsed = parse_backend_output(backend=args.backend, stdout=stdout, stderr=stderr,
                                  final_message_path=Path(paths["final_message"]), exit_code=code, activity=activity,
                                  require_structured=bool(args.output_schema))
    return dict(parsed, exit_code=code, timed_out=timeout, cancelled=cancelled, tree_terminated=terminated,
                stderr_text=stderr)


def summarize_run(plan: RunPlan, result: dict, monitor: stream_monitor.Heartbeat) -> tuple[dict, int]:
    args = plan.args
    code, timed_out, cancelled = result["exit_code"], result["timed_out"], result["cancelled"]
    warnings = result.get("approval_warnings", []) + extract_soft_denied_warnings(result["stderr_text"])
    warnings = list(dict.fromkeys(_truncate_text(w, MAX_WARNING_LINE_CHARS) for w in warnings))
    failure = classify_failure(
        exit_code=code, timed_out=timed_out, cancelled=cancelled, stderr=result["stderr_text"],
        error_text=result["error_text"], soft_denied=warnings, structured_error=result["structured_error"],
        protocol_error=result["protocol_error"],
    )
    status = "completed_with_warnings" if warnings else "success"
    if failure:
        status = "timeout" if timed_out else "cancelled" if cancelled else "error"
    sid = result["session_id"]
    if sid is not None:
        try:
            sid = validate_session_id(args.backend, sid)
        except GuardrailError:
            sid = None
    if args.action == "fork" or args.fork_session:
        if sid == plan.session_id:
            sid = None
    elif args.action == "resume" and not result["session_id"]:
        sid = plan.session_id
    preview, truncated = truncate_preview(result["final_message"], args.preview_chars)
    fields = monitor.activity.fields
    fields.update(session_id=sid, event_count=result.get("event_count", fields["event_count"]))
    if not fields["last_agent_message"]:
        fields["last_agent_message"] = result["final_message"][:500]
    summary = dict(
        plan.metadata(), ok=failure is None, status=status, failure_category=failure, exit_code=code,
        process_tree_terminated=result["tree_terminated"] if timed_out or cancelled else None,
        session_id=sid, resumable=bool(sid and not args.ephemeral), soft_denied_warnings=warnings,
        error=_truncate_text(result["error_text"], MAX_ERROR_TEXT_CHARS) if result["error_text"] else None,
        usage=result["usage"], final_message_preview=preview, final_message_truncated=truncated,
        activity_summary={k: fields[k] for k in ("event_count", "command_count", "files_changed", "files_changed_count")},
        artifacts=plan.artifacts,
    )
    if result["protocol_error"]:
        summary["protocol_error"] = True
    if "capture_warning" in monitor.data:
        summary["capture_warning"] = monitor.data["capture_warning"]
    receipt = {k: summary[k] for k in (
        "run_id", "backend", "action", "session_id", "cwd", "requested_mode", "backend_permission_mode",
        "unsafe_full_access", "sandbox_enforcement", "skip_git_repo_check", "ephemeral", "resumable", "codex_approve_for_me"
    )}
    if args.backend == "claude":
        receipt["fallback_model"] = args.fallback_model
    high = is_high_cost_tier(plan.model, plan.effort) or any(
        is_high_cost_tier(name, None) for name in (args.fallback_model or "").split(",")
    )
    receipt.update(schema_version=1, model=plan.model, effort=plan.effort,
                   high_cost_tier=high or bool(plan.receipt.get("high_cost_tier")))
    if args.backend == "dsh":
        receipt.update(protocol="sdk-jsonrpc", dsh_provider=plan.provider, dsh_goal=args.dsh_goal,
                       dsh_patches=[str(Path(p).expanduser().resolve()) for p in args.dsh_patch],
                       dsh_approve_tools=sorted(dsh_sdk.parse_tool_allowlist(args.dsh_approve_tools)),
                       approval_hook=str(plan.hook) if plan.hook else None)
        summary.update(protocol="sdk-jsonrpc", provider=plan.provider, model=plan.model,
                       model_discovery_fallback=plan.discovery_fallback, approvals=result["approvals"],
                       approvals_summary=result["approvals_summary"], event_count=result["event_count"],
                       dsh_goal=args.dsh_goal)
    try:
        stream_monitor.atomic_json(Path(plan.artifacts["receipt"]), receipt)
    except OSError as exc:
        if timed_out or cancelled:
            summary["receipt_error"] = str(exc)
            return summary, 124 if timed_out else 130
        summary.update(ok=False, status="error", failure_category="artifact_io_error",
                       error=f"Failed to write session receipt: {exc}")
        return summary, 1
    if not failure:
        return summary, 0
    if timed_out or cancelled:
        return summary, 124 if timed_out else 130
    return summary, code if code and code > 0 else 1


def execute_run(plan: RunPlan) -> tuple[dict, int]:
    args = plan.args
    started = time.monotonic()
    monitor = None
    category = "artifact_io_error"
    try:
        Path(plan.artifacts["scratch_dir"]).mkdir(mode=0o700, parents=True, exist_ok=False)
        monitor = stream_monitor.Heartbeat(plan.run_id, args.backend, args.action, plan.cwd,
                                           plan.artifacts, args.stream_progress and args.backend != "dsh")
        category = "spawn_error"
        if args.backend == "dsh":
            result = run_dsh(plan, monitor)
            heartbeat = result.get("heartbeat", {})
            monitor.data.update(heartbeat)
            monitor.activity.fields["last_event_type"] = heartbeat.get("last_event_type")
            monitor.activity.fields["turn_count"] = heartbeat.get("turn", 0)
        else:
            result = run_stream(plan, monitor)
        category = "artifact_io_error"
        summary, code = summarize_run(plan, result, monitor)
    except OSError as exc:
        if monitor and monitor.data["state"] == "running":
            category = "artifact_io_error"
        if args.backend == "dsh" and "runtime_patch" in plan.artifacts and monitor:
            try:
                Path(plan.artifacts["runtime_patch"]).unlink(missing_ok=True)
            except OSError:
                pass
        summary = dict(plan.metadata(), ok=False, status="error", failure_category=category,
                       session_id=None, resumable=False, error=str(exc), artifacts=plan.artifacts)
        code = 1
    summary["duration_sec"] = round(time.monotonic() - started, 2)
    if monitor:
        monitor.publish("completed" if summary["ok"] else summary["status"])
    return summary, code


JOB_FLAGS = {
    "confirm_high_tier", "unsafe_full_access", "confirm_unsafe", "skip_git_repo_check",
    "ephemeral", "codex_approve_for_me", "uncommitted", "fork_session", "claude_restricted", "dsh_goal",
}
JOB_STRINGS = {
    "backend", "cwd", "mode", "spec_file", "spec_text", "session_id", "receipt", "model", "effort",
    "output_schema", "base", "commit", "title", "tools", "allowed_tools", "disallowed_tools",
    "fallback_model", "dsh_provider", "dsh_approve_tools", "approval_hook", "binary",
}


def job_arguments(job: dict) -> list[str]:
    action = job.get("action", "run")
    if action not in ("run", "resume", "fork", "review"):
        raise GuardrailError("Invalid batch action.")
    argv = [action]
    for key, value in job.items():
        if key in ("id", "action"):
            continue
        flag = "--" + key.replace("_", "-")
        if key in JOB_FLAGS:
            if type(value) is not bool:
                raise GuardrailError(f"{key} must be a boolean.")
            if value:
                argv.append(flag)
            continue
        if key == "worktree" and type(value) is bool:
            if value:
                argv.append(flag)
            continue
        if key in ("add_dir", "image", "dsh_patch"):
            values = value if isinstance(value, list) else [value]
            if not all(isinstance(v, str) for v in values):
                raise GuardrailError(f"{key} requires paths.")
            argv.extend(f"{flag}={v}" for v in values)
            continue
        if key in ("approval_hook_timeout", "timeout", "preview_chars"):
            if type(value) is not int:
                raise GuardrailError(f"{key} requires an integer.")
        elif key == "max_budget_usd":
            if type(value) not in (int, float):
                raise GuardrailError("max_budget_usd requires a number.")
        elif key in JOB_STRINGS or key == "worktree":
            if not isinstance(value, str):
                raise GuardrailError(f"{key} requires a string.")
        else:
            raise GuardrailError(f"Unknown batch job key: {key}")
        # Keep a value beginning with '-' in its own option, even for untrusted manifests.
        argv.append(f"{flag}={value}")
    return argv


def check_write_conflicts(plans: dict[str, RunPlan]) -> None:
    roots: list[tuple[str, Path]] = []
    named: dict[tuple[Path, str], str] = {}

    def conflict(first, second):
        raise GuardrailError(f"Jobs {first} and {second} share writable paths or a named worktree. "
                             "Use disjoint roots or --allow-shared-write-cwd.",
                             category="concurrent_write_conflict")

    for name, plan in plans.items():
        worktree = plan.args.worktree
        if worktree:
            key = (plan.cwd, os.path.normcase(worktree))
            if key in named:
                conflict(named[key], name)
            named[key] = name
        if plan.permissions["effective_mode"] == "read-only":
            continue
        writable = list(plan.add_dirs)
        if worktree is None:
            writable.append(plan.cwd)
        for path in writable:
            for other, directory in roots:
                if path.is_relative_to(directory) or directory.is_relative_to(path):
                    conflict(other, name)
        roots.extend((name, path) for path in writable)


def prepare_batch(args, parser, root: Path) -> tuple[int, dict[str, RunPlan]]:
    raw = sys.stdin.read() if args.manifest == "-" else Path(args.manifest).expanduser().read_text(encoding="utf-8-sig")
    manifest = json.loads(raw.lstrip("\ufeff"))
    if isinstance(manifest, list):
        manifest = {"jobs": manifest}
    if not isinstance(manifest, dict) or manifest.keys() - {"jobs", "max_concurrency"}:
        raise GuardrailError("Expected an array or an object with jobs and optional max_concurrency.")
    jobs = manifest.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        raise GuardrailError("A batch requires a non-empty jobs array.")
    concurrency = args.max_concurrency if args.max_concurrency is not None else manifest.get("max_concurrency", 3)
    if type(concurrency) is not int or concurrency < 1:
        raise GuardrailError("max_concurrency must be a positive integer.")
    plans = {}
    seen = {"batch-status.json"}
    for index, job in enumerate(jobs, 1):
        if not isinstance(job, dict):
            raise GuardrailError(f"Job {index} must be an object.")
        name = job.get("id", f"job-{index}")
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", name)
                or name.endswith(".") or name.lower() in seen
                or re.fullmatch(r"con|prn|aux|nul|com[0-9]|lpt[0-9]", name.lower().split(".")[0])):
            raise GuardrailError(f"Job {index} requires a unique, portable directory slug.")
        seen.add(name.lower())
        try:
            if not args.allow_manifest_overrides and job.keys() & {"binary", "approval_hook", "dsh_patch"}:
                raise GuardrailError("Binary, hook and patch overrides require batch --allow-manifest-overrides.")
            child = parser.parse_args(job_arguments(job))
            # Manifest fields describe the job. Only the caller can authorize it.
            child.confirm_unsafe = args.confirm_unsafe
            child.confirm_high_tier = args.confirm_high_tier
            child.dry_run, child.stream_progress = args.dry_run, args.stream_progress
            child.allow_nested = args.allow_nested
            plans[name] = prepare_run(child, root / name)
        except GuardrailError as exc:
            raise GuardrailError(f"Job {name}: {exc}", category=exc.category) from exc

    if not args.allow_shared_write_cwd:
        check_write_conflicts(plans)
    if not args.dry_run:
        for plan in plans.values():
            resolve_dsh_config(plan)
    return concurrency, plans


def run_batch(args: argparse.Namespace, parser: argparse.ArgumentParser) -> tuple[dict, int]:
    start = time.monotonic()
    batch_id = uuid.uuid4().hex[:12]
    root = scratch_parent(args) / f"delegate-batch-{batch_id}-{uuid.uuid4().hex[:8]}"
    concurrency, plans = prepare_batch(args, parser, root)
    artifacts = dict(scratch_dir=str(root), status_file=str(root / "batch-status.json"))
    payload = dict(batch_id=batch_id, total=len(plans), max_concurrency=concurrency, artifacts=artifacts)
    if args.dry_run:
        jobs = [dict(id=name, **plan.preview()) for name, plan in plans.items()]
        return dict(payload, ok=True, dry_run=True, jobs=jobs), 0
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=False)
    except OSError as exc:
        return dict(payload, ok=False, status="error", failure_category="artifact_io_error", error=str(exc)), 1

    jobs = [dict(id=name, backend=plan.args.backend, action=plan.args.action, run_id=plan.run_id,
                 model=plan.model, effort=plan.effort,
                 ok=False, status="queued", session_id=None, duration_sec=0, resumable=False, artifacts={},
                 final_message_preview="") for name, plan in plans.items()]
    monitor = stream_monitor.Heartbeat(batch_id, "batch", "batch", Path.cwd(), artifacts)
    payload.update(jobs=jobs, succeeded=0, failed=0, skipped=0)
    stop = threading.Event()
    cancellation = stream_monitor.Cancellation(_terminate_process_tree)

    def worker(plan):
        # A failure can occur while the main thread is writing the batch snapshot.
        if stop.is_set():
            return {"status": "skipped"}
        try:
            plan.cancellation = cancellation
            summary, _ = execute_run(plan)
        except Exception as exc:
            summary = dict(ok=False, status="error", error=str(exc), failure_category="execution_error")
        if args.fail_fast and not summary["ok"]:
            stop.set()
        return summary

    pending = {}
    next_index = 0
    changed = True

    def collect(future):
        job = pending[future]
        if future.cancelled():
            job.update(status="skipped", artifacts={})
        else:
            summary = future.result()
            for key in (*job.keys(), "failure_category", "error", "receipt_error", "capture_warning"):
                if key in summary:
                    job[key] = summary[key]
            if job["status"] == "skipped":
                job["artifacts"] = {}
        del pending[future]

    def counts():
        payload.update(succeeded=sum(j["ok"] for j in jobs),
                       skipped=sum(j["status"] == "skipped" for j in jobs),
                       failed=sum(j["status"] in ("error", "cancelled", "timeout") for j in jobs))

    pool = ThreadPoolExecutor(max_workers=concurrency)
    try:
        while pending or next_index < len(jobs):
            while next_index < len(jobs) and len(pending) < concurrency:
                job = jobs[next_index]
                next_index += 1
                if stop.is_set():
                    job["status"] = "skipped"
                    continue
                plan = plans[job["id"]]
                job.update(status="running", artifacts=plan.artifacts)
                pending[pool.submit(worker, plan)] = job
            counts()
            monitor.publish("running" if changed else None, **payload)
            if not pending:
                break
            # Finite waits let Windows deliver Ctrl+C during long-running jobs.
            done, _ = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
            changed = bool(done)
            for future in done:
                collect(future)
    except KeyboardInterrupt:
        stop.set()
        for future in pending:
            future.cancel()
        cancellation.cancel()
        deadline = time.monotonic() + 6
        for future in list(pending):
            if not future.done():
                try:
                    future.exception(timeout=max(0, deadline - time.monotonic()))
                except FutureTimeout:
                    continue
            collect(future)
        for job in jobs:
            if job["status"] == "queued":
                job.update(status="skipped")
            elif job["status"] == "running":
                job.update(status="cancelled", failure_category="cancelled")
        counts()
        payload.update(ok=False, status="cancelled", failure_category="cancelled",
                       duration_sec=round(time.monotonic() - start, 2))
        monitor.publish("cancelled", **payload)
        return payload, 130
    finally:
        pool.shutdown(wait=not cancellation.event.is_set(), cancel_futures=True)
    counts()
    ok = payload["failed"] == 0
    status = "success" if ok else "partial_failure" if payload["succeeded"] else "error"
    payload.update(ok=ok, status=status, duration_sec=round(time.monotonic() - start, 2))
    monitor.publish("completed" if ok else "error", **payload)
    return payload, 0 if ok else 1


class RunnerParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise GuardrailError(message)


def add_dispatch_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--stream-progress", action="store_true", help="Print compact progress to stderr")
    parser.add_argument("--stream-stderr", dest="stream_progress", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--allow-nested", action="store_true", help="Explicitly allow multi-hop delegation")
    parser.add_argument("--scratch-dir", help="Parent directory for isolated artifacts")
    parser.add_argument("--run-dir", "--out-dir", dest="scratch_dir", help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", action="store_true", help="Validate without creating files or launching workers")


def add_common_exec_flags(subparser: argparse.ArgumentParser, action: str) -> None:
    add_dispatch_flags(subparser)
    subparser.add_argument("--backend", choices=sorted(BUILT_IN_BACKENDS),
                           default="codex" if action == "review" else None)
    subparser.add_argument("--cwd", help="Existing absolute project directory, excluding root and home")
    spec = subparser.add_mutually_exclusive_group()
    spec.add_argument("--spec-file", help="UTF-8 file or '-' for stdin")
    spec.add_argument("--prompt-file", dest="spec_file", help=argparse.SUPPRESS)
    spec.add_argument("--spec-text", help="Inline execution spec")
    if action in ("resume", "fork"):
        subparser.add_argument("--session-id", help="Explicit session/conversation ID")
        subparser.add_argument("--receipt", help="Fill and verify backend, workspace, ID and permission history")
    if action == "review":
        subparser.add_argument("--uncommitted", action="store_true")
        subparser.add_argument("--base", metavar="BRANCH")
        subparser.add_argument("--commit", metavar="SHA")
        subparser.add_argument("--title", help="Review title for --commit")
    modes = ("read-only", "workspace-write")
    subparser.add_argument("--mode", choices=modes, default="read-only" if action == "run" else None,
                           help="Default read-only. Continuations can inherit a receipt mode. Omit on review.")
    subparser.add_argument("--sandbox", dest="mode", choices=modes, help=argparse.SUPPRESS)
    subparser.add_argument("--ephemeral", action="store_true", help="Disable session persistence (Codex or Claude)")
    subparser.add_argument("-i", "--image", action="append", default=[], help="Attach a file (Codex, repeatable)")
    subparser.add_argument("--codex-approve-for-me", action="store_true", help="Automated review for Codex workspace writes")
    subparser.add_argument("--max-budget-usd", type=float, help="Positive budget (Claude)")
    subparser.add_argument("--fallback-model", help="Comma-separated fallback models (Claude)")
    subparser.add_argument("--claude-restricted", action="store_true", help="Enable Claude restricted mode")
    subparser.add_argument("--add-dir", action="append", default=[], help="Extra authorized absolute directory (repeatable)")
    subparser.add_argument(
        "--worktree",
        nargs="?",
        const="",
        default=None,
        help="Isolate edits in a Git worktree (codex without name; claude with optional name)",
    )
    subparser.add_argument("--model", default=None, help="Explicit model slug override")
    subparser.add_argument(
        "--effort",
        choices=["off", "low", "medium", "high", "xhigh", "max", "ultra"],
        default=None,
        help="Explicit reasoning effort override (validated per backend)",
    )
    subparser.add_argument(
        "--confirm-high-tier",
        action="store_true",
        help="Required confirmation flag when using xhigh / max / ultra tiers",
    )
    subparser.add_argument(
        "--unsafe-full-access",
        action="store_true",
        help="Relax sandbox to full access (requires --confirm-unsafe)",
    )
    subparser.add_argument(
        "--confirm-unsafe",
        action="store_true",
        help="Required confirmation flag alongside --unsafe-full-access",
    )
    subparser.add_argument("--output-schema", default=None, help="JSON schema file (codex / claude / antigravity)")
    subparser.add_argument("--skip-git-repo-check", action="store_true", help="Pass --skip-git-repo-check (codex only)")
    subparser.add_argument(
        "--tools",
        default=None,
        help="Restrict available built-in tools via --tools (claude only; distinct from --allowed-tools)",
    )
    subparser.add_argument(
        "--allowed-tools",
        default=None,
        help="Pass permission auto-allow rules via --allowedTools (claude only)",
    )
    subparser.add_argument("--disallowed-tools", default=None, help="Pass --disallowedTools (claude only)")
    subparser.add_argument("--fork-session", action="store_true", help="Pass --fork-session on resume (claude only)")
    subparser.add_argument(
        "--dsh-provider",
        default=None,
        help="Explicit LLM provider override for dsh --profile sdk initialize (dsh only)",
    )
    subparser.add_argument(
        "--dsh-patch",
        action="append",
        default=[],
        help="Repeatable YAML/JSON patch overlay file passed to dsh --patch (dsh only)",
    )
    subparser.add_argument(
        "--dsh-approve-tools",
        default=None,
        help="Comma-separated tool names explicitly allowed for allowed-once on approval/request (dsh only)",
    )
    subparser.add_argument(
        "--approval-hook",
        default=None,
        help="Absolute path to executable or .py hook that evaluates approval/request JSON via stdin->stdout (dsh only)",
    )
    subparser.add_argument(
        "--approval-hook-timeout",
        type=int,
        default=None,
        help="Timeout in seconds for --approval-hook (dsh only; fail-closed on timeout; default: 15)",
    )
    subparser.add_argument(
        "--dsh-goal",
        action="store_true",
        help="Drive multi-round autonomous completion via DSH native /goal loop (dsh only)",
    )
    subparser.add_argument(
        "--timeout",
        type=int,
        default=1800,
        help="Timeout in seconds, 0 for unlimited, maximum 365 days (default 1800)",
    )
    subparser.add_argument(
        "--preview-chars",
        type=int,
        default=1500,
        help="Max characters of final_message included in JSON summary (0 = unlimited, default: 1500)",
    )
    subparser.add_argument("--binary", default=None, help="Override CLI binary name or explicit absolute path")


def build_parser() -> argparse.ArgumentParser:
    parser = RunnerParser(
        allow_abbrev=False,
        prog="delegate.py",
        description="Zero-dependency headless delegation runner for Codex, Claude Code, Antigravity, and DeepSeek Harness CLIs.",
    )
    subparsers = parser.add_subparsers(dest="action", required=True)

    subparsers.add_parser("doctor", help="Read-only probe of installed CLIs and local override paths")

    for action, help_text in (
        ("run", "Launch a fresh turn"),
        ("resume", "Continue an existing session"),
        ("fork", "Branch a Codex or Claude session"),
        ("review", "Review a diff or a custom prompt with Codex"),
    ):
        add_common_exec_flags(subparsers.add_parser(action, help=help_text, allow_abbrev=False), action)

    status = subparsers.add_parser("status", help="Inspect active and recent runs")
    select = status.add_mutually_exclusive_group()
    select.add_argument("--run-dir")
    select.add_argument("--status-file")
    select.add_argument("--run-id")
    status.add_argument("--cwd", help="Filter runs by resolved working directory")
    status.add_argument("--limit", type=int, default=10)
    status.add_argument("--running-only", action="store_true")

    batch = subparsers.add_parser("batch", help="Preflight and run independent jobs in parallel", allow_abbrev=False)
    add_dispatch_flags(batch)
    batch.add_argument("--manifest", required=True, help="JSON file or '-' for stdin")
    batch.add_argument("--max-concurrency", type=int, help="Override manifest concurrency (default 3)")
    batch.add_argument("--confirm-unsafe", action="store_true", help="Authorize requested or inherited full access")
    batch.add_argument("--confirm-high-tier", action="store_true", help="Authorize high-cost jobs")
    batch.add_argument("--allow-manifest-overrides", action="store_true", help="Allow job binaries, hooks and DSH patches")
    batch.add_argument("--fail-fast", action="store_true", help="Skip queued jobs after a failure")
    batch.add_argument("--allow-shared-write-cwd", action="store_true", help="Permit overlapping writable workspaces")
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    parser = build_parser()
    args = None
    try:
        args = parser.parse_args(argv)
        if args.action == "doctor":
            return run_doctor()
        if args.action == "status":
            _emit_json(stream_monitor.read_status(args))
            return 0
        check_depth(args)
        if args.action == "batch":
            payload, code = run_batch(args, parser)
        else:
            plan = prepare_run(args)
            if args.dry_run:
                payload, code = plan.preview(), 0
            else:
                resolve_dsh_config(plan)
                payload, code = execute_run(plan)
    except KeyboardInterrupt:
        # An interrupt can also arrive during manifest loading or model discovery.
        payload = {"ok": False, "action": getattr(args, "action", None), "status": "cancelled",
                   "failure_category": "cancelled"}
        code = 130
    except (OSError, ValueError, RuntimeError) as exc:
        category = getattr(exc, "category", "guardrail_blocked")
        missing = category == "cli_not_found" and getattr(args, "action", None) != "batch"
        payload = {"ok": False, "backend": getattr(args, "backend", None),
                   "action": getattr(args, "action", None), "status": "error" if missing else "blocked",
                   "failure_category": category, "error": str(exc)}
        code = 127 if missing else 2
    _emit_json(payload)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
