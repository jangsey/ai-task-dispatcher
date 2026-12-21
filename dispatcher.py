"""GitHub issue inbox and explicitly approved task queue."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol


ENVELOPE = re.compile(r"\A\s*<!-- ai-workspace-task:v([12]) -->\s*\x60{3}json[ \t]*\r?\n(.*?)\r?\n\x60{3}\s*\Z", re.S)
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
TASK_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
SESSION_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\Z")
ACTIONS = {"smoke", "handoff"}
CONNECTOR = (1144995, "chatgpt-codex-connector")
OPEN = ("pending", "approved", "handoff_ready")
RECOVERABLE = OPEN + ("cancelled", "stale", "quota", "session_failed", "timeout", "interrupted")
TERMINAL_RESULTS = {"completed", "quota", "session_failed", "timeout", "blocked", "publication_unknown", "partially_published"}


class Reader(Protocol):
    def comments(self, repo: str, issue: int) -> list[dict]: ...


class ReceiptWriter(Protocol):
    def receipt(self, repo: str, issue: int, body: str) -> str: ...


class ExecutionResult(Protocol):
    status: str
    session_id: str | None


class Executor(Protocol):
    def run(self, action: str) -> ExecutionResult: ...


@dataclass(frozen=True)
class Watch:
    repo: str
    issue: int
    author_ids: frozenset[int]
    connector: bool = False
    project: str | None = None
    snapshot: tuple[Path, ...] = ()
    root: Path | None = None
    development_base: str | None = None
    checks: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[str, int]:
        return self.repo, self.issue

    def review_scope(self) -> list:
        return [self.project, str(self.root.resolve()) if self.root else None,
                [path.as_posix() for path in self.snapshot], sorted(self.author_ids), self.connector]


@dataclass(frozen=True)
class Config:
    watches: tuple[Watch, ...]
    codex: str
    interval: int
    pwsh: str = "pwsh"
    credential_dir: Path | None = None
    auth_script: Path | None = None
    expected_bot: str = "example-dispatch[bot]"

    @classmethod
    def load(cls, path: Path) -> Config:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or set(raw) - {"watches", "codex", "interval_seconds", "github_app"}:
            raise ValueError("unexpected config fields")
        rows = raw.get("watches")
        if not isinstance(rows, list) or not 1 <= len(rows) <= 10:
            raise ValueError("watch 1–10 explicit repository/issue pairs")
        watches = []
        for row in rows:
            if not isinstance(row, dict) or not {"repo", "issue", "author_ids"} <= set(row) or set(row) - {
                "repo", "issue", "author_ids", "allow_connector", "project", "root", "snapshot", "development_base", "checks"
            }:
                raise ValueError("invalid watch fields")
            repo, issue, authors = row["repo"], row["issue"], row["author_ids"]
            if not isinstance(repo, str) or not REPOSITORY.fullmatch(repo):
                raise ValueError("invalid repository")
            if type(issue) is not int or issue <= 0:
                raise ValueError("invalid issue number")
            if not isinstance(authors, list) or not authors or any(type(x) is not int or x <= 0 for x in authors):
                raise ValueError("author_ids must contain GitHub numeric account IDs")
            connector = row.get("allow_connector", False)
            if type(connector) is not bool:
                raise ValueError("invalid connector opt-in")
            project, root, files = (row.get(k) for k in ("project", "root", "snapshot"))
            if root is not None or project is not None or files is not None:
                if (not isinstance(project, str) or not TASK_ID.fullmatch(project)
                    or project != repo.lower().split("/")[1] or not isinstance(root, str)
                    or not Path(root).is_absolute() or not isinstance(files, list)
                    or not 1 <= len(files) <= 12
                    or any(not isinstance(f, str) or not safe_snapshot_path(f) for f in files)):
                    raise ValueError("invalid project snapshot route")
            base, checks = row.get("development_base"), row.get("checks", [])
            if base is not None and (not connector or not root or repo.split("/")[0] in {".", ".."} or not isinstance(base, str)
                    or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9/_-]*", base) or not checks):
                raise ValueError("development requires a project, connector, base and local checks")
            if not isinstance(checks, list) or any(not isinstance(x, str) or not x for x in checks):
                raise ValueError("checks must be a command argument list")
            watches.append(Watch(repo.lower(), issue, frozenset(authors), connector, project,
                                 tuple(Path(f) for f in files or []), Path(root) if root else None, base, tuple(checks)))
        if len({w.key for w in watches}) != len(watches):
            raise ValueError("duplicate watched issue")
        codex = raw.get("codex", "codex")
        auth = raw.get("github_app")
        if not isinstance(codex, str) or not codex:
            raise ValueError("codex must be an executable path or name")
        if not isinstance(auth, dict) or set(auth) - {"pwsh", "credential_dir", "auth_script", "expected_bot"}:
            raise ValueError("github_app configuration is required")
        pwsh = auth.get("pwsh", "pwsh")
        raw_dir = auth.get("credential_dir")
        raw_script = auth.get("auth_script")
        if not isinstance(pwsh, str) or not pwsh or not isinstance(raw_dir, str) or not raw_dir:
            raise ValueError("invalid github_app configuration")
        if raw_script is not None and (not isinstance(raw_script, str) or not raw_script):
            raise ValueError("invalid auth_script")
        credential_dir = (path.parent / Path(raw_dir).expanduser()).resolve()
        auth_script = (
            (path.parent / Path(raw_script).expanduser()).resolve()
            if raw_script else Path(__file__).with_name("github_app.ps1")
        )
        interval = raw.get("interval_seconds", 30)
        if type(interval) is not int or not 10 <= interval <= 300:
            raise ValueError("interval_seconds must be 10–300")
        bot = auth.get("expected_bot", "example-dispatch[bot]")
        if not isinstance(bot, str) or not re.fullmatch(r"[a-z0-9-]+\[bot\]", bot):
            raise ValueError("invalid github_app.expected_bot")
        return cls(tuple(watches), codex, interval, pwsh, credential_dir, auth_script, bot)


def safe_snapshot_path(value: str) -> bool:
    path = Path(value)
    parts = value.replace("\\", "/").split("/")
    return (
        not path.is_absolute() and not path.anchor and ":" not in value
        and all(part and not part.startswith(".") and part == part.rstrip(". ") for part in parts)
        and path.suffix.lower() in {".md", ".txt", ".gd", ".py"}
    )


def from_connector(comment: dict) -> bool:
    app = comment.get("performed_via_github_app")
    return isinstance(app, dict) and type(app.get("id")) is int and (app["id"], app["slug"]) == CONNECTOR


def trusted(comment: dict, watch: Watch) -> bool:
    user = comment.get("user") or {}
    return (
        user.get("type") == "User"
        and user.get("id") in watch.author_ids
        and "performed_via_github_app" in comment
        and (comment["performed_via_github_app"] is None or watch.connector and from_connector(comment))
        and isinstance(comment.get("body"), str)
    )


def parse(comment: dict, watch: Watch) -> dict | None:
    if not trusted(comment, watch):
        return None
    body = comment["body"]
    if watch.development_base and from_connector(comment) and len(body) <= 4096:
        command = re.fullmatch(r"/develop ([a-z0-9][a-z0-9-]{0,63})\s+(.{1,2990})", body, re.S)
        if command and command[2].strip():
            return {"event": "request", "repo": watch.repo, "issue": watch.issue,
                    "executor": "codex", "task": command[1], "project": watch.project,
                    "action": "handoff", "request": "/develop " + command[2].strip()}
    if len(body) > 4096 or not (match := ENVELOPE.fullmatch(body)):
        return None
    try:
        def unique_object(pairs):
            result = dict(pairs)
            if len(result) != len(pairs):
                raise ValueError("duplicate JSON keys")
            return result

        data = json.loads(match[2], object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        return None
    v2 = match[1] == "2"
    required = {"event", "repo", "issue", "executor", "task", "action"}
    if v2:
        required |= {"project", "request"}
        if isinstance(data, dict) and data.get("action") == "docs":
            required.add("path")
    if not isinstance(data, dict) or set(data) != required:
        return None
    if any(not isinstance(data[k], str) for k in ("event", "repo", "executor", "task", "action")):
        return None
    if (
        data["event"] not in {"request", "update", "cancel"}
        or data["repo"].lower() != watch.repo
        or type(data["issue"]) is not int
        or data["issue"] != watch.issue
        or data["executor"] != "codex"
        or not TASK_ID.fullmatch(data["task"])
        or data["action"] not in ({"review", "handoff", "docs"} if v2 else ACTIONS)
    ):
        return None
    if data["action"] == "docs" and (
        not from_connector(comment) or not isinstance(data["path"], str)
        or "\\" in data["path"] or not data["path"].endswith(".md")
        or not safe_snapshot_path(data["path"])
    ):
        return None
    if v2 and (not watch.project or data["project"] != watch.project
               or not isinstance(data["request"], str) or not 1 <= len(data["request"].strip()) <= 3000):
        return None
    return data


def revision(comment: dict) -> str:
    data = [comment.get("updated_at"), comment["user"]["id"], comment["body"]]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode("utf-8")).hexdigest()


def issue_url(repo: str, issue: int, comment: int) -> str:
    return f"https://github.com/{repo}/issues/{issue}#issuecomment-{comment}"


class State:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS baseline (
                repo TEXT, issue INTEGER, PRIMARY KEY(repo, issue));
            CREATE TABLE IF NOT EXISTS seen (
                repo TEXT, issue INTEGER, comment INTEGER, PRIMARY KEY(repo, issue, comment));
            CREATE TABLE IF NOT EXISTS tasks (
                repo TEXT, issue INTEGER, name TEXT, action TEXT, source INTEGER, digest TEXT,
                status TEXT, session_id TEXT, receipt TEXT, receipt_url TEXT,
                PRIMARY KEY(repo, issue, name));
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS review_grants (
                repo TEXT, issue INTEGER, project TEXT, starts TEXT, expires TEXT,
                PRIMARY KEY(repo, issue));
            CREATE TABLE IF NOT EXISTS journal (
                time TEXT, repo TEXT, issue INTEGER, task TEXT, event TEXT);
        """)

    def close(self) -> None:
        self.db.close()

    def event(self, key: tuple[str, int, str], label: str) -> None:
        self.db.execute(
            "INSERT INTO journal VALUES (?, ?, ?, ?, ?)",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"), *key, label),
        )

    def scan(self, watch: Watch, comments: list[dict]) -> int:
        # Fetch the full snapshot before this transaction. A partial or failed read
        # must not seed history, invalidate approvals, or allow a run.
        actual = {c["id"]: c for c in comments if type(c.get("id")) is int and c["id"] > 0}
        created = 0
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            seeded = not self.db.execute(
                "INSERT OR IGNORE INTO baseline VALUES (?, ?)", watch.key
            ).rowcount
            for task in self.db.execute(
                "SELECT * FROM tasks WHERE repo=? AND issue=?", watch.key
            ).fetchall():
                if task["status"] not in OPEN + ("running",):
                    continue
                source = actual.get(task["source"])
                if source is None or parse(source, watch) is None or revision(source) != task["digest"]:
                    status = "cancel_requested" if task["status"] == "running" else "stale"
                    self.set_status((watch.repo, watch.issue, task["name"]), status)
            for comment_id, comment in sorted(actual.items()):
                new = self.db.execute(
                    "INSERT OR IGNORE INTO seen VALUES (?, ?, ?)", (*watch.key, comment_id)
                ).rowcount
                if not seeded or not new or not (data := parse(comment, watch)):
                    continue
                key = (*watch.key, data["task"])
                old = self.get(key)
                event = data["event"]
                if event == "cancel" and old and old["action"] == data["action"] and old["status"] in OPEN + ("running",):
                    status = "cancel_requested" if old["status"] == "running" else "cancelled"
                    self.set_status(key, status)
                elif event == "update" and old and old["status"] == "running":
                    self.set_status(key, "cancel_requested")
                elif (event == "request" and old is None) or (event == "update" and old and old["status"] in RECOVERABLE):
                    self.db.execute("""
                        INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, NULL)
                        ON CONFLICT(repo, issue, name) DO UPDATE SET action=excluded.action,
                        source=excluded.source, digest=excluded.digest, status='pending',
                        session_id=NULL, receipt=NULL, receipt_url=NULL
                    """, (*key, data["action"], comment_id, revision(comment)))
                    self.event(key, "requested" if old is None else "updated_requires_approval")
                    created += 1
            if not seeded:
                self.event((*watch.key, "-"), "history_baseline")
        return created

    def get(self, key: tuple[str, int, str]) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM tasks WHERE repo=? AND issue=? AND name=?", key).fetchone()

    def set_status(self, key: tuple[str, int, str], status: str) -> None:
        self.db.execute("UPDATE tasks SET status=? WHERE repo=? AND issue=? AND name=?", (status, *key))
        self.event(key, status)

    def approve(self, key: tuple[str, int, str], source: int, digest: str) -> bool:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            task = self.get(key)
            if (not task or task["action"] == "docs" or task["status"] != "pending"
                or task["source"] != source or task["digest"] != digest):
                return False
            self.set_status(key, "handoff_ready" if task["action"] == "handoff" else "approved")
            return True

    def cancel(self, key: tuple[str, int, str]) -> bool:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            task = self.get(key)
            if not task or task["status"] not in OPEN + ("running",):
                return False
            self.set_status(key, "cancel_requested" if task["status"] == "running" else "cancelled")
            return True

    def paused(self) -> bool:
        row = self.db.execute("SELECT value FROM settings WHERE key='paused'").fetchone()
        return bool(row and row[0] == "1")

    def pause(self, value: bool) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('paused', ?)", (str(int(value)),))

    def stop_requested(self) -> bool:
        row = self.db.execute("SELECT value FROM settings WHERE key='stop'").fetchone()
        return bool(row and row[0] == "1")

    def request_stop(self, enabled: bool) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('stop', ?)", (str(int(enabled)),))

    def recover_worker(self) -> int:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            rows = self.db.execute("SELECT repo, issue, name FROM tasks WHERE status IN ('running','cancel_requested')").fetchall()
            for row in rows:
                self.set_status(tuple(row), "interrupted")
        return len(rows)

    def grant(self, watch: Watch, minutes: int | None) -> None:
        scope_key = f"review_scope/{watch.repo}/{watch.issue}"
        with self.db:
            if minutes is None:
                self.db.execute("DELETE FROM review_grants WHERE repo=? AND issue=?", watch.key)
                self.db.execute("DELETE FROM settings WHERE key=?", (scope_key,))
            else:
                if not watch.connector or not watch.project or not 1 <= minutes <= 1440:
                    raise ValueError("grant requires a configured connector project and 1–1440 minutes")
                now = datetime.now(timezone.utc)
                self.db.execute("INSERT OR REPLACE INTO review_grants VALUES (?, ?, ?, ?, ?)",
                                (*watch.key, watch.project, now.isoformat(),
                                 (now + timedelta(minutes=minutes)).isoformat()))
                self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)",
                                (scope_key, json.dumps(watch.review_scope())))
            self.event((*watch.key, "-"), "review_granted" if minutes else "review_revoked")

    def grants(self) -> list[dict]:
        return [dict(row) for row in self.db.execute("SELECT * FROM review_grants ORDER BY repo,issue")]

    def auto_review(self, watch: Watch, source: dict) -> bool:
        grant = self.db.execute("SELECT * FROM review_grants WHERE repo=? AND issue=?", watch.key).fetchone()
        scope = self.db.execute("SELECT value FROM settings WHERE key=?",
                                (f"review_scope/{watch.repo}/{watch.issue}",)).fetchone()
        if (not grant or grant["project"] != watch.project or not from_connector(source)
            or not scope or json.loads(scope[0]) != watch.review_scope()):
            return False
        try:
            posted = datetime.fromisoformat(source["created_at"].replace("Z", "+00:00"))
            starts, expires = (datetime.fromisoformat(grant[k]) for k in ("starts", "expires"))
            return starts <= posted <= datetime.now(timezone.utc) < expires
        except (KeyError, AttributeError, TypeError, ValueError):
            return False

    def claim(self, keys: set[tuple[str, int]], sources=None) -> sqlite3.Row | None:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.paused():
                return None
            rows = self.db.execute("""SELECT * FROM tasks WHERE (status='approved' AND action='smoke')
                OR (status IN ('pending','approved') AND action='review') ORDER BY source""")
            for row in rows:
                key = (row["repo"], row["issue"], row["name"])
                if key[:2] not in keys:
                    continue
                if row["action"] == "review":
                    entry = (sources or {}).get((*key[:2], row["source"]))
                    if not entry:
                        continue
                    watch, source, task = entry
                    if task["action"] != "review" or revision(source) != row["digest"]:
                        continue
                    if row["status"] == "pending":
                        if not self.auto_review(watch, source):
                            continue
                        self.event(key, "review_grant_used")
                self.set_status(key, "running")
                return row
        return None

    def finish(self, key: tuple[str, int, str], result: ExecutionResult, *, record=None) -> str:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.get(key)
            if row is None or row["status"] not in {"running", "cancel_requested"}:
                raise RuntimeError("task is not running")
            status = result.status if result.status in TERMINAL_RESULTS else "session_failed"
            if (row["status"] == "cancel_requested" and status not in {"partially_published", "publication_unknown"}
                and (record is None or status != "completed")):
                status = "cancelled"
            self.set_status(key, status)
            session_id = result.session_id
            if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
                session_id = None
            self.db.execute("UPDATE tasks SET session_id=? WHERE repo=? AND issue=? AND name=?", (session_id, *key))
            if record is not None:
                record(status)
            return status

    def start_receipt(self, key: tuple[str, int, str]) -> bool:
        # Posting has no documented idempotency key. A crash or ambiguous error
        # leaves posting/unknown state for manual reconciliation, never an auto retry.
        with self.db:
            return bool(self.db.execute("""
                UPDATE tasks SET receipt='posting' WHERE repo=? AND issue=? AND name=?
                AND status='completed' AND receipt IS NULL
            """, key).rowcount)

    def finish_receipt(self, key: tuple[str, int, str], url: str | None) -> None:
        with self.db:
            self.db.execute(
                "UPDATE tasks SET receipt=?, receipt_url=? WHERE repo=? AND issue=? AND name=?",
                ("posted" if url else "unknown", url, *key),
            )
            self.event(key, "receipt_posted" if url else "receipt_unknown")

    def tasks(self) -> list[dict]:
        result = []
        for row in self.db.execute("SELECT * FROM tasks ORDER BY source"):
            task = dict(row)
            task["source_url"] = issue_url(row["repo"], row["issue"], row["source"])
            result.append(task)
        return result

    def journal(self, limit: int = 30) -> list[dict]:
        return [dict(row) for row in self.db.execute("SELECT * FROM journal ORDER BY rowid DESC LIMIT ?", (limit,))]


def poll(state: State, reader: Reader, config: Config, sources=None) -> int:
    snapshots = [(watch, reader.comments(*watch.key)) for watch in config.watches]
    if sources is not None:
        for watch, comments in snapshots:
            for source in comments:
                if data := parse(source, watch):
                    sources[(*watch.key, source["id"])] = watch, source, data
    return sum(state.scan(watch, comments) for watch, comments in snapshots)
