"""Explicit, manually controlled Windows worker startup."""

import os
from pathlib import Path
import re
import subprocess
import sys
import time
from uuid import uuid4


def launch_path(directory: Path, token: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("invalid launch token")
    return directory / f"listener-{token}.ready"


def wait_for_ack(ready: Path, *, timeout=12) -> bool:
    with ready.open("x", encoding="ascii") as marker:
        marker.write(str(os.getpid()))
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if ready.with_suffix(".ack").is_file():
            return True
        time.sleep(0.05)
    return False


def stop_unconfirmed(process) -> bool:
    try:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return process.poll() is not None
    return True


def start(args, directory: Path, script: Path, *, timeout=10) -> tuple[int, dict, subprocess.Popen | None]:
    if sys.platform != "win32":
        return 1, {"event": "background_requires_windows"}, None
    token = uuid4().hex
    ready = launch_path(directory, token)
    log = directory / f"listener-{token}.log"
    command = [sys.executable, "-B", str(script.resolve()), "--config", str(args.config.resolve()),
               "--state-dir", str(directory), "watch",
               "--startup-token", token]
    if args.minutes is not None:
        command.extend(['--minutes', str(args.minutes)])
    if args.execute:
        command.append("--execute")
    if getattr(args, "run_docs", False):
        command.append("--run-docs")
    if args.post_receipts:
        command.append("--post-receipts")
    with log.open("xb") as output:
        process = subprocess.Popen(
            command, cwd=directory, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
            env={**os.environ, "PYTHONUTF8": "1"},
        )
    info = {"pid": process.pid, "log": str(log), "minutes": args.minutes}
    until = time.monotonic() + timeout
    acknowledged = False
    check_failed = False
    try:
        while time.monotonic() < until:
            if process.poll() is not None:
                return 1, {"event": "background_exited", **info}, process
            if (ready.is_file() and ready.read_text(encoding="ascii") == str(process.pid)
                and time.monotonic() < until):
                ready.with_suffix(".ack").touch(exist_ok=False)
                acknowledged = True
                return 0, {"event": "background_started", **info}, process
            time.sleep(0.05)
    except OSError:
        check_failed = True
    finally:
        if not acknowledged:
            stopped = stop_unconfirmed(process)
    if not stopped:
        event = "background_start_unconfirmed_no_ack"
    else:
        event = "background_start_check_failed_stopped" if check_failed else "background_start_timeout_stopped"
    return 1, {"event": event, **info}, process
