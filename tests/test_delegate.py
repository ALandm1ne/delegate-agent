"""Offline unit & regression tests for scripts/delegate.py (zero live model calls)."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import delegate  # noqa: E402
import dsh_sdk  # noqa: E402
import stream_monitor  # noqa: E402


class DelegateRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="delegate-test-")
        self.tmp_path = Path(self._tmp.name).resolve()
        env = mock.patch.dict(os.environ, {"DELEGATE_AGENT_STATE_DIR": str(self.tmp_path / "state"),
                                           "DELEGATE_AGENT_DEPTH": "0", "DELEGATE_AGENT_MAX_DEPTH": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.work_dir = self.tmp_path / "project"
        self.work_dir.mkdir()
        self.spec_file = self.tmp_path / "spec.md"
        self.spec_file.write_text("# Objective\nCheck `$HOME` and `echo \"hi\"` — 中文测试 🚀.\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, argv: list[str]) -> tuple[int, dict]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = delegate.main(argv)
        return code, json.loads(buf.getvalue())

    def _mock_streaming(
        self,
        *,
        stdout_text: str = "",
        stderr_text: str = "",
        exit_code: int | None = 0,
        timed_out: bool = False,
        cancelled: bool = False,
        tree_terminated: bool = False,
        final_file_text: str | None = None,
    ):
        def fake_streaming(cmd, *, cwd, stdin_payload, raw_stdout_path, raw_stderr_path, timeout, **kwargs):
            raw_stdout_path.write_text(stdout_text, encoding="utf-8")
            raw_stderr_path.write_text(stderr_text, encoding="utf-8")
            if final_file_text is not None and "-o" in cmd:
                out_path = Path(cmd[cmd.index("-o") + 1])
                out_path.write_text(final_file_text, encoding="utf-8")
            return exit_code, timed_out, cancelled, tree_terminated

        return fake_streaming

    # ------------------------------------------------------------------
    # Workspace & path guardrails (P2-01)
    # ------------------------------------------------------------------

    def test_rejects_relative_root_and_home_cwd(self) -> None:
        for bad_cwd in [".", "..", "relative/subdir", "", "   "]:
            code, data = self._run_cli([
                "run", "--backend", "codex", "--cwd", bad_cwd, "--spec-file", str(self.spec_file), "--dry-run"
            ])
            self.assertEqual(code, 2, f"Expected block for cwd={bad_cwd!r}")
            self.assertEqual(data["failure_category"], "guardrail_blocked")

        root = Path(self.work_dir.resolve().anchor)
        code, data = self._run_cli([
            "run", "--backend", "codex", "--cwd", str(root), "--spec-file", str(self.spec_file), "--dry-run"
        ])
        self.assertEqual(code, 2)
        self.assertEqual(data["failure_category"], "guardrail_blocked")

        code2, data2 = self._run_cli([
            "run", "--backend", "codex", "--cwd", str(Path.home()), "--spec-file", str(self.spec_file), "--dry-run"
        ])
        self.assertEqual(code2, 2)
        self.assertEqual(data2["failure_category"], "guardrail_blocked")

    # ------------------------------------------------------------------
    # Executable resolution & Windows shim safety (P0-01)
    # ------------------------------------------------------------------

    def test_resolve_binary_ignores_cwd_and_relative_path_entries(self) -> None:
        untrusted_cwd = self.tmp_path / "untrusted"
        untrusted_cwd.mkdir()
        trusted_bin = self.tmp_path / "trusted-bin"
        trusted_bin.mkdir()

        if os.name == "nt":
            (untrusted_cwd / "codex.exe").write_bytes(b"fake")
            (trusted_bin / "codex.cmd").write_text("@echo off\r\n", encoding="utf-8")
            (trusted_bin / "codex.exe").write_bytes(b"real")
            expected = str(trusted_bin / "codex.exe")
        else:
            bad = untrusted_cwd / "codex"
            bad.write_text("#!/bin/sh\n", encoding="utf-8")
            bad.chmod(0o755)
            good = trusted_bin / "codex"
            good.write_text("#!/bin/sh\n", encoding="utf-8")
            good.chmod(0o755)
            expected = str(good)

        prev_cwd = os.getcwd()
        try:
            os.chdir(untrusted_cwd)
            # Only relative/empty PATH entries -> must NOT resolve untrusted_cwd/codex
            self.assertIsNone(delegate.resolve_binary("codex", path_env=f".{os.pathsep}{os.pathsep}relative"))
            # With trusted absolute dir -> resolves trusted binary (and prefers .exe over .cmd on Windows)
            resolved = delegate.resolve_binary("codex", path_env=f".{os.pathsep}{trusted_bin}")
            self.assertEqual(resolved, expected)
        finally:
            os.chdir(prev_cwd)

    def test_rejects_relative_binary_override(self) -> None:
        code, data = self._run_cli([
            "run", "--backend", "codex", "--cwd", str(self.work_dir),
            "--binary", "./codex", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 2)
        self.assertEqual(data["failure_category"], "guardrail_blocked")

    def test_windows_cmd_shim_blocks_shell_metachars_in_argv(self) -> None:
        with self.assertRaises(delegate.GuardrailError):
            delegate.validate_argv_for_executable(
                r"C:\tools\claude.CMD",
                [r"C:\tools\claude.CMD", "-p", "--model", "opus&whoami"],
                backend="claude",
                spec_text="safe",
                is_windows=True,
            )
        # Safe flags like Bash(git push *) are allowed
        delegate.validate_argv_for_executable(
            r"C:\tools\claude.CMD",
            [r"C:\tools\claude.CMD", "-p", "--disallowedTools", "Bash(git push *)"],
            backend="claude",
            spec_text="safe",
            is_windows=True,
        )
        # Antigravity rejects .cmd shim because full spec goes into argv
        with self.assertRaises(delegate.GuardrailError):
            delegate.validate_argv_for_executable(
                r"C:\tools\agy.cmd",
                [r"C:\tools\agy.cmd", "-p", "hello"],
                backend="antigravity",
                spec_text="hello",
                is_windows=True,
            )
        # Antigravity enforces Windows argv length limit even on native .exe
        with self.assertRaises(delegate.GuardrailError) as ctx:
            delegate.validate_argv_for_executable(
                r"C:\tools\agy.exe",
                [r"C:\tools\agy.exe", "-p", "x"],
                backend="antigravity",
                spec_text="x" * (delegate.WINDOWS_MAX_ARGV_SPEC_CHARS + 1),
                is_windows=True,
            )
        self.assertEqual(ctx.exception.category, "invalid_spec")

    # ------------------------------------------------------------------
    # Cost-tier, permission plan & capability matrix (P1-04, P1-07, P2-03)
    # ------------------------------------------------------------------

    def test_high_cost_tier_and_backend_effort_matrix(self) -> None:
        # Codex supports ultra, gated by --confirm-high-tier
        code, data = self._run_cli([
            "run", "--backend", "codex", "--cwd", str(self.work_dir),
            "--effort", "ultra", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 2)
        self.assertEqual(data["failure_category"], "guardrail_blocked")

        code_ok, data_ok = self._run_cli([
            "run", "--backend", "codex", "--cwd", str(self.work_dir),
            "--effort", "ultra", "--confirm-high-tier", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code_ok, 0)
        self.assertIn('model_reasoning_effort="ultra"', data_ok["command"])

        # Claude and Antigravity reject unsupported 'ultra' effort even with --confirm-high-tier
        for backend in ("claude", "antigravity"):
            c, d = self._run_cli([
                "run", "--backend", backend, "--cwd", str(self.work_dir),
                "--effort", "ultra", "--confirm-high-tier", "--spec-file", str(self.spec_file), "--dry-run",
            ])
            self.assertEqual(c, 2)
            self.assertEqual(d["failure_category"], "guardrail_blocked")

        # High-cost model slug suffix gate
        code_slug, data_slug = self._run_cli([
            "run", "--backend", "antigravity", "--cwd", str(self.work_dir),
            "--model", "example-model-xhigh", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code_slug, 2)
        self.assertEqual(data_slug["failure_category"], "guardrail_blocked")

    def test_unsafe_full_access_summary_matches_actual_command(self) -> None:
        code, data = self._run_cli([
            "run", "--backend", "claude", "--cwd", str(self.work_dir),
            "--unsafe-full-access", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 2)
        self.assertEqual(data["failure_category"], "guardrail_blocked")

        for backend, expected_flag in (
            ("codex", "danger-full-access"),
            ("claude", "bypassPermissions"),
            ("antigravity", "--dangerously-skip-permissions"),
        ):
            code_ok, data_ok = self._run_cli([
                "run", "--backend", backend, "--cwd", str(self.work_dir),
                "--unsafe-full-access", "--confirm-unsafe", "--spec-file", str(self.spec_file), "--dry-run",
            ])
            self.assertEqual(code_ok, 0)
            self.assertIn(expected_flag, data_ok["command"])
            self.assertEqual(data_ok["mode"], "unsafe-full-access")
            self.assertTrue(data_ok["unsafe_full_access"])
            self.assertEqual(data_ok["sandbox_enforcement"], "disabled_unsafe")

    def test_capability_rejections_worktree_fork_and_tools(self) -> None:
        # Antigravity rejects worktree
        code, data = self._run_cli([
            "run", "--backend", "antigravity", "--cwd", str(self.work_dir),
            "--worktree", "feat-x", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 2)
        self.assertEqual(data["failure_category"], "guardrail_blocked")

        # Codex rejects named --worktree (prevents silently dropping name)
        code, data = self._run_cli([
            "run", "--backend", "codex", "--cwd", str(self.work_dir),
            "--worktree", "feat-x", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 2)
        self.assertEqual(data["failure_category"], "guardrail_blocked")

        # Codex accepts bare --worktree
        code, data = self._run_cli([
            "run", "--backend", "codex", "--cwd", str(self.work_dir),
            "--worktree", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 0)
        self.assertIn("--worktree", data["command"])

        # Claude rejects --fork-session on run
        code, data = self._run_cli([
            "run", "--backend", "claude", "--cwd", str(self.work_dir),
            "--fork-session", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 2)
        self.assertEqual(data["failure_category"], "guardrail_blocked")

        # Claude accepts --tools (including empty string "")
        code, data = self._run_cli([
            "run", "--backend", "claude", "--cwd", str(self.work_dir),
            "--tools", "Read,Grep", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 0)
        self.assertIn("--tools", data["command"])
        self.assertIn("Read,Grep", data["command"])

        # Codex rejects --tools
        code, data = self._run_cli([
            "run", "--backend", "codex", "--cwd", str(self.work_dir),
            "--tools", "Read", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 2)

    # ------------------------------------------------------------------
    # Resume session ID & sandbox guards (P1-01, P1-02)
    # ------------------------------------------------------------------

    def test_resume_session_id_validation_blocks_flag_injection(self) -> None:
        # Codex blocks --last and non-UUIDs
        for bad_sid in ("--last", "-l", "not-a-uuid", "12345678-1234-1234-1234-56789abcdef0 extra"):
            code, data = self._run_cli([
                "resume", "--backend", "codex", "--cwd", str(self.work_dir),
                f"--session-id={bad_sid}", "--spec-file", str(self.spec_file), "--dry-run",
            ])
            self.assertEqual(code, 2, f"Expected block for codex sid={bad_sid!r}")
            self.assertEqual(data["failure_category"], "guardrail_blocked")

        # Valid Codex UUID places options before positional SESSION_ID and launches read-only by default
        valid_uuid = "12345678-1234-1234-1234-123456789abc"
        code, data = self._run_cli([
            "resume", "--backend", "codex", "--cwd", str(self.work_dir),
            "--session-id", valid_uuid, "--model", "gpt-test",
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(data["mode"], "read-only")
        self.assertEqual(data["sandbox_enforcement"], "os_sandbox")
        self.assertEqual(data["command"][-2:], [valid_uuid, "-"])

        # Claude & Antigravity block flag-like session IDs
        for backend in ("claude", "antigravity"):
            code, data = self._run_cli([
                "resume", "--backend", backend, "--cwd", str(self.work_dir),
                "--session-id=--continue", "--spec-file", str(self.spec_file), "--dry-run",
            ])
            self.assertEqual(code, 2)
            self.assertEqual(data["failure_category"], "guardrail_blocked")

    def test_codex_resume_rejects_add_dir(self) -> None:
        code, data = self._run_cli([
            "resume", "--backend", "codex", "--cwd", str(self.work_dir),
            "--session-id", "12345678-1234-1234-1234-123456789abc",
            "--add-dir", str(self.tmp_path), "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 2)
        self.assertEqual(data["failure_category"], "guardrail_blocked")

    # ------------------------------------------------------------------
    # Dry-run & scratch isolation (P1-05, P2-08)
    # ------------------------------------------------------------------

    def test_dry_run_and_cli_not_found_create_no_files(self) -> None:
        scratch_parent = self.tmp_path / "never-created"
        code, data = self._run_cli([
            "run", "--backend", "codex", "--cwd", str(self.work_dir),
            "--scratch-dir", str(scratch_parent),
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 0)
        self.assertFalse(data["artifacts"]["created"])
        self.assertFalse(scratch_parent.exists())

        with mock.patch.object(delegate, "resolve_binary", return_value=None):
            code2, data2 = self._run_cli([
                "run", "--backend", "codex", "--cwd", str(self.work_dir),
                "--scratch-dir", str(scratch_parent),
                "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(code2, 127)
        self.assertEqual(data2["failure_category"], "cli_not_found")
        self.assertFalse(scratch_parent.exists())

    def test_reusing_scratch_dir_never_reads_stale_final_message(self) -> None:
        scratch_parent = self.tmp_path / "shared-scratch"
        jsonl_ok = json.dumps({"type": "thread.started", "thread_id": "11111111-2222-3333-4444-555555555555"}) + "\n"

        # Run 1 writes a final message
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/codex"), \
             mock.patch.object(
                 delegate,
                 "_run_subprocess_streaming",
                 side_effect=self._mock_streaming(stdout_text=jsonl_ok, final_file_text="Run 1 answer."),
             ):
            code1, data1 = self._run_cli([
                "run", "--backend", "codex", "--cwd", str(self.work_dir),
                "--scratch-dir", str(scratch_parent), "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(code1, 0)
        self.assertEqual(data1["final_message_preview"], "Run 1 answer.")

        # Run 2 uses the same --scratch-dir but produces empty output -> must NOT read Run 1's answer
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/codex"), \
             mock.patch.object(
                 delegate,
                 "_run_subprocess_streaming",
                 side_effect=self._mock_streaming(stdout_text="", stderr_text="", exit_code=0),
             ):
            code2, data2 = self._run_cli([
                "run", "--backend", "codex", "--cwd", str(self.work_dir),
                "--scratch-dir", str(scratch_parent), "--spec-file", str(self.spec_file),
            ])
        self.assertNotEqual(data1["artifacts"]["scratch_dir"], data2["artifacts"]["scratch_dir"])
        self.assertEqual(code2, 1)
        self.assertFalse(data2["ok"])
        self.assertEqual(data2["failure_category"], "invalid_backend_output")
        self.assertEqual(data2["final_message_preview"], "")

    # ------------------------------------------------------------------
    # Structured output parsing & fail-closed behavior (P1-03, P2-04)
    # ------------------------------------------------------------------

    def test_extract_json_object_handles_leading_and_trailing_noise(self) -> None:
        noisy = 'INFO: boot\n{"status": "ERROR", "error": "authentication required"}\nTrailing diagnostic line\n'
        parsed = delegate.extract_json_object(noisy)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["status"], "ERROR")
        self.assertEqual(parsed["error"], "authentication required")

    def test_mocked_codex_jsonl_success_and_turn_failed(self) -> None:
        scratch = self.tmp_path / "scratch-codex"
        jsonl = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "11111111-2222-3333-4444-555555555555"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Fallback text"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}}),
        ])
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/codex"), \
             mock.patch.object(
                 delegate,
                 "_run_subprocess_streaming",
                 side_effect=self._mock_streaming(stdout_text=jsonl, final_file_text="Implemented fix."),
             ):
            code, data = self._run_cli([
                "run", "--backend", "codex", "--cwd", str(self.work_dir),
                "--mode", "workspace-write", "--scratch-dir", str(scratch),
                "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(code, 0)
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["session_id"], "11111111-2222-3333-4444-555555555555")
        self.assertEqual(data["usage"]["output_tokens"], 20)
        self.assertEqual(data["final_message_preview"], "Implemented fix.")

        # turn.failed even with exit_code=0 must fail
        jsonl_fail = json.dumps({"type": "turn.failed", "error": {"message": "unknown model foo"}})
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/codex"), \
             mock.patch.object(
                 delegate,
                 "_run_subprocess_streaming",
                 side_effect=self._mock_streaming(stdout_text=jsonl_fail, exit_code=0),
             ):
            code_f, data_f = self._run_cli([
                "run", "--backend", "codex", "--cwd", str(self.work_dir),
                "--scratch-dir", str(scratch), "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(code_f, 1)
        self.assertFalse(data_f["ok"])
        self.assertEqual(data_f["failure_category"], "unknown_model")

    def test_mocked_claude_success_error_fork_and_invalid_output(self) -> None:
        scratch = self.tmp_path / "scratch-claude"
        # Success case
        payload = json.dumps({
            "session_id": "claude-sess-42",
            "result": "Reviewed module; 0 critical issues.",
            "is_error": False,
            "total_cost_usd": 0.04,
        })
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/claude"), \
             mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=self._mock_streaming(stdout_text=payload)):
            code, data = self._run_cli([
                "run", "--backend", "claude", "--cwd", str(self.work_dir),
                "--scratch-dir", str(scratch), "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(code, 0)
        self.assertEqual(data["session_id"], "claude-sess-42")
        self.assertEqual(data["usage"]["total_cost_usd"], 0.04)

        # is_error=True with exit_code=0 + trailing noise must fail
        err_payload = json.dumps({"session_id": "claude-sess-42", "result": "Authentication required", "is_error": True}) + "\nextra log\n"
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/claude"), \
             mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=self._mock_streaming(stdout_text=err_payload)):
            code_e, data_e = self._run_cli([
                "run", "--backend", "claude", "--cwd", str(self.work_dir),
                "--scratch-dir", str(scratch), "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(code_e, 1)
        self.assertFalse(data_e["ok"])
        self.assertEqual(data_e["failure_category"], "auth_or_proxy")

        # Empty stdout fails closed
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/claude"), \
             mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=self._mock_streaming(stdout_text="")):
            code_empty, data_empty = self._run_cli([
                "run", "--backend", "claude", "--cwd", str(self.work_dir),
                "--scratch-dir", str(scratch), "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(code_empty, 1)
        self.assertEqual(data_empty["failure_category"], "invalid_backend_output")

        # --fork-session does NOT fall back to old session_id when response omits new session_id
        fork_payload = json.dumps({"result": "Forked branch done.", "is_error": False})
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/claude"), \
             mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=self._mock_streaming(stdout_text=fork_payload)):
            code_fk, data_fk = self._run_cli([
                "resume", "--backend", "claude", "--cwd", str(self.work_dir),
                "--session-id", "old-sess-1", "--fork-session",
                "--scratch-dir", str(scratch), "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(code_fk, 0)
        self.assertIsNone(data_fk["session_id"])

    def test_mocked_antigravity_soft_denied_and_fail_closed_status(self) -> None:
        scratch = self.tmp_path / "scratch-agy"
        payload = json.dumps({
            "conversation_id": "agy-conv-99",
            "status": "SUCCESS",
            "response": "Drafted patch.",
        })
        stderr = (
            "| `Permission denied` | table line ignored |\n"
            "WARN: Tool shell_exec was soft-denied because approval required in headless mode.\n"
            "WARN: Operation not permitted on /etc/hosts\n"
        )
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/agy"), \
             mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=self._mock_streaming(stdout_text=payload, stderr_text=stderr)):
            code, data = self._run_cli([
                "run", "--backend", "antigravity", "--cwd", str(self.work_dir),
                "--scratch-dir", str(scratch), "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(code, 0)
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "completed_with_warnings")
        self.assertEqual(data["session_id"], "agy-conv-99")
        self.assertEqual(len(data["soft_denied_warnings"]), 2)

        # Missing status ({}) must fail closed as invalid_backend_output
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/agy"), \
             mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=self._mock_streaming(stdout_text="{}")):
            code_bad, data_bad = self._run_cli([
                "run", "--backend", "antigravity", "--cwd", str(self.work_dir),
                "--scratch-dir", str(scratch), "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(code_bad, 1)
        self.assertFalse(data_bad["ok"])
        self.assertEqual(data_bad["failure_category"], "invalid_backend_output")

    # ------------------------------------------------------------------
    # Timeout, spawn error, encoding & doctor (P1-06, P2-05, P2-06)
    # ------------------------------------------------------------------

    def test_timeout_and_spawn_error_structured_json(self) -> None:
        scratch = self.tmp_path / "scratch-proc"
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/codex"), \
             mock.patch.object(
                 delegate,
                 "_run_subprocess_streaming",
                 side_effect=self._mock_streaming(exit_code=-9, timed_out=True, tree_terminated=True),
             ):
            code, data = self._run_cli([
                "run", "--backend", "codex", "--cwd", str(self.work_dir),
                "--scratch-dir", str(scratch), "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(code, 124)
        self.assertEqual(data["status"], "timeout")
        self.assertEqual(data["failure_category"], "timeout")
        self.assertTrue(data["process_tree_terminated"])

        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/codex"), \
             mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=OSError("exec format error")):
            code_os, data_os = self._run_cli([
                "run", "--backend", "codex", "--cwd", str(self.work_dir),
                "--scratch-dir", str(scratch), "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(code_os, 1)
        self.assertEqual(data_os["failure_category"], "spawn_error")

    def test_invalid_utf8_and_bom_spec_handling(self) -> None:
        bad_spec = self.tmp_path / "bad.bin"
        bad_spec.write_bytes(b"\xff\xfe\x80\x81")
        code, data = self._run_cli([
            "run", "--backend", "codex", "--cwd", str(self.work_dir),
            "--spec-file", str(bad_spec), "--dry-run",
        ])
        self.assertEqual(code, 2)
        self.assertEqual(data["failure_category"], "invalid_spec")

        bom_spec = self.tmp_path / "bom.md"
        bom_spec.write_bytes("中文 BOM spec".encode("utf-8-sig"))
        code2, data2 = self._run_cli([
            "run", "--backend", "codex", "--cwd", str(self.work_dir),
            "--spec-file", str(bom_spec), "--dry-run",
        ])
        self.assertEqual(code2, 0)
        self.assertEqual(data2["spec_chars"], len("中文 BOM spec"))

    def test_soft_denied_warning_truncates_long_lines(self) -> None:
        long_line = "Permission denied: " + ("x" * 500)
        warnings = delegate.extract_soft_denied_warnings(long_line)
        self.assertEqual(len(warnings), 1)
        self.assertLessEqual(len(warnings[0]), delegate.MAX_WARNING_LINE_CHARS + 20)
        self.assertTrue(warnings[0].endswith("... [truncated]"))

    def test_doctor_uses_unified_resolver(self) -> None:
        with mock.patch.object(delegate, "resolve_binary", return_value=None):
            code, data = self._run_cli(["doctor"])
        self.assertEqual(code, 0)
        self.assertTrue(data["ok"])
        self.assertEqual(set(data["backends"].keys()), {"codex", "claude", "antigravity", "dsh"})
        self.assertEqual(data["backends"]["dsh"]["protocol"], "sdk-jsonrpc")
        self.assertIn("note", data["local_overrides"])

    def test_streaming_subprocess_utf8_stdin_and_real_timeout(self) -> None:
        out_p = self.tmp_path / "real-out.log"
        err_p = self.tmp_path / "real-err.log"
        echo_code = "import sys; data = sys.stdin.read(); sys.stdout.write(data); sys.stderr.write('ok\\n')"
        exit_code, timed_out, cancelled, _ = delegate._run_subprocess_streaming(
            [sys.executable, "-c", echo_code],
            cwd=self.work_dir,
            stdin_payload="UTF-8 payload: 中文 & `echo $HOME`",
            raw_stdout_path=out_p,
            raw_stderr_path=err_p,
            timeout=10,
        )
        self.assertEqual(exit_code, 0)
        self.assertFalse(timed_out)
        self.assertFalse(cancelled)
        self.assertEqual(out_p.read_text(encoding="utf-8"), "UTF-8 payload: 中文 & `echo $HOME`")
        self.assertEqual(err_p.read_text(encoding="utf-8").strip(), "ok")

        # Real timeout triggers process-tree termination cleanly
        sleep_code = "import time; time.sleep(30)"
        _, timed_out2, _, terminated = delegate._run_subprocess_streaming(
            [sys.executable, "-c", sleep_code],
            cwd=self.work_dir,
            stdin_payload=None,
            raw_stdout_path=self.tmp_path / "t-out.log",
            raw_stderr_path=self.tmp_path / "t-err.log",
            timeout=1,
        )
        self.assertTrue(timed_out2)
        self.assertTrue(terminated)

    def test_receipt_written_and_enforces_resume_cwd_tier_and_unsafe(self) -> None:
        scratch = self.tmp_path / "scratch-receipt"
        sid = "11111111-2222-3333-4444-555555555555"
        jsonl = json.dumps({"type": "thread.started", "thread_id": sid}) + "\n"

        # Initial Codex run with high-cost effort + unsafe-full-access writes a receipt
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/codex"), \
             mock.patch.object(
                 delegate,
                 "_run_subprocess_streaming",
                 side_effect=self._mock_streaming(stdout_text=jsonl, final_file_text="Done."),
             ):
            code, run_data = self._run_cli([
                "run", "--backend", "codex", "--cwd", str(self.work_dir),
                "--effort", "ultra", "--confirm-high-tier",
                "--unsafe-full-access", "--confirm-unsafe",
                "--scratch-dir", str(scratch), "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(code, 0)
        receipt_path = Path(run_data["artifacts"]["receipt"])
        self.assertTrue(receipt_path.is_file())
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertTrue(receipt["high_cost_tier"])
        self.assertTrue(receipt["unsafe_full_access"])
        self.assertEqual(receipt["session_id"], sid)

        # Resume with --receipt blocks if --confirm-high-tier is omitted
        c1, d1 = self._run_cli([
            "resume", "--backend", "codex", "--cwd", str(self.work_dir),
            "--session-id", sid, "--receipt", str(receipt_path),
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c1, 2)
        self.assertEqual(d1["failure_category"], "guardrail_blocked")

        # Resume with --confirm-high-tier still blocks if --confirm-unsafe is omitted
        c2, d2 = self._run_cli([
            "resume", "--backend", "codex", "--cwd", str(self.work_dir),
            "--session-id", sid, "--receipt", str(receipt_path),
            "--confirm-high-tier", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c2, 2)
        self.assertEqual(d2["failure_category"], "guardrail_blocked")

        # Resume with wrong cwd is rejected
        other_dir = self.tmp_path / "other-project"
        other_dir.mkdir()
        c3, d3 = self._run_cli([
            "resume", "--backend", "codex", "--cwd", str(other_dir),
            "--session-id", sid, "--receipt", str(receipt_path),
            "--confirm-high-tier", "--confirm-unsafe",
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c3, 2)
        self.assertEqual(d3["failure_category"], "guardrail_blocked")

        # Resume with wrong session_id is rejected
        c4, d4 = self._run_cli([
            "resume", "--backend", "codex", "--cwd", str(self.work_dir),
            "--session-id", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "--receipt", str(receipt_path),
            "--confirm-high-tier", "--confirm-unsafe",
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c4, 2)
        self.assertEqual(d4["failure_category"], "guardrail_blocked")

        # Resume with matching receipt + both confirmations succeeds and reports verified permissions
        c5, d5 = self._run_cli([
            "resume", "--backend", "codex", "--cwd", str(self.work_dir),
            "--session-id", sid, "--receipt", str(receipt_path),
            "--confirm-high-tier", "--confirm-unsafe",
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c5, 0)
        self.assertTrue(d5["receipt_verified"])
        self.assertEqual(d5["mode"], "unsafe-full-access")
        self.assertTrue(d5["unsafe_full_access"])
        self.assertEqual(d5["backend_permission_mode"], "danger-full-access")

    # ------------------------------------------------------------------
    # DeepSeek Harness (dsh --profile sdk) built-in backend tests
    # ------------------------------------------------------------------

    def test_dsh_windows_desktop_fallback_discovery(self) -> None:
        fake_local = self.tmp_path / "localappdata"
        bundled = (
            fake_local
            / "Programs"
            / "DeepSeek Harness"
            / "resources"
            / "runtime"
            / "cli"
            / "bin"
            / "dsh.cmd"
        )
        bundled.parent.mkdir(parents=True)
        bundled.write_text("@echo off\r\n", encoding="utf-8")

        # Falls back to bundled desktop CLI on Windows when PATH has no dsh
        resolved = delegate.resolve_binary(
            "dsh",
            path_env="",
            localappdata=str(fake_local),
            is_windows=True,
        )
        self.assertEqual(resolved, str(bundled))

        # PATH takes precedence over desktop fallback (works on POSIX hosts even when PATHEXT is unset or explicit)
        trusted_bin = self.tmp_path / "trusted-dsh"
        trusted_bin.mkdir()
        path_dsh = trusted_bin / "dsh.exe"
        path_dsh.write_bytes(b"exe")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PATHEXT", None)
            resolved_default_ext = delegate.resolve_binary(
                "dsh",
                path_env=str(trusted_bin),
                localappdata=str(fake_local),
                is_windows=True,
            )
        self.assertEqual(resolved_default_ext, str(path_dsh))

        resolved_explicit_ext = delegate.resolve_binary(
            "dsh",
            path_env=str(trusted_bin),
            pathext=".COM;.EXE;.BAT;.CMD",
            localappdata=str(fake_local),
            is_windows=True,
        )
        self.assertEqual(resolved_explicit_ext, str(path_dsh))

        # Non-Windows does not use Windows %LOCALAPPDATA% fallback
        resolved_posix = delegate.resolve_binary(
            "dsh",
            path_env="",
            localappdata=str(fake_local),
            is_windows=False,
        )
        self.assertIsNone(resolved_posix)

    def test_dsh_guardrails_and_capability_matrix(self) -> None:
        # `off` effort is DSH-only
        c_ok, d_ok = self._run_cli([
            "run", "--backend", "dsh", "--cwd", str(self.work_dir),
            "--effort", "off", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c_ok, 0)
        self.assertEqual(d_ok["dsh_config"]["effort"], "off")

        c_bad_codex, d_bad_codex = self._run_cli([
            "run", "--backend", "codex", "--cwd", str(self.work_dir),
            "--effort", "off", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c_bad_codex, 2)
        self.assertEqual(d_bad_codex["failure_category"], "guardrail_blocked")

        # `ultra` effort rejected on dsh
        c_ultra, d_ultra = self._run_cli([
            "run", "--backend", "dsh", "--cwd", str(self.work_dir),
            "--effort", "ultra", "--confirm-high-tier", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c_ultra, 2)
        self.assertEqual(d_ultra["failure_category"], "guardrail_blocked")

        # High-cost effort on dsh requires --confirm-high-tier
        c_xhigh, d_xhigh = self._run_cli([
            "run", "--backend", "dsh", "--cwd", str(self.work_dir),
            "--effort", "xhigh", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c_xhigh, 2)
        self.assertEqual(d_xhigh["failure_category"], "guardrail_blocked")

        # Blank --model or --dsh-provider overrides are rejected
        for bad_args in (["--model", ""], ["--model", "   "], ["--dsh-provider", ""]):
            c_blank, d_blank = self._run_cli([
                "run", "--backend", "dsh", "--cwd", str(self.work_dir),
                *bad_args, "--spec-file", str(self.spec_file), "--dry-run",
            ])
            self.assertEqual(c_blank, 2)
            self.assertEqual(d_blank["failure_category"], "guardrail_blocked")

        # Non-dsh backends reject dsh-only flags including explicit --approval-hook-timeout
        for extra_flags in (
            ["--dsh-approve-tools", "read_file"],
            ["--dsh-goal"],
            ["--approval-hook-timeout", "5"],
        ):
            c_cross, d_cross = self._run_cli([
                "run", "--backend", "codex", "--cwd", str(self.work_dir),
                *extra_flags, "--spec-file", str(self.spec_file), "--dry-run",
            ])
            self.assertEqual(c_cross, 2)
            self.assertEqual(d_cross["failure_category"], "guardrail_blocked")

        # P0-2: Confined modes block wildcard '*' and privilege-expanding tools in --dsh-approve-tools
        for bad_tools in ("*", "read_file,*", "plugin_manager", "bash", "PowerShell"):
            c_ceil, d_ceil = self._run_cli([
                "run", "--backend", "dsh", "--cwd", str(self.work_dir),
                "--mode", "workspace-write", "--dsh-approve-tools", bad_tools,
                "--spec-file", str(self.spec_file), "--dry-run",
            ])
            self.assertEqual(c_ceil, 2, f"Expected ceiling block for tools={bad_tools!r}")
            self.assertEqual(d_ceil["failure_category"], "guardrail_blocked")

        # Under --unsafe-full-access --confirm-unsafe, wildcard '*' is permitted
        c_wild_ok, d_wild_ok = self._run_cli([
            "run", "--backend", "dsh", "--cwd", str(self.work_dir),
            "--unsafe-full-access", "--confirm-unsafe", "--dsh-approve-tools", "*",
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c_wild_ok, 0)

        # P0-3: Custom --dsh-patch under confined mode is allowed but degrades sandbox_enforcement honestly
        custom_patch = self.tmp_path / "custom.yml"
        custom_patch.write_text("[]\n", encoding="utf-8")
        c_cp, d_cp = self._run_cli([
            "run", "--backend", "dsh", "--cwd", str(self.work_dir),
            "--mode", "workspace-write", "--dsh-patch", str(custom_patch),
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c_cp, 0)
        self.assertEqual(d_cp["sandbox_enforcement"], "unverified_custom_patch")

        # Negative --timeout is blocked, while --timeout 0 (no runner timeout) is allowed
        c_neg_to, d_neg_to = self._run_cli([
            "run", "--backend", "dsh", "--cwd", str(self.work_dir),
            "--timeout", "-1", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c_neg_to, 2)
        self.assertEqual(d_neg_to["failure_category"], "guardrail_blocked")

        c_zero_to, d_zero_to = self._run_cli([
            "run", "--backend", "dsh", "--cwd", str(self.work_dir),
            "--unsafe-full-access", "--confirm-unsafe",
            "--dsh-goal", "--timeout", "0",
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c_zero_to, 0)
        self.assertEqual(d_zero_to["backend_permission_mode"], "danger-full-access")
        self.assertTrue(d_zero_to["dsh_config"]["dsh_goal"])

        # P2-9: Control invocations like `/goal clear` are rejected as --dsh-goal specs
        for bad_goal in ("/goal clear", "/goal pause", "/goal resume", "/goal"):
            bad_goal_spec = self.tmp_path / "bad-goal.md"
            bad_goal_spec.write_text(bad_goal + "\n", encoding="utf-8")
            c_bg, d_bg = self._run_cli([
                "run", "--backend", "dsh", "--cwd", str(self.work_dir),
                "--dsh-goal", "--spec-file", str(bad_goal_spec), "--dry-run",
            ])
            self.assertEqual(c_bg, 2, f"Expected reject for {bad_goal!r}")
            self.assertEqual(d_bg["failure_category"], "invalid_spec")

        # Missing --dsh-patch file is blocked
        c_patch, d_patch = self._run_cli([
            "run", "--backend", "dsh", "--cwd", str(self.work_dir),
            "--dsh-patch", str(self.tmp_path / "missing.yml"),
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c_patch, 2)
        self.assertEqual(d_patch["failure_category"], "guardrail_blocked")

        # Relative --approval-hook is blocked
        c_hook, d_hook = self._run_cli([
            "run", "--backend", "dsh", "--cwd", str(self.work_dir),
            "--approval-hook", "./hook.py",
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c_hook, 2)
        self.assertEqual(d_hook["failure_category"], "guardrail_blocked")

        # Zero --approval-hook-timeout is blocked
        c_hto, d_hto = self._run_cli([
            "run", "--backend", "dsh", "--cwd", str(self.work_dir),
            "--approval-hook-timeout", "0",
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c_hto, 2)
        self.assertEqual(d_hto["failure_category"], "guardrail_blocked")

    def test_dsh_dry_run_runtime_patch_and_dump_config_parser(self) -> None:
        extra_dir = self.tmp_path / "shared-cache"
        extra_dir.mkdir()
        scratch = self.tmp_path / "dry-dsh-scratch"
        code, data = self._run_cli([
            "run", "--backend", "dsh", "--cwd", str(self.work_dir),
            "--mode", "workspace-write", "--add-dir", str(extra_dir),
            "--scratch-dir", str(scratch),
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 0)
        self.assertTrue(data["dry_run"])
        self.assertFalse(scratch.exists())
        self.assertEqual(data["protocol"], "sdk-jsonrpc")
        self.assertEqual(data["sandbox_enforcement"], "workspace_sandbox")
        self.assertTrue(data["dsh_config"]["runtime_patch_planned"])
        self.assertIn("runtime_patch", data["artifacts"])
        self.assertIn("--patch", data["command"])

        # Runtime patch writer emits valid Cordis patchList JSON-as-YAML
        patch_out = self.tmp_path / "dsh-runtime-patch.yml"
        written = dsh_sdk.write_runtime_patch_file(
            patch_out,
            backend_permission_mode="workspace-write",
            cwd=self.work_dir,
            add_dirs=[extra_dir],
        )
        self.assertEqual(written, patch_out)
        patch_data = json.loads(patch_out.read_text(encoding="utf-8"))
        self.assertEqual(patch_data[0]["id"], "sandbox-policy")
        self.assertEqual(patch_data[0]["config"]["mode"], "workspace-write")
        self.assertEqual(patch_data[0]["config"]["additionalWritableRoots"], [str(extra_dir)])

        # `--dump-config` parser extracts top-level config scalars and ignores nested keys/comments
        sample_yaml = (
            "- id: agent\n"
            "  name: '@deepseek-ai/dsh-agent'\n"
            "- id: agent-default-model\n"
            "  name: '@deepseek-ai/dsh-agent-default-model'\n"
            "  config:\n"
            "    provider: custom-provider # inline comment\n"
            "    fallback:\n"
            "      provider: nested-wrong\n"
            "      model: nested-wrong-model\n"
            "    model: deepseek-v4-reasoner\n"
            "- id: jobs\n"
            "  name: '@deepseek-ai/dsh-jobs-local'\n"
        )
        self.assertEqual(
            dsh_sdk.parse_default_model_from_dump_config(sample_yaml),
            ("custom-provider", "deepseek-v4-reasoner"),
        )

    def _write_mock_dsh_sdk_server(self, *, mode: str = "normal", session_cwd: Path | None = None) -> Path:
        """Create a standalone Python mock DSH SDK JSON-RPC server matching real dsh 0.2.2-rc.5 frames."""
        server_path = self.tmp_path / f"mock_dsh_server_{mode}.py"
        wd_str = str(session_cwd or self.work_dir)
        server_code = f'''import json, os, sys, time

MODE = {mode!r}
SESSION_WD = {wd_str!r}
assert os.environ["DELEGATE_AGENT_BACKEND"] == "dsh"
assert os.environ["DELEGATE_AGENT_DEPTH"] == "1"
assert os.environ["DELEGATE_AGENT_CALLER_RUN_ID"]

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()

def read_msg():
    line = sys.stdin.readline()
    if not line:
        return None
    return json.loads(line)

initialized = False
switched_permission = None
last_session = None
last_effort = None

if MODE == "block_stdin":
    # Never read stdin so large writes hit the runner's finite timeout
    time.sleep(30)
    sys.exit(0)

while True:
    msg = read_msg()
    if msg is None:
        break
    if "method" not in msg:
        continue
    req_id = msg.get("id")
    method = msg["method"]
    params = msg.get("params") or {{}}

    if method == "initialize":
        if MODE == "init_error":
            send({{"jsonrpc": "2.0", "id": req_id, "error": {{"code": -32603, "message": "authentication required"}}}})
            continue
        if MODE == "malformed_rpc":
            # Invalid envelope (missing both result and error)
            send({{"jsonrpc": "2.0", "id": req_id}})
            continue
        initialized = True
        last_effort = params.get("reasoningEffort")
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"serverInfo": {{"name": "mock-dsh-sdk", "version": "0.2.2"}}}}}})
    elif method == "session/resume":
        # Upstream ignores any extra permissionMode field and keeps stored session state
        last_session = params["sessionId"]
        send({{
            "jsonrpc": "2.0",
            "method": "session.event",
            "params": {{
                "sessionId": last_session,
                "event": {{
                    "type": "assistant/message",
                    "seq": 1,
                    "data": {{"turn": 1, "message": {{"role": "assistant", "content": [{{"type": "text", "text": "STALE_TURN1_REPLAY"}}]}}}}
                }}
            }}
        }})
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{}}}})
    elif method == "session/working-directory/get":
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"workingDirectory": SESSION_WD}}}})
    elif method == "session/query":
        last_session = params["sessionId"]
        blocks = params.get("contentBlocks") or []
        qtext = blocks[0].get("text", "") if blocks else ""
        if qtext.startswith("/permission "):
            if MODE == "perm_unknown_method":
                send({{"jsonrpc": "2.0", "id": req_id, "error": {{"code": -32601, "message": "unknown method session/query"}}}})
                continue
            if MODE == "perm_as_prompt":
                send({{"jsonrpc": "2.0", "id": req_id, "result": {{"kind": "prompt", "messageId": "m-bad"}}}})
                continue
            switched_permission = qtext.split(None, 1)[1].strip()
            send({{
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {{
                    "kind": "command",
                    "execution": {{"commandId": "cmd-perm", "result": {{"kind": "success", "text": f"preset {{switched_permission}}"}}}},
                }},
            }})
            send({{
                "jsonrpc": "2.0",
                "method": "session.query.completed",
                "params": {{"sessionId": last_session, "commandId": "cmd-perm", "finishReason": "completed", "finalResponse": f"preset {{switched_permission}}"}},
            }})
        elif qtext.startswith("/goal "):
            cmd_id = "cmd-goal-1"
            send({{
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {{
                    "kind": "command",
                    "execution": {{"commandId": cmd_id, "result": {{"kind": "success", "text": "Goal created"}}}},
                }},
            }})
            send({{"jsonrpc": "2.0", "method": "session.event", "params": {{"sessionId": last_session, "event": {{"type": "goal/change", "data": {{"operation": "create", "goal": {{"id": "g1", "phase": "active", "roundsStarted": 1, "maxGoalRounds": 5}}}}}}}}}})
            send({{"jsonrpc": "2.0", "method": "session.event", "params": {{"sessionId": last_session, "event": {{"type": "turn/start", "data": {{"turn": 1}}}}}}}})
            send({{"jsonrpc": "2.0", "id": 301, "method": "approval/request", "params": {{"sessionId": last_session, "toolName": "pwsh", "callId": "c-301", "reason": "run full build"}}}})
            aresp = read_msg()
            pwsh_outcome = aresp["result"]["outcome"]
            # Also send a subagent approval after subagent.started -> should be allowed in full access
            send({{"jsonrpc": "2.0", "method": "subagent.started", "params": {{"parentSessionId": last_session, "childSessionId": "sub-1"}}}})
            send({{"jsonrpc": "2.0", "id": 302, "method": "approval/request", "params": {{"sessionId": "sub-1", "toolName": "pwsh", "callId": "c-302", "reason": "subagent build"}}}})
            sresp = read_msg()
            sub_outcome = sresp["result"]["outcome"]
            send({{"jsonrpc": "2.0", "method": "subagent.finished", "params": {{"parentSessionId": last_session, "childSessionId": "sub-1", "status": "ok", "stopReason": "completed"}}}})
            send({{"jsonrpc": "2.0", "method": "session.event", "params": {{"sessionId": last_session, "event": {{"type": "turn/end", "data": {{"turn": 1, "reason": {{"kind": "completed"}}}}}}}}}})
            final_goal_msg = f"GOAL_DONE env={{os.environ.get('DSH_PERMISSION_MODE')}} pwsh={{pwsh_outcome}} sub={{sub_outcome}} q={{qtext[:30]}}"
            send({{
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {{
                    "sessionId": last_session,
                    "event": {{
                        "type": "assistant/message",
                        "data": {{
                            "turn": 2,
                            "message": {{"role": "assistant", "content": [{{"type": "text", "text": final_goal_msg}}]}},
                            "usage": {{"inputTokens": 120, "outputTokens": 30, "totalTokens": 150}},
                        }},
                    }},
                }},
            }})
            finish_reason = "error" if MODE == "goal_error" else "completed"
            send({{
                "jsonrpc": "2.0",
                "method": "session.query.completed",
                "params": {{
                    "sessionId": last_session,
                    "commandId": cmd_id,
                    "finishReason": finish_reason,
                    "finalResponse": "Goal aborted due to failure" if MODE == "goal_error" else final_goal_msg,
                }},
            }})
        else:
            send({{"jsonrpc": "2.0", "id": req_id, "result": {{"kind": "prompt", "messageId": "msg-q"}}}})
    elif method == "session/prompt":
        last_session = params["sessionId"]
        # Emit a malformed notification (`agent: "bad"`) to ensure client never crashes with AttributeError
        send({{"jsonrpc": "2.0", "method": "session.status", "params": {{"sessionId": last_session, "agent": "bad"}}}})
        send({{"jsonrpc": "2.0", "method": "session.status", "params": {{"sessionId": last_session, "status": "running"}}}})
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"messageId": "msg-1"}}}})
    elif method == "session/wait":
        if MODE == "hang":
            time.sleep(30)
            continue
        if MODE in ("goal", "goal_error"):
            send({{"jsonrpc": "2.0", "id": req_id, "result": {{}}}})
            continue
        sid = params["sessionId"]
        turn = 2 if switched_permission else 1
        send({{"jsonrpc": "2.0", "method": "session.event", "params": {{"sessionId": sid, "event": {{"type": "turn/start", "data": {{"turn": turn}}}}}}}})
        # Unrelated session event must be ignored
        send({{"jsonrpc": "2.0", "method": "session.event", "params": {{"sessionId": "other-session", "event": {{"type": "assistant/message", "data": {{"message": {{"role": "assistant", "content": [{{"type": "text", "text": "WRONG_SESSION"}}]}}}}}}}}}})

        decisions = []
        if MODE == "approvals":
            for idx, (tool, reason) in enumerate([
                ("read_file", "read README"),
                ("write_file", "edit safe file"),
                ("custom_tool", "denied by hook"),
                ("bash", "attempt sandbox breakout"),
            ], start=100):
                send({{
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "approval/request",
                    "params": {{"sessionId": sid, "toolName": tool, "callId": f"c-{{idx}}", "reason": reason}},
                }})
                resp = read_msg()
                decisions.append(f"{{tool}}={{resp['result']['outcome']}}")
            # Unsupported interactive server request must fail closed without hanging
            send({{"jsonrpc": "2.0", "id": 200, "method": "user/question", "params": {{"sessionId": sid}}}})
            qresp = read_msg()
            decisions.append(f"question_err={{qresp['error']['code']}}")

        reply_text = f"DSH_OK turn={{turn}} env={{os.environ.get('DSH_PERMISSION_MODE')}} perm={{switched_permission}} effort={{last_effort}} 中文 " + ",".join(decisions)
        send({{
            "jsonrpc": "2.0",
            "method": "session.event",
            "params": {{
                "sessionId": sid,
                "event": {{
                    "type": "assistant/message",
                    "data": {{
                        "turn": turn,
                        "step": 1,
                        "message": {{
                            "role": "assistant",
                            "content": [
                                {{"type": "reasoning", "text": "internal chain of thought"}},
                                {{"type": "text", "text": reply_text}},
                            ],
                        }},
                        "usage": {{"inputTokens": 42, "outputTokens": 11, "totalTokens": 53}},
                    }},
                }},
            }},
        }})
        send({{"jsonrpc": "2.0", "method": "session.event", "params": {{"sessionId": sid, "event": {{"type": "turn/end", "data": {{"turn": turn, "reason": {{"kind": "completed"}}}}}}}}}})
        send({{"jsonrpc": "2.0", "method": "session.status", "params": {{"sessionId": sid, "status": "idle"}}}})
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{}}}})
        if MODE == "crash_after_wait":
            sys.exit(9)
    elif method == "shutdown":
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{}}}})
        break
    else:
        send({{"jsonrpc": "2.0", "id": req_id, "error": {{"code": -32601, "message": f"Method not found: {{method}}"}}}})
'''
        server_path.write_text(server_code, encoding="utf-8")
        return server_path

    def test_dsh_sdk_end_to_end_approvals_hook_ledger_and_resume(self) -> None:
        server = self._write_mock_dsh_sdk_server(mode="approvals")
        hook = self.tmp_path / "approval_hook.py"
        # Hook tries to approve both `write_file` and `bash`; ceiling must still block `bash` under confined mode
        hook.write_text(
            "import json, os, sys\n"
            "req = json.loads(sys.stdin.read())\n"
            "assert os.environ['DELEGATE_AGENT_DEPTH'] == '1'\n"
            "assert os.environ['DELEGATE_AGENT_BACKEND'] == 'dsh'\n"
            "assert os.environ['DELEGATE_AGENT_CALLER_RUN_ID'] == req['run_id']\n"
            "if req.get('tool_name') in ('write_file', 'bash'):\n"
            "    print(json.dumps({'outcome': 'allowed-once', 'note': 'approved by test hook'}))\n"
            "else:\n"
            "    print(json.dumps({'outcome': 'rejected', 'note': 'denied by test hook'}))\n",
            encoding="utf-8",
        )
        extra_dir = self.tmp_path / "extra-write"
        extra_dir.mkdir()
        scratch = self.tmp_path / "dsh-e2e-scratch"

        real_build_command = delegate.build_command

        def patched_build_command(**kwargs):
            cmd, stdin_payload = real_build_command(**kwargs)
            return [sys.executable, "-X", "utf8", str(server)] + cmd[1:], stdin_payload

        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/dsh"), \
             mock.patch.object(delegate, "build_command", side_effect=patched_build_command), \
             mock.patch.object(dsh_sdk, "discover_default_model_config_detailed", return_value=("deepseek-official", "deepseek-flash", False)):
            code, data = self._run_cli([
                "run", "--backend", "dsh", "--cwd", str(self.work_dir),
                "--mode", "workspace-write", "--add-dir", str(extra_dir),
                "--effort", "high",
                "--dsh-approve-tools", "read_file",
                "--approval-hook", str(hook),
                "--timeout", "15",
                "--scratch-dir", str(scratch),
                "--spec-file", str(self.spec_file),
            ])

        self.assertEqual(code, 0)
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "completed_with_warnings")
        self.assertEqual(data["protocol"], "sdk-jsonrpc")
        self.assertEqual(data["provider"], "deepseek-official")
        self.assertEqual(data["model"], "deepseek-flash")
        self.assertFalse(data["model_discovery_fallback"])
        self.assertEqual(data["usage"]["totalTokens"], 53)
        self.assertIn("read_file=allowed-once", data["final_message_preview"])
        self.assertIn("write_file=allowed-once", data["final_message_preview"])
        self.assertIn("custom_tool=rejected", data["final_message_preview"])
        self.assertIn("bash=rejected", data["final_message_preview"])
        self.assertIn("question_err=-32601", data["final_message_preview"])
        self.assertIn("中文", data["final_message_preview"])
        self.assertNotIn("internal chain of thought", data["final_message_preview"])
        self.assertNotIn("WRONG_SESSION", data["final_message_preview"])

        # Verify structured approvals, ceiling enforcement, & warnings
        self.assertEqual(len(data["approvals"]), 4)
        self.assertEqual(data["approvals"][0]["source"], "allowlist")
        self.assertEqual(data["approvals"][1]["source"], "hook")
        self.assertEqual(data["approvals"][2]["outcome"], "rejected")
        self.assertEqual(data["approvals"][3]["source"], "ceiling_enforced")
        self.assertEqual(data["approvals"][3]["outcome"], "rejected")
        self.assertEqual(data["approvals_summary"], {"total": 4, "allowed": 2, "denied": 2, "truncated": False})
        self.assertTrue(any("custom_tool" in w for w in data["soft_denied_warnings"]))
        self.assertTrue(any("bash" in w for w in data["soft_denied_warnings"]))
        self.assertTrue(any("user/question" in w for w in data["soft_denied_warnings"]))

        # Verify real-time ledger content (P3-2), heartbeat status, runtime patch, and receipt
        ledger_path = Path(data["artifacts"]["events_ledger"])
        status_path = Path(data["artifacts"]["status_file"])
        patch_path = Path(data["artifacts"]["runtime_patch"])
        receipt_path = Path(data["artifacts"]["receipt"])
        self.assertTrue(ledger_path.is_file())
        self.assertTrue(status_path.is_file())
        self.assertTrue(patch_path.is_file())
        self.assertTrue(receipt_path.is_file())

        ledger_records = [
            json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        self.assertGreaterEqual(len(ledger_records), 8)
        directions = [r["direction"] for r in ledger_records]
        self.assertIn("client->server", directions)
        self.assertIn("server->client", directions)
        self.assertEqual(directions.count("approval_decision"), 4)
        self.assertEqual(directions.count("server_request_rejected"), 1)
        client_methods = [
            r["payload"].get("method") for r in ledger_records if r["direction"] == "client->server" and "method" in r["payload"]
        ]
        self.assertEqual(client_methods[:3], ["initialize", "session/prompt", "session/wait"])

        heartbeat = json.loads(status_path.read_text(encoding="utf-8"))
        self.assertEqual(heartbeat["phase"], "completed")
        _, snapshot = self._run_cli(["status", "--run-id", data["run_id"]])
        self.assertEqual(snapshot["backend"], "dsh")
        self.assertEqual(snapshot["event_count"], data["event_count"])
        self.assertEqual(snapshot["session_id"], data["session_id"])
        self.assertFalse(snapshot["alive"])
        self.assertEqual(heartbeat["approvals"], {"total": 4, "allowed": 2, "denied": 2})

        # Resume with receipt verifies working directory, switches permission, transmits inherited effort, and discards Turn 1 replay
        server_normal = self._write_mock_dsh_sdk_server(mode="normal")

        def patched_build_resume(**kwargs):
            cmd, stdin_payload = real_build_command(**kwargs)
            return [sys.executable, "-X", "utf8", str(server_normal)] + cmd[1:], stdin_payload

        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/dsh"), \
             mock.patch.object(delegate, "build_command", side_effect=patched_build_resume):
            code2, data2 = self._run_cli([
                "resume", "--backend", "dsh", "--cwd", str(self.work_dir),
                "--mode", "read-only",
                "--session-id", data["session_id"],
                "--receipt", str(receipt_path),
                "--timeout", "15",
                "--scratch-dir", str(scratch),
                "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(code2, 0)
        self.assertTrue(data2["ok"])
        self.assertTrue(data2["receipt_verified"])
        self.assertEqual(data2["status"], "success")
        self.assertIn("DSH_OK turn=2 env=read-only perm=read-only effort=high", data2["final_message_preview"])
        self.assertNotIn("STALE_TURN1_REPLAY", data2["final_message_preview"])
        self.assertNotIn("preset read-only", data2["final_message_preview"])

    def test_dsh_full_access_goal_zero_timeout_and_resume_inheritance(self) -> None:
        # Verify safe `/goal` formatting when spec begins with `Edit` / `clear` / `pause` / `resume`
        self.assertEqual(
            dsh_sdk.format_dsh_goal_query("Edit main.py and run tests"),
            "/goal Objective:\nEdit main.py and run tests",
        )
        self.assertEqual(
            dsh_sdk.format_dsh_goal_query("Implement feature X"),
            "/goal Implement feature X",
        )
        self.assertEqual(
            dsh_sdk.format_dsh_goal_query("/goal Already wrapped"),
            "/goal Already wrapped",
        )
        with self.assertRaises(ValueError):
            dsh_sdk.format_dsh_goal_query("/goal clear")

        # P0-2 & P1-9: Confined mode rejects wildcard, default-deny rejects unmatched tools, and malformed/foreign approvals fail closed
        wild_confined = dsh_sdk.evaluate_approval_request(
            {"sessionId": "s1", "toolName": "any_tool", "callId": "c1"},
            run_id="r1",
            cwd=self.work_dir,
            mode="workspace-write",
            backend_permission_mode="workspace-write",
            allowlist=dsh_sdk.parse_tool_allowlist("*"),
            approval_hook=None,
            approval_hook_timeout=5,
            allowed_session_ids=frozenset({"s1"}),
        )
        self.assertEqual(wild_confined["outcome"], "rejected")
        self.assertEqual(wild_confined["source"], "default_deny")

        default_deny = dsh_sdk.evaluate_approval_request(
            {"sessionId": "s1", "toolName": "custom_read", "callId": "c2"},
            run_id="r1",
            cwd=self.work_dir,
            mode="read-only",
            backend_permission_mode="read-only",
            allowlist=frozenset(),
            approval_hook=None,
            approval_hook_timeout=5,
            allowed_session_ids=frozenset({"s1"}),
        )
        self.assertEqual(default_deny["outcome"], "rejected")
        self.assertEqual(default_deny["source"], "default_deny")

        malformed_full = dsh_sdk.evaluate_approval_request(
            {},
            run_id="r1",
            cwd=self.work_dir,
            mode="unsafe-full-access",
            backend_permission_mode="danger-full-access",
            allowlist=dsh_sdk.parse_tool_allowlist("*"),
            approval_hook=None,
            approval_hook_timeout=5,
            allowed_session_ids=frozenset({"s1"}),
        )
        self.assertEqual(malformed_full["outcome"], "rejected")
        self.assertEqual(malformed_full["source"], "invalid_request")

        foreign_full = dsh_sdk.evaluate_approval_request(
            {"sessionId": "foreign-sess", "toolName": "pwsh", "callId": "c3"},
            run_id="r1",
            cwd=self.work_dir,
            mode="unsafe-full-access",
            backend_permission_mode="danger-full-access",
            allowlist=dsh_sdk.parse_tool_allowlist("*"),
            approval_hook=None,
            approval_hook_timeout=5,
            allowed_session_ids=frozenset({"s1"}),
        )
        self.assertEqual(foreign_full["outcome"], "rejected")
        self.assertEqual(foreign_full["source"], "foreign_session")

        # Full-access autonomous run with `--dsh-goal` and `--timeout 0`
        goal_spec = self.tmp_path / "goal-spec.md"
        goal_spec.write_text("Edit module and finish all verification rounds.", encoding="utf-8")
        goal_server = self._write_mock_dsh_sdk_server(mode="goal")
        scratch = self.tmp_path / "dsh-full-goal-scratch"
        real_build_command = delegate.build_command

        def patched_goal_cmd(**kwargs):
            cmd, stdin_payload = real_build_command(**kwargs)
            return [sys.executable, "-X", "utf8", str(goal_server)] + cmd[1:], stdin_payload

        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/dsh"), \
             mock.patch.object(delegate, "build_command", side_effect=patched_goal_cmd), \
             mock.patch.object(dsh_sdk, "discover_default_model_config_detailed", return_value=("deepseek-official", "deepseek-flash", False)):
            code, data = self._run_cli([
                "run", "--backend", "dsh", "--cwd", str(self.work_dir),
                "--unsafe-full-access", "--confirm-unsafe",
                "--dsh-goal", "--timeout", "0",
                "--scratch-dir", str(scratch),
                "--spec-file", str(goal_spec),
            ])

        self.assertEqual(code, 0)
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["mode"], "unsafe-full-access")
        self.assertEqual(data["backend_permission_mode"], "danger-full-access")
        self.assertTrue(data["unsafe_full_access"])
        self.assertTrue(data["dsh_goal"])
        self.assertEqual(data["soft_denied_warnings"], [])
        self.assertEqual(len(data["approvals"]), 2)
        self.assertEqual(data["approvals"][0]["source"], "full_access")
        self.assertEqual(data["approvals"][1]["session_id"], "sub-1")
        self.assertEqual(data["approvals"][1]["outcome"], "allowed-once")
        self.assertIn("GOAL_DONE env=danger-full-access pwsh=allowed-once sub=allowed-once", data["final_message_preview"])
        self.assertEqual(data["usage"]["totalTokens"], 150)

        receipt_path = Path(data["artifacts"]["receipt"])
        sid = data["session_id"]

        # Resuming a full-access DSH session via --receipt without --confirm-unsafe (and no --mode downgrade) blocks
        c_block, d_block = self._run_cli([
            "resume", "--backend", "dsh", "--cwd", str(self.work_dir),
            "--session-id", sid, "--receipt", str(receipt_path),
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c_block, 2)
        self.assertEqual(d_block["failure_category"], "guardrail_blocked")

        # Resuming with --receipt + --confirm-unsafe inherits danger-full-access automatically
        normal_server = self._write_mock_dsh_sdk_server(mode="normal")

        def patched_resume_cmd(**kwargs):
            cmd, stdin_payload = real_build_command(**kwargs)
            return [sys.executable, "-X", "utf8", str(normal_server)] + cmd[1:], stdin_payload

        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/dsh"), \
             mock.patch.object(delegate, "build_command", side_effect=patched_resume_cmd):
            c_res, d_res = self._run_cli([
                "resume", "--backend", "dsh", "--cwd", str(self.work_dir),
                "--session-id", sid, "--receipt", str(receipt_path),
                "--confirm-unsafe", "--timeout", "15",
                "--scratch-dir", str(scratch),
                "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(c_res, 0)
        self.assertTrue(d_res["ok"])
        self.assertTrue(d_res["unsafe_full_access"])
        self.assertEqual(d_res["backend_permission_mode"], "danger-full-access")
        self.assertIn("env=danger-full-access perm=danger-full-access", d_res["final_message_preview"])

        # Goal failure (`finishReason="error"`) fails closed
        goal_err_server = self._write_mock_dsh_sdk_server(mode="goal_error")

        def patched_goal_err_cmd(**kwargs):
            cmd, stdin_payload = real_build_command(**kwargs)
            return [sys.executable, "-X", "utf8", str(goal_err_server)] + cmd[1:], stdin_payload

        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/dsh"), \
             mock.patch.object(delegate, "build_command", side_effect=patched_goal_err_cmd), \
             mock.patch.object(dsh_sdk, "discover_default_model_config_detailed", return_value=("deepseek-official", "deepseek-flash", False)):
            c_err, d_err = self._run_cli([
                "run", "--backend", "dsh", "--cwd", str(self.work_dir),
                "--unsafe-full-access", "--confirm-unsafe",
                "--dsh-goal", "--timeout", "15",
                "--scratch-dir", str(scratch),
                "--spec-file", str(goal_spec),
            ])
        self.assertNotEqual(c_err, 0)
        self.assertFalse(d_err["ok"])
        self.assertIn("Goal aborted due to failure", d_err["error"])

    def test_dsh_resume_fails_closed_on_wd_mismatch_and_permission_sync_errors(self) -> None:
        other_dir = self.tmp_path / "wrong-project"
        other_dir.mkdir()
        scratch = self.tmp_path / "dsh-resume-fail"

        # P1-2: Session belongs to other_dir, caller passes self.work_dir -> fail closed
        wd_server = self._write_mock_dsh_sdk_server(mode="normal", session_cwd=other_dir)
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/dsh"), \
             mock.patch.object(delegate, "build_command", return_value=([sys.executable, "-X", "utf8", str(wd_server)], None)), \
             mock.patch.object(dsh_sdk, "discover_default_model_config_detailed", return_value=("deepseek-official", "deepseek-flash", False)):
            c_wd, d_wd = self._run_cli([
                "resume", "--backend", "dsh", "--cwd", str(self.work_dir),
                "--session-id", "sess-wd-1", "--mode", "read-only",
                "--timeout", "10", "--scratch-dir", str(scratch),
                "--spec-file", str(self.spec_file),
            ])
        self.assertNotEqual(c_wd, 0)
        self.assertFalse(d_wd["ok"])
        self.assertIn("working directory mismatch", d_wd["error"])

        # P1-1: Unsupported session/query or `/permission` treated as prompt -> fail closed
        for bad_mode in ("perm_unknown_method", "perm_as_prompt"):
            srv = self._write_mock_dsh_sdk_server(mode=bad_mode)
            with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/dsh"), \
                 mock.patch.object(delegate, "build_command", return_value=([sys.executable, "-X", "utf8", str(srv)], None)), \
                 mock.patch.object(dsh_sdk, "discover_default_model_config_detailed", return_value=("deepseek-official", "deepseek-flash", False)):
                c_p, d_p = self._run_cli([
                    "resume", "--backend", "dsh", "--cwd", str(self.work_dir),
                    "--session-id", "sess-perm-1", "--mode", "read-only",
                    "--timeout", "10", "--scratch-dir", str(scratch),
                    "--spec-file", str(self.spec_file),
                ])
            self.assertNotEqual(c_p, 0, f"Expected fail-closed for {bad_mode}")
            self.assertFalse(d_p["ok"])

    def test_receipt_strict_validation_and_discovered_high_tier_gate(self) -> None:
        # P1-3: Missing/blank session_id or bad field types in receipt must be rejected
        bad_receipt_empty_sid = self.tmp_path / "bad-rec-empty.json"
        bad_receipt_empty_sid.write_text(json.dumps({
            "backend": "dsh",
            "session_id": "",
            "cwd": str(self.work_dir),
            "requested_mode": "workspace-write",
        }), encoding="utf-8")
        c1, d1 = self._run_cli([
            "resume", "--backend", "dsh", "--cwd", str(self.work_dir),
            "--session-id", "sess-1", "--receipt", str(bad_receipt_empty_sid),
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c1, 2)
        self.assertEqual(d1["failure_category"], "invalid_receipt")

        # Case-sensitive mismatch for non-Codex session_id
        bad_receipt_case = self.tmp_path / "bad-rec-case.json"
        bad_receipt_case.write_text(json.dumps({
            "backend": "claude",
            "session_id": "Session-ABC",
            "cwd": str(self.work_dir),
            "requested_mode": "workspace-write",
        }), encoding="utf-8")
        c2, d2 = self._run_cli([
            "resume", "--backend", "claude", "--cwd", str(self.work_dir),
            "--session-id", "session-abc", "--receipt", str(bad_receipt_case),
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c2, 2)
        self.assertEqual(d2["failure_category"], "guardrail_blocked")

        # Non-boolean unsafe_full_access rejected
        bad_receipt_type = self.tmp_path / "bad-rec-type.json"
        bad_receipt_type.write_text(json.dumps({
            "backend": "dsh",
            "session_id": "sess-1",
            "cwd": str(self.work_dir),
            "unsafe_full_access": "yes",
        }), encoding="utf-8")
        c3, d3 = self._run_cli([
            "resume", "--backend", "dsh", "--cwd", str(self.work_dir),
            "--session-id", "sess-1", "--receipt", str(bad_receipt_type),
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(c3, 2)
        self.assertEqual(d3["failure_category"], "invalid_receipt")

        # P1-4 & P2-8: Discovered high-cost model (`paid-max`) is blocked before SDK launch and cleans up runtime patch
        extra_dir = self.tmp_path / "extra-tier"
        extra_dir.mkdir()
        scratch = self.tmp_path / "scratch-tier"
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/dsh"), \
             mock.patch.object(dsh_sdk, "discover_default_model_config_detailed", return_value=("deepseek-official", "paid-max", False)):
            c4, d4 = self._run_cli([
                "run", "--backend", "dsh", "--cwd", str(self.work_dir),
                "--mode", "workspace-write", "--add-dir", str(extra_dir),
                "--scratch-dir", str(scratch),
                "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(c4, 2)
        self.assertEqual(d4["failure_category"], "guardrail_blocked")
        leftover_patches = list(scratch.rglob("dsh-runtime-patch.yml"))
        self.assertEqual(leftover_patches, [])

    def test_dsh_approval_hook_fails_closed_on_error_and_timeout(self) -> None:
        bad_hook = self.tmp_path / "bad_hook.py"
        bad_hook.write_text("import sys; sys.stdout.write('not-json'); sys.exit(0)\n", encoding="utf-8")
        dec = dsh_sdk.evaluate_approval_request(
            {"sessionId": "s1", "toolName": "custom_tool", "callId": "c1", "reason": "test"},
            run_id="r1",
            cwd=self.work_dir,
            mode="read-only",
            allowlist=frozenset(),
            approval_hook=bad_hook,
            approval_hook_timeout=5,
            allowed_session_ids=frozenset({"s1"}),
        )
        self.assertEqual(dec["outcome"], "rejected")
        self.assertEqual(dec["source"], "hook_invalid_output")

        slow_hook = self.tmp_path / "slow_hook.py"
        slow_hook.write_text("import time; time.sleep(5)\n", encoding="utf-8")
        dec2 = dsh_sdk.evaluate_approval_request(
            {"sessionId": "s1", "toolName": "custom_tool", "callId": "c2", "reason": "test"},
            run_id="r1",
            cwd=self.work_dir,
            mode="read-only",
            allowlist=frozenset(),
            approval_hook=slow_hook,
            approval_hook_timeout=1,
            allowed_session_ids=frozenset({"s1"}),
            terminate_tree_fn=delegate._terminate_process_tree,
        )
        self.assertEqual(dec2["outcome"], "rejected")
        self.assertEqual(dec2["source"], "hook_timeout")

    def test_dsh_sdk_rpc_error_crash_malformed_and_timeout_cleanup(self) -> None:
        err_server = self._write_mock_dsh_sdk_server(mode="init_error")
        malformed_server = self._write_mock_dsh_sdk_server(mode="malformed_rpc")
        crash_server = self._write_mock_dsh_sdk_server(mode="crash_after_wait")
        hang_server = self._write_mock_dsh_sdk_server(mode="hang")
        block_stdin_server = self._write_mock_dsh_sdk_server(mode="block_stdin")
        scratch = self.tmp_path / "dsh-err-scratch"

        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/dsh"), \
             mock.patch.object(delegate, "build_command", return_value=([sys.executable, "-X", "utf8", str(err_server)], None)), \
             mock.patch.object(dsh_sdk, "discover_default_model_config_detailed", return_value=("deepseek-official", "deepseek-flash", False)):
            code, data = self._run_cli([
                "run", "--backend", "dsh", "--cwd", str(self.work_dir),
                "--timeout", "10", "--scratch-dir", str(scratch),
                "--spec-file", str(self.spec_file),
            ])
        self.assertNotEqual(code, 0)
        self.assertFalse(data["ok"])
        self.assertEqual(data["failure_category"], "auth_or_proxy")

        # P1-7: Malformed RPC response envelope fails closed
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/dsh"), \
             mock.patch.object(delegate, "build_command", return_value=([sys.executable, "-X", "utf8", str(malformed_server)], None)), \
             mock.patch.object(dsh_sdk, "discover_default_model_config_detailed", return_value=("deepseek-official", "deepseek-flash", False)):
            c_mal, d_mal = self._run_cli([
                "run", "--backend", "dsh", "--cwd", str(self.work_dir),
                "--timeout", "10", "--scratch-dir", str(scratch),
                "--spec-file", str(self.spec_file),
            ])
        self.assertNotEqual(c_mal, 0)
        self.assertFalse(d_mal["ok"])
        self.assertEqual(d_mal["failure_category"], "invalid_backend_output")

        # P1-7: Unexpected nonzero process crash after session/wait is NOT masked as exit 0
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/dsh"), \
             mock.patch.object(delegate, "build_command", return_value=([sys.executable, "-X", "utf8", str(crash_server)], None)), \
             mock.patch.object(dsh_sdk, "discover_default_model_config_detailed", return_value=("deepseek-official", "deepseek-flash", False)):
            c_cr, d_cr = self._run_cli([
                "run", "--backend", "dsh", "--cwd", str(self.work_dir),
                "--timeout", "10", "--scratch-dir", str(scratch),
                "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(c_cr, 9)
        self.assertFalse(d_cr["ok"])
        self.assertEqual(d_cr["exit_code"], 9)

        # Standard timeout triggers process-tree termination cleanly
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/dsh"), \
             mock.patch.object(delegate, "build_command", return_value=([sys.executable, "-X", "utf8", str(hang_server)], None)), \
             mock.patch.object(dsh_sdk, "discover_default_model_config_detailed", return_value=("deepseek-official", "deepseek-flash", False)):
            code2, data2 = self._run_cli([
                "run", "--backend", "dsh", "--cwd", str(self.work_dir),
                "--timeout", "1",
                "--scratch-dir", str(scratch),
                "--spec-file", str(self.spec_file),
            ])
        self.assertEqual(code2, 124)
        self.assertFalse(data2["ok"])
        self.assertEqual(data2["status"], "timeout")
        self.assertEqual(data2["failure_category"], "timeout")
        self.assertTrue(data2["process_tree_terminated"])
        hb = json.loads(Path(data2["artifacts"]["status_file"]).read_text(encoding="utf-8"))
        self.assertEqual(hb["phase"], "timeout")

        # P1-5: Finite timeout interrupts blocked stdin writes on large spec without deadlocking
        big_spec = self.tmp_path / "big-spec.md"
        big_spec.write_text("# Huge\n" + ("A" * 300_000), encoding="utf-8")
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/dsh"), \
             mock.patch.object(delegate, "build_command", return_value=([sys.executable, "-X", "utf8", str(block_stdin_server)], None)), \
             mock.patch.object(dsh_sdk, "discover_default_model_config_detailed", return_value=("deepseek-official", "deepseek-flash", False)):
            code3, data3 = self._run_cli([
                "run", "--backend", "dsh", "--cwd", str(self.work_dir),
                "--timeout", "1",
                "--scratch-dir", str(scratch),
                "--spec-file", str(big_spec),
            ])
        self.assertEqual(code3, 124)
        self.assertEqual(data3["failure_category"], "timeout")
        self.assertTrue(data3["process_tree_terminated"])


    # CLI compatibility, continuation and native review
    SID = "11111111-2222-3333-4444-555555555555"

    def _args(self, backend="codex", action="run"):
        return [action, "--backend", backend, "--cwd", str(self.work_dir),
                "--spec-text", "Inspect 模块", "--scratch-dir", str(self.tmp_path / "runs"),
                "--binary", sys.executable]

    def _receipt(self, **values):
        path = self.tmp_path / "receipt.json"
        payload = dict(backend="codex", cwd=str(self.work_dir), session_id=self.SID, requested_mode="workspace-write")
        payload.update(values)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def _dry(self, argv, expected=0):
        code, body = self._run_cli([*argv, "--dry-run"])
        self.assertEqual(code, expected, body)
        return body

    def test_codex_approvals_all_actions(self):
        for action in ("run", "review", "resume", "fork"):
            args = self._args(action=action)
            if action in ("resume", "fork"):
                args += ["--session-id", self.SID]
            cmd = self._dry(args)["command"]
            self.assertNotIn("-a", cmd)
            expected = ["exec"]
            if action != "review":
                expected += ["-C", str(self.work_dir)]
            expected += ["-s", "read-only", "-c", 'approval_policy="never"']
            if action != "run":
                expected.append(action)
            self.assertEqual(cmd[1:1 + len(expected)], expected)
            self.assertEqual(cmd[-1], "-")
            unsafe = self._dry(args + ["--unsafe-full-access", "--confirm-unsafe"])["command"]
            self.assertNotIn("-a", unsafe)
            if action == "run":
                self.assertIn('approval_policy="never"', unsafe)
                self.assertEqual(unsafe[unsafe.index("-s") + 1], "danger-full-access")
            else:
                self.assertNotIn("-s", unsafe)
                self.assertNotIn("-c", unsafe)
                self.assertIn("--dangerously-bypass-approvals-and-sandbox", unsafe)
                if action in ("resume", "fork"):
                    self.assertEqual(unsafe[2:5], ["-C", str(self.work_dir), action])
            self._dry(args + ["--codex-approve-for-me"], 2)

    def test_approve_for_me_constraints_and_receipt(self):
        flags = ["--mode", "workspace-write", "--codex-approve-for-me"]
        args = self._args() + flags
        cmd = self._dry(args)["command"]
        self.assertEqual(cmd[1], "exec")
        self.assertIn("--approve-for-me", cmd)
        self.assertNotIn("-a", cmd)
        self.assertNotIn("-s", cmd)
        self.assertNotIn("-c", cmd)
        self._dry(args + ["--unsafe-full-access", "--confirm-unsafe"], 2)
        self._dry(self._args("claude") + flags, 2)
        fake = self._mock_streaming(stdout_text=json.dumps({"type": "thread.started", "thread_id": self.SID}))
        with mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=fake):
            code, data = self._run_cli(args + ["--ephemeral", "--skip-git-repo-check"])
        self.assertEqual(code, 0)
        for record in (data, json.loads(Path(data["artifacts"]["receipt"]).read_text(encoding="utf-8"))):
            self.assertTrue(record["ephemeral"] and record["codex_approve_for_me"] and record["skip_git_repo_check"])
            self.assertFalse(record["resumable"])

    def test_new_soft_denials(self):
        lines = ["configured to ask a human for approval", "Immediately rejects approval requests",
                 "Sandbox provisioning failed", "Not inside a trusted directory"]
        self.assertEqual(delegate.extract_soft_denied_warnings("\n".join(lines)), lines)

    def test_continuations_inherit_receipt_and_reject_mismatch(self):
        for action in ("fork", "resume"):
            path = self._receipt(skip_git_repo_check=True)
            args = [action, "--receipt", path, "--spec-text", "continue"]
            plan = self._dry(args)
            self.assertTrue(plan["receipt_verified"])
            self.assertEqual(plan["mode"], "workspace-write")
            self.assertEqual(plan["sandbox_enforcement"], "os_sandbox")
            self.assertEqual(plan["command"][1:9], ["exec", "-C", str(self.work_dir), "-s", "workspace-write",
                                                    "-c", 'approval_policy="never"', action])
            self.assertEqual(plan["command"][-2:], [self.SID, "-"])
            self.assertIn("--skip-git-repo-check", plan["command"])
            for flag, value in (("--backend", "claude"), ("--cwd", str(self.tmp_path)),
                                ("--session-id", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")):
                blocked = self._dry(args + [flag, value], 2)
                self.assertEqual(blocked["failure_category"], "guardrail_blocked")
            for tail in ([], ["--backend", "codex"], ["--backend", "codex", "--cwd", str(self.work_dir)]):
                self.assertEqual(self._dry([action, "--spec-text", "check", *tail], 2)["failure_category"],
                                 "guardrail_blocked")
            self._receipt(high_cost_tier=True, unsafe_full_access=True, sandbox_enforcement="disabled_unsafe")
            self._dry(args + ["--model", "example", "--confirm-unsafe"], 2)
            self._dry(args + ["--confirm-high-tier"], 2)
            self._dry(args + ["--confirm-high-tier", "--confirm-unsafe"])
            self._receipt(skip_git_repo_check="false")
            self.assertEqual(self._dry(args, 2)["failure_category"], "invalid_receipt")

    def test_non_codex_receipt_autofill_and_downgrade(self):
        for backend in ("dsh", "antigravity", "claude"):
            path = self._receipt(backend=backend, unsafe_full_access=True, sandbox_enforcement="disabled_unsafe")
            args = ["resume", "--receipt", path, "--spec-text", "review"]
            self._dry(args, 2)
            result = self._dry(args + ["--mode", "read-only"])
            self.assertEqual(result["backend"], backend)
            self.assertFalse(result["unsafe_full_access"])
            args[0] = "fork"
            result = self._dry(args + ["--mode", "read-only"], 0 if backend == "claude" else 2)
            if backend == "claude":
                self.assertEqual(result["command"][1:5], ["-p", "--resume", self.SID, "--fork-session"])

    def test_codex_images_worktrees_and_schema(self):
        files = [self.tmp_path / name for name in ("a.png", "b.png")]
        for path in files:
            path.touch()
        for action in ("run", "resume", "fork"):
            args = self._args(action=action)
            if action != "run":
                args += ["--session-id", self.SID]
                for invalid in (["--add-dir", str(self.tmp_path)], ["--worktree", "name"]):
                    self._dry(args + invalid, 2)
            self._dry(args + ["--worktree"], 2 if action == "resume" else 0)
            self._dry(args + ["--worktree", "--ephemeral"], 2)
            comma = self.tmp_path / "a,b.png"
            comma.touch()
            self._dry(args + ["-i", str(comma)], 2)
            flags = ["--skip-git-repo-check", "--ephemeral"]
            cmd = self._dry(args + flags + ["--image", str(files[0]), "-i", str(files[1]),
                                          "--output-schema", str(self.spec_file), "--effort", "low", "--model", "demo"])["command"]
            self.assertEqual(cmd[cmd.index("--json") - 2], "-i")
            self.assertEqual(cmd[-1], "-")
            self.assertTrue(all(flag in cmd for flag in flags + ["--output-schema", "-m", "-c"]))
            self.assertEqual([cmd[i + 1] for i, token in enumerate(cmd) if token == "-i"], list(map(str, files)))
        for bad in (self.tmp_path, self.tmp_path / "missing.png"):
            self._dry(self._args() + ["--image", str(bad)], 2)
        for backend in ("claude", "antigravity", "dsh"):
            self._dry(self._args(backend) + ["--image", str(files[0])], 2)
            if backend != "claude":
                self._dry(self._args(backend) + ["--ephemeral"], 2)

    def test_review_selection_and_devnull(self):
        args = ["review", "--cwd", str(self.work_dir)]
        for target in (["--uncommitted"], ["--base", "main"], ["--commit", "abcdef", "--title", "test"]):
            data = self._dry(args + target)
            self.assertFalse(data["uses_stdin"])
            self.assertEqual(data["command"][1:9], ["exec", "-s", "read-only", "-c",
                                                    'approval_policy="never"', "review", "--json", "-o"])
            self.assertEqual(data["command"][10:], target)
            self.assertNotIn("-C", data["command"])
            result = self._dry(args + target + ["--spec-text", "check"], 2)
            self.assertIn("run --mode read-only", result["error"])
        for invalid in ([], ["--base", "x", "--uncommitted"], ["--title", "a"],
                        ["--backend", "claude", "--uncommitted"], ["--uncommitted", "-i", str(self.spec_file)],
                        ["--base", "x", "--output-schema", str(self.spec_file)]):
            self._dry(args + invalid, 2)
        self._dry(args + ["--uncommitted", "--worktree"], 2)
        for value in ("--help", " ", "bad\ntitle"):
            self._dry(args + ["--commit", "abc", "--title=" + value], 2)
        custom = self._dry(args + ["--spec-file", str(self.spec_file), "--ephemeral"])
        self.assertTrue(custom["uses_stdin"])
        self.assertEqual(custom["command"][-1], "-")

    def test_fork_never_reuses_parent_id(self):
        for backend in ("claude", "codex"):
            args = self._args(backend, "fork") + ["--session-id", self.SID]
            for sid in (None, self.SID, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"):
                fake = self._mock_streaming(stdout_text=json.dumps({"type": "result" if backend == "claude" else "thread.started",
                                                                     "session_id": sid, "result": "done"}))
                with mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=fake):
                    code, body = self._run_cli(args)
                self.assertEqual(code, 0)
                self.assertEqual(body["session_id"], None if sid == self.SID else sid)
                self.assertEqual(body["resumable"], bool(sid and sid != self.SID))

    def test_input_aliases_default_timeout_and_empty_specs(self):
        for alias in ("--run-dir", "--out-dir"):
            result = self._dry(["run", "--backend", "codex", "--cwd", str(self.work_dir),
                                "--prompt-file", str(self.spec_file), alias, str(self.tmp_path),
                                "--sandbox", "workspace-write", "--stream-stderr"])
            self.assertEqual(Path(result["artifacts"]["scratch_dir"]).parent, self.tmp_path)
            self.assertEqual(result["mode"], "workspace-write")
            self.assertEqual(result["timeout"], 1800)
        self.assertEqual(self._dry(self._args() + ["--timeout", "0"])["timeout"], 0)
        self._dry(self._args() + ["--prompt-file", str(self.spec_file)], 2)
        self._dry(self._args() + ["--spec-text", "  "], 2)
        for flag in ("--stream-stderr", "--stream-progress"):
            self.assertTrue(self._dry(self._args("dsh") + [flag])["dsh_config"]["stream_stderr"])

    def test_depth_guard_all_actions_and_invalid_env(self):
        with mock.patch.dict(os.environ, {"DELEGATE_AGENT_DEPTH": "1", "DELEGATE_AGENT_MAX_DEPTH": "1"}):
            for args in (["run"], ["resume"], ["fork"], ["review"], ["batch", "--manifest", "absent"]):
                self.assertEqual(self._dry(args, 2)["failure_category"], "recursion_blocked")
            self._dry(self._args() + ["--allow-nested"])
            self.assertEqual(self._run_cli(["status"])[0], 0)
        for name in ("DELEGATE_AGENT_DEPTH", "DELEGATE_AGENT_MAX_DEPTH"):
            for value in ("bad", "", " ", "-1", "1.5", "0" if name.endswith("MAX_DEPTH") else "-2"):
                with mock.patch.dict(os.environ, {name: value}):
                    result = self._dry(self._args() + ["--allow-nested"], 2)
                    self.assertEqual(result["failure_category"], "recursion_blocked")
        with mock.patch.dict(os.environ, {"DELEGATE_AGENT_DEPTH": "1", "DELEGATE_AGENT_MAX_DEPTH": "2"}):
            for backend in ("codex", "claude", "antigravity"):
                fake = self._mock_streaming(stdout_text='{"type":"result","result":"ok","status":"SUCCESS"}')
                with mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=fake) as runner:
                    code, data = self._run_cli(self._args(backend))
                self.assertEqual(code, 0)
                env = runner.call_args.kwargs["env"]
                self.assertEqual(env["DELEGATE_AGENT_DEPTH"], "2")
                self.assertEqual(env["DELEGATE_AGENT_BACKEND"], backend)
                self.assertEqual(env["DELEGATE_AGENT_CALLER_RUN_ID"], data["run_id"])
            self.assertEqual(os.environ["DELEGATE_AGENT_DEPTH"], "1")

    def test_windows_claude_unwrap_and_fallback(self):
        shim = self.tmp_path / "claude.cmd"
        shim.touch()
        kwargs = dict(is_windows=True, path_env=str(self.tmp_path), pathext=".CMD")
        self.assertEqual(delegate.resolve_binary("claude", **kwargs), str(shim))
        native = self.tmp_path / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
        native.parent.mkdir(parents=True)
        native.touch()
        self.assertEqual(delegate.resolve_binary("claude", **kwargs), str(native))
        self.assertEqual(delegate.resolve_binary("claude", str(shim), **kwargs), str(shim))
        self.assertEqual(delegate.resolve_binary("claude", "claude.cmd", **kwargs), str(shim))
        wrapper = self.tmp_path / "custom.bat"
        wrapper.touch()
        self.assertEqual(delegate.resolve_binary("claude", str(wrapper), **kwargs), str(wrapper))
        self.assertEqual(delegate.resolve_binary("codex", str(shim), **kwargs), str(shim))

    def test_claude_flags_and_schema_validation(self):
        path = self.tmp_path / "schema.json"
        path.write_text('{ "type": "object" }', encoding="utf-8")
        args = self._args("claude") + ["--output-schema", str(path), "--ephemeral", "--max-budget-usd",
                                      "1.5", "--fallback-model", "example", "--claude-restricted"]
        plan = delegate.prepare_run(delegate.build_parser().parse_args(args))
        cmd = plan.cmd
        self.assertEqual(cmd[cmd.index("--output-format") + 1:cmd.index("--output-format") + 3], ["stream-json", "--verbose"])
        self.assertEqual(cmd[cmd.index("--json-schema") + 1], '{"type":"object"}')
        self.assertEqual(cmd[cmd.index("--max-budget-usd") + 1], "1.5")
        self.assertIn("--no-session-persistence", cmd)
        self.assertIn("--restricted", cmd)
        self.assertIn("--fallback-model", cmd)
        self._dry(args + ["--unsafe-full-access", "--confirm-unsafe"], 2)
        for bad in ("[1]", "{", '{"bad":NaN}'):
            path.write_text(bad, encoding="utf-8")
            self._dry(args, 2)
        for bad in ("0", "-1", "nan", "inf"):
            self._dry(self._args("claude") + ["--max-budget-usd", bad], 2)
        self._dry(self._args("claude") + ["--fallback-model", " "], 2)
        for flags in (["--fallback-model", "example"], ["--max-budget-usd", "1"], ["--claude-restricted"]):
            self._dry(self._args() + flags, 2)


    # Real local subprocesses, failure recovery and registry
    def _events(self, events):
        return "\n".join(json.dumps(event) for event in events)

    def test_codex_truncated_503_timeout_and_cancel_salvage(self):
        command = {"type": "command_execution", "id": "x", "command": "test " * 80}
        message = "partial " * 120
        events = [{"type": "thread.started", "thread_id": self.SID}, {"type": "turn.started"},
                  {"type": "item.started", "item": command}, {"type": "item.completed", "item": command},
                  {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "first"}]}},
                  {"type": "item.completed", "item": {"type": "patch_apply", "changes": {"first": {}, "second": {}}}},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": message}},
                  {"type": "turn.completed", "usage": {"tokens": 13}}, {"type": "turn.failed", "error": {"message": "503"}}]
        for expected, status in ((1, "error"), (124, "timeout"), (130, "cancelled")):
            fake = self._mock_streaming(stdout_text=self._events(events) + '\n{"truncated":',
                                        timed_out=expected == 124, cancelled=expected == 130,
                                        exit_code=1, final_file_text="")
            with mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=fake):
                code, body = self._run_cli(self._args())
            self.assertEqual(code, expected)
            self.assertEqual(body["status"], status)
            self.assertTrue(body["resumable"])
            self.assertEqual(body["session_id"], self.SID)
            self.assertEqual(body["usage"], {"tokens": 13})
            self.assertEqual(body["final_message_preview"], message.strip())
            artifacts = body["artifacts"]
            self.assertEqual(Path(artifacts["final_message"]).read_text(encoding="utf-8"), message.strip())
            self.assertEqual(json.loads(Path(artifacts["receipt"]).read_text(encoding="utf-8"))["session_id"], self.SID)
            self.assertEqual(body["activity_summary"], dict(event_count=len(events), command_count=1,
                                                            files_changed=["first", "second"], files_changed_count=2))
            _, live = self._run_cli(["status", "--run-id", body["run_id"]])
            self.assertEqual(live["state"], status)
            self.assertEqual(live["turn_count"], 1)
            self.assertEqual(len(live["recent_activity"]), 8)
            self.assertLessEqual(len(live["last_agent_message"]), 500)
            self.assertLessEqual(len(live["last_command"]), 200)

    def test_file_count_deduplicates_beyond_cap(self):
        activity = stream_monitor.Activity("codex")
        for _ in range(2):
            activity.event({"type": "item.completed", "item": {
                "type": "file_change", "changes": [{"path": str(i)} for i in range(60)]}})
        self.assertEqual(activity.fields["files_changed_count"], 60)
        self.assertEqual(len(activity.fields["files_changed"]), 50)

    def test_claude_stream_and_interrupted_assistant(self):
        events = [{"type": "system", "subtype": "init", "session_id": "claude-session"},
                  {"type": "assistant", "message": {"content": [
                      {"type": "text", "text": "working"},
                      {"type": "tool_use", "name": "Bash", "input": {"command": "test"}},
                      {"type": "tool_use", "name": "Edit", "input": {"file_path": "edited.py"}}]}}]
        for final in (None, False, True):
            stream = list(events)
            if final is not None:
                stream.append({"type": "result", "is_error": final, "result": "done", "usage": {"output_tokens": 5}})
            fake = self._mock_streaming(stdout_text=self._events(stream), exit_code=1 if final is None else 0)
            with mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=fake):
                code, body = self._run_cli(self._args("claude"))
            self.assertEqual(code, 0 if final is False else 1)
            self.assertEqual(body["session_id"], "claude-session")
            self.assertEqual(body["final_message_preview"], "working" if final is None else "done")
            if final is not None:
                self.assertEqual(body["usage"], {"output_tokens": 5})
            self.assertTrue(body["artifacts"]["raw_stdout"].endswith(".jsonl"))
            self.assertEqual(body["activity_summary"]["command_count"], 1)
            self.assertEqual(body["activity_summary"]["files_changed"], ["edited.py"])

    def test_real_stream_bytes_progress_heartbeat_and_status_selectors(self):
        # Wait inside the fake worker for its live session to appear before sending final output.
        script = r"""
