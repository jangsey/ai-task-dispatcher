"""V0.2 scope, approval, restart, and execution boundary checks."""

from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from adapters import CodexExecutor
from dispatcher import CONNECTOR, Config, State, Watch, parse, poll, safe_snapshot_path
from intake import cycle
from test_dispatcher import MemoryReader, OWNER_ID


REPO = "owner/workspace"
WATCH = Watch(REPO, 9, frozenset({OWNER_ID}), True, "workspace")
KEY = (*WATCH.key, "review-one")
SESSION = "01a297db-1400-7d42-92d9-e20ae8288a81"


def review_comment(app=CONNECTOR, *, project="workspace", action="review", created=None):
    stamp = (created or datetime.now(timezone.utc)).isoformat()
    payload = {"repo": REPO, "issue": 9, "event": "request", "executor": "codex",
               "task": "review-one", "action": action, "project": project,
               "request": "根据所提供的文档，解释项目的任务归属和审查流程。"}
    return {"id": 17, "user": {"type": "User", "id": OWNER_ID},
            "performed_via_github_app": dict(zip(("id", "slug"), app)) if app else None,
            "created_at": stamp, "updated_at": stamp,
            "body": "<!-- ai-workspace-task:v2 -->\n```json\n" + json.dumps(payload) + "\n```"}


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "queue.sqlite3"
        self.state = State(self.db)
        self.addCleanup(self.state.close)
        self.state.scan(WATCH, [])
        self.config = Config((WATCH,), "codex", 15)

    def enqueue(self, comment):
        reader = MemoryReader({WATCH.key: [comment]})
        sources = {}
        self.assertEqual(poll(self.state, reader, self.config, sources), 1)
        return sources

    def test_source_requires_exact_opted_in_app_and_user(self):
        genuine = review_comment()
        self.assertIsNotNone(parse(genuine, WATCH))
        self.assertIsNone(parse(genuine, replace(WATCH, connector=False)))
        self.assertIsNone(parse(review_comment((1, CONNECTOR[1])), WATCH))
        self.assertIsNone(parse(review_comment((CONNECTOR[0], "spoof")), WATCH))
        self.assertIsNone(parse(review_comment(project="other"), WATCH))
        self.assertIsNone(parse({**genuine, "user": {"type": "Bot", "id": OWNER_ID}}, WATCH))
        self.assertIsNone(parse({**genuine, "user": {"type": "User", "id": 99}}, WATCH))
        self.assertIsNotNone(parse(review_comment(None), WATCH))

    def test_grant_pause_and_restart_do_not_repeat(self):
        self.state.grant(WATCH, 30)
        source = review_comment()
        sources = self.enqueue(source)
        self.state.pause(True)
        self.assertIsNone(self.state.claim({WATCH.key}, sources))
        self.state.pause(False)
        self.assertEqual(self.state.claim({WATCH.key}, sources)["status"], "pending")
        self.assertIn("review_grant_used", [row["event"] for row in self.state.journal()])
        self.state.close()
        self.state = State(self.db)
        self.addCleanup(self.state.close)
        self.assertEqual(self.state.recover_worker(), 1)
        self.assertIsNone(self.state.claim({WATCH.key}, sources))
        self.assertEqual(self.state.scan(WATCH, [source]), 0)

    def test_revoke_reverts_to_exact_manual_approval(self):
        self.state.grant(WATCH, 30)
        sources = self.enqueue(review_comment())
        self.state.grant(WATCH, None)
        self.assertIsNone(self.state.claim({WATCH.key}, sources))
        row = self.state.get(KEY)
        self.assertFalse(self.state.approve(KEY, row["source"], "wrong"))
        self.assertTrue(self.state.approve(KEY, row["source"], row["digest"]))
        self.assertIsNotNone(self.state.claim({WATCH.key}, sources))

    def test_grant_does_not_pick_up_older_comment(self):
        source = review_comment(created=datetime.now(timezone.utc) - timedelta(hours=1))
        self.state.grant(WATCH, 30)
        self.assertIsNone(self.state.claim({WATCH.key}, self.enqueue(source)))

    def test_website_review_cannot_use_connector_grant(self):
        self.state.grant(WATCH, 30)
        self.assertIsNone(self.state.claim({WATCH.key}, self.enqueue(review_comment(None))))

    def test_review_grant_is_invalid_after_route_change(self):
        self.state.grant(WATCH, 30)
        source = review_comment()
        self.assertTrue(self.state.auto_review(WATCH, source))
        for watch in (replace(WATCH, root=self.root), replace(WATCH, snapshot=(Path("other.md"),)),
                      replace(WATCH, author_ids=frozenset({OWNER_ID, 99}))):
            self.assertFalse(self.state.auto_review(watch, source))

    def test_dev_handoff_stays_manual(self):
        self.state.grant(WATCH, 30)
        sources = self.enqueue(review_comment(action="handoff"))
        row = self.state.get(KEY)
        self.assertTrue(self.state.approve(KEY, row["source"], row["digest"]))
        self.assertEqual(self.state.get(KEY)["status"], "handoff_ready")
        self.assertIsNone(self.state.claim({WATCH.key}, sources))

    def test_snapshot_scope_and_local_result(self):
        for path in ("../secret.md", ".git/config.md", "C:private.md", "/absolute.md", "user.env"):
            self.assertFalse(safe_snapshot_path(path))
        checkout = self.root / "checkout"
        checkout.mkdir()
        (checkout / ".git").mkdir()
        (checkout / "AGENTS.md").write_text("Only this snapshot is shared.", encoding="utf-8")
        watch = replace(WATCH, root=checkout, snapshot=(Path("AGENTS.md"),))
        self.state.grant(watch, 30)
        source = review_comment()
        config = replace(self.config, watches=(watch,))
        reader = MemoryReader({watch.key: [source]})
        comments = []

        class Writer:
            def receipt(self, repo, issue, body):
                comments.append(body)
                return "https://example.invalid/fixed-result"

        events = [
            {"type": "thread.started", "thread_id": SESSION},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Local result only."}},
            {"type": "turn.completed"},
        ]
        run = subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), "")
        executor = CodexExecutor("codex", self.root / "scratch")
        with patch("adapters.subprocess.run", return_value=run) as process, redirect_stdout(StringIO()):
            self.assertTrue(cycle(self.state, reader, config, executor, Writer()))
            self.assertTrue(cycle(self.state, reader, config, executor, Writer()))
        command = process.call_args.args[0]
        self.assertEqual(process.call_count, 1)
        self.assertIn("shell_tool", command)
        self.assertIn("read-only", command)
        self.assertIn("Only this snapshot is shared.", process.call_args.kwargs["input"])
        self.assertIn("Local result only.", (self.root / "reports" / f"{SESSION}.md").read_text())
        self.assertEqual(len(comments), 1)
        self.assertNotIn("Local result only.", comments[0])
        self.assertEqual(self.state.get(KEY)["status"], "completed")


if __name__ == "__main__":
    unittest.main()
