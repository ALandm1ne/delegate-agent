"""Unit tests for scripts/delegate.py (no live model calls or network access)."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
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
        self.spec_file.write_text("# Objective\nCheck `$HOME` and `echo \"hi\"`.\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, argv: list[str]) -> tuple[int, dict]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = delegate.main(argv)
        return code, json.loads(buf.getvalue())

    def test_rejects_filesystem_root_and_home(self) -> None:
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

    def test_high_cost_tier_gate(self) -> None:
        code, data = self._run_cli([
            "run", "--backend", "codex", "--cwd", str(self.work_dir),
            "--effort", "ultra", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 2)
        self.assertEqual(data["failure_category"], "guardrail_blocked")

        code_slug, data_slug = self._run_cli([
            "run", "--backend", "antigravity", "--cwd", str(self.work_dir),
            "--model", "example-model-xhigh", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code_slug, 2)
        self.assertEqual(data_slug["failure_category"], "guardrail_blocked")

        code_ok, data_ok = self._run_cli([
            "run", "--backend", "codex", "--cwd", str(self.work_dir),
            "--effort", "ultra", "--confirm-high-tier", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code_ok, 0)
        self.assertTrue(data_ok["ok"])
        self.assertIn('model_reasoning_effort="ultra"', data_ok["command"])

    def test_unsafe_full_access_gate(self) -> None:
        code, data = self._run_cli([
            "run", "--backend", "claude", "--cwd", str(self.work_dir),
            "--unsafe-full-access", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 2)
        self.assertEqual(data["failure_category"], "guardrail_blocked")

        code_ok, data_ok = self._run_cli([
            "run", "--backend", "claude", "--cwd", str(self.work_dir),
            "--unsafe-full-access", "--confirm-unsafe", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code_ok, 0)
        self.assertIn("bypassPermissions", data_ok["command"])

    def test_codex_resume_blocks_sandbox_mutation(self) -> None:
        code, data = self._run_cli([
            "resume", "--backend", "codex", "--cwd", str(self.work_dir),
            "--session-id", "12345678-1234-1234-1234-123456789abc",
            "--mode", "workspace-write", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 2)
        self.assertEqual(data["failure_category"], "guardrail_blocked")

    def test_antigravity_rejects_worktree(self) -> None:
        code, data = self._run_cli([
            "run", "--backend", "antigravity", "--cwd", str(self.work_dir),
            "--worktree", "feat-x", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 2)
        self.assertEqual(data["failure_category"], "guardrail_blocked")

    def test_dry_run_commands_for_all_three_backends(self) -> None:
        # Codex read-only default
        code, codex_data = self._run_cli([
            "run", "--backend", "codex", "--cwd", str(self.work_dir),
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(codex_data["command"][1:6], ["exec", "-C", str(self.work_dir.resolve()), "-s", "read-only"])
        self.assertTrue(codex_data["uses_stdin"])
        self.assertEqual(codex_data["command"][-1], "-")

        # Claude workspace-write + worktree + disallowed-tools
        code, claude_data = self._run_cli([
            "run", "--backend", "claude", "--cwd", str(self.work_dir),
            "--mode", "workspace-write", "--worktree", "wt-1",
            "--disallowed-tools", "Bash(git push *)",
            "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 0)
        self.assertIn("acceptEdits", claude_data["command"])
        self.assertIn("--permission-prompts", claude_data["command"])
        self.assertIn("-w", claude_data["command"])
        self.assertIn("wt-1", claude_data["command"])
        self.assertTrue(claude_data["uses_stdin"])

        # Antigravity masks prompt in dry-run preview
        code, agy_data = self._run_cli([
            "run", "--backend", "antigravity", "--cwd", str(self.work_dir),
            "--mode", "workspace-write", "--spec-file", str(self.spec_file), "--dry-run",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(agy_data["command"][1:3], ["-p", "<SPEC_TEXT>"])
        self.assertIn("--sandbox", agy_data["command"])
        self.assertIn("--disable-slash-commands", agy_data["command"])
        self.assertFalse(agy_data["uses_stdin"])

    def test_mocked_codex_run_parses_session_and_last_message(self) -> None:
        scratch = self.tmp_path / "scratch-codex"

        def fake_run(cmd, **kwargs):
            out_idx = cmd.index("-o") + 1
            Path(cmd[out_idx]).write_text("Implemented fix and ran pytest.", encoding="utf-8")
            return mock.Mock(
                returncode=0,
                stdout="",
                stderr="session id: 11111111-2222-3333-4444-555555555555\n",
            )

        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/codex"), \
             mock.patch.object(delegate.subprocess, "run", side_effect=fake_run):
            code, data = self._run_cli([
                "run", "--backend", "codex", "--cwd", str(self.work_dir),
                "--mode", "workspace-write", "--scratch-dir", str(scratch),
                "--spec-file", str(self.spec_file),
            ])

        self.assertEqual(code, 0)
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["session_id"], "11111111-2222-3333-4444-555555555555")
        self.assertEqual(data["final_message_preview"], "Implemented fix and ran pytest.")

    def test_mocked_claude_run_parses_json_and_error(self) -> None:
        scratch = self.tmp_path / "scratch-claude"
        payload = json.dumps({
            "session_id": "claude-sess-42",
            "result": "Reviewed module; 0 critical issues.",
            "is_error": False,
            "total_cost_usd": 0.04,
        })
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/claude"), \
             mock.patch.object(delegate.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=payload, stderr="")):
            code, data = self._run_cli([
                "run", "--backend", "claude", "--cwd", str(self.work_dir),
                "--scratch-dir", str(scratch), "--spec-file", str(self.spec_file),
            ])

        self.assertEqual(code, 0)
        self.assertEqual(data["session_id"], "claude-sess-42")
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["usage"]["total_cost_usd"], 0.04)

    def test_mocked_antigravity_detects_soft_denied_warning(self) -> None:
        scratch = self.tmp_path / "scratch-agy"
        payload = json.dumps({
            "conversation_id": "agy-conv-99",
            "status": "SUCCESS",
            "response": "Drafted patch.",
        })
        stderr = "WARN: Tool shell_exec was soft-denied because approval required in headless mode.\n"
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/agy"), \
             mock.patch.object(delegate.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=payload, stderr=stderr)):
            code, data = self._run_cli([
                "run", "--backend", "antigravity", "--cwd", str(self.work_dir),
                "--scratch-dir", str(scratch), "--spec-file", str(self.spec_file),
            ])

        self.assertEqual(code, 0)
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "completed_with_warnings")
        self.assertEqual(data["session_id"], "agy-conv-99")
        self.assertEqual(len(data["soft_denied_warnings"]), 1)

    def test_mocked_auth_failure_classification(self) -> None:
        scratch = self.tmp_path / "scratch-auth"
        with mock.patch.object(delegate, "resolve_binary", return_value="/usr/bin/codex"), \
             mock.patch.object(
                 delegate.subprocess,
                 "run",
                 return_value=mock.Mock(returncode=1, stdout="", stderr="Error: connection refused at 127.0.0.1"),
             ):
            code, data = self._run_cli([
                "run", "--backend", "codex", "--cwd", str(self.work_dir),
                "--scratch-dir", str(scratch), "--spec-file", str(self.spec_file),
            ])

        self.assertEqual(code, 1)
        self.assertFalse(data["ok"])
        self.assertEqual(data["failure_category"], "auth_or_proxy")

    def test_doctor_outputs_expected_structure(self) -> None:
        with mock.patch.object(delegate.shutil, "which", return_value=None):
            code, data = self._run_cli(["doctor"])
        self.assertEqual(code, 0)
        self.assertTrue(data["ok"])
        self.assertEqual(set(data["backends"].keys()), {"codex", "claude", "antigravity"})
        self.assertIn("local_overrides", data)


if __name__ == "__main__":
    unittest.main()