import json, os, sys, time
from pathlib import Path
status = Path(sys.argv[1])
sid = sys.argv[2]
assert os.environ["DELEGATE_AGENT_DEPTH"] == "1"
assert os.environ["DELEGATE_AGENT_BACKEND"] == "codex"
assert "Inspect" in sys.stdin.read()
sys.stdout.buffer.write((json.dumps(dict(type="thread.started", thread_id=sid)) + "\r\n").encode())
sys.stdout.flush()
sys.stderr.buffer.write(b"\xff" * 180000)
sys.stderr.flush()
for _ in range(300):
    current = json.loads(status.read_text(encoding="utf-8"))
    if current["state"] == "running" and current["session_id"] == sid and current["pid"] == os.getpid():
        assert current["run_id"] == os.environ["DELEGATE_AGENT_CALLER_RUN_ID"]
        break
    time.sleep(.01)
else:
    raise RuntimeError("missing live heartbeat")
sys.stdout.buffer.write(b'{"type":"item.completed","item":{"type":"agent_message","text":"ready"}}')
"""
        def command(**kwargs):
            status = kwargs["final_message_path"].with_name("codex-status.json")
            return [sys.executable, "-X", "utf8", "-c", script, str(status), self.SID], kwargs["spec_text"]

        progress = io.StringIO()
        with mock.patch.object(delegate, "build_command", side_effect=command), contextlib.redirect_stderr(progress):
            code, data = self._run_cli(self._args() + ["--stream-progress", "--timeout", "10"])
        self.assertEqual(code, 0, data)
        self.assertIn("[codex ", progress.getvalue())
        self.assertIn(self.SID, progress.getvalue())
        self.assertEqual(data["final_message_preview"], "ready")
        artifacts = data["artifacts"]
        self.assertEqual(Path(artifacts["raw_stderr"]).read_bytes(), b"\xff" * 180000)
        self.assertIn(b"\r\n", Path(artifacts["raw_stdout"]).read_bytes())
        for flag, value in (("--run-id", data["run_id"]), ("--run-dir", artifacts["scratch_dir"]),
                            ("--status-file", artifacts["status_file"])):
            code, detail = self._run_cli(["status", flag, value])
            self.assertEqual(code, 0)
            self.assertFalse(detail["alive"])
            self.assertEqual(detail["event_count"], 2)
            self.assertEqual(detail["state"], "completed")
        self.assertEqual(self._run_cli(["status", "--running-only"])[1]["runs"], [])

    def test_real_timeout_after_session_keeps_receipt(self):
        event = json.dumps({"type": "thread.started", "thread_id": self.SID})
        script = f"import time; print({event!r}, flush=True); time.sleep(30)"
        with mock.patch.object(delegate, "build_command", return_value=([sys.executable, "-c", script], None)):
            code, data = self._run_cli(self._args() + ["--timeout", "1"])
        self.assertEqual(code, 124)
        self.assertTrue(data["resumable"] and data["process_tree_terminated"])
        self.assertTrue(Path(data["artifacts"]["receipt"]).is_file())
        self.assertEqual(self._run_cli(["status"])[1]["runs"][0]["state"], "timeout")

    def test_registry_limit_activity_and_io_failures(self):
        self.assertTrue(stream_monitor.alive(os.getpid()))
        self.assertFalse(stream_monitor.alive(-1))
        for index in range(32):
            stream_monitor.register(dict(run_id=str(index), artifacts={}, pid=os.getpid(),
                                         state="running" if index == 28 else "completed"))
        self.assertEqual(len(stream_monitor.recent_runs()), 30)
        self.assertEqual(len(self._run_cli(["status"])[1]["runs"]), 10)
        self.assertEqual(self._run_cli(["status", "--running-only", "--limit", "1"])[1]["runs"][0]["run_id"], "28")
        self.assertEqual(self._run_cli(["status", "--run-id", "missing"])[0], 2)
        stream_monitor.registry_path().write_text("[broken", encoding="utf-8")
        self.assertEqual(self._run_cli(["status"])[1]["runs"], [])
        with mock.patch.dict(os.environ, {"DELEGATE_AGENT_STATE_DIR": str(self.spec_file)}), \
             mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=self._mock_streaming(
                 stdout_text='{"type":"turn.completed"}')):
            self.assertEqual(self._run_cli(self._args())[0], 0)

    def test_atomic_status_retries_and_cleans_temp(self):
        target = self.tmp_path / "status.json"
        original = os.replace
        with mock.patch.object(os, "replace", side_effect=[PermissionError(), None]) as replacement:
            stream_monitor.atomic_json(target, {})
            self.assertEqual(replacement.call_count, 2)
        with mock.patch.object(os, "replace", side_effect=PermissionError()), self.assertRaises(PermissionError):
            stream_monitor.atomic_json(target, {})
        self.assertEqual(list(self.tmp_path.glob("*.tmp")), [])
        self.assertIs(os.replace, original)


    def _job(self, **kwargs):
        return dict({"backend": "codex", "cwd": str(self.work_dir), "spec_text": "private task",
                     "binary": sys.executable}, **kwargs)

    def _batch(self, manifest, *flags, allow_test_binary=True):
        # The offline fixture uses sys.executable as an explicit binary override.
        options = ["--allow-manifest-overrides"] if allow_test_binary else []
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(manifest))):
            return self._run_cli(["batch", "--manifest", "-", "--scratch-dir", str(self.tmp_path / "batches"),
                                  *options, *flags])

    def test_batch_plans_mixed_actions_and_zero_side_effects(self):
        receipt = self._receipt()
        jobs = [self._job(backend="antigravity"), {"action": "review", "cwd": str(self.work_dir), "base": "main"},
                {"action": "resume", "receipt": receipt, "spec_text": "go"},
                {"action": "fork", "receipt": receipt, "spec_text": "next", "worktree": True}, self._job(backend="dsh", dsh_goal=True)]
        manifest = {"jobs": jobs, "max_concurrency": 2}
        code, body = self._batch(manifest, "--dry-run")
        self.assertEqual(code, 0, body)
        self.assertTrue(body["dry_run"])
        self.assertEqual(body["max_concurrency"], 2)
        self.assertEqual([j["id"] for j in body["jobs"]], [f"job-{i}" for i in range(1, 6)])
        self.assertNotIn("private task", json.dumps(body))
        path = self.tmp_path / "jobs.json"
        path.write_text(json.dumps(manifest), encoding="utf-8-sig")
        code, body = self._run_cli(["batch", "--manifest", str(path), "--max-concurrency", "5",
                                    "--allow-manifest-overrides", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual(body["max_concurrency"], 5)
        self.assertFalse((self.tmp_path / "batches").exists())
        self.assertFalse(stream_monitor.registry_path().exists())

    def test_batch_all_jobs_validated_before_any_worker(self):
        bad_jobs = [self._job(typo=True), self._job(unsafe_full_access=True), self._job(cwd="."),
                    self._job(backend="claude", image=str(self.spec_file)), self._job(effort="max"),
                    self._job(binary=str(self.tmp_path / "missing")), self._job(spec_text=" "),
                    self._job(allow_nested=True), self._job(confirm_unsafe="false"), self._job(action="batch"),
                    self._job(timeout=True), self._job(mode="other"), self._job(spec_file="-")]
        bad_batches = [[], {}, {"jobs": [self._job()], "max_concurrency": 0}, [1], [self._job(id="X"), self._job(id="x")]]
        for slug in ("../escape", ".", "NUL", "aux.txt", "a/b", "batch-status.json", ""):
            bad_batches.append([self._job(id=slug)])
        with mock.patch.object(delegate, "execute_run") as execute:
            for manifest in bad_batches + [[self._job(), job] for job in bad_jobs]:
                code, data = self._batch(manifest)
                self.assertEqual(code, 2, manifest)
                self.assertFalse(data["ok"])
            with mock.patch.object(delegate, "validate_argv_for_executable", side_effect=[None, delegate.GuardrailError("unsafe")]):
                self.assertEqual(self._batch([self._job(), self._job()])[0], 2)
            with mock.patch.object(dsh_sdk, "discover_default_model_config_detailed", return_value=("test", "test-max", False)):
                self.assertEqual(self._batch([self._job(), self._job(backend="dsh")])[0], 2)
            execute.assert_not_called()
        self.assertFalse((self.tmp_path / "batches").exists())

    def test_batch_overlapping_writers_and_isolation_options(self):
        nested = self.work_dir / "nested"
        nested.mkdir()
        sibling = self.tmp_path / "project-two"
        sibling.mkdir()
        writer = self._job(mode="workspace-write")
        for target in (self.work_dir, nested, self.tmp_path):
            jobs = [writer, self._job(cwd=str(target), unsafe_full_access=True, confirm_unsafe=True)]
            code, result = self._batch(jobs, "--dry-run", "--confirm-unsafe")
            self.assertEqual(code, 2)
            self.assertEqual(result["failure_category"], "concurrent_write_conflict")
            self.assertEqual(self._batch(jobs, "--dry-run", "--confirm-unsafe", "--allow-shared-write-cwd")[0], 0)
        for other in (self._job(), dict(writer, cwd=str(sibling)), dict(writer, worktree=True),
                      self._job(action="review")):
            self.assertEqual(self._batch([writer, other], "--dry-run")[0], 0)

    def test_batch_parallelism_artifacts_and_registry(self):
        barrier = threading.Barrier(2, timeout=5)
        def run(cmd, **kw):
            barrier.wait()
            backend = kw["env"]["DELEGATE_AGENT_BACKEND"]
            self.assertEqual(kw["env"]["DELEGATE_AGENT_DEPTH"], "1")
            return self._mock_streaming(stdout_text=json.dumps({
                "type": "result", "status": "SUCCESS", "result": "ok", "response": "ok", "session_id": backend
            }))(cmd, **kw)
        with mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=run):
            code, body = self._batch([self._job(backend="claude", id="alpha"), self._job(backend="antigravity")],
                                     "--max-concurrency", "2")
        self.assertEqual(code, 0, body)
        self.assertEqual(body["succeeded"], 2)
        self.assertEqual(body["status"], "success")
        self.assertEqual([j["id"] for j in body["jobs"]], ["alpha", "job-2"])
        root = Path(body["artifacts"]["scratch_dir"])
        for job in body["jobs"]:
            self.assertEqual(job["final_message_preview"], "ok")
            for name in ("receipt.json", "status.json", "final.md"):
                self.assertTrue((root / job["id"] / name).is_file())
        _, recent = self._run_cli(["status"])
        self.assertEqual({row["backend"] for row in recent["runs"]}, {"batch", "antigravity", "claude"})
        self.assertEqual(self._run_cli(["status", "--run-dir", str(root)])[1]["status"], "success")

    def test_batch_fail_fast_and_partial_results(self):
        for fail_fast in (True, False):
            calls = []
            def run(cmd, **kwargs):
                calls.append(kwargs["stdin_payload"])
                return self._mock_streaming(stdout_text='{"type":"turn.completed"}',
                                            exit_code=int(len(calls) == 1))(cmd, **kwargs)
            flags = ["--fail-fast"] if fail_fast else []
            with mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=run):
                code, result = self._batch([self._job(), self._job(), self._job()], "--max-concurrency", "1", *flags)
            self.assertEqual(code, 1)
            self.assertEqual(result["status"], "error" if fail_fast else "partial_failure")
            self.assertEqual(result["failed"], 1)
            self.assertEqual(result["skipped"], 2 if fail_fast else 0)
            self.assertEqual(len(calls), 1 if fail_fast else 3)
            self.assertEqual(result["jobs"][-1]["status"], "skipped" if fail_fast else "success")


    def test_batch_fail_fast_finishes_running_sibling(self):
        entered = threading.Barrier(2, timeout=5)
        failed = threading.Event()
        calls = []

        def execute(plan):
            calls.append(plan.spec)
            entered.wait()
            if plan.spec == "fail":
                failed.set()
                return dict(ok=False, status="error"), 1
            self.assertTrue(failed.wait(timeout=5))
            return dict(ok=True, status="success"), 0

        with mock.patch.object(delegate, "execute_run", side_effect=execute):
            code, body = self._batch([self._job(spec_text=s) for s in ("fail", "running", "queued")],
                                     "--max-concurrency", "2", "--fail-fast")
        self.assertEqual(code, 1)
        self.assertCountEqual(calls, ["fail", "running"])
        self.assertEqual([j["status"] for j in body["jobs"]], ["error", "success", "skipped"])

    def test_live_claude_ndjson_and_legacy_pretty_json(self):
        events = [{"type": "system", "subtype": "init", "session_id": "example"},
                  {"type": "assistant", "message": {"content": [{"type": "text", "text": "draft"}]}},
                  {"type": "result", "result": "finished", "is_error": False,
                   "usage": {"input_tokens": 23}, "total_cost_usd": 0.02}]
        for raw in (self._events(events), json.dumps(dict(events[-1], session_id="example"), indent=2)):
            cmd = [sys.executable, "-c", f"print({raw!r})"]
            with mock.patch.object(delegate, "build_command", return_value=(cmd, None)), \
                 contextlib.redirect_stderr(io.StringIO()) as progress:
                code, data = self._run_cli(self._args("claude") + ["--stream-stderr"])
            self.assertEqual(code, 0, data)
            self.assertIn("[claude ", progress.getvalue())
            self.assertEqual(data["session_id"], "example")
            self.assertEqual(data["final_message_preview"], "finished")
            self.assertEqual(data["usage"], {"total_cost_usd": 0.02, "tokens": {"input_tokens": 23}})

    def test_status_live_merge_quiet_worker_and_invalid_selectors(self):
        path = self.tmp_path / "codex-status.json"
        beat = stream_monitor.Heartbeat("abc", "codex", "run", self.work_dir,
                                       {"status_file": str(path), "scratch_dir": str(self.tmp_path)})
        beat.publish("running")
        beat.line(json.dumps({"type": "thread.started", "thread_id": self.SID}))
        beat.line(json.dumps({"type": "item.started", "item": {"type": "command_execution", "command": "test"}}))
        beat.last -= 2
        beat.publish()
        code, data = self._run_cli(["status", "--running-only"])
        self.assertEqual(code, 0)
        self.assertEqual(data["runs"][0]["last_command"], "test")
        self.assertTrue(data["runs"][0]["alive"])
        self.assertEqual(data["runs"][0]["session_id"], self.SID)
        for flags in (["--limit", "0"], ["--run-dir", str(self.work_dir)], ["--status-file", str(self.spec_file)],
                      ["--run-id", "abc", "--status-file", str(path)]):
            self.assertEqual(self._run_cli(["status", *flags])[0], 2)


    def test_continuation_launch_permissions_and_receipt(self):
        fake = self._mock_streaming(stdout_text='{"type":"turn.completed"}')
        for action in ("resume", "fork"):
            path = self._receipt()
            args = self._args(action=action) + ["--receipt", path]
            for mode in ("read-only", "workspace-write"):
                with mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=fake) as proc:
                    code, body = self._run_cli(args + ["--mode", mode])
                self.assertEqual(code, 0, body)
                cmd = proc.call_args.args[0]
                self.assertEqual(cmd[1:9], ["exec", "-C", str(self.work_dir), "-s", mode, "-c",
                                             'approval_policy="never"', action])
                receipt = json.loads(Path(body["artifacts"]["receipt"]).read_text(encoding="utf-8"))
                for record in (body, receipt):
                    self.assertEqual(record["requested_mode"], mode)
                    self.assertEqual(record["backend_permission_mode"], mode)
                    self.assertEqual(record["sandbox_enforcement"], "os_sandbox")
            self._receipt(unsafe_full_access=True, sandbox_enforcement="disabled_unsafe")
            self._dry(args, 2)
            self.assertEqual(self._dry(args + ["--mode", "read-only"])["mode"], "read-only")
            unsafe = self._dry(args + ["--confirm-unsafe"])
            self.assertTrue(unsafe["unsafe_full_access"])
            self.assertIn("--dangerously-bypass-approvals-and-sandbox", unsafe["command"])
            self._receipt(requested_mode="inherited_unverified")
            self.assertEqual(self._dry(args)["mode"], "read-only")

    def test_receipt_consistency_and_legacy(self):
        args = ["resume", "--spec-text", "check", "--receipt"]
        for invalid in (dict(ephemeral=True), dict(resumable=False), dict(unsafe_full_access=True),
                        dict(unsafe_full_access=True, sandbox_enforcement="os_sandbox"),
                        dict(unsafe_full_access=False, sandbox_enforcement="disabled_unsafe"),
                        *(dict(unsafe_full_access=False, backend_permission_mode=v)
                          for v in ("danger-full-access", "bypassPermissions", "dangerously-skip-permissions"))):
            result = self._dry(args + [self._receipt(**invalid), "--confirm-unsafe"], 2)
            self.assertEqual(result["failure_category"], "invalid_receipt")
        self.assertTrue(self._dry(args + [self._receipt()])["receipt_verified"])
        legacy = self._receipt(requested_mode=None, backend_permission_mode="workspace-write")
        self.assertEqual(self._dry(args + [legacy])["mode"], "workspace-write")
        mismatch = self._receipt(requested_mode="read-only", backend_permission_mode="workspace-write")
        self.assertEqual(self._dry(args + [mismatch], 2)["failure_category"], "invalid_receipt")

    def test_refuse_invalid_output_and_session_ids(self):
        for stdout in ("not json", "{}", '{"bad":', '{"type":null}'):
            for trusted in (None, "complete"):
                fake = self._mock_streaming(stdout_text=stdout, final_file_text=trusted)
                with mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=fake):
                    code, data = self._run_cli(self._args())
                self.assertEqual(code, 0 if trusted else 1, data)
                self.assertEqual(data["final_message_preview"], trusted or "")
        for backend, event in (("codex", {"type": "thread.started", "thread_id": "invalid"}),
                               ("claude", {"type": "result", "session_id": "--last", "result": "done"})):
            fake = self._mock_streaming(stdout_text=json.dumps(event))
            with mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=fake):
                _, body = self._run_cli(self._args(backend))
            self.assertFalse(body["resumable"])
            self.assertIsNone(body["session_id"])

    def test_interruption_survives_receipt_failure(self):
        real_write = stream_monitor.atomic_json

        def write(path, data):
            if path.name.endswith("receipt.json"):
                raise OSError("no space")
            real_write(path, data)

        for timeout in (True, False):
            fake = self._mock_streaming(stdout_text=json.dumps({"type": "thread.started", "thread_id": self.SID}),
                                        exit_code=None, timed_out=timeout, cancelled=not timeout)
            with mock.patch.object(stream_monitor, "atomic_json", side_effect=write), \
                 mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=fake):
                code, data = self._run_cli(self._args())
            self.assertEqual(code, 124 if timeout else 130)
            self.assertEqual(data["failure_category"], "timeout" if timeout else "cancelled")
            self.assertIn("no space", data["receipt_error"])

    def test_timeout_bound_and_cleanup_before_wait(self):
        with mock.patch.object(subprocess, "Popen") as popen:
            for val in ("9" * 351, str(365 * 86400 + 1), "-1"):
                self.assertEqual(self._run_cli(self._args() + ["--timeout", val])[0], 2)
            popen.assert_not_called()
        proc = mock.Mock(stdout=io.BytesIO(), stderr=io.BytesIO())
        monitor = mock.Mock()
        monitor.publish.side_effect = OSError("cannot publish")
        stop = mock.Mock()
        with self.assertRaises(OSError):
            stream_monitor.pump(proc, io.BytesIO(), io.BytesIO(), 1, stop, monitor)
        stop.assert_called_once_with(proc)
        self.assertTrue(proc.stdout.closed and proc.stderr.closed)

    def test_fallback_chain_confirmation_and_receipt(self):
        args = self._args("claude") + ["--fallback-model"]
        for value in ("a,,b", ",a", "a, ", "a, --help", "a, b-max, c"):
            self._dry(args + [value], 2)
        fake = self._mock_streaming(stdout_text='{"type":"result","session_id":"example","result":"ok"}')
        with mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=fake):
            code, body = self._run_cli(args + ["a, b-max, c", "--confirm-high-tier"])
        self.assertEqual(code, 0)
        receipt = json.loads(Path(body["artifacts"]["receipt"]).read_text(encoding="utf-8"))
        self.assertEqual(receipt["fallback_model"], "a,b-max,c")
        self.assertTrue(receipt["high_cost_tier"])
        self._dry(["resume", "--receipt", body["artifacts"]["receipt"], "--spec-text", "next"], 2)

    def test_schema_requires_structured_result_and_redacts_preview_and_shim(self):
        path = self.tmp_path / "schema.json"
        path.write_text('{"description":"example&marker"}', encoding="utf-8")
        args = self._args("claude") + ["--output-schema", str(path)]
        self.assertNotIn("marker", json.dumps(self._dry(args)))
        cmd = delegate.prepare_run(delegate.build_parser().parse_args(args)).cmd
        with self.assertRaises(delegate.GuardrailError) as error:
            delegate.validate_argv_for_executable("claude.cmd", cmd, backend="claude", spec_text="", is_windows=True)
        self.assertNotIn("marker", str(error.exception))
        for fields in ({}, {"structured_output": None}, {"structured_output": {}}, {"structured_output": [1]}):
            event = dict(type="result", result="prose", **fields)
            fake = self._mock_streaming(stdout_text=json.dumps(event))
            with mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=fake):
                code, data = self._run_cli(args)
            if fields.get("structured_output") is None:
                self.assertEqual(code, 1)
                self.assertTrue(data["protocol_error"])
                self.assertFalse(data["final_message_preview"])
            else:
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(data["final_message_preview"]), fields["structured_output"])

    def test_batch_privilege_gates(self):
        for key in ("binary", "approval_hook", "dsh_patch"):
            job = dict(backend="dsh", cwd=str(self.work_dir), spec_text="check")
            job[key] = str(Path(__file__).resolve()) if key != "binary" else sys.executable
            code, body = self._batch([job], "--dry-run", allow_test_binary=False)
            self.assertEqual(code, 2)
            self.assertIn("--allow-manifest-overrides", body["error"])
            self.assertEqual(self._batch([job], "--dry-run")[0], 0)
        for job, flag in ((self._job(unsafe_full_access=True), "--confirm-unsafe"),
                          (self._job(effort="max"), "--confirm-high-tier"),
                          (self._job(backend="claude", fallback_model="a,b-max"), "--confirm-high-tier")):
            job[flag[2:].replace("-", "_")] = True
            self.assertEqual(self._batch([job], "--dry-run")[0], 2)
            self.assertEqual(self._batch([job], "--dry-run", flag)[0], 0)
        path = self._receipt(unsafe_full_access=True, sandbox_enforcement="disabled_unsafe", high_cost_tier=True)
        job = self._job(action="resume", receipt=path, confirm_unsafe=True, confirm_high_tier=True)
        for flag in ("--confirm-unsafe", "--confirm-high-tier"):
            self.assertEqual(self._batch([job], "--dry-run", flag)[0], 2)
        self.assertEqual(self._batch([job], "--dry-run", "--confirm-unsafe", "--confirm-high-tier")[0], 0)
        with mock.patch.object(dsh_sdk, "discover_default_model_config_detailed", return_value=("test", "a-max", False)):
            self.assertEqual(self._batch([self._job(backend="dsh", confirm_high_tier=True)])[0], 2)

    def test_batch_additional_write_conflicts(self):
        writer = self._job(mode="workspace-write")
        isolated = dict(writer, worktree=True, add_dir=str(self.work_dir))
        named = dict(writer, backend="claude", worktree="topic")
        for pair in ([writer, self._job(action="review", unsafe_full_access=True)],
                     [writer, isolated], [isolated, dict(isolated, add_dir=[str(self.tmp_path)])], [named, named]):
            code, data = self._batch(pair, "--confirm-unsafe", "--dry-run")
            self.assertEqual(code, 2)
            self.assertEqual(data["failure_category"], "concurrent_write_conflict")
            self.assertEqual(self._batch(pair, "--confirm-unsafe", "--dry-run", "--allow-shared-write-cwd")[0], 0)
        self.assertEqual(self._batch([named, dict(named, worktree="other")], "--dry-run")[0], 0)

    def test_batch_resume_uses_launch_mode(self):
        writer = self._job(mode="workspace-write")
        resume = self._job(action="resume", session_id=self.SID)
        prior = dict(resume, receipt=self._receipt())
        for safe in (resume, dict(resume, mode="read-only"), dict(prior, mode="read-only")):
            self.assertEqual(self._batch([writer, safe], "--dry-run")[0], 0)
        for writable in (prior, dict(resume, mode="workspace-write"), dict(resume, unsafe_full_access=True)):
            code, data = self._batch([writer, writable], "--confirm-unsafe", "--dry-run")
            self.assertEqual(code, 2)
            self.assertEqual(data["failure_category"], "concurrent_write_conflict")

    def test_batch_interrupt_during_preflight(self):
        with mock.patch.object(delegate, "prepare_batch", side_effect=KeyboardInterrupt):
            code, data = self._batch([self._job()])
        self.assertEqual(code, 130)
        self.assertEqual(data["failure_category"], "cancelled")

    def test_batch_interrupt_terminates_active_and_skips_waiting(self):
        self._interrupt_batch("codex")

    def test_batch_interrupt_cancels_sdk(self):
        self._interrupt_batch("dsh")

    def _interrupt_batch(self, backend):
        registered = threading.Event()
        real_add = stream_monitor.Cancellation.add
        procs = []

        def register(token, proc):
            real_add(token, proc)
            procs.append(proc)
            registered.set()

        def interrupt(*args, **kwargs):
            self.assertTrue(registered.wait(5))
            raise KeyboardInterrupt

        job = self._job(backend=backend)
        if backend == "dsh":
            job.update(dsh_provider="test", model="test")
        cmd = [sys.executable, "-B", "-c", "import time; time.sleep(20)"]
        with mock.patch.object(stream_monitor.Cancellation, "add", register), \
             mock.patch.object(delegate, "build_command", return_value=(cmd, None)), \
             mock.patch.object(delegate, "wait", side_effect=interrupt):
            code, data = self._batch([job, self._job()], "--max-concurrency", "1")
        self.assertEqual(code, 130)
        self.assertEqual(len(procs), 1)
        self.assertIsNotNone(procs[0].poll())
        self.assertEqual([job["status"] for job in data["jobs"]], ["cancelled", "skipped"])
        status = json.loads(Path(data["artifacts"]["status_file"]).read_text(encoding="utf-8"))
        self.assertEqual(status["state"], "cancelled")
        self.assertEqual((data["failed"], data["skipped"]), (1, 1))
        child_path = Path(data["jobs"][0]["artifacts"]["status_file"])
        self.assertEqual(json.loads(child_path.read_text(encoding="utf-8"))["state"], "cancelled")

    def test_cancel_spawn_race_and_approval_hook_tracking(self):
        stop = mock.Mock()
        token = stream_monitor.Cancellation(stop)
        worker, hook, late = mock.Mock(), mock.Mock(), mock.Mock()
        token.add(worker)

        def communicate(**kwargs):
            token.cancel()
            return '{"outcome":"rejected"}', ""

        hook.communicate.side_effect = communicate
        hook.returncode = 0
        hook.poll.return_value = 0
        with mock.patch.object(subprocess, "Popen", return_value=hook):
            dsh_sdk.run_approval_hook(Path("hook.py"), {}, cwd=self.work_dir,
                                      cancellation=token, terminate_tree_fn=stop)
        token.discard(worker)
        token.add(late)
        self.assertCountEqual([call.args[0] for call in stop.call_args_list], [worker, hook, late])
        self.assertFalse(token.active)

    def test_oversize_records_raw_capture_and_recovery(self):
        oversized = b'{"type":"ignored","text":"' + b"x" * stream_monitor.MAX_PARSE_LINE_BYTES + b'"}\n'
        valid = json.dumps({"type": "thread.started", "thread_id": self.SID}).encode()
        raw = oversized + valid
        beat = stream_monitor.Heartbeat("id", "codex", "run", self.work_dir,
                                        {"status_file": str(self.tmp_path / "status.json")})
        out = io.BytesIO()
        pipe = mock.MagicMock(spec=["read", "__enter__", "__exit__"])
        pipe.read.side_effect = io.BytesIO(raw).read
        proc = mock.Mock(stdout=pipe, stderr=io.BytesIO(), returncode=0, pid=os.getpid())
        proc.poll.return_value = 0
        stream_monitor.pump(proc, out, io.BytesIO(), 1, mock.Mock(), beat)
        self.assertEqual(out.getvalue(), raw)
        self.assertEqual(beat.activity.fields["event_count"], 1)
        fake = self._mock_streaming(stdout_text=raw.decode(), stderr_text="x" * len(raw) + "denied", exit_code=1)
        plan = delegate.prepare_run(delegate.build_parser().parse_args(self._args()))
        Path(plan.artifacts["scratch_dir"]).mkdir(parents=True)
        with mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=fake):
            result = delegate.run_stream(plan, beat)
        self.assertEqual(result["session_id"], self.SID)
        self.assertEqual(beat.activity.fields["event_count"], 1)
        self.assertLessEqual(len(result["stderr_text"]), stream_monitor.MAX_PARSE_LINE_BYTES)
        self.assertTrue(result["stderr_text"].endswith("denied"))

    def test_late_pipe_and_frozen_heartbeat(self):
        release, closed = threading.Event(), threading.Event()

        class BlockingPipe(io.BytesIO):
            def close(self):
                super().close()
                closed.set()

            def read1(self, size):
                release.wait(5)
                return self.read(size)

        path = self.tmp_path / "status.json"
        beat = stream_monitor.Heartbeat("id", "codex", "run", self.work_dir, {"status_file": str(path)})
        proc = mock.Mock(stdout=BlockingPipe(b'{"type":"turn.started"}'), stderr=io.BytesIO(),
                         returncode=0, pid=os.getpid())
        proc.poll.return_value = 0
        target = mock.Mock()
        with mock.patch.object(stream_monitor, "READER_JOIN_SECONDS", 0.05):
            stream_monitor.pump(proc, target, io.BytesIO(), 1, mock.Mock(), beat)
        self.assertIn("capture_warning", beat.data)
        beat.publish("completed")
        release.set()
        self.assertTrue(closed.wait(3))
        target.write.assert_not_called()
        beat.line('{"type":"thread.started","thread_id":"late"}')
        beat.publish("running")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["state"], "completed")
        self.assertEqual(beat.activity.fields["event_count"], 0)

    def test_quiet_progress_and_cwd_filter(self):
        path = self.tmp_path / "status.json"
        progress = io.StringIO()
        with mock.patch.object(stream_monitor.time, "monotonic", return_value=100) as clock, \
             contextlib.redirect_stderr(progress):
            beat = stream_monitor.Heartbeat("id", "codex", "run", self.work_dir, {"status_file": str(path)}, True)
            beat.publish("running")
            for now in range(101, 130):
                clock.return_value = now
                beat.publish()
            self.assertEqual(len(progress.getvalue().splitlines()), 2)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["elapsed_sec"], 29)
            clock.return_value = 130
            beat.publish()
            beat.line(json.dumps({"type": "thread.started", "thread_id": self.SID}))
            beat.line('{"type":"turn.started"}')
            clock.return_value = 131
            beat.publish()
            self.assertEqual(len(progress.getvalue().splitlines()), 5)
        stream_monitor.Heartbeat("other", "claude", "run", self.tmp_path,
                                 {"status_file": str(self.tmp_path / "other.json")})
        cwd = str(self.work_dir / ".." / self.work_dir.name)
        query = ["status", "--running-only", "--limit", "1", "--cwd", cwd.swapcase() if os.name == "nt" else cwd]
        self.assertEqual(self._run_cli(query)[1]["runs"][0]["run_id"], "id")

    def test_corrupt_status_and_registry(self):
        path = stream_monitor.registry_path()
        path.parent.mkdir(parents=True)
        deep = "[" * 5000 + "]" * 5000
        for raw in (deep, '{"run_id":true}', '{"run_id":"  "}'):
            path.write_text(raw, encoding="utf-8")
            self.assertEqual(self._run_cli(["status", "--status-file", str(path)])[0], 2)
            self.assertEqual(stream_monitor.recent_runs(), [])
        path.write_text(deep, encoding="utf-8")
        stream_monitor.register(dict(run_id="ok", artifacts={}))
        self.assertEqual(stream_monitor.recent_runs()[0]["run_id"], "ok")

    def test_summary_reports_model_and_effort(self):
        dry = self._dry(self._args("codex") + ["--model", "gpt-5.4", "--effort", "medium"])
        self.assertEqual(dry["model"], "gpt-5.4")
        self.assertEqual(dry["effort"], "medium")
        default_dry = self._dry(self._args("codex"))
        self.assertIsNone(default_dry["model"])
        self.assertIsNone(default_dry["effort"])
        fake = self._mock_streaming(
            stdout_text=json.dumps({"type": "thread.started", "thread_id": self.SID}),
            final_file_text="done",
        )
        with mock.patch.object(delegate, "_run_subprocess_streaming", side_effect=fake):
            code, run_body = self._run_cli(self._args("codex") + ["--model", "gpt-5.4", "--effort", "high"])
            self.assertEqual(code, 0)
            self.assertEqual(run_body["model"], "gpt-5.4")
            self.assertEqual(run_body["effort"], "high")
            r_code, resume_body = self._run_cli([
                "resume", "--receipt", run_body["artifacts"]["receipt"], "--spec-text", "next",
                "--scratch-dir", str(self.tmp_path), "--binary", sys.executable,
            ])
            self.assertEqual(r_code, 0)
            self.assertEqual(resume_body["model"], "gpt-5.4")
            self.assertEqual(resume_body["effort"], "high")
            b_code, batch_body = self._batch([
                self._job(id="explicit", model="gpt-5.4", effort="low"),
                self._job(id="defaults"),
            ])
            self.assertEqual(b_code, 0)
            by_id = {job["id"]: job for job in batch_body["jobs"]}
            self.assertEqual((by_id["explicit"]["model"], by_id["explicit"]["effort"]), ("gpt-5.4", "low"))
            self.assertEqual((by_id["defaults"]["model"], by_id["defaults"]["effort"]), (None, None))


if __name__ == "__main__":
    unittest.main()
