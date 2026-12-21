"""Tests for the V0.4 authorization and publication boundary."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import StringIO
from contextlib import redirect_stdout
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from adapters import AdapterError, RunResult
import auto_docs
import development
from dispatcher import Config, State, parse
from intake import cycle
from test_dispatcher import MemoryReader
from test_review import WATCH, SESSION, review_comment


DOC = "# Project onboarding\n\n- Confirm the project scope and approved files before starting work.\n"
PATH = "docs/welcome.md"
KEY = (*WATCH.key, "review-one")


def docs_comment(*, path=PATH, **kwargs):
    source = review_comment(action="docs", **kwargs)
    lines = source["body"].splitlines()
    data = json.loads(lines[2])
    data["path"] = path
    lines[2] = json.dumps(data)
    source["body"] = "\n".join(lines)
    return source


class DocsTests(unittest.TestCase):
    def setUp(self):
        if not shutil.which("git"):
            self.skipTest("Git is required")
        environment = patch.dict(os.environ, {"GIT_CONFIG_COUNT": "0"})
        environment.start()
        self.addCleanup(environment.stop)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        root = self.directory / "source"
        root.mkdir()
        development.git(root, "init", "--initial-branch=main")
        (root / "AGENTS.md").write_text("# Scope\n\nConfirm approvals.\n", encoding="utf-8")
        development.git(root, "add", "AGENTS.md")
        development.git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-m", "fixture")
        development.git(root, "remote", "add", "origin", "https://github.com/owner/workspace.git")
        self.watch = replace(WATCH, root=root, snapshot=(Path("AGENTS.md"),))
        self.base = development.git(root, "rev-parse", "HEAD").strip()
        self.state = State(self.directory / "inbox.sqlite3")
        self.addCleanup(self.state.close)
        self.state.scan(self.watch, [])
        self.config = Config((self.watch,), "codex", 15)
        self.writer = SimpleNamespace(receipt=self.receipt)
        self.receipts = []
        self.runs = []
        self.text = DOC
        self.outcome = RunResult("completed", SESSION)
        self.revoke_mid_run = False

    def receipt(self, repo, issue, body):
        self.receipts.append(body)
        return f"https://github.com/{repo}/issues/{issue}#issuecomment-{len(self.receipts)}"

    def review(self, watch, request, *, draft=False, documents=None):
        self.runs.append((watch.project, draft))
        self.assertEqual(documents, {"AGENTS.md": "# Scope\n\nConfirm approvals.\n"})
        if self.outcome.status == "completed":
            folder = self.directory / "reports"
            folder.mkdir()
            (folder / f"{SESSION}.md").write_text(self.text, encoding="utf-8")
        if self.revoke_mid_run:
            auto_docs.configure(self.state, self.watch, SimpleNamespace(command="revoke-docs"))
        return self.outcome

    def grant(self, *, publish=False):
        auto_docs.configure(self.state, self.watch, SimpleNamespace(
            command="grant-docs", minutes=30, runs=1, path=PATH, base=self.base,
            author_name="Test", author_email="test@example.invalid", publish=publish,
        ))

    def execute(self, source):
        reader = MemoryReader({self.watch.key: [source]})
        with redirect_stdout(StringIO()):
            self.assertTrue(cycle(self.state, reader, self.config, None, self.writer,
                                  docs_executor=self, directory=self.directory))

    def test_local_git_commit_and_draft_receipt_once(self):
        self.grant(publish=True)
        (self.watch.root / "AGENTS.md").write_text("Uncommitted file", encoding="utf-8")
        source = docs_comment()
        url = "https://github.com/owner/workspace/pull/15"
        with patch("auto_docs.development.publish", return_value=url) as publish:
            self.execute(source)
            self.execute(source)
        self.assertEqual(self.runs, [("workspace", True)])
        self.assertEqual(self.state.get(KEY)["status"], "completed")
        self.assertEqual(len(self.receipts), 2)
        self.assertIn(url, self.receipts[-1])
        self.assertNotIn(DOC, self.receipts[-1])
        checkout, manifest, head = publish.call_args.args
        self.assertEqual((checkout / PATH).read_text(), DOC)
        self.assertEqual(development.inspect_checkout(checkout, manifest)["commits"], [head])
        self.assertFalse((self.watch.root / PATH).exists())
        scope = auto_docs.summary(self.state)
        self.assertEqual(scope["docs_grants"][0]["remaining"], 0)
        self.assertNotIn("author", scope["docs_grants"][0])
        self.assertEqual(scope["docs_results"][0]["snapshot"]["base"], self.base)
        self.assertEqual(len(scope["docs_results"][0]["snapshot"]["sha256"]["AGENTS.md"]), 64)

    def test_window_source_and_scope_are_required(self):
        self.grant()
        direct = docs_comment(app=None)
        self.assertIsNone(parse(direct, self.watch))
        out_of_scope = docs_comment(path="docs/other.md")
        self.execute(out_of_scope)
        self.assertEqual(self.state.get(KEY)["status"], "blocked")
        self.assertEqual(self.runs, [])
        self.assertEqual(auto_docs.summary(self.state)["docs_grants"][0]["remaining"], 1)

    def test_older_comments_cannot_use_a_new_grant(self):
        self.grant()
        self.execute(docs_comment(created=datetime.now(timezone.utc) - timedelta(hours=1)))
        self.assertEqual(self.runs, [])
        self.assertEqual(self.state.get(KEY)["status"], "blocked")

    def test_revocation_during_generation_prevents_commit(self):
        self.grant(publish=True)
        self.revoke_mid_run = True
        with patch("auto_docs.development.publish") as publish:
            self.execute(docs_comment())
        publish.assert_not_called()
        self.assertEqual(self.state.get(KEY)["status"], "blocked")
        self.assertFalse((self.directory / "development").exists())

    def test_unsafe_model_output_and_quota_are_blocked(self):
        self.grant()
        self.text = DOC + "\nA link to https://example.invalid cannot be published.\n"
        self.execute(docs_comment())
        self.assertEqual(self.state.get(KEY)["status"], "blocked")
        self.assertFalse((self.directory / "development").exists())
        self.assertEqual(auto_docs.summary(self.state)["docs_results"][0]["reason"], "document_validation_failed")

    def test_quota_pauses_claims(self):
        self.grant()
        self.outcome = RunResult("quota")
        self.execute(docs_comment())
        self.assertTrue(self.state.paused())
        self.assertEqual(self.state.get(KEY)["status"], "quota")

    def test_unverified_bot_receipt_prevents_development_for_publication(self):
        self.grant(publish=True)
        with patch.object(self.writer, "receipt", side_effect=AdapterError("github_access")):
            self.execute(docs_comment())
        self.assertEqual(self.runs, [])
        self.assertEqual(self.state.get(KEY)["status"], "blocked")
        self.assertIn("docs_notice_unknown", [entry["event"] for entry in self.state.journal()])

    def test_ambiguous_publication_never_repeats(self):
        self.grant(publish=True)
        def failed_push(*args, checkpoint):
            checkpoint("before_push")
            raise development.DevelopmentError("git_push_failed")
        with patch("auto_docs.development.publish", side_effect=failed_push) as publish:
            source = docs_comment()
            self.execute(source)
            self.execute(source)
        self.assertEqual(self.state.get(KEY)["status"], "publication_unknown")
        self.assertEqual(publish.call_count, 1)
        self.assertIn("未自动重试", self.receipts[-1])

    def test_interrupted_publication_reports_unknown(self):
        self.grant(publish=True)
        reader = MemoryReader({self.watch.key: [docs_comment()]})
        def interrupted(*args, checkpoint):
            checkpoint("before_push")
            raise KeyboardInterrupt
        with patch("auto_docs.development.publish", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt), redirect_stdout(StringIO()):
                cycle(self.state, reader, self.config, None, self.writer,
                      docs_executor=self, directory=self.directory)
        self.assertEqual(self.state.recover_worker(), 1)
        self.assertEqual(auto_docs.summary(self.state)["docs_results"][0]["status"], "publication_unknown")
        self.grant(publish=True)
        update = docs_comment()
        update["id"] = 18
        lines = update["body"].splitlines()
        payload = json.loads(lines[2])
        payload["event"] = "update"
        lines[2] = json.dumps(payload)
        update["body"] = "\n".join(lines)
        self.execute(update)
        self.assertEqual(self.state.get(KEY)["source"], 18)
        self.assertEqual(self.state.get(KEY)["status"], "pending")
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(auto_docs.summary(self.state)["docs_results"][0]["status"], "publication_unknown")

    def test_revoke_after_push_reports_partial_and_blocks_pr(self):
        self.grant(publish=True)
        def revoke_between(*args, checkpoint):
            checkpoint("before_push")
            checkpoint("branch_confirmed")
            auto_docs.configure(self.state, self.watch, SimpleNamespace(command="revoke-docs"))
            checkpoint("before_pr")
            self.fail("PR side effect must not start after revocation")
        with patch("auto_docs.development.publish", side_effect=revoke_between):
            self.execute(docs_comment())
        self.assertEqual(self.state.get(KEY)["status"], "partially_published")
        self.assertEqual(auto_docs.summary(self.state)["docs_results"][0]["stage"], "branch_confirmed")

    def test_finalize_failure_rolls_back_task_and_recovers_unknown(self):
        self.grant(publish=True)
        put = auto_docs.put
        def fail_result(state, key, value):
            put(state, key, value)
            if key == auto_docs.result_key(KEY) and value["status"] == "completed":
                raise RuntimeError("injected write failure")
        def publish(*args, checkpoint):
            checkpoint("before_push")
            checkpoint("branch_confirmed")
            checkpoint("before_pr")
            return "https://github.com/owner/workspace/pull/15"
        with patch("auto_docs.put", side_effect=fail_result), patch("auto_docs.development.publish", side_effect=publish):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                self.execute(docs_comment())
        self.assertEqual(self.state.get(KEY)["status"], "running")
        self.assertEqual(auto_docs.summary(self.state)["docs_results"][0]["status"], "publishing")
        self.state.close()
        self.state = State(self.directory / "inbox.sqlite3")
        self.addCleanup(self.state.close)
        self.assertEqual(self.state.recover_worker(), 1)
        self.assertEqual(auto_docs.summary(self.state)["docs_results"][0]["status"], "publication_unknown")


if __name__ == "__main__":
    unittest.main()
