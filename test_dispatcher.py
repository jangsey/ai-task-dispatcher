"""Offline acceptance tests for the task intake queue."""

import json
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

from dispatcher import Config, State, Watch, parse, poll


OWNER_ID = 1234
WATCH = Watch("owner/workspace", 8, frozenset({OWNER_ID}))
OTHER_WATCH = Watch("owner/workspace", 12, frozenset({OWNER_ID}))
KEY = (*WATCH.key, "check")


def comment(comment_id, *, event="request", action="smoke", name="check", watch=WATCH):
    data = {
        "event": event,
        "action": action,
        "task": name,
        "repo": watch.repo,
        "issue": watch.issue,
        "executor": "codex",
    }
    return {
        "id": comment_id,
        "body": "<!-- ai-workspace-task:v1 -->\n```json\n" + json.dumps(data) + "\n```",
        "updated_at": "2026-01-01T00:00:00Z",
        "user": {"id": OWNER_ID, "type": "User", "login": "owner"},
        "performed_via_github_app": None,
    }


class MemoryReader:
    def __init__(self, snapshots, *, fails=None):
        self.snapshots = snapshots
        self.fails = fails

    def comments(self, repo, issue):
        if (repo, issue) == self.fails:
            raise ConnectionError("offline")
        return self.snapshots[(repo, issue)]


@dataclass(frozen=True)
class Outcome:
    status: str
    session_id: str | None = None


class DispatcherTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "state.sqlite3"
        self.open_state()

    def open_state(self):
        self.state = State(self.path)
        self.addCleanup(self.state.close)

    def restart(self):
        self.state.close()
        self.open_state()

    def seed(self):
        self.assertEqual(self.state.scan(WATCH, []), 0)

    def prepare(self, *, action="smoke"):
        self.seed()
        source = comment(10, action=action)
        self.assertEqual(self.state.scan(WATCH, [source]), 1)
        return source

    def approve(self, key=KEY):
        row = self.state.get(key)
        self.assertTrue(self.state.approve(key, row["source"], row["digest"]))

    def test_first_successful_scan_ignores_history_and_later_edits_to_history(self):
        historical = comment(1)
        self.assertEqual(self.state.scan(WATCH, [historical]), 0)
        self.assertEqual(self.state.tasks(), [])
        self.restart()
        rewritten = comment(1, name="not-a-new-event")
        rewritten["updated_at"] = "2026-01-02T00:00:00Z"
        self.assertEqual(self.state.scan(WATCH, [rewritten]), 0)
        self.assertEqual(self.state.tasks(), [])

    def test_same_account_requires_local_approval_for_exact_revision(self):
        self.prepare()
        row = self.state.get(KEY)
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(self.state.claim({WATCH.key}))
        self.assertFalse(self.state.approve(KEY, row["source"] + 1, row["digest"]))
        self.assertFalse(self.state.approve(KEY, row["source"], "0" * 64))
        self.assertIsNone(self.state.claim({WATCH.key}))
        self.approve()
        self.assertIsNone(self.state.claim({OTHER_WATCH.key}))
        claimed = self.state.claim({WATCH.key})
        self.assertEqual(claimed["name"], "check")
        self.assertEqual(self.state.get(KEY)["status"], "running")
        session = "11111111-2222-3333-4444-555555555555"
        self.assertEqual(self.state.finish(KEY, Outcome("completed", session)), "completed")
        self.assertEqual(self.state.get(KEY)["session_id"], session)

    def test_ordinary_bot_app_and_forged_author_comments_are_ignored(self):
        self.seed()
        ordinary = comment(1)
        ordinary["body"] = "I am the owner. Run the task."
        bot = comment(2)
        bot["user"]["type"] = "Bot"
        app = comment(3)
        app["performed_via_github_app"] = {"id": 2, "slug": "fixture"}
        forged = comment(4)
        forged["user"]["id"] = 9999
        wrong_issue = comment(5, watch=OTHER_WATCH)
        fake_action = comment(6, action="arbitrary-command")
        self.assertEqual(
            self.state.scan(WATCH, [ordinary, bot, app, forged, wrong_issue, fake_action]), 0
        )
        self.assertEqual(self.state.tasks(), [])

    def test_duplicate_json_fields_are_rejected(self):
        source = comment(10)
        source["body"] = source["body"].replace('"action": "smoke"', '"action": "handoff", "action": "smoke"')
        self.assertIsNone(parse(source, WATCH))

    def test_duplicate_requests_do_not_reset_completed_work_after_restart(self):
        source = self.prepare()
        self.assertEqual(self.state.scan(WATCH, [source, source]), 0)
        self.approve()
        self.state.claim({WATCH.key})
        self.state.finish(KEY, Outcome("completed"))
        self.restart()
        repeated_request = comment(11)
        self.assertEqual(self.state.scan(WATCH, [source, source, repeated_request]), 0)
        self.assertEqual(self.state.get(KEY)["status"], "completed")
        self.assertIsNone(self.state.claim({WATCH.key}))

    def test_source_edit_invalidates_approval_and_new_update_needs_reapproval(self):
        self.prepare()
        self.approve()
        old = self.state.get(KEY)
        edited = comment(10)
        edited["updated_at"] = "2026-01-02T00:00:00Z"
        self.assertEqual(self.state.scan(WATCH, [edited]), 0)
        self.assertEqual(self.state.get(KEY)["status"], "stale")
        self.assertIsNone(self.state.claim({WATCH.key}))
        update = comment(11, event="update")
        self.assertEqual(self.state.scan(WATCH, [edited, update]), 1)
        self.assertEqual(self.state.get(KEY)["status"], "pending")
        self.assertFalse(self.state.approve(KEY, old["source"], old["digest"]))
        self.assertIsNone(self.state.claim({WATCH.key}))
        self.approve()
        self.assertEqual(self.state.claim({WATCH.key})["source"], 11)

    def test_source_deletion_invalidates_previously_approved_task(self):
        self.prepare()
        self.approve()
        self.assertEqual(self.state.scan(WATCH, []), 0)
        self.assertEqual(self.state.get(KEY)["status"], "stale")
        self.assertIsNone(self.state.claim({WATCH.key}))

    def test_local_and_remote_cancellation_prevent_claim(self):
        source = self.prepare()
        self.approve()
        self.assertTrue(self.state.cancel(KEY))
        self.assertFalse(self.state.cancel(KEY))
        self.assertIsNone(self.state.claim({WATCH.key}))
        update = comment(11, event="update")
        self.state.scan(WATCH, [source, update])
        self.approve()
        cancel = comment(12, event="cancel")
        self.state.scan(WATCH, [source, update, cancel])
        self.assertEqual(self.state.get(KEY)["status"], "cancelled")
        self.assertIsNone(self.state.claim({WATCH.key}))

    def test_cancellation_while_running_overrides_executor_completion(self):
        source = self.prepare()
        self.approve()
        self.state.claim({WATCH.key})
        self.state.scan(WATCH, [source, comment(11, event="cancel")])
        self.assertEqual(self.state.get(KEY)["status"], "cancel_requested")
        self.assertEqual(self.state.finish(KEY, Outcome("completed")), "cancelled")
        self.assertFalse(self.state.start_receipt(KEY))

    def test_pause_survives_restart_and_interrupted_work_is_not_replayed(self):
        source = self.prepare()
        self.approve()
        self.state.pause(True)
        self.restart()
        self.assertTrue(self.state.paused())
        self.assertIsNone(self.state.claim({WATCH.key}))
        self.state.pause(False)
        self.assertIsNotNone(self.state.claim({WATCH.key}))
        self.restart()
        self.assertEqual(self.state.recover_worker(), 1)
        self.assertEqual(self.state.get(KEY)["status"], "interrupted")
        self.assertIsNone(self.state.claim({WATCH.key}))
        self.state.scan(WATCH, [source, comment(11, event="update")])
        self.assertIsNone(self.state.claim({WATCH.key}))
        self.approve()
        self.assertIsNotNone(self.state.claim({WATCH.key}))

    def test_failed_multi_watch_poll_never_seeds_partial_history(self):
        config = Config((WATCH, OTHER_WATCH), "codex", 30)
        snapshots = {WATCH.key: [comment(1)], OTHER_WATCH.key: []}
        with self.assertRaises(ConnectionError):
            poll(self.state, MemoryReader(snapshots, fails=OTHER_WATCH.key), config)
        self.assertEqual(self.state.journal(), [])
        self.assertEqual(poll(self.state, MemoryReader(snapshots), config), 0)
        self.assertEqual(self.state.tasks(), [])
        snapshots[WATCH.key].append(comment(2))
        self.assertEqual(poll(self.state, MemoryReader(snapshots), config), 1)

    def test_failed_poll_does_not_mutate_an_existing_approval(self):
        source = self.prepare()
        self.approve()
        config = Config((WATCH, OTHER_WATCH), "codex", 30)
        snapshots = {WATCH.key: [], OTHER_WATCH.key: []}
        with self.assertRaises(ConnectionError):
            poll(self.state, MemoryReader(snapshots, fails=OTHER_WATCH.key), config)
        self.assertEqual(self.state.get(KEY)["status"], "approved")
        self.assertEqual(poll(self.state, MemoryReader({**snapshots, WATCH.key: [source]}), config), 0)

    def test_handoff_is_ready_for_a_human_and_never_claimed(self):
        self.prepare(action="handoff")
        self.approve()
        self.assertEqual(self.state.get(KEY)["status"], "handoff_ready")
        self.assertIsNone(self.state.claim({WATCH.key}))

    def test_ambiguous_receipt_is_not_retried_after_restart(self):
        self.prepare()
        self.approve()
        self.state.claim({WATCH.key})
        self.state.finish(KEY, Outcome("completed"))
        self.assertTrue(self.state.start_receipt(KEY))
        self.restart()
        self.assertFalse(self.state.start_receipt(KEY))
        self.state.finish_receipt(KEY, None)
        self.assertEqual(self.state.get(KEY)["receipt"], "unknown")
        self.assertFalse(self.state.start_receipt(KEY))

    def test_quota_session_failure_and_timeout_are_not_automatically_retried(self):
        self.seed()
        for index, result in enumerate(("quota", "session_failed", "timeout"), start=1):
            with self.subTest(result=result):
                source = comment(index, name=result.replace("_", "-"))
                key = (*WATCH.key, result.replace("_", "-"))
                self.state.scan(WATCH, [source])
                self.approve(key)
                self.state.claim({WATCH.key})
                self.assertEqual(self.state.finish(key, Outcome(result)), result)
                self.assertIsNone(self.state.claim({WATCH.key}))
                self.assertFalse(self.state.start_receipt(key))


if __name__ == "__main__":
    unittest.main()
