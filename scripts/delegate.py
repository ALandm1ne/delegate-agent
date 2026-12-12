#!/usr/bin/env python3
"""Zero-dependency headless runner for the delegate-agent skill (Python 3.10+).

Wraps Codex CLI (`codex`), Claude Code CLI (`claude`), and Antigravity CLI (`agy`)
with deterministic workspace/cost-tier guardrails, safe UTF-8 spec passing (zero shell
interpolation), raw artifact capture, soft-denied warning extraction, and a compact
JSON summary to keep main-agent context usage low.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

BUILT_IN_BACKENDS: dict[str, str] = {
    "codex": "codex",
    "claude": "claude",
    "antigravity": "agy",
}

HIGH_COST_EFFORTS: frozenset[str] = frozenset({"xhigh", "max", "ultra"})
HIGH_COST_MODEL_RE = re.compile(r"(?:^|[-_:])(xhigh|max|ultra)$", re.IGNORECASE)
UUID_SESSION_RE = re.compile(
    r"(?:session|thread)[ _-]?id\s*[:=]\s*([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
    re.IGNORECASE,
)

SOFT_DENIED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"soft[- ]?denied", re.IGNORECASE),
    re.compile(r"permission\s+(?:denied|refused|required)", re.IGNORECASE),
    re.compile(r"requires?\s+(?:interactive\s+)?approval", re.IGNORECASE),
    re.compile(r"denied\s+by\s+sandbox", re.IGNORECASE),
    re.compile(r"approval\s+denied", re.IGNORECASE),
    re.compile(r"tool\s+.*?\s+blocked", re.IGNORECASE),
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


class GuardrailError(ValueError):
    """Raised when a deterministic safety, workspace, or cost-tier check fails."""


def _emit_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def validate_directory(raw_path: str, *, label: str = "--cwd") -> Path:
    """Ensure a workspace/add-dir path exists and is not a drive root or $HOME."""
    candidate = Path(raw_path).expanduser()
    if not candidate.exists():
        raise GuardrailError(f"{label} does not exist: {candidate}")
    if not candidate.is_dir():
        raise GuardrailError(f"{label} is not a directory: {candidate}")

    resolved = candidate.resolve()
    if resolved == resolved.parent:
        raise GuardrailError(f"{label} must not be a filesystem or drive root: {resolved}")

    home = Path.home().resolve()
    if resolved == home:
        raise GuardrailError(f"{label} must not be the user home directory: {resolved}")

    return resolved


def is_high_cost_tier(model: str | None, effort: str | None) -> bool:
    if effort and effort.lower() in HIGH_COST_EFFORTS:
        return True
    if model and HIGH_COST_MODEL_RE.search(model.strip()):
        return True
    return False


def enforce_guardrails(args: argparse.Namespace) -> tuple[Path, list[Path]]:
    """Run all deterministic workspace, sandbox, and cost-tier guardrails."""
    cwd = validate_directory(args.cwd, label="--cwd")
    add_dirs = [validate_directory(d, label="--add-dir") for d in (args.add_dir or [])]

    if is_high_cost_tier(args.model, args.effort) and not args.confirm_high_tier:
        raise GuardrailError(
            "High-consumption reasoning tier (xhigh/max/ultra) requires explicit user "
            "confirmation and --confirm-high-tier."
        )

    if args.unsafe_full_access and not args.confirm_unsafe:
        raise GuardrailError(
            "Relaxing the workspace sandbox (--unsafe-full-access) requires explicit "
            "per-run user authorization and --confirm-unsafe."
        )

    if args.action == "resume":
        if not args.session_id or not args.session_id.strip():
            raise GuardrailError("resume requires a non-empty --session-id.")
        if args.backend == "codex":
            if args.unsafe_full_access or args.add_dir or args.worktree is not None or args.mode is not None:
                raise GuardrailError(
                    "codex exec resume inherits the original session's workspace and sandbox; "
                    "do not pass --mode, --add-dir, --worktree, or --unsafe-full-access on resume "
                    "(start a fresh `run` if sandbox/workspace must change)."
                )
            if args.skip_git_repo_check:
                raise GuardrailError(
                    "codex exec resume does not take --skip-git-repo-check; start a fresh `run` if needed."
                )

    if args.backend == "antigravity" and args.worktree is not None:
        raise GuardrailError(
            "Antigravity CLI does not expose a native --worktree flag; create a Git worktree "
            "first and pass its path via --cwd."
        )

    if args.backend != "claude" and (args.allowed_tools or args.disallowed_tools or args.fork_session):
        raise GuardrailError(
            "--allowed-tools, --disallowed-tools, and --fork-session are only supported for --backend claude."
        )

    if args.backend != "codex" and args.skip_git_repo_check:
        raise GuardrailError("--skip-git-repo-check is only supported for --backend codex.")

    if args.backend == "claude" and args.output_schema:
        raise GuardrailError(
            "--output-schema is supported for codex and antigravity; for claude, specify "
            "JSON schema requirements directly in the Execution Spec."
        )

    if args.output_schema:
        schema_path = Path(args.output_schema).expanduser()
        if not schema_path.is_file():
            raise GuardrailError(f"--output-schema file does not exist: {schema_path}")

    return cwd, add_dirs


def read_spec(spec_file: str) -> str:
    if spec_file == "-":
        text = sys.stdin.read()
    else:
        path = Path(spec_file).expanduser()
        if not path.is_file():
            raise GuardrailError(f"--spec-file does not exist: {path}")
        text = path.read_text(encoding="utf-8")
    if not text.strip():
        raise GuardrailError("Execution Spec is empty.")
    return text


def resolve_binary(backend: str, override: str | None = None) -> str | None:
    name = override or BUILT_IN_BACKENDS[backend]
    return shutil.which(name)


def build_command(
    *,
    args: argparse.Namespace,
    executable: str,
    cwd: Path,
    add_dirs: list[Path],
    spec_text: str,
    final_message_path: Path,
) -> tuple[list[str], str | None]:
    """Build argv list and optional stdin payload (never uses shell=True)."""
    backend = args.backend
    mode = args.mode or "read-only"

    if backend == "codex":
        if args.action == "run":
            sandbox = (
                "danger-full-access"
                if args.unsafe_full_access
                else ("workspace-write" if mode == "workspace-write" else "read-only")
            )
            cmd = [
                executable,
                "exec",
                "-C",
                str(cwd),
                "-s",
                sandbox,
                "-o",
                str(final_message_path),
            ]
            for extra in add_dirs:
                cmd.extend(["--add-dir", str(extra)])
            if args.worktree is not None:
                cmd.append("--worktree")
            if args.skip_git_repo_check:
                cmd.append("--skip-git-repo-check")
        else:
            cmd = [
                executable,
                "exec",
                "resume",
                args.session_id.strip(),
                "-o",
                str(final_message_path),
            ]

        if args.model:
            cmd.extend(["-m", args.model])
        if args.effort:
            cmd.extend(["-c", f'model_reasoning_effort="{args.effort}"'])
        if args.output_schema:
            cmd.extend(["--output-schema", str(Path(args.output_schema).expanduser().resolve())])
        cmd.append("-")
        return cmd, spec_text

    if backend == "claude":
        cmd = [executable, "-p"]
        if args.action == "resume":
            cmd.extend(["--resume", args.session_id.strip()])
            if args.fork_session:
                cmd.append("--fork-session")

        perm_mode = (
            "bypassPermissions"
            if args.unsafe_full_access
            else ("acceptEdits" if mode == "workspace-write" else "plan")
        )
        cmd.extend([
            "--permission-mode",
            perm_mode,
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
        if args.allowed_tools:
            cmd.extend(["--allowedTools", args.allowed_tools])
        if args.disallowed_tools:
            cmd.extend(["--disallowedTools", args.disallowed_tools])
        return cmd, spec_text

    if backend == "antigravity":
        cmd = [executable, "-p", spec_text]
        if args.action == "resume":
            cmd.extend(["--conversation", args.session_id.strip()])

        if args.unsafe_full_access:
            cmd.append("--dangerously-skip-permissions")
        else:
            agy_mode = "accept-edits" if mode == "workspace-write" else "plan"
            cmd.extend(["--mode", agy_mode, "--sandbox"])

        cmd.extend([
            "--disable-slash-commands",
            "--output-format",
            "json",
            "--print-timeout",
            f"{args.timeout}s",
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

    raise GuardrailError(f"Unsupported backend: {backend}")


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Parse a JSON object from stdout, tolerating leading/trailing non-JSON lines."""
    stripped = text.strip()
    if not stripped:
        return None
    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    # Fallback: try parsing from the last JSON object start
    for idx in range(len(stripped) - 1, -1, -1):
        if stripped[idx] == "{":
            try:
                obj = json.loads(stripped[idx:])
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue
    return None


