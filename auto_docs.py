"""Bounded, opt-in unattended Markdown delivery."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
from uuid import uuid4

from adapters import AdapterError, RunResult
from dispatcher import issue_url, parse, revision, safe_snapshot_path
import development


PRIVATE = re.compile(
    r"(?i)private[-_ ]key|-----BEGIN|github_pat_|\bgh[oprsu]_|\bsk-[A-Za-z0-9_-]{12,}|"
    r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\b(?:token|secret|password)\s*[:=]|\b[A-Z]:(?:\\|/(?!/))|@\S+\.\w+"
)


def setting(state, key):
    row = state.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def put(state, key, value):
    state.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, json.dumps(value)))


def grant_key(watch):
    return f"docs_grant/{watch.repo}/{watch.issue}"


def result_key(task):
    return "docs_result/" + "/".join(map(str, task))


def configure(state, watch, args):
    key = grant_key(watch)
    with state.db:
        if args.command == "revoke-docs":
            state.db.execute("DELETE FROM settings WHERE key=?", (key,))
        else:
            if (not watch.connector or watch.root is None or not watch.snapshot
                or not 1 <= args.minutes <= 120 or not 1 <= args.runs <= 5
                or not development.SHA.fullmatch(args.base)
                or not args.path.endswith(".md") or "\\" in args.path or not safe_snapshot_path(args.path)
                or not args.author_name.strip() or any(c in args.author_name for c in "\r\n<>")
                or not re.fullmatch(r"[^\s<>]+@[^\s<>]+", args.author_email)):
                raise ValueError("invalid document grant")
            start = datetime.now(timezone.utc)
            put(state, key, {"id": uuid4().hex, "route": watch.review_scope(), "base": args.base,
                             "path": args.path, "starts": start.isoformat(),
                             "expires": (start + timedelta(minutes=args.minutes)).isoformat(),
                             "remaining": args.runs, "publish": args.publish,
                             "author": [args.author_name, args.author_email]})
        state.event((*watch.key, "-"), args.command.replace("-", "_"))


def summary(state):
    grants = []
    results = []
    for key, raw in state.db.execute("SELECT key,value FROM settings WHERE key LIKE 'docs_%/%'"):
        data = json.loads(raw)
        if key.startswith("docs_grant/"):
            grants.append({"target": key.split("/", 1)[1], **{
                field: data[field] for field in ("path", "base", "starts", "expires", "remaining", "publish")
            }})
        elif key.startswith("docs_result/"):
            row = state.get(tuple(data["task"]))
            if row and row["status"] != "running" and data["status"] == "publishing":
                data["status"] = publication_status(data.get("stage", "pr_requested"))
            results.append(data)
    return {"docs_grants": grants, "docs_results": results}


def authorized(watch, source, payload, grant):
    if not grant or grant["route"] != watch.review_scope() or payload["path"] != grant["path"]:
        return False
    try:
        posted = datetime.fromisoformat(source["created_at"].replace("Z", "+00:00"))
        return (datetime.fromisoformat(grant["starts"]) <= posted <= datetime.now(timezone.utc)
                < datetime.fromisoformat(grant["expires"]))
    except (KeyError, AttributeError, ValueError, TypeError):
        return False


def claim(state, sources):
    with state.db:
        state.db.execute("BEGIN IMMEDIATE")
        if state.paused() or state.stop_requested():
            return None
        for row in state.db.execute("SELECT * FROM tasks WHERE action='docs' AND status='pending' ORDER BY source"):
            key = (row["repo"], row["issue"], row["name"])
            previous = setting(state, result_key(key))
            if previous and previous["status"] in {"publishing", "publication_unknown", "partially_published"}:
                continue
            entry = sources.get((*key[:2], row["source"]))
            if entry is None:
                continue
            watch, source, payload = entry
            if payload["action"] != "docs" or revision(source) != row["digest"]:
                continue
            grant = setting(state, grant_key(watch))
            if not authorized(watch, source, payload, grant) or not grant["remaining"]:
                grant = None
            else:
                grant["remaining"] -= 1
                put(state, grant_key(watch), grant)
            state.set_status(key, "running")
            return row, watch, source, payload, grant
    return None


def notify(state, writer, key, source, event, body):
    if writer is None or state.stop_requested():
        return
    marker = "docs_notice/" + "/".join(map(str, (*key, source, event)))
    with state.db:
        if setting(state, marker) is not None:
            return
        put(state, marker, "posting")
    try:
        result = writer.receipt(*key[:2], body)
    except (AdapterError, OSError):
        result = "unknown"
    with state.db:
        put(state, marker, result)
        state.event(key, "docs_notice_unknown" if result == "unknown" else f"docs_notice_{event}")
    return result


def validate(text, watch):
    body = text.strip()
    if (not 30 <= len(body) <= 8000 or not re.match(r"# [^\n]+\n", body)
        or re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", body)
        or re.search(r"(?im)^ {4}|^\t|https?://|www\.|[<>`]|\[[^\n]*\]\(", body)
        or PRIVATE.search(body) or any(re.search(rf"\b{author}\b", body) for author in watch.author_ids)):
        raise development.DevelopmentError("document_validation_failed")
    return body + "\n"


def check_current(state, reader, watch, key, old_source, payload, grant):
    comments = reader.comments(*watch.key)
    state.scan(watch, comments)
    row = state.get(key)
    current = setting(state, grant_key(watch))
    found = next((comment for comment in comments if comment["id"] == old_source["id"]), None)
    if (not row or row["status"] != "running" or state.paused() or state.stop_requested()
        or not found or parse(found, watch) != payload or revision(found) != row["digest"]
        or not current or current["id"] != grant["id"] or not authorized(watch, found, payload, current)):
        raise development.DevelopmentError("document_authorization_or_source_changed")


def create_commit(checkout, manifest, body, grant):
    rel = manifest["paths"][0]
    target = checkout / rel
    if target.parent.resolve() != target.parent or target.exists():
        raise development.DevelopmentError("document_path_not_new_or_is_redirected")
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(body)
    statuses = development.inspect_checkout(checkout, manifest)
    if statuses["paths"] != [rel] or statuses["outside_scope"] or statuses["commits"]:
        raise development.DevelopmentError("document_changed_outside_scope")
    development.git(checkout, "add", "--", rel)
    development.git(checkout, "diff", "--cached", "--check")
    author, email = grant["author"]
    development.git(checkout, "-c", f"user.name={author}", "-c", f"user.email={email}",
                    "commit", "-m", "Add authorized documentation draft")
    statuses = development.inspect_checkout(checkout, manifest)
    if (statuses["dirty"] or statuses["paths"] != [rel] or len(statuses["commits"]) != 1
        or development.git(checkout, "show", f"HEAD:{rel}") != body):
        raise development.DevelopmentError("document_commit_verification_failed")
    return statuses["head"]


def publication_status(stage):
    if stage == "branch_confirmed":
        return "partially_published"
    if stage in {"push_requested", "pr_requested"}:
        return "publication_unknown"
    return "blocked"


def run_one(state, reader, writer, executor, directory: Path, sources, emit) -> bool:
    claimed = claim(state, sources)
    if not claimed:
        return False
    row, watch, source, payload, grant = claimed
    key = (row["repo"], row["issue"], row["name"])
    link = issue_url(*key[:2], row["source"])
    info = {"task": key, "source": row["source"], "path": payload["path"]}
    result = RunResult("blocked")
    reason = "no_matching_document_grant"
    committing = False
    stage = None
    if grant:
        emit({"event": "docs_running", **info})
        try:
            notice = notify(state, writer, key, row["source"], "running",
                            f"已接取文档任务 `{key[2]}`，正在处理。 [来源]({link})")
            if grant["publish"] and (not notice or notice == "unknown"):
                raise development.DevelopmentError("bot_running_receipt_not_verified")
            check_current(state, reader, watch, key, source, payload, grant)
            documents, hashes = development.committed_snapshot(watch, grant["base"])
            info["snapshot"] = {"base": grant["base"], "sha256": hashes}
            output = executor.review(watch, payload["request"], draft=True, documents=documents)
            result = output
            reason = output.status
            if output.status == "completed":
                report = (directory / "reports" / f"{output.session_id}.md").read_text(encoding="utf-8")
                body = validate(report, watch)
                check_current(state, reader, watch, key, source, payload, grant)
                location = development.task_location(directory, *key, row["source"])
                location.mkdir(parents=True, exist_ok=False)
                manifest = development.prepare_checkout(
                    watch, location, key[2], row["source"], row["digest"], grant["base"], [grant["path"]]
                )
                checkout = (location / "checkout").resolve()
                check_current(state, reader, watch, key, source, payload, grant)
                committing = True
                info["commit"] = create_commit(checkout, manifest, body, grant)
                if grant["publish"]:
                    def checkpoint(event):
                        nonlocal stage
                        if event != "branch_confirmed":
                            check_current(state, reader, watch, key, source, payload, grant)
                        with state.db:
                            state.db.execute("BEGIN IMMEDIATE")
                            if event != "branch_confirmed":
                                current = setting(state, grant_key(watch))
                                if (not current or current["id"] != grant["id"] or not authorized(watch, source, payload, current)
                                    or state.paused() or state.stop_requested() or state.get(key)["status"] != "running"):
                                    raise development.DevelopmentError("document_authorization_or_source_changed")
                            stage = {"before_push": "push_requested", "branch_confirmed": "branch_confirmed",
                                     "before_pr": "pr_requested"}[event]
                            info["stage"] = stage
                            info["branch"] = manifest["branch"]
                            put(state, result_key(key), {**info, "status": "publishing"})
                            state.event(key, f"docs_{stage}")
                    info["pull_request"] = development.publish(checkout, manifest, info["commit"], checkpoint=checkpoint)
                reason = "draft_pr_created" if "pull_request" in info else "local_commit_created"
        except (development.DevelopmentError, AdapterError, subprocess.TimeoutExpired, OSError, ValueError) as error:
            result = RunResult(publication_status(stage), result.session_id)
            reason = error.code if isinstance(error, AdapterError) else (
                str(error) if isinstance(error, development.DevelopmentError)
                else "local_document_step_failed" if committing else "document_preflight_failed"
            )
    if result.status == "quota":
        state.pause(True)
    def record(status):
        info.update(status=status, reason=reason)
        put(state, result_key(key), info)

    status = state.finish(key, result, record=record)
    emit({"event": "docs_result", **info})
    if "pull_request" in info:
        message = f"已提交文档草稿。 [草稿 PR]({info['pull_request']})，提交 `{info['commit']}`。"
    elif status == "completed":
        message = f"文档已在本机提交，提交 `{info['commit']}`。"
    else:
        public_reason = {
            "publication_unknown": "发布结果待核对，未自动重试",
            "partially_published": "分支已推送，草稿 PR 未确认，未自动重试",
        }.get(status, f"此次未发布，原因 `{reason}`")
        message = f"任务状态为 `{status}`。{public_reason}。"
    notify(state, writer, key, row["source"], "result", message + f" [来源]({link})")
    return True
