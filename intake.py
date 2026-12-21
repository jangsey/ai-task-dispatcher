"""Task intake CLI. Execution, posting and background startup are opt-in."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from contextlib import contextmanager
from pathlib import Path
import subprocess
import time

from adapters import AdapterError, CodexExecutor, GitHub, RunResult
from dispatcher import Config, Executor, Reader, ReceiptWriter, State, issue_url, poll
import auto_docs
import worker
import development
import listener_process


def show(value) -> None:
    if isinstance(value, dict) and "event" in value:
        value = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), **value}
    print(json.dumps(value, ensure_ascii=False, indent=2), flush=True)


@contextmanager
def worker_lock(directory: Path):
    """One foreground scanner/worker per database. The OS releases a crash lock."""
    file = directory / "worker.lock"
    with file.open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise ValueError("another dispatcher is already running") from None
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise ValueError("another dispatcher is already running") from None
            yield


def worker_running(directory: Path) -> bool:
    try:
        with worker_lock(directory):
            return False
    except (OSError, ValueError):
        return True


def cycle(
    state: State, reader: Reader, config: Config, executor: Executor | None,
    writer: ReceiptWriter | None,
    *, docs_executor=None, directory: Path | None = None,
) -> bool:
    sources = {}
    try:
        new = poll(state, reader, config, sources)
    except AdapterError as error:
        show({"event": "poll_blocked", "reason": error.code})
        return False
    show({"event": "poll_ok", "new_or_updated": new, "paused": state.paused()})
    if executor and directory and worker.process(state, reader, config, writer, directory, sources, show):
        return True
    if docs_executor is not None and auto_docs.run_one(
        state, reader, writer, docs_executor, directory, sources, show
    ):
        return True
    if executor is None or state.stop_requested():
        return True
    task = state.claim({w.key for w in config.watches}, sources)
    if task is None:
        return True
    key = (task["repo"], task["issue"], task["name"])
    show({"event": "running", "task": key, "source": task["source"]})
    try:
        if task["action"] == "review":
            watch, _, payload = sources[(*key[:2], task["source"])]
            result = executor.review(watch, payload["request"])
        else:
            result = executor.run(task["action"])
    except KeyboardInterrupt:
        state.recover_worker()
        raise
    except Exception:
        # A future executor may have thrown an error containing sensitive output.
        result = RunResult("session_failed")
    receipt_allowed = not state.paused()
    try:
        poll(state, reader, config)
    except AdapterError as error:
        receipt_allowed = False
        show({"event": "post_run_poll_blocked", "reason": error.code})
    status = state.finish(key, result)
    show({"event": status, "task": key, "session_id": state.get(key)["session_id"]})
    if result.status == "quota":
        state.pause(True)
        show({"event": "paused", "reason": "codex_quota"})
    if (status == "completed" and writer is not None and receipt_allowed and not state.paused()
        and not state.stop_requested() and state.start_receipt(key)):
        body = (
            f"任务 `{task['name']}` 已完成本地只读审阅，结果保存在本机。"
            if task["action"] == "review" else f"任务 `{task['name']}` 已通过 Codex CLI 只读测试。"
        ) + (
            f" [来源评论]({issue_url(task['repo'], task['issue'], task['source'])})"
        )
        try:
            url = writer.receipt(task["repo"], task["issue"], body)
        except AdapterError as error:
            state.finish_receipt(key, None)
            show({"event": "receipt_unknown", "reason": error.code})
        else:
            state.finish_receipt(key, url)
            show({"event": "receipt_posted", "url": url})
    return True


def handle_development(args, state: State, config: Config, directory: Path) -> int:
    watch = next((entry for entry in config.watches if entry.key == (args.repo.lower(), args.issue)), None)
    if watch is None or watch.project is None:
        raise development.DevelopmentError("project_route_not_configured")
    location = development.task_location(directory, watch.repo, watch.issue, args.task, args.comment)
    if args.command == "dev-prepare":
        location.mkdir(parents=True, exist_ok=True)
    reader = GitHub(config.pwsh, config.auth_script, config.credential_dir, config.expected_bot)
    with worker_lock(location):
        if args.command == "dev-prepare":
            show(development.prepare(state, reader, watch, location, args))
            return 0
        manifest, payload = development.approved_manifest(state, reader, watch, location, args)
        checkout = location / "checkout"
        if args.command == "dev-open":
            return development.open_codex(config.codex, checkout, manifest, payload)
        if args.command == "dev-check":
            result = development.inspect_checkout(checkout, manifest)
            show(result)
            return int(bool(result["outside_scope"]))
        show({"event": "draft_pr", "url": development.publish(checkout, manifest, args.head)})
        return 0


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, default=Path.home() / ".ai-workspace-task-intake")
    actions = parser.add_subparsers(dest="command", required=True)
    for name in ("once", "watch", "start-background"):
        run = actions.add_parser(name)
        run.add_argument("--execute", action="store_true", help="run approved tasks and configured Connector development jobs")
        run.add_argument("--run-docs", action="store_true", help="process explicitly authorized documentation tasks")
        run.add_argument("--post-receipts", action="store_true", help="post verified Bot updates")
        if name != "once":
            run.add_argument("--minutes", type=int)
        if name == "watch":
            run.add_argument("--startup-token", help=argparse.SUPPRESS)
    for name in ("status", "pause", "resume", "stop"):
        actions.add_parser(name)
    for name in ("grant-review", "revoke-review"):
        command = actions.add_parser(name)
        command.add_argument("repo")
        command.add_argument("issue", type=int)
        if name == "grant-review":
            command.add_argument("minutes", type=int)
    for name in ("grant-docs", "revoke-docs"):
        command = actions.add_parser(name)
        command.add_argument("repo")
        command.add_argument("issue", type=int)
        if name == "grant-docs":
            command.add_argument("minutes", type=int)
            command.add_argument("--base", required=True)
            command.add_argument("--path", required=True)
            command.add_argument("--author-name", required=True)
            command.add_argument("--author-email", required=True)
            command.add_argument("--runs", type=int, default=1)
            command.add_argument("--publish", action="store_true")
    for name in ("approve", "cancel"):
        command = actions.add_parser(name)
        command.add_argument("repo")
        command.add_argument("issue", type=int)
        command.add_argument("task")
        if name == "approve":
            command.add_argument("comment", type=int)
            command.add_argument("digest")
    for name in ("dev-prepare", "dev-open", "dev-check", "dev-publish"):
        command = actions.add_parser(name)
        command.add_argument("repo")
        command.add_argument("issue", type=int)
        command.add_argument("task")
        command.add_argument("comment", type=int)
        if name == "dev-prepare":
            command.add_argument("digest")
            command.add_argument("--base", required=True)
            command.add_argument("--path", action="append", required=True)
        if name == "dev-publish":
            command.add_argument("--head", required=True)
    return parser, parser.parse_args()


def main() -> int:
    parser, args = parse_args()
    try:
        config = Config.load(args.config)
    except (OSError, ValueError):
        parser.error("cannot read configuration or configuration is invalid")
    directory = args.state_dir.resolve()
    if any((parent / ".git").exists() for parent in (directory, *directory.parents)):
        parser.error("state-dir must sit outside Git checkouts")
    state = State(directory / "inbox.sqlite3")
    try:
        if args.command.startswith("dev-"):
            return handle_development(args, state, config, directory)
        elif args.command == "status":
            show({"running": worker_running(directory), "paused": state.paused(), "stop_requested": state.stop_requested(),
                  "grants": state.grants(), "tasks": state.tasks(), "journal": state.journal(),
                  "deliveries": worker.deliveries(state), **auto_docs.summary(state)})
        elif args.command in {"pause", "resume"}:
            state.pause(args.command == "pause")
            show({"paused": state.paused()})
        elif args.command == "stop":
            state.request_stop(True)
            show({"stop_requested": True})
        elif args.command in {"grant-review", "revoke-review"}:
            watch = next((entry for entry in config.watches if entry.key == (args.repo.lower(), args.issue)), None)
            if watch is None:
                parser.error("target is outside config")
            state.grant(watch, args.minutes if args.command == "grant-review" else None)
            show({"grants": state.grants()})
        elif args.command in {"grant-docs", "revoke-docs"}:
            watch = next((entry for entry in config.watches if entry.key == (args.repo.lower(), args.issue)), None)
            if watch is None:
                parser.error("target is outside config")
            auto_docs.configure(state, watch, args)
            show(auto_docs.summary(state))
        elif args.command in {"approve", "cancel"}:
            key = (args.repo.lower(), args.issue, args.task)
            if key[:2] not in {watch.key for watch in config.watches}:
                parser.error("target is outside config")
            if args.command == "approve":
                changed = state.approve(key, args.comment, args.digest)
            else:
                changed = state.cancel(key)
            show({"changed": changed, "task": key})
            return 0 if changed else 1
        else:
            if args.post_receipts and not (args.execute or args.run_docs):
                parser.error("--post-receipts requires --execute or --run-docs")
            minutes = getattr(args, "minutes", None)
            if minutes is not None and not 1 <= minutes <= 120:
                parser.error("--minutes must be between 1 and 120")
            if args.command == "start-background":
                if worker_running(directory):
                    show({"event": "worker_already_running"})
                    return 1
                code, event, _worker = listener_process.start(args, directory, Path(__file__))
                show(event)
                return code
            reader = GitHub(config.pwsh, config.auth_script, config.credential_dir, config.expected_bot)
            executor = CodexExecutor(config.codex, directory / "scratch") if args.execute or args.run_docs else None
            if args.run_docs or args.execute:
                os.environ["GIT_TERMINAL_PROMPT"] = "0"
                os.environ["GH_PROMPT_DISABLED"] = "1"
            token = getattr(args, "startup_token", None)
            ready = listener_process.launch_path(directory, token) if token else None
            deadline = time.monotonic() + minutes * 60 if minutes else None
            with worker_lock(directory):
                if ready and not listener_process.wait_for_ack(ready):
                    show({"event": "startup_not_acknowledged"})
                    return 1
                state.request_stop(False)
                if executor is not None:
                    recovered = state.recover_worker()
                    if recovered:
                        show({"event": "interrupted_on_restart", "count": recovered})
                delay = config.interval
                while True:
                    if deadline is not None and time.monotonic() >= deadline:
                        show({"event": "duration_elapsed"})
                        return 0
                    ok = cycle(state, reader, config, executor if args.execute else None,
                               reader if args.post_receipts else None,
                               docs_executor=executor if args.run_docs else None, directory=directory)
                    if args.command == "once":
                        return 0 if ok else 1
                    delay = config.interval if ok else min(300, delay * 2)
                    for _ in range(delay):
                        if state.stop_requested():
                            show({"event": "stopped"})
                            return 0
                        if deadline is not None and time.monotonic() >= deadline:
                            break
                        time.sleep(1)
        return 0
    except KeyboardInterrupt:
        show({"event": "stopped"})
        return 130
    except (AdapterError, development.DevelopmentError) as error:
        show({"event": "operation_blocked", "reason": str(error)})
        return 1
    except subprocess.TimeoutExpired:
        show({"event": "operation_blocked", "reason": "subprocess_timeout"})
        return 1
    except (OSError, ValueError):
        show({"event": "local_dispatcher_unavailable"})
        return 1
    finally:
        state.close()


if __name__ == "__main__":
    raise SystemExit(main())