def extract_soft_denied_warnings(stderr: str, max_items: int = 10) -> list[str]:
    warnings: list[str] = []
    seen: set[str] = set()
    for raw_line in stderr.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if any(pat.search(line) for pat in SOFT_DENIED_PATTERNS):
            if line not in seen:
                seen.add(line)
                warnings.append(line)
                if len(warnings) >= max_items:
                    break
    return warnings


def classify_failure(
    *,
    exit_code: int | None,
    timed_out: bool,
    stderr: str,
    error_text: str | None,
    soft_denied: list[str],
    structured_error: bool,
) -> str | None:
    if timed_out:
        return "timeout"
    combined = "\n".join(part for part in (error_text or "", stderr) if part)
    if exit_code == 0 and not structured_error:
        return None
    if any(pat.search(combined) for pat in AUTH_OR_PROXY_PATTERNS):
        return "auth_or_proxy"
    if any(pat.search(combined) for pat in UNKNOWN_MODEL_PATTERNS):
        return "unknown_model"
    if soft_denied or any(pat.search(combined) for pat in SOFT_DENIED_PATTERNS):
        return "sandbox_or_permission"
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
) -> dict[str, Any]:
    """Extract session_id, final message, structured error, and usage per backend."""
    session_id: str | None = None
    final_message = ""
    structured_error = False
    error_text: str | None = None
    usage: Any = None

    if backend == "codex":
        for source in (stderr, stdout):
            match = UUID_SESSION_RE.search(source)
            if match:
                session_id = match.group(1)
                break
        if final_message_path.is_file():
            final_message = final_message_path.read_text(encoding="utf-8", errors="replace").strip()
        elif stdout.strip():
            final_message = stdout.strip()
            final_message_path.write_text(final_message, encoding="utf-8")

    elif backend == "claude":
        data = extract_json_object(stdout)
        if data is not None:
            raw_sid = data.get("session_id")
            if isinstance(raw_sid, str) and raw_sid.strip():
                session_id = raw_sid.strip()
            result_val = data.get("result")
            if isinstance(result_val, str):
                final_message = result_val.strip()
            elif result_val is not None:
                final_message = json.dumps(result_val, ensure_ascii=False, indent=2)
            if bool(data.get("is_error")):
                structured_error = True
                error_text = final_message or str(data.get("error") or "Claude returned is_error=true")
            usage = data.get("usage")
            if data.get("total_cost_usd") is not None:
                usage = {"total_cost_usd": data.get("total_cost_usd"), "tokens": usage}
        else:
            final_message = stdout.strip()
        final_message_path.write_text(final_message, encoding="utf-8")

    elif backend == "antigravity":
        data = extract_json_object(stdout)
        if data is not None:
            raw_cid = data.get("conversation_id") or data.get("session_id")
            if isinstance(raw_cid, str) and raw_cid.strip():
                session_id = raw_cid.strip()
            status_val = str(data.get("status") or "").upper()
            err_val = data.get("error")
            if status_val and status_val != "SUCCESS":
                structured_error = True
            if err_val:
                structured_error = True
                error_text = err_val if isinstance(err_val, str) else json.dumps(err_val, ensure_ascii=False)
            resp_val = data.get("response")
            if isinstance(resp_val, str):
                final_message = resp_val.strip()
            elif data.get("structured_output") is not None:
                final_message = json.dumps(data["structured_output"], ensure_ascii=False, indent=2)
            usage = data.get("usage")
        else:
            final_message = stdout.strip()
        final_message_path.write_text(final_message, encoding="utf-8")

    return {
        "session_id": session_id,
        "final_message": final_message,
        "structured_error": structured_error,
        "error_text": error_text,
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


def run_doctor() -> int:
    """Read-only environment probe: check CLI availability & local override paths."""
    backends_report: dict[str, Any] = {}
    for name, binary in BUILT_IN_BACKENDS.items():
        resolved = shutil.which(binary)
        entry: dict[str, Any] = {"binary": binary, "installed": bool(resolved), "path": resolved, "version": None}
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
        },
    })
    return 0


