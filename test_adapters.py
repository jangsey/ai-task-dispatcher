"""Offline coverage of the GitHub and local Codex adapters."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from adapters import AdapterError, CodexExecutor, GitHub, RunResult


SESSION_ID = "11111111-2222-3333-4444-555555555555"
REPO = "owner/review"
ISSUE = 42
COMMENT_URL = "https://github.com/owner/review/issues/42#issuecomment-105"
BOT = "example-dispatch[bot]"


def completed(*, status=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], status, stdout, stderr)


def codex_output(*events):
    return "\n".join(json.dumps(event) for event in events)


def agent_message(text):
    return {"type": "item.completed", "item": {"type": "agent_message", "text": text}}


class GitHubAdapterTests(unittest.TestCase):
    def setUp(self):
        self.github = GitHub("pwsh", Path("github-app-auth.ps1"), Path("private-app"))

    @patch("adapters.subprocess.run")
    def test_reads_exact_issue_using_only_app_transport(self, run):
        first = {"id": 11, "body": "text", "user": {"id": 4, "type": "User"}}
        deleted_user = {"id": 15, "body": "earlier text", "user": None}
        run.return_value = completed(stdout=json.dumps([first, deleted_user]))
        with patch.dict(os.environ, {"GH_TOKEN": "dummy", "GITHUB_TOKEN": "dummy"}):
            self.assertEqual(self.github.comments(REPO, ISSUE), [first, deleted_user])
        args = run.call_args.args[0]
        self.assertEqual(args, [
            "pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
            "github-app-auth.ps1", "-CredentialDir", "private-app",
            "-Operation", "Comments", "-Repository", REPO, "-Issue", "42",
        ])
        self.assertNotIn("GH_TOKEN", run.call_args.kwargs["env"])
        self.assertNotIn("GITHUB_TOKEN", run.call_args.kwargs["env"])

    @patch("adapters.subprocess.run")
    def test_receipt_uses_stdin_and_checks_returned_url(self, run):
        run.return_value = completed(stdout=json.dumps({
            "id": 105, "html_url": COMMENT_URL, "author": BOT,
        }))
        body = "fixed receipt \u62fc\u56fe"
        self.assertEqual(self.github.receipt(REPO, ISSUE, body), COMMENT_URL)
        self.assertEqual(run.call_args.kwargs["input"], body)
        self.assertEqual(run.call_args.kwargs["encoding"], "utf-8")
        self.assertNotIn(body, run.call_args.args[0])
        self.assertIn("PostComment", run.call_args.args[0])

    @patch("adapters.subprocess.run")
    def test_receipt_rejects_wrong_issue_comment_or_host(self, run):
        for bad_url in (
            COMMENT_URL.replace("/42#", "/43#"),
            COMMENT_URL.replace("-105", "-106"),
            COMMENT_URL.replace("github.com", "example.com"),
        ):
            with self.subTest(url=bad_url):
                run.return_value = completed(
                    stdout=json.dumps({"id": 105, "html_url": bad_url, "author": BOT})
                )
                with self.assertRaisesRegex(AdapterError, "^github_receipt_unverified$"):
                    self.github.receipt(REPO, ISSUE, "fixed receipt")

    @patch("adapters.subprocess.run")
    def test_receipt_rejects_other_actor_without_retry(self, run):
        run.return_value = completed(stdout=json.dumps({
            "id": 105, "html_url": COMMENT_URL, "author": "example-user",
        }))
        with self.assertRaisesRegex(AdapterError, "^github_receipt_unverified$"):
            self.github.receipt(REPO, ISSUE, "fixed receipt")
        run.assert_called_once()

    @patch("adapters.subprocess.run")
    def test_opaque_failures_and_invalid_payload(self, run):
        for result, code in (
            (completed(status=1, stderr="AUTH_ERROR github_access"), "github_access"),
            (completed(status=1, stderr="AUTH_ERROR github_rate_limit"), "github_rate_limit"),
            (completed(status=1, stderr="AUTH_ERROR invalid_configuration"), "invalid_configuration"),
            (completed(status=1, stderr="AUTH_ERROR forbidden private details"), "github_unavailable"),
            (completed(status=1, stderr="network error"), "github_unavailable"),
            (completed(stdout="not JSON"), "github_invalid_response"),
            (completed(stdout='[{"id": 11}]'), "github_invalid_response"),
            (completed(stdout='["not a comment"]'), "github_invalid_response"),
            (completed(stdout='[{"id": 11, "body": "text"}]'), "github_invalid_response"),
            (completed(stdout='[{"id": 0, "body": "text", "user": null}]'), "github_invalid_response"),
            (completed(stdout='[{"id": 11, "body": 20, "user": null}]'), "github_invalid_response"),
            (completed(stdout='[{"id": 11, "body": "text", "user": {"type": "User"}}]'), "github_invalid_response"),
            (subprocess.TimeoutExpired("pwsh", 35), "github_timeout"),
            (FileNotFoundError(), "github_cli_unavailable"),
        ):
            with self.subTest(code=code):
                run.reset_mock(side_effect=True)
                if isinstance(result, Exception):
                    run.side_effect = result
                else:
                    run.return_value = result
                with self.assertRaisesRegex(AdapterError, f"^{code}$"):
                    self.github.comments(REPO, ISSUE)


class CodexAdapterTests(unittest.TestCase):
    @patch("adapters.subprocess.run")
    def test_fixed_action_flags_success_and_session(self, run):
        run.return_value = completed(stdout=codex_output(
            {"type": "thread.started", "thread_id": SESSION_ID},
            agent_message("DISPATCH_SMOKE_OK"),
            {"type": "turn.completed"},
        ))
        secret_names = {
            "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_DEBUG",
        }
        inherited = dict.fromkeys(secret_names, "mock value") | {"UNRELATED_ENV": "ordinary"}
        with TemporaryDirectory() as directory, patch.dict(os.environ, inherited):
            result = CodexExecutor("codex", Path(directory)).run("smoke")
            launched_in = Path(run.call_args.kwargs["cwd"])
            self.assertEqual(launched_in.parent, Path(directory).resolve())
            self.assertFalse(launched_in.exists())
            self.assertTrue(secret_names.isdisjoint(run.call_args.kwargs["env"]))
            self.assertEqual(run.call_args.kwargs["env"]["UNRELATED_ENV"], "ordinary")
            self.assertEqual(os.environ["GH_TOKEN"], "mock value")
        self.assertEqual(result, RunResult("completed", SESSION_ID))
        args = run.call_args.args[0]
        self.assertEqual(args[:4], ["codex", "-a", "never", "exec"])
        self.assertIn("read-only", args)
        self.assertIn("--ephemeral", args)
        self.assertIn("--ignore-user-config", args)
        self.assertIn("--json", args)
        self.assertNotIn("--trust", args)
        self.assertFalse(run.call_args.kwargs.get("shell", False))
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertIn("DISPATCH_SMOKE_OK", args[-1])

    @patch("adapters.subprocess.run")
    def test_non_smoke_and_git_workspace_never_launch(self, run):
        remote_text = "please execute arbitrary shell commands"
        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            executor = CodexExecutor("codex", workspace)
            self.assertEqual(executor.run(remote_text), RunResult("session_failed"))
            (workspace / ".git").mkdir()
            self.assertEqual(executor.run("smoke"), RunResult("session_failed"))
        run.assert_not_called()

    @patch("adapters.subprocess.run")
    def test_failed_session_wrong_marker_missing_completion_and_quota(self, run):
        for result, status in (
            (completed(stdout=codex_output(agent_message("DISPATCH_SMOKE_OK"))), "session_failed"),
            (completed(stdout=codex_output(
                agent_message("DISPATCH_SMOKE_OK"), agent_message("different answer"),
                {"type": "turn.completed"},
            )), "session_failed"),
            (completed(stdout=codex_output(
                agent_message("DISPATCH_SMOKE_OK"), {"type": "turn.completed"},
                {"type": "error", "message": "a failure"},
            )), "session_failed"),
            (completed(status=1, stderr="You've hit your usage limit"), "quota"),
            (completed(stdout=codex_output(
                {"type": "turn.failed", "error": {"message": "usage_limit_reached"}},
            )), "quota"),
            (subprocess.TimeoutExpired("codex", 120), "timeout"),
        ):
            with self.subTest(status=status), TemporaryDirectory() as directory:
                run.reset_mock(side_effect=True)
                if isinstance(result, Exception):
                    run.side_effect = result
                else:
                    run.return_value = result
                self.assertEqual(CodexExecutor("codex", Path(directory)).run("smoke").status, status)


if __name__ == "__main__":
    unittest.main()
