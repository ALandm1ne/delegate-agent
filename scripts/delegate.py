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
import json
import os
from pathlib import Path, PureWindowsPath
import re
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any
import uuid

import dsh_sdk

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
        "supports_output_schema": False,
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

HIGH_COST_EFFORTS: frozenset[str] = frozenset({"xhigh", "max", "ultra"})
HIGH_COST_MODEL_RE = re.compile(r"(?:^|[-_:])(xhigh|max|ultra)$", re.IGNORECASE)
UUID_SESSION_RE = re.compile(
    r"(?:session|thread)[ _-]?id\s*[:=]\s*([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
    re.IGNORECASE,
)

SOFT_DENIED_PATTERNS: tuple[re.Pattern[str], ...] = (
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
    if not raw_session_id or not raw_session_id.strip():
        raise GuardrailError("resume requires a non-empty --session-id.")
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
                f"codex resume requires an explicit UUID --session-id (got: {sid!r})."
            ) from exc
        return str(parsed)

    return sid


def is_high_cost_tier(model: str | None, effort: str | None) -> bool:
    if effort and effort.lower() in HIGH_COST_EFFORTS:
        return True
    if model and HIGH_COST_MODEL_RE.search(model.strip()):
        return True
    return False


def load_and_validate_receipt(
    raw_receipt_path: str,
    *,
    backend: str,
    cwd: Path,
    validated_sid: str,
) -> dict[str, Any]:
    """Load and verify a prior run's receipt.json against the current resume target."""
    path = Path(raw_receipt_path).expanduser()
    if not path.is_file():
        raise GuardrailError(f"--receipt file does not exist: {path}", category="invalid_receipt")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GuardrailError(f"Failed to parse --receipt JSON: {exc}", category="invalid_receipt") from exc
    if not isinstance(data, dict):
        raise GuardrailError("--receipt must contain a JSON object.", category="invalid_receipt")

    rec_backend = data.get("backend")
    if rec_backend != backend:
        raise GuardrailError(
            f"--receipt backend mismatch: receipt is for {rec_backend!r}, current run is {backend!r}.",
            category="guardrail_blocked",
        )

    rec_sid = data.get("session_id")
    if not isinstance(rec_sid, str) or not rec_sid.strip():
        raise GuardrailError(
            "--receipt is missing a valid non-empty 'session_id' field.",
            category="invalid_receipt",
        )
    rec_sid_clean = rec_sid.strip()
    if backend == "codex":
        try:
            sid_matches = str(uuid.UUID(rec_sid_clean)) == validated_sid
        except ValueError as exc:
            raise GuardrailError(
                f"--receipt contains invalid Codex UUID session_id: {rec_sid!r}.",
                category="invalid_receipt",
            ) from exc
    else:
        sid_matches = rec_sid_clean == validated_sid
    if not sid_matches:
        raise GuardrailError(
            f"--receipt session_id mismatch: receipt has {rec_sid!r}, got --session-id {validated_sid!r}.",
            category="guardrail_blocked",
        )

    for bool_field in ("unsafe_full_access", "high_cost_tier"):
        if bool_field in data and not isinstance(data[bool_field], bool):
            raise GuardrailError(
                f"--receipt field '{bool_field}' must be a boolean.",
                category="invalid_receipt",
            )
    for opt_str_field in (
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

    rec_cwd_raw = data.get("cwd")
    if not isinstance(rec_cwd_raw, str) or not rec_cwd_raw.strip():
        raise GuardrailError("--receipt is missing a valid 'cwd' field.", category="invalid_receipt")
    try:
        rec_cwd = Path(rec_cwd_raw).expanduser().resolve(strict=True)
    except OSError as exc:
        raise GuardrailError(f"--receipt cwd cannot be resolved: {rec_cwd_raw} ({exc})", category="invalid_receipt") from exc

    same_cwd = rec_cwd == cwd
    if not same_cwd:
        try:
            same_cwd = os.path.samefile(rec_cwd, cwd)
        except OSError:
            same_cwd = False
    if not same_cwd:
        raise GuardrailError(
            f"--receipt cwd mismatch: original session ran in {rec_cwd}, current --cwd is {cwd}.",
            category="guardrail_blocked",
        )

    return data


def resolve_permission_plan(
    args: argparse.Namespace,
    *,
    receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Single source of truth for permissions shared by argv, dry-run, and summary."""
    backend = args.backend
    if args.action == "resume" and backend == "codex":
        if receipt is not None:
            rec_unsafe = bool(receipt.get("unsafe_full_access"))
            rec_req_mode = str(receipt.get("requested_mode") or "inherited_unverified")
            rec_backend_perm = str(receipt.get("backend_permission_mode") or "inherited_unverified")
            rec_enforcement = str(receipt.get("sandbox_enforcement") or "inherited_unverified")
            return {
                "effective_mode": "unsafe-full-access" if rec_unsafe else rec_req_mode,
                "requested_mode": rec_req_mode,
                "backend_permission_mode": rec_backend_perm,
                "unsafe_full_access": rec_unsafe,
                "sandbox_enforcement": rec_enforcement,
                "receipt_verified": True,
            }
        return {
            "effective_mode": "inherited_unverified",
            "requested_mode": "inherited_unverified",
            "backend_permission_mode": "inherited_unverified",
            "unsafe_full_access": False,
            "sandbox_enforcement": "inherited_unverified",
            "receipt_verified": False,
        }

    inherited_unsafe = (
        args.action == "resume"
        and receipt is not None
        and args.mode is None
        and not args.unsafe_full_access
        and bool(receipt.get("unsafe_full_access"))
    )
    rec_req_mode = str(receipt.get("requested_mode") or "") if receipt is not None else ""
    if args.mode is not None:
        requested_mode = args.mode
    elif args.action == "resume" and rec_req_mode in ("read-only", "workspace-write"):
        requested_mode = rec_req_mode
    else:
        requested_mode = "read-only"

    if args.unsafe_full_access or inherited_unsafe:
        backend_perm = {
            "codex": "danger-full-access",
            "claude": "bypassPermissions",
            "antigravity": "dangerously-skip-permissions",
            "dsh": "danger-full-access",
        }[backend]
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


def enforce_guardrails(
    args: argparse.Namespace,
) -> tuple[Path, list[Path], str | None, dict[str, Any] | None, Path | None]:
    """Run all deterministic workspace, capability, sandbox, receipt, and cost-tier guardrails."""
    caps = BACKEND_CAPABILITIES[args.backend]
    cwd = validate_directory(args.cwd, label="--cwd")
    add_dirs = [validate_directory(d, label="--add-dir") for d in (args.add_dir or [])]

    if args.timeout < 0:
        raise GuardrailError("--timeout must be >= 0 (use 0 for no runner timeout).")
    if args.preview_chars < 0:
        raise GuardrailError("--preview-chars must be >= 0.")

    if args.model is not None and not args.model.strip():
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

    validated_sid: str | None = None
    receipt: dict[str, Any] | None = None
    inherited_unsafe = False
    if args.action == "resume":
        validated_sid = validate_session_id(args.backend, args.session_id)
        if args.backend == "codex":
            if (
                args.unsafe_full_access
                or args.add_dir
                or args.worktree is not None
                or args.mode is not None
            ):
                raise GuardrailError(
                    "codex exec resume inherits the original session's workspace and sandbox; "
                    "do not pass --mode, --add-dir, --worktree, or --unsafe-full-access on resume "
                    "(start a fresh `run` if sandbox/workspace must change)."
                )
            if args.skip_git_repo_check:
                raise GuardrailError(
                    "codex exec resume does not accept --skip-git-repo-check through this runner; "
                    "start a fresh `run` if needed."
                )

        if args.receipt:
            receipt = load_and_validate_receipt(
                args.receipt,
                backend=args.backend,
                cwd=cwd,
                validated_sid=validated_sid,
            )
            eff_model = args.model if args.model is not None else receipt.get("model")
            eff_effort = args.effort if args.effort is not None else receipt.get("effort")
            inherited_high_tier = bool(receipt.get("high_cost_tier")) and (
                args.model is None and args.effort is None
            )
            if (inherited_high_tier or is_high_cost_tier(eff_model, eff_effort)) and not args.confirm_high_tier:
                raise GuardrailError(
                    "Resuming a session created with a high-consumption tier (from --receipt) "
                    "requires explicit user confirmation and --confirm-high-tier."
                )
            inherited_unsafe = (
                bool(receipt.get("unsafe_full_access"))
                and args.mode is None
                and not args.unsafe_full_access
            )
            if (
                (args.backend == "codex" and bool(receipt.get("unsafe_full_access")))
                or inherited_unsafe
            ) and not args.confirm_unsafe:
                raise GuardrailError(
                    "Resuming a session created with --unsafe-full-access (from --receipt) "
                    "requires --confirm-unsafe (or an explicit --mode downgrade on non-Codex backends)."
                )
    else:
        if args.fork_session:
            raise GuardrailError("--fork-session is only valid with `resume` (not `run`).")

    if args.worktree is not None:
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
        args.tools is not None or args.allowed_tools or args.disallowed_tools or args.fork_session
    ):
        raise GuardrailError(
            "--tools, --allowed-tools, --disallowed-tools, and --fork-session are only supported "
            "for --backend claude."
        )

    if not caps["supports_dsh_controls"] and (
        args.dsh_provider is not None
        or args.dsh_patch
        or args.dsh_approve_tools is not None
        or args.approval_hook is not None
        or args.approval_hook_timeout is not None
        or args.stream_stderr
        or args.dsh_goal
    ):
        raise GuardrailError(
            "--dsh-provider, --dsh-patch, --dsh-approve-tools, --approval-hook, "
            "--approval-hook-timeout, --stream-stderr, and --dsh-goal are only supported for --backend dsh."
        )

    if args.approval_hook_timeout is not None and args.approval_hook_timeout <= 0:
        raise GuardrailError("--approval-hook-timeout must be a positive integer.")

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

    if args.output_schema:
        if not caps["supports_output_schema"]:
            raise GuardrailError(
                f"--output-schema is not supported by this runner for backend '{args.backend}'."
            )
        schema_path = Path(args.output_schema).expanduser()
        if not schema_path.is_file():
            raise GuardrailError(f"--output-schema file does not exist: {schema_path}")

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
        if p.is_dir():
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
            return str(candidate.resolve())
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
                if cand.is_file():
                    return str(cand)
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
                    if bundled.is_file():
                        return str(bundled)
        return None

    for directory in dirs:
        cand = directory / name
        if cand.is_file() and os.access(cand, os.X_OK):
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
                    f"Refusing to pass shell-sensitive characters in argument {arg!r} "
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
        if args.action == "run":
            cmd = [
                executable,
                "exec",
                "-C",
                str(cwd),
                "-s",
                backend_perm,
                "--json",
                "-o",
                str(final_message_path),
            ]
            for extra in add_dirs:
                cmd.extend(["--add-dir", str(extra)])
            if args.worktree is not None:
                cmd.append("--worktree")
            if args.skip_git_repo_check:
                cmd.append("--skip-git-repo-check")
            if args.model:
                cmd.extend(["-m", args.model])
            if args.effort:
                cmd.extend(["-c", f'model_reasoning_effort="{args.effort}"'])
            if args.output_schema:
                cmd.extend(["--output-schema", str(Path(args.output_schema).expanduser().resolve())])
            cmd.append("-")
            return cmd, spec_text

        # codex exec resume [OPTIONS] <SESSION_ID> -
        cmd = [
            executable,
            "exec",
            "resume",
            "--json",
            "-o",
            str(final_message_path),
        ]
        if args.model:
            cmd.extend(["-m", args.model])
        if args.effort:
            cmd.extend(["-c", f'model_reasoning_effort="{args.effort}"'])
        if args.output_schema:
            cmd.extend(["--output-schema", str(Path(args.output_schema).expanduser().resolve())])
        assert validated_session_id is not None
        cmd.extend([validated_session_id, "-"])
        return cmd, spec_text

    if backend == "claude":
        cmd = [executable, "-p"]
        if args.action == "resume":
            assert validated_session_id is not None
            cmd.extend(["--resume", validated_session_id])
            if args.fork_session:
                cmd.append("--fork-session")

        cmd.extend([
            "--permission-mode",
            backend_perm,
            "--permission-prompts",
            "none",
            "--output-format",
            "json",
        ])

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


def _parse_codex_jsonl(stdout: str) -> dict[str, Any]:
    """Parse Codex `--json` JSONL events from stdout."""
    session_id: str | None = None
    last_agent_message = ""
    structured_error = False
    error_text: str | None = None
    usage: Any = None
    event_count = 0

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        event_count += 1

        tid = event.get("thread_id") or event.get("session_id")
        if isinstance(tid, str) and tid.strip() and not session_id:
            session_id = tid.strip()

        ev_type = str(event.get("type") or "")
        if ev_type == "turn.completed" and event.get("usage") is not None:
            usage = event.get("usage")
        elif ev_type in ("turn.failed", "error"):
            structured_error = True
            err = event.get("error") or event.get("message")
            if isinstance(err, dict):
                error_text = str(err.get("message") or json.dumps(err, ensure_ascii=False))
            elif err:
                error_text = str(err)
            else:
                error_text = f"Codex emitted {ev_type}"
        elif ev_type == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    last_agent_message = txt.strip()

    return {
        "event_count": event_count,
        "session_id": session_id,
        "last_agent_message": last_agent_message,
        "structured_error": structured_error,
        "error_text": error_text,
        "usage": usage,
    }


def parse_backend_output(
    *,
    backend: str,
    stdout: str,
    stderr: str,
    final_message_path: Path,
    exit_code: int | None,
) -> dict[str, Any]:
    """Extract session_id, final message, structured error, protocol validity, and usage."""
    session_id: str | None = None
    final_message = ""
    structured_error = False
    protocol_error = False
    error_text: str | None = None
    usage: Any = None

    if backend == "codex":
        jsonl = _parse_codex_jsonl(stdout)
        session_id = jsonl["session_id"]
        structured_error = jsonl["structured_error"]
        error_text = jsonl["error_text"]
        usage = jsonl["usage"]

        if not session_id:
            # Fallback to stderr banner only (never scan arbitrary agent prose)
            match = UUID_SESSION_RE.search(stderr)
            if match:
                session_id = match.group(1)

        if final_message_path.is_file():
            final_message = final_message_path.read_text(encoding="utf-8", errors="replace").strip()
        if not final_message and jsonl["last_agent_message"]:
            final_message = jsonl["last_agent_message"]
            final_message_path.write_text(final_message, encoding="utf-8")
        elif not final_message and stdout.strip() and jsonl["event_count"] == 0:
            final_message = stdout.strip()
            final_message_path.write_text(final_message, encoding="utf-8")
        elif not final_message_path.exists():
            final_message_path.write_text(final_message, encoding="utf-8")

        if exit_code == 0 and not structured_error and not final_message and jsonl["event_count"] == 0:
            protocol_error = True
            error_text = "Codex exited 0 but produced neither a final message nor valid JSONL events."

    elif backend == "claude":
        data = extract_json_object(stdout)
        if data is None:
            final_message = stdout.strip()
            protocol_error = True
            error_text = (
                "Claude returned empty stdout instead of a JSON envelope."
                if not final_message
                else "Failed to parse Claude JSON output envelope."
            )
        elif "result" not in data and "is_error" not in data:
            final_message = json.dumps(data, ensure_ascii=False, indent=2)
            protocol_error = True
            error_text = "Claude JSON output is missing expected 'result'/'is_error' fields."
        else:
            raw_sid = data.get("session_id")
            if isinstance(raw_sid, str) and raw_sid.strip():
                session_id = raw_sid.strip()
            result_val = data.get("result")
            if isinstance(result_val, str):
                final_message = result_val.strip()
            elif result_val is not None:
                final_message = json.dumps(result_val, ensure_ascii=False, indent=2)
            if data.get("is_error") is True:
                structured_error = True
                error_text = final_message or str(data.get("error") or "Claude returned is_error=true")
            usage = data.get("usage")
            if data.get("total_cost_usd") is not None:
                usage = {"total_cost_usd": data.get("total_cost_usd"), "tokens": usage}
        final_message_path.write_text(final_message, encoding="utf-8")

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
        "error_text": _truncate_text(error_text, MAX_ERROR_TEXT_CHARS) if error_text else None,
        "usage": usage,
    }


def sanitize_cmd_for_preview(backend: str, cmd: list[str]) -> list[str]:
    """Avoid dumping the full Execution Spec text into dry-run command previews."""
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
) -> tuple[int | None, bool, bool, bool]:
    """Run subprocess with streaming log files, OS-backed stdin, and process-tree cleanup."""
    popen_kwargs: dict[str, Any] = {"cwd": str(cwd)}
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
            popen_kwargs["stdout"] = out_f
            popen_kwargs["stderr"] = err_f
            proc = subprocess.Popen(cmd, **popen_kwargs)
            try:
                wait_timeout = timeout if timeout > 0 else None
                exit_code = proc.wait(timeout=wait_timeout)
                return exit_code, False, False, False
            except subprocess.TimeoutExpired:
                terminated = _terminate_process_tree(proc)
                return proc.returncode, True, False, terminated
            except KeyboardInterrupt:
                terminated = _terminate_process_tree(proc)
                return proc.returncode, False, True, terminated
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
        if custom_dir.is_dir()
        else []
    )

    _emit_json({
        "ok": True,
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "backends": backends_report,
        "local_overrides": {
            "local_md": str(local_md),
            "local_md_exists": local_md.is_file(),
            "custom_backends_dir": str(custom_dir),
            "custom_backends": custom_backends,
            "note": "Custom backends are documentation-level extensions for the main agent, not executable runner plugins.",
        },
    })
    return 0


def run_delegate(args: argparse.Namespace) -> int:
    try:
        cwd, add_dirs, validated_sid, receipt, approval_hook_path = enforce_guardrails(args)
        spec_text = read_spec(args.spec_file)
        if args.backend == "dsh" and args.dsh_goal:
            try:
                dsh_sdk.format_dsh_goal_query(spec_text)
            except ValueError as exc:
                raise GuardrailError(str(exc), category="invalid_spec") from exc
        executable = resolve_binary(args.backend, args.binary)
    except GuardrailError as exc:
        _emit_json({
            "ok": False,
            "backend": args.backend,
            "action": args.action,
            "status": "blocked",
            "failure_category": exc.category,
            "error": str(exc),
        })
        return 2

    if not executable and not args.dry_run:
        _emit_json({
            "ok": False,
            "backend": args.backend,
            "action": args.action,
            "status": "error",
            "failure_category": "cli_not_found",
            "error": (
                f"CLI executable not found on trusted PATH for backend '{args.backend}': "
                f"{args.binary or BUILT_IN_BACKENDS[args.backend]}"
            ),
        })
        return 127

    permission_plan = resolve_permission_plan(args, receipt=receipt)
    run_id = uuid.uuid4().hex[:12]
    stdout_ext = "jsonl" if args.backend in ("codex", "dsh") else "json"
    user_dsh_patches = [Path(p).expanduser().resolve() for p in (args.dsh_patch or [])]
    dsh_allowlist = dsh_sdk.parse_tool_allowlist(args.dsh_approve_tools)
    effective_hook_timeout = 15 if args.approval_hook_timeout is None else args.approval_hook_timeout
    eff_effort = args.effort if args.effort is not None else (receipt.get("effort") if receipt else None)

    if args.dry_run:
        # Zero filesystem side-effects on --dry-run
        planned_parent = (
            Path(args.scratch_dir).expanduser().resolve()
            if args.scratch_dir
            else Path(tempfile.gettempdir())
        )
        planned_dir = planned_parent / f"delegate-{args.backend}-{run_id}"
        raw_stdout_path = planned_dir / f"{args.backend}-stdout.{stdout_ext}"
        raw_stderr_path = planned_dir / f"{args.backend}-stderr.log"
        final_message_path = planned_dir / f"{args.backend}-final.md"
        receipt_path = planned_dir / f"{args.backend}-receipt.json"
        planned_runtime_patch = (
            planned_dir / "dsh-runtime-patch.yml" if (args.backend == "dsh" and add_dirs) else None
        )
        display_exec = executable or args.binary or BUILT_IN_BACKENDS[args.backend]
        cmd, stdin_payload = build_command(
            args=args,
            executable=display_exec,
            cwd=cwd,
            add_dirs=add_dirs,
            spec_text=spec_text,
            final_message_path=final_message_path,
            permission_plan=permission_plan,
            validated_session_id=validated_sid,
            dsh_runtime_patch_path=planned_runtime_patch,
        )
        try:
            validate_argv_for_executable(display_exec, cmd, backend=args.backend, spec_text=spec_text)
        except GuardrailError as exc:
            _emit_json({
                "ok": False,
                "backend": args.backend,
                "action": args.action,
                "status": "blocked",
                "failure_category": exc.category,
                "error": str(exc),
            })
            return 2

        dry_artifacts: dict[str, Any] = {
            "scratch_dir": str(planned_dir),
            "final_message": str(final_message_path),
            "raw_stdout": str(raw_stdout_path),
            "raw_stderr": str(raw_stderr_path),
            "receipt": str(receipt_path),
            "created": False,
        }
        dry_payload: dict[str, Any] = {
            "ok": True,
            "dry_run": True,
            "run_id": run_id,
            "backend": args.backend,
            "action": args.action,
            "cwd": str(cwd),
            "resolved_binary": executable,
            "mode": permission_plan["effective_mode"],
            "requested_mode": permission_plan["requested_mode"],
            "backend_permission_mode": permission_plan["backend_permission_mode"],
            "unsafe_full_access": permission_plan["unsafe_full_access"],
            "sandbox_enforcement": permission_plan["sandbox_enforcement"],
            "receipt_verified": permission_plan["receipt_verified"],
            "command": sanitize_cmd_for_preview(args.backend, cmd),
            "uses_stdin": stdin_payload is not None or args.backend == "dsh",
            "spec_chars": len(spec_text),
            "artifacts": dry_artifacts,
        }
        if args.backend == "dsh":
            dry_artifacts["events_ledger"] = str(planned_dir / "dsh-events.jsonl")
            dry_artifacts["status_file"] = str(planned_dir / "dsh-status.json")
            if planned_runtime_patch is not None:
                dry_artifacts["runtime_patch"] = str(planned_runtime_patch)
            dry_payload["protocol"] = "sdk-jsonrpc"
            dry_payload["dsh_config"] = {
                "provider": args.dsh_provider,
                "model": args.model,
                "effort": eff_effort,
                "patches": [str(p) for p in user_dsh_patches],
                "runtime_patch_planned": planned_runtime_patch is not None,
                "approve_tools": sorted(dsh_allowlist),
                "approval_hook": str(approval_hook_path) if approval_hook_path else None,
                "approval_hook_timeout": effective_hook_timeout,
                "stream_stderr": bool(args.stream_stderr),
                "dsh_goal": bool(args.dsh_goal),
            }
        _emit_json(dry_payload)
        return 0

    assert executable is not None
    try:
        if args.scratch_dir:
            parent_dir = Path(args.scratch_dir).expanduser().resolve()
            if parent_dir.exists() and not parent_dir.is_dir():
                raise OSError(f"--scratch-dir exists and is not a directory: {parent_dir}")
            parent_dir.mkdir(parents=True, exist_ok=True)
            scratch_dir = Path(
                tempfile.mkdtemp(prefix=f"{args.backend}-{run_id}-", dir=str(parent_dir))
            )
        else:
            scratch_dir = Path(tempfile.mkdtemp(prefix=f"delegate-{args.backend}-{run_id}-"))
    except OSError as exc:
        _emit_json({
            "ok": False,
            "run_id": run_id,
            "backend": args.backend,
            "action": args.action,
            "status": "error",
            "failure_category": "artifact_io_error",
            "error": f"Failed to create isolated scratch directory: {exc}",
        })
        return 1

    raw_stdout_path = scratch_dir / f"{args.backend}-stdout.{stdout_ext}"
    raw_stderr_path = scratch_dir / f"{args.backend}-stderr.log"
    final_message_path = scratch_dir / f"{args.backend}-final.md"
    receipt_path = scratch_dir / f"{args.backend}-receipt.json"
    dsh_events_ledger_path = scratch_dir / "dsh-events.jsonl"
    dsh_status_path = scratch_dir / "dsh-status.json"
    dsh_runtime_patch_path: Path | None = None
    if args.backend == "dsh" and add_dirs:
        try:
            dsh_runtime_patch_path = dsh_sdk.write_runtime_patch_file(
                scratch_dir / "dsh-runtime-patch.yml",
                backend_permission_mode=permission_plan["backend_permission_mode"],
                cwd=cwd,
                add_dirs=add_dirs,
            )
        except OSError as exc:
            _emit_json({
                "ok": False,
                "run_id": run_id,
                "backend": args.backend,
                "action": args.action,
                "status": "error",
                "failure_category": "artifact_io_error",
                "error": f"Failed to write DSH runtime patch overlay: {exc}",
            })
            return 1

    def _cleanup_runtime_patch() -> None:
        if dsh_runtime_patch_path is not None and dsh_runtime_patch_path.exists():
            try:
                dsh_runtime_patch_path.unlink()
            except OSError:
                pass

    cmd, stdin_payload = build_command(
        args=args,
        executable=executable,
        cwd=cwd,
        add_dirs=add_dirs,
        spec_text=spec_text,
        final_message_path=final_message_path,
        permission_plan=permission_plan,
        validated_session_id=validated_sid,
        dsh_runtime_patch_path=dsh_runtime_patch_path,
    )
    try:
        validate_argv_for_executable(executable, cmd, backend=args.backend, spec_text=spec_text)
    except GuardrailError as exc:
        _cleanup_runtime_patch()
        _emit_json({
            "ok": False,
            "run_id": run_id,
            "backend": args.backend,
            "action": args.action,
            "status": "blocked",
            "failure_category": exc.category,
            "error": str(exc),
        })
        return 2

    started = time.monotonic()
    dsh_result: dict[str, Any] | None = None
    dsh_provider_used: str | None = None
    dsh_model_used: str | None = None
    dsh_discovery_fallback = False

    if args.backend == "dsh":
        rec_provider = receipt.get("dsh_provider") if receipt else None
        rec_model = receipt.get("model") if receipt else None
        dsh_provider_used = args.dsh_provider.strip() if args.dsh_provider else (
            rec_provider.strip() if isinstance(rec_provider, str) and rec_provider.strip() else None
        )
        dsh_model_used = args.model.strip() if args.model else (
            rec_model.strip() if isinstance(rec_model, str) and rec_model.strip() else None
        )
        if not dsh_provider_used or not dsh_model_used:
            disc_provider, disc_model, used_fallback = dsh_sdk.discover_default_model_config_detailed(
                executable,
                cwd=cwd,
                patches=user_dsh_patches,
            )
            dsh_provider_used = dsh_provider_used or disc_provider
            dsh_model_used = dsh_model_used or disc_model
            dsh_discovery_fallback = used_fallback

        # P1-4: Re-enforce high-cost tier gate on the final resolved/discovered DSH model & effort
        if is_high_cost_tier(dsh_model_used, eff_effort) and not args.confirm_high_tier:
            _cleanup_runtime_patch()
            _emit_json({
                "ok": False,
                "run_id": run_id,
                "backend": args.backend,
                "action": args.action,
                "status": "blocked",
                "failure_category": "guardrail_blocked",
                "error": (
                    f"Resolved DSH model/effort ({dsh_model_used!r} / {eff_effort!r}) hits a high-consumption "
                    "tier (xhigh/max/ultra) and requires explicit user confirmation with --confirm-high-tier."
                ),
            })
            return 2

        try:
            dsh_result = dsh_sdk.run_dsh_sdk_session(
                cmd=cmd,
                cwd=cwd,
                run_id=run_id,
                action=args.action,
                spec_text=spec_text,
                backend_permission_mode=permission_plan["backend_permission_mode"],
                requested_mode=permission_plan["effective_mode"],
                provider=dsh_provider_used,
                model=dsh_model_used,
                effort=eff_effort,
                session_id=validated_sid,
                allowlist=dsh_allowlist,
                approval_hook=approval_hook_path,
                approval_hook_timeout=effective_hook_timeout,
                raw_stdout_path=raw_stdout_path,
                raw_stderr_path=raw_stderr_path,
                events_ledger_path=dsh_events_ledger_path,
                status_path=dsh_status_path,
                final_message_path=final_message_path,
                timeout=args.timeout,
                stream_stderr=bool(args.stream_stderr),
                dsh_goal=bool(args.dsh_goal),
                terminate_tree_fn=_terminate_process_tree,
            )
        except OSError as exc:
            _cleanup_runtime_patch()
            _emit_json({
                "ok": False,
                "run_id": run_id,
                "backend": args.backend,
                "action": args.action,
                "status": "error",
                "failure_category": "spawn_error",
                "resolved_binary": executable,
                "error": f"Failed to start DSH SDK process: {exc}",
                "artifacts": {
                    "scratch_dir": str(scratch_dir),
                    "final_message": str(final_message_path),
                    "raw_stdout": str(raw_stdout_path),
                    "raw_stderr": str(raw_stderr_path),
                    "events_ledger": str(dsh_events_ledger_path),
                    "status_file": str(dsh_status_path),
                },
            })
            return 1

        duration_sec = round(time.monotonic() - started, 2)
        exit_code = dsh_result["exit_code"]
        timed_out = dsh_result["timed_out"]
        cancelled = dsh_result["cancelled"]
        tree_terminated = dsh_result["tree_terminated"]
        stderr_text = dsh_result["stderr_text"]
        parsed = {
            "session_id": dsh_result["session_id"],
            "final_message": dsh_result["final_message"],
            "structured_error": dsh_result["structured_error"],
            "protocol_error": dsh_result["protocol_error"],
            "error_text": _truncate_text(dsh_result["error_text"], MAX_ERROR_TEXT_CHARS)
            if dsh_result["error_text"]
            else None,
            "usage": dsh_result["usage"],
        }
        stderr_soft = extract_soft_denied_warnings(stderr_text)
        soft_denied: list[str] = []
        seen_warn: set[str] = set()
        for w in list(dsh_result["approval_warnings"]) + stderr_soft:
            clipped = _truncate_text(w, MAX_WARNING_LINE_CHARS)
            if clipped not in seen_warn:
                seen_warn.add(clipped)
                soft_denied.append(clipped)
    else:
        try:
            exit_code, timed_out, cancelled, tree_terminated = _run_subprocess_streaming(
                cmd,
                cwd=cwd,
                stdin_payload=stdin_payload,
                raw_stdout_path=raw_stdout_path,
                raw_stderr_path=raw_stderr_path,
                timeout=args.timeout,
            )
        except OSError as exc:
            _emit_json({
                "ok": False,
                "run_id": run_id,
                "backend": args.backend,
                "action": args.action,
                "status": "error",
                "failure_category": "spawn_error",
                "resolved_binary": executable,
                "error": f"Failed to start backend process: {exc}",
                "artifacts": {
                    "scratch_dir": str(scratch_dir),
                    "final_message": str(final_message_path),
                    "raw_stdout": str(raw_stdout_path),
                    "raw_stderr": str(raw_stderr_path),
                },
            })
            return 1

        duration_sec = round(time.monotonic() - started, 2)
        try:
            stdout_text = (
                raw_stdout_path.read_text(encoding="utf-8", errors="replace")
                if raw_stdout_path.is_file()
                else ""
            )
            stderr_text = (
                raw_stderr_path.read_text(encoding="utf-8", errors="replace")
                if raw_stderr_path.is_file()
                else ""
            )
            parsed = parse_backend_output(
                backend=args.backend,
                stdout=stdout_text,
                stderr=stderr_text,
                final_message_path=final_message_path,
                exit_code=exit_code,
            )
        except OSError as exc:
            _emit_json({
                "ok": False,
                "run_id": run_id,
                "backend": args.backend,
                "action": args.action,
                "status": "error",
                "failure_category": "artifact_io_error",
                "exit_code": exit_code,
                "duration_sec": duration_sec,
                "error": f"Failed to read/write run artifacts: {exc}",
            })
            return 1

        soft_denied = extract_soft_denied_warnings(stderr_text)
    failure_category = classify_failure(
        exit_code=exit_code,
        timed_out=timed_out,
        cancelled=cancelled,
        stderr=stderr_text,
        error_text=parsed["error_text"],
        soft_denied=soft_denied,
        structured_error=parsed["structured_error"],
        protocol_error=parsed["protocol_error"],
    )

    ok = failure_category is None
    if not ok:
        if timed_out:
            status = "timeout"
        elif cancelled:
            status = "cancelled"
        else:
            status = "error"
    elif soft_denied:
        status = "completed_with_warnings"
    else:
        status = "success"

    preview, truncated = truncate_preview(parsed["final_message"], args.preview_chars)
    if args.action == "resume" and args.fork_session:
        # Never fall back to the original session ID when --fork-session was requested
        session_id = parsed["session_id"]
    else:
        session_id = parsed["session_id"] or (validated_sid if args.action == "resume" else None)

    eff_model = (
        dsh_model_used
        if args.backend == "dsh"
        else (args.model if args.model is not None else (receipt.get("model") if receipt else None))
    )
    eff_high_tier = is_high_cost_tier(eff_model, eff_effort) or bool(
        receipt and receipt.get("high_cost_tier") and args.model is None and args.effort is None
    )
    receipt_payload: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run_id,
        "backend": args.backend,
        "action": args.action,
        "session_id": session_id,
        "cwd": str(cwd),
        "requested_mode": permission_plan["requested_mode"],
        "backend_permission_mode": permission_plan["backend_permission_mode"],
        "unsafe_full_access": permission_plan["unsafe_full_access"],
        "sandbox_enforcement": permission_plan["sandbox_enforcement"],
        "model": eff_model,
        "effort": eff_effort,
        "high_cost_tier": eff_high_tier,
    }
    if args.backend == "dsh":
        receipt_payload["protocol"] = "sdk-jsonrpc"
        receipt_payload["dsh_provider"] = dsh_provider_used
        receipt_payload["dsh_patches"] = [str(p) for p in user_dsh_patches]
        receipt_payload["dsh_approve_tools"] = sorted(dsh_allowlist)
        receipt_payload["approval_hook"] = str(approval_hook_path) if approval_hook_path else None
        receipt_payload["dsh_goal"] = bool(args.dsh_goal)
    try:
        receipt_path.write_text(
            json.dumps(receipt_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        _emit_json({
            "ok": False,
            "run_id": run_id,
            "backend": args.backend,
            "action": args.action,
            "status": "error",
            "failure_category": "artifact_io_error",
            "exit_code": exit_code,
            "duration_sec": duration_sec,
            "error": f"Failed to write session receipt: {exc}",
        })
        return 1

    artifacts_payload: dict[str, Any] = {
        "scratch_dir": str(scratch_dir),
        "final_message": str(final_message_path),
        "raw_stdout": str(raw_stdout_path),
        "raw_stderr": str(raw_stderr_path),
        "receipt": str(receipt_path),
    }
    if args.backend == "dsh":
        artifacts_payload["events_ledger"] = str(dsh_events_ledger_path)
        artifacts_payload["status_file"] = str(dsh_status_path)
        if dsh_runtime_patch_path is not None:
            artifacts_payload["runtime_patch"] = str(dsh_runtime_patch_path)

    summary: dict[str, Any] = {
        "ok": ok,
        "run_id": run_id,
        "backend": args.backend,
        "action": args.action,
        "status": status,
        "failure_category": failure_category,
        "exit_code": exit_code,
        "process_tree_terminated": tree_terminated if (timed_out or cancelled) else None,
        "session_id": session_id,
        "cwd": str(cwd),
        "resolved_binary": executable,
        "mode": permission_plan["effective_mode"],
        "requested_mode": permission_plan["requested_mode"],
        "backend_permission_mode": permission_plan["backend_permission_mode"],
        "unsafe_full_access": permission_plan["unsafe_full_access"],
        "sandbox_enforcement": permission_plan["sandbox_enforcement"],
        "receipt_verified": permission_plan["receipt_verified"],
        "duration_sec": duration_sec,
        "soft_denied_warnings": soft_denied,
        "error": parsed["error_text"],
        "usage": parsed["usage"],
        "final_message_preview": preview,
        "final_message_truncated": truncated,
        "artifacts": artifacts_payload,
    }
    if args.backend == "dsh" and dsh_result is not None:
        summary["protocol"] = "sdk-jsonrpc"
        summary["provider"] = dsh_provider_used
        summary["model"] = dsh_model_used
        summary["model_discovery_fallback"] = dsh_discovery_fallback
        summary["approvals"] = dsh_result["approvals"]
        summary["approvals_summary"] = dsh_result["approvals_summary"]
        summary["event_count"] = dsh_result["event_count"]
        summary["dsh_goal"] = bool(args.dsh_goal)
    _emit_json(summary)
    if ok:
        return 0
    if timed_out:
        return 124
    if cancelled:
        return 130
    return exit_code if exit_code and exit_code > 0 else 1


def add_common_exec_flags(subparser: argparse.ArgumentParser, *, is_resume: bool) -> None:
    subparser.add_argument("--backend", required=True, choices=sorted(BUILT_IN_BACKENDS.keys()))
    subparser.add_argument(
        "--cwd",
        required=True,
        help="Existing explicit absolute project directory (never relative, root, or $HOME)",
    )
    subparser.add_argument(
        "--spec-file",
        required=True,
        help="UTF-8 Execution Spec file path, or '-' to read stdin",
    )
    if is_resume:
        subparser.add_argument("--session-id", required=True, help="Explicit session/conversation ID to resume")
        subparser.add_argument(
            "--receipt",
            default=None,
            help="Optional prior run receipt JSON path to verify original cwd, permissions, and cost tier",
        )
        subparser.add_argument(
            "--mode",
            choices=["read-only", "workspace-write"],
            default=None,
            help="Workspace permission mode (omit on codex resume, which inherits the original session)",
        )
    else:
        subparser.add_argument(
            "--mode",
            choices=["read-only", "workspace-write"],
            default="read-only",
            help="Workspace permission mode (default: read-only)",
        )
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
    subparser.add_argument("--output-schema", default=None, help="JSON schema file (codex / antigravity)")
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
        "--stream-stderr",
        action="store_true",
        help="Mirror compact live progress lines to stderr during dsh SDK execution (dsh only)",
    )
    subparser.add_argument(
        "--dsh-goal",
        action="store_true",
        help="Drive multi-round autonomous completion via DSH native /goal loop (dsh only)",
    )
    subparser.add_argument(
        "--scratch-dir",
        default=None,
        help="Parent directory under which an isolated per-run artifact subdirectory is created",
    )
    subparser.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="Subprocess timeout in seconds (0 = no timeout / wait until completion; default: 600)",
    )
    subparser.add_argument(
        "--preview-chars",
        type=int,
        default=1500,
        help="Max characters of final_message included in JSON summary (0 = unlimited, default: 1500)",
    )
    subparser.add_argument("--binary", default=None, help="Override CLI binary name or explicit absolute path")
    subparser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and print sanitized command JSON without creating files or running",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="delegate.py",
        description="Zero-dependency headless delegation runner for Codex, Claude Code, Antigravity, and DeepSeek Harness CLIs.",
    )
    subparsers = parser.add_subparsers(dest="action", required=True)

    subparsers.add_parser("doctor", help="Read-only probe of installed CLIs and local override paths")

    run_p = subparsers.add_parser("run", help="Launch a fresh headless delegation turn")
    add_common_exec_flags(run_p, is_resume=False)

    resume_p = subparsers.add_parser("resume", help="Resume an existing session/conversation for bounded rework")
    add_common_exec_flags(resume_p, is_resume=True)

    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.action == "doctor":
        return run_doctor()
    return run_delegate(args)


if __name__ == "__main__":
    raise SystemExit(main())