def run_delegate(args: argparse.Namespace) -> int:
    try:
        cwd, add_dirs = enforce_guardrails(args)
        spec_text = read_spec(args.spec_file)
    except GuardrailError as exc:
        _emit_json({
            "ok": False,
            "backend": args.backend,
            "action": args.action,
            "status": "blocked",
            "failure_category": "guardrail_blocked",
            "error": str(exc),
        })
        return 2

    if args.scratch_dir:
        scratch_dir = Path(args.scratch_dir).expanduser().resolve()
        scratch_dir.mkdir(parents=True, exist_ok=True)
    else:
        scratch_dir = Path(tempfile.mkdtemp(prefix=f"delegate-{args.backend}-"))

    stdout_ext = "json" if args.backend in ("claude", "antigravity") else "log"
    raw_stdout_path = scratch_dir / f"{args.backend}-stdout.{stdout_ext}"
    raw_stderr_path = scratch_dir / f"{args.backend}-stderr.log"
    final_message_path = scratch_dir / f"{args.backend}-final.md"

    executable = resolve_binary(args.backend, args.binary)
    if not executable and not args.dry_run:
        _emit_json({
            "ok": False,
            "backend": args.backend,
            "action": args.action,
            "status": "error",
            "failure_category": "cli_not_found",
            "error": f"CLI executable not found on PATH for backend '{args.backend}': {args.binary or BUILT_IN_BACKENDS[args.backend]}",
        })
        return 127

    display_exec = executable or args.binary or BUILT_IN_BACKENDS[args.backend]
    cmd, stdin_payload = build_command(
        args=args,
        executable=display_exec,
        cwd=cwd,
        add_dirs=add_dirs,
        spec_text=spec_text,
        final_message_path=final_message_path,
    )

    if args.dry_run:
        _emit_json({
            "ok": True,
            "dry_run": True,
            "backend": args.backend,
            "action": args.action,
            "cwd": str(cwd),
            "mode": args.mode or ("inherited" if args.action == "resume" and args.backend == "codex" else "read-only"),
            "command": sanitize_cmd_for_preview(args.backend, cmd),
            "uses_stdin": stdin_payload is not None,
            "spec_chars": len(spec_text),
            "artifacts": {
                "scratch_dir": str(scratch_dir),
                "final_message": str(final_message_path),
                "raw_stdout": str(raw_stdout_path),
                "raw_stderr": str(raw_stderr_path),
            },
        })
        return 0

    started = time.monotonic()
    timed_out = False
    exit_code: int | None = None
    stdout_text = ""
    stderr_text = ""

    try:
        proc = subprocess.run(
            cmd,
            input=stdin_payload,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=args.timeout,
        )
        exit_code = proc.returncode
        stdout_text = proc.stdout or ""
        stderr_text = proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout_text = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout.decode("utf-8", errors="replace") if exc.stdout else "")
        stderr_text = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr.decode("utf-8", errors="replace") if exc.stderr else "")

    duration_sec = round(time.monotonic() - started, 2)
    raw_stdout_path.write_text(stdout_text, encoding="utf-8")
    raw_stderr_path.write_text(stderr_text, encoding="utf-8")

    parsed = parse_backend_output(
        backend=args.backend,
        stdout=stdout_text,
        stderr=stderr_text,
        final_message_path=final_message_path,
    )
    soft_denied = extract_soft_denied_warnings(stderr_text)
    failure_category = classify_failure(
        exit_code=exit_code,
        timed_out=timed_out,
        stderr=stderr_text,
        error_text=parsed["error_text"],
        soft_denied=soft_denied,
        structured_error=parsed["structured_error"],
    )

    ok = failure_category is None
    if not ok:
        status = "timeout" if timed_out else "error"
    elif soft_denied:
        status = "completed_with_warnings"
    else:
        status = "success"

    preview, truncated = truncate_preview(parsed["final_message"], args.preview_chars)
    session_id = parsed["session_id"] or (args.session_id.strip() if args.action == "resume" else None)

    summary: dict[str, Any] = {
        "ok": ok,
        "backend": args.backend,
        "action": args.action,
        "status": status,
        "failure_category": failure_category,
        "exit_code": exit_code,
        "session_id": session_id,
        "cwd": str(cwd),
        "mode": args.mode or ("inherited" if args.action == "resume" and args.backend == "codex" else "read-only"),
        "duration_sec": duration_sec,
        "soft_denied_warnings": soft_denied,
        "error": parsed["error_text"],
        "usage": parsed["usage"],
        "final_message_preview": preview,
        "final_message_truncated": truncated,
        "artifacts": {
            "scratch_dir": str(scratch_dir),
            "final_message": str(final_message_path),
            "raw_stdout": str(raw_stdout_path),
            "raw_stderr": str(raw_stderr_path),
        },
    }
    _emit_json(summary)
    return 0 if ok else (124 if timed_out else (exit_code if exit_code and exit_code > 0 else 1))


