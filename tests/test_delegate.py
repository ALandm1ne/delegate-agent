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
import dsh_sdk  # noqa: E402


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
            "import json, sys\n"
            "req = json.loads(sys.stdin.read())\n"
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


if __name__ == "__main__":
    unittest.main()
