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
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import delegate  # noqa: E402


class DelegateRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="delegate-test-")
        self.tmp_path = Path(self._tmp.name)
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
        def fake_streaming(cmd, *, cwd, stdin_payload, raw_stdout_path, raw_stderr_path, timeout):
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

        # Valid Codex UUID places options before positional SESSION_ID and reports inherited_unverified
        valid_uuid = "12345678-1234-1234-1234-123456789abc"
        code, data = self._run_cli([
            "resume", "--backend", "codex", "--cwd", str(self.work_dir),
            "--session-id", valid_uuid, "--model", "gpt-test",
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(data["mode"], "inherited_unverified")
        self.assertEqual(data["sandbox_enforcement"], "inherited_unverified")
        self.assertEqual(data["command"][-2:], [valid_uuid, "-"])

        # Claude & Antigravity block flag-like session IDs
        for backend in ("claude", "antigravity"):
            code, data = self._run_cli([
                "resume", "--backend", backend, "--cwd", str(self.work_dir),
                "--session-id=--continue", "--spec-file", str(self.spec_file), "--dry-run",
            ])
            self.assertEqual(code, 2)
            self.assertEqual(data["failure_category"], "guardrail_blocked")

    def test_codex_resume_blocks_sandbox_mutation(self) -> None:
        code, data = self._run_cli([
            "resume", "--backend", "codex", "--cwd", str(self.work_dir),
            "--session-id", "12345678-1234-1234-1234-123456789abc",
            "--mode", "workspace-write", "--spec-file", str(self.spec_file), "--dry-run",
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
        self.assertEqual(set(data["backends"].keys()), {"codex", "claude", "antigravity"})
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


if __name__ == "__main__":
    unittest.main()
