"""Continuous dispatch regression tests."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import subprocess
import unittest
from unittest.mock import patch

import worker
from adapters import _read_codex_result
from dispatcher import Config, State, parse, revision
from test_review import WATCH, review_comment, OWNER_ID, SESSION


class DispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.watch = replace(WATCH, development_base="main", checks=("python", "-V"), root=self.folder)
        self.source = review_comment(action="handoff")
        body = self.source["body"].splitlines()
        payload = json.loads(body[2])
        payload["request"] = "/develop fix the test"
        body[2] = json.dumps(payload)
        self.source["body"] = "\n".join(body)
        self.entry = self.watch, self.source, parse(self.source, self.watch)
        self.row = dict(status="pending", action="handoff", digest=revision(self.source))

    def test_requires_explicit_route_command_and_connector(self):
        self.assertTrue(worker.eligible(self.row, self.entry))
        _, src, data = self.entry
        for entry in [(WATCH, src, data), (self.watch, src, dict(data, request="discuss")),
                      (self.watch, dict(src, performed_via_github_app=None), data)]:
            self.assertFalse(worker.eligible(self.row, entry))
        self.assertFalse(worker.eligible(dict(self.row, digest="old"), self.entry))

    def test_short_command_only_for_opted_in_connector(self):
        source = dict(self.source, body="/develop fix-worker improve tests")
        self.assertEqual(parse(source, self.watch)["task"], "fix-worker")
        self.assertIsNone(parse(source, WATCH))
        self.assertIsNone(parse(dict(source, performed_via_github_app=None), self.watch))
        self.assertIsNone(parse(dict(source, body="discussion /develop x y"), self.watch))

    def test_review_is_bound_to_head_account_and_command(self):
        head = "a" * 40
        item = dict(user=dict(type="User", id=OWNER_ID), state="COMMENTED", id=2,
                    commit_id=head, body=f"/rework {head} fix failing check")
        self.assertTrue(worker.review_matches(item, self.watch, head))
        for change in [dict(user=dict(type="Bot", id=OWNER_ID)), dict(commit_id="b"*40),
                       dict(body="please fix"), dict(body=f"/rework {head} "),
                       dict(state="DISMISSED"), dict(user=dict(type="User", id=99)),
                       dict(performed_via_github_app=dict(id=3, slug="other"))]:
            self.assertFalse(worker.review_matches({**item, **change}, self.watch, head))

    def test_codex_requires_completed_session_and_marker(self):
        events = [dict(type="thread.started", thread_id=SESSION),
                  dict(type="item.completed", item=dict(type="agent_message", text="CHECKS_PASSED")),
                  dict(type="turn.completed")]
        for selection, ok in [(events, True), (events[:-1], False), (events[1:], False)]:
            run = subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, selection)), "")
            self.assertEqual(_read_codex_result(run, development=True)[0].status == "completed", ok)

    def test_history_duplicates_and_pause(self):
        state = State(self.folder / "inbox.sqlite3")
        self.addCleanup(state.close)
        config = Config((self.watch,), "codex", 10)
        args = (state, None, config, None, self.folder, {(*WATCH.key, 17): self.entry}, print)
        self.assertEqual(state.scan(self.watch, []), 0)
        self.assertEqual(state.scan(self.watch, [self.source]), 1)
        self.assertEqual(state.scan(self.watch, [self.source]), 0)
        with patch("worker.execute") as run:
            state.pause(True)
            self.assertFalse(worker.process(*args))
            state.pause(False)
            self.assertTrue(worker.process(*args))
            run.assert_called_once()

    def test_unknown_publish_never_replays(self):
        state = State(self.folder / "inbox.sqlite3")
        self.addCleanup(state.close)
        state.scan(self.watch, [])
        state.scan(self.watch, [self.source])
        key = (*WATCH.key, "review-one")
        with state.db:
            state.set_status(key, "publication_unknown")
        self.assertFalse(worker.eligible(state.get(key), self.entry))

    def test_recovery_never_restarts_inflight_job(self):
        state = State(self.folder / "inbox.sqlite3")
        self.addCleanup(state.close)
        state.scan(self.watch, [])
        state.scan(self.watch, [self.source])
        key = (*WATCH.key, "review-one")
        with state.db:
            state.set_status(key, "running")
        self.assertEqual(state.recover_worker(), 1)
        self.assertFalse(worker.eligible(state.get(key), self.entry))
