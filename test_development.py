"""Local Git and bounded dispatcher process acceptance checks."""

from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import development
from dispatcher import State
from intake import worker_running
import listener_process
from test_dispatcher import MemoryReader
from test_review import WATCH, review_comment


class DevelopmentTests(unittest.TestCase):
    def setUp(self):
        if not shutil.which("git"):
            self.skipTest("Git is required")
        git_environment = patch.dict(os.environ, {"GIT_CONFIG_COUNT": "0"})
        git_environment.start()
        self.addCleanup(git_environment.stop)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source_root = self.root / "source"
        self.source_root.mkdir()
        development.git(self.source_root, "init", "--initial-branch=main")
        (self.source_root / "notes.md").write_text("baseline\n", encoding="utf-8")
        development.git(self.source_root, "add", "notes.md")
        self.commit(self.source_root, "initial")
        self.base = development.git(self.source_root, "rev-parse", "HEAD").strip()
        development.git(self.source_root, "remote", "add", "origin", "https://github.com/owner/workspace.git")
        self.watch = replace(WATCH, root=self.source_root)
        self.state = State(self.root / "queue.sqlite3")
        self.addCleanup(self.state.close)
        self.state.scan(self.watch, [])
        self.comment = review_comment(action="handoff")
        self.reader = MemoryReader({self.watch.key: [self.comment]})
        self.state.scan(self.watch, [self.comment])
        row = self.state.get((*self.watch.key, "review-one"))
        self.args = SimpleNamespace(task="review-one", comment=self.comment["id"],
                                    digest=row["digest"], base=self.base, path=["notes.md"])
        self.location = self.root / "candidate"
        self.location.mkdir()

    def commit(self, checkout, title):
        subprocess.run(["git", "-C", str(checkout), "-c", "user.name=Test",
                        "-c", "user.email=test@example.invalid", "commit", "-m", title],
                       capture_output=True, check=True)

    def prepare(self):
        result = development.prepare(self.state, self.reader, self.watch, self.location, self.args)
        return Path(result["checkout"]), result

    def test_clone_scope_status_and_local_commit(self):
        checkout, manifest = self.prepare()
        self.assertEqual(self.state.get((*self.watch.key, self.args.task))["status"], "handoff_ready")
        self.assertEqual(development.git(checkout, "branch", "--show-current").strip(), manifest["branch"])
        (checkout / "notes.md").write_text("candidate change\n", encoding="utf-8")
        development.git(checkout, "add", "notes.md")
        self.commit(checkout, "candidate change")
        self.assertEqual((self.source_root / "notes.md").read_text(), "baseline\n")
        self.assertEqual(development.inspect_checkout(checkout, manifest)["paths"], ["notes.md"])
        (checkout / "extra.md").write_text("outside scope\n", encoding="utf-8")
        self.assertEqual(development.inspect_checkout(checkout, manifest)["outside_scope"], ["extra.md"])
        development.git(checkout, "add", "extra.md")
        self.commit(checkout, "introduced and then deleted")
        development.git(checkout, "rm", "extra.md")
        self.commit(checkout, "remove outside file")
        result = development.inspect_checkout(checkout, manifest)
        self.assertFalse(result["dirty"])
        self.assertEqual(result["outside_scope"], ["extra.md"])
        with self.assertRaisesRegex(development.DevelopmentError, "in_scope"):
            development.publish(checkout, manifest, result["head"])

    def test_changed_source_is_blocked_before_codex(self):
        self.prepare()
        envelope = self.comment["body"].splitlines()
        payload = json.loads(envelope[2])
        payload["request"] = "Add an unrelated file."
        envelope[2] = json.dumps(payload)
        changed = {**self.comment, "body": "\n".join(envelope)}
        reader = MemoryReader({self.watch.key: [changed]})
        with self.assertRaisesRegex(development.DevelopmentError, "changed"):
            development.approved_manifest(self.state, reader, self.watch, self.location, self.args)

    def test_interactive_command_preserves_approval_and_does_not_invoke_shell(self):
        checkout, manifest = self.prepare()
        payload = {"request": "Edit notes.md."}
        with patch("development.git", return_value=manifest["branch"]):
            with patch("development.subprocess.run", return_value=SimpleNamespace(returncode=0)) as runner:
                self.assertEqual(development.open_codex("codex", checkout, manifest, payload), 0)
        arguments = runner.call_args.args[0]
        self.assertIn("workspace-write", arguments)
        self.assertNotIn("--ask-for-approval", arguments)
        self.assertEqual(arguments[-2], "--")
        self.assertIn("Edit notes.md.", arguments[-1])
        self.assertEqual(runner.call_args.kwargs["cwd"], checkout)

    def test_publish_reuses_matching_draft_and_leaves_main_untouched(self):
        checkout, manifest = self.prepare()
        head = "b" * 40
        branch = manifest["branch"]
        head_url = "https://github.com/owner/workspace/pull/42"
        result = {"head": head, "dirty": False, "commits": [head], "outside_scope": []}
        with patch("development.inspect_checkout", return_value=result):
            with patch("development.git", side_effect=["", f"{self.base} refs/heads/main", "", ""]) as git:
                reply = json.dumps([{"url": head_url, "headRefOid": head, "isDraft": True}])
                with patch("development.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=reply)) as gh:
                    self.assertEqual(development.publish(checkout, manifest, head), head_url)
        self.assertEqual(git.call_args.args, (checkout, "push", "https://github.com/owner/workspace.git",
                                             f"refs/heads/{branch}:refs/heads/{branch}"))
        self.assertEqual(gh.call_count, 1)
        self.assertEqual(gh.call_args.args[0][1:3], ["pr", "list"])

    def test_publish_rechecks_authorization_after_push_and_before_pr(self):
        checkout, manifest = self.prepare()
        head = "b" * 40
        events = []

        def checkpoint(event):
            events.append(event)
            if event == "before_pr":
                raise development.DevelopmentError("revoked")

        status = {"head": head, "dirty": False, "commits": [head], "outside_scope": []}
        with patch("development.inspect_checkout", return_value=status):
            with patch("development.git", side_effect=["", f"{self.base} refs/heads/main", "", ""]):
                with patch("development.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="[]")) as gh:
                    with self.assertRaisesRegex(development.DevelopmentError, "revoked"):
                        development.publish(checkout, manifest, head, checkpoint=checkpoint)
        self.assertEqual(events, ["before_push", "branch_confirmed", "before_pr"])
        self.assertEqual(gh.call_count, 1)
        self.assertEqual(gh.call_args.args[0][1:3], ["pr", "list"])


@unittest.skipUnless(sys.platform == "win32", "Windows process flags")
class ListenerTests(unittest.TestCase):
    def test_delayed_start_is_terminated_before_work(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            child = root / "delayed.py"
            child.write_text(
                "import time\nfrom pathlib import Path\ntime.sleep(1)\nPath('side-effect').touch()\n",
                encoding="utf-8",
            )
            args = SimpleNamespace(config=root/"config.json", minutes=1, execute=False, post_receipts=False)
            code, event, process = listener_process.start(args, root, child, timeout=0.1)
            self.assertEqual(code, 1)
            self.assertEqual(event["event"], "background_start_timeout_stopped")
            self.assertIsNotNone(process.poll())
            self.assertFalse((root/"side-effect").exists())

    def test_detached_child_acquires_lock_polls_and_stops(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.json"
            config.write_text(json.dumps({
                "watches": [{"repo": "owner/workspace", "issue": 8, "author_ids": [1]}],
                "interval_seconds": 10, "codex": "unused",
                "github_app": {"credential_dir": "unused"},
            }), encoding="utf-8")
            child = root / "worker.py"
            child.write_text(
                "import sys\nfrom unittest.mock import patch\n"
                f"sys.path.insert(0, {str(Path(__file__).parent)!r})\n"
                "import intake\n"
                "with patch('intake.GitHub') as github:\n"
                "    github.return_value.comments.return_value=[]\n"
                "    raise SystemExit(intake.main())\n", encoding="utf-8",
            )
            state = State(root / "inbox.sqlite3")
            process = None
            try:
                args = SimpleNamespace(config=config, minutes=1, execute=False, post_receipts=False)
                code, event, process = listener_process.start(args, root, child)
                self.assertEqual(code, 0, event)
                self.assertTrue(worker_running(root))
                log = Path(event["log"])
                until = time.monotonic() + 4
                while not state.journal() and time.monotonic() < until:
                    time.sleep(0.05)
                self.assertEqual(state.journal()[0]["event"], "history_baseline")
            finally:
                state.request_stop(True)
                until = time.monotonic() + 4
                while worker_running(root) and time.monotonic() < until:
                    time.sleep(0.05)
                if process is not None:
                    self.assertEqual(process.wait(timeout=4), 0)
                state.close()
            self.assertFalse(worker_running(root))
            self.assertIn('"event": "stopped"', log.read_text(encoding="utf-8"))