def add_common_exec_flags(subparser: argparse.ArgumentParser, *, is_resume: bool) -> None:
    subparser.add_argument("--backend", required=True, choices=sorted(BUILT_IN_BACKENDS.keys()))
    subparser.add_argument("--cwd", required=True, help="Existing absolute project directory (never root or $HOME)")
    subparser.add_argument("--spec-file", required=True, help="UTF-8 Execution Spec file path, or '-' to read stdin")
    if is_resume:
        subparser.add_argument("--session-id", required=True, help="Explicit session/conversation ID to resume")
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
    subparser.add_argument("--add-dir", action="append", default=[], help="Extra authorized directory (repeatable)")
    subparser.add_argument(
        "--worktree",
        nargs="?",
        const="",
        default=None,
        help="Isolate edits in a Git worktree (codex / claude; optional name for claude)",
    )
    subparser.add_argument("--model", default=None, help="Explicit model slug override")
    subparser.add_argument(
        "--effort",
        choices=["low", "medium", "high", "xhigh", "max", "ultra"],
        default=None,
        help="Explicit reasoning effort override",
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
    subparser.add_argument("--allowed-tools", default=None, help="Pass --allowedTools (claude only)")
    subparser.add_argument("--disallowed-tools", default=None, help="Pass --disallowedTools (claude only)")
    subparser.add_argument("--fork-session", action="store_true", help="Pass --fork-session on resume (claude only)")
    subparser.add_argument("--scratch-dir", default=None, help="Directory for raw stdout/stderr/final-message artifacts")
    subparser.add_argument("--timeout", type=int, default=600, help="Subprocess timeout in seconds (default: 600)")
    subparser.add_argument(
        "--preview-chars",
        type=int,
        default=1500,
        help="Max characters of final_message included in JSON summary (0 = unlimited, default: 1500)",
    )
    subparser.add_argument("--binary", default=None, help="Override CLI binary name/path")
    subparser.add_argument("--dry-run", action="store_true", help="Validate and print sanitized command JSON without running")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="delegate.py",
        description="Zero-dependency headless delegation runner for Codex, Claude Code, and Antigravity CLIs.",
    )
    subparsers = parser.add_subparsers(dest="action", required=True)

    subparsers.add_parser("doctor", help="Read-only probe of installed CLIs and local override paths")

    run_p = subparsers.add_parser("run", help="Launch a fresh headless delegation turn")
    add_common_exec_flags(run_p, is_resume=False)

    resume_p = subparsers.add_parser("resume", help="Resume an existing session/conversation for bounded rework")
    add_common_exec_flags(resume_p, is_resume=True)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.action == "doctor":
        return run_doctor()
    return run_delegate(args)


if __name__ == "__main__":
    raise SystemExit(main())
