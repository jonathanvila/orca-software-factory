#!/usr/bin/env python3
"""End-to-end tests for the one-command factory workflow using a fake Orca CLI.

These tests use a mock HTTP server for GitHub/Jira/GitLab/notification
endpoints, a real temporary git repository, a local bare remote (wired via git
insteadOf), and a stateful fake `orca-ide` that simulates supervised workers
writing phase artifacts and modifying the implementation worktree.
"""

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FACTORY_REPO = Path(__file__).resolve().parent.parent

FAKE_ORCA = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path

STATE = Path(os.environ["FAKE_ORCA_STATE"])
SCENARIO_PATH = Path(os.environ.get("FAKE_ORCA_SCENARIO", str(STATE) + ".scenario"))
STATE.parent.mkdir(parents=True, exist_ok=True)
if STATE.is_file():
    data = json.loads(STATE.read_text())
else:
    data = {"tasks": {}, "dispatches": {}, "gates": {}, "worktrees": [], "seq": 0}
try:
    scenario = json.loads(SCENARIO_PATH.read_text()) if SCENARIO_PATH.is_file() else {}
except Exception:
    scenario = {}


def save():
    STATE.write_text(json.dumps(data, indent=2))


def save_scenario():
    SCENARIO_PATH.write_text(json.dumps(scenario, indent=2))


def next_id(prefix):
    data["seq"] = int(data.get("seq", 0)) + 1
    return f"{prefix}_{data['seq']}"


def out(obj, code=0):
    print(json.dumps(obj))
    sys.exit(code)


args = sys.argv[1:]
# Top-level worktree/repo commands
if args[:1] == ["worktree"] and len(args) > 1 and args[1] == "ps":
    target = os.environ.get("FAKE_ORCA_TARGET", "")
    wts = []
    if target:
        wts.append({"path": target, "worktreeId": "main", "branch": "refs/heads/main"})
    wts.extend(data.get("worktrees", []))
    out({"ok": True, "result": {"worktrees": wts}})
if args[:1] == ["repo"] and len(args) > 1 and args[1] == "add":
    out({"ok": True, "result": {"added": True}})
if args[:1] == ["worktree"] and len(args) > 1 and args[1] == "create":
    def opt(name, default=None):
        return args[args.index(name) + 1] if name in args else default
    repo = opt("--repo", "").replace("path:", "")
    name = opt("--name")
    branch = opt("--branch")
    base = opt("--base-branch", "main")
    wt_path = Path(os.environ["FAKE_ORCA_WORKTREES"]) / name
    if not wt_path.exists():
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        exists = subprocess.run(
            ["git", "-C", repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]
        ).returncode == 0
        cmd = ["git", "-C", repo, "worktree", "add"]
        if exists:
            cmd += [str(wt_path), branch]
        else:
            cmd += ["-b", branch, str(wt_path), base]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            out({"ok": False, "error": {"code": "worktree_failed", "message": r.stderr}}, 1)
    wt = {"path": str(wt_path), "branch": f"refs/heads/{branch}", "id": f"wt_{name}"}
    data.setdefault("worktrees", [])
    if not any(w.get("path") == str(wt_path) for w in data["worktrees"]):
        data["worktrees"].append(wt)
    save()
    out({"ok": True, "result": {"worktree": wt}})

if args[:1] != ["orchestration"]:
    out({"ok": False, "error": {"code": "invalid_argument", "message": f"unsupported args {args}"}}, 2)

cmd = args[1] if len(args) > 1 else ""
rest = args[2:]


def opt(name, default=None):
    return rest[rest.index(name) + 1] if name in rest else default


if cmd == "run-create":
    out({"ok": True, "result": {"runId": "run_test_001", "objective": opt("--objective", "")}})

if cmd == "task-create":
    title = opt("--task-title", "task")
    spec_file = opt("--spec-file")
    spec = Path(spec_file).read_text() if spec_file else opt("--spec", "")
    tid = next_id("task")
    data["tasks"][tid] = {
        "id": tid, "task_title": title, "display_name": title, "spec": spec,
        "status": "ready", "result": None,
        "created_at": f"2026-01-01T00:00:{int(data.get('seq', 0)) % 60:02d}",
    }
    save()
    out({"ok": True, "result": {"taskId": tid, "status": "ready"}})

if cmd == "task-list":
    tasks = list(data["tasks"].values())
    out({"ok": True, "result": {"tasks": tasks, "runId": opt("--run", "run_test_001")}})

if cmd == "worker-start":
    tid = opt("--task")
    worktree = (opt("--worktree") or "").replace("path:", "")
    model = opt("--model", "")
    did = next_id("ctx")
    data["dispatches"][did] = {
        "dispatchId": did, "taskId": tid, "model": model, "worktree": worktree,
        "state": "working", "polls": 0,
    }
    data["tasks"][tid]["status"] = "dispatched"
    save()
    out({"ok": True, "result": {"dispatchId": did, "taskId": tid, "state": "ready"}})

if cmd == "dispatch-show":
    tid = opt("--task")
    matches = [d for d in data["dispatches"].values() if d["taskId"] == tid]
    if not matches:
        out({"ok": False, "error": {"code": "not_found", "message": "no dispatch"}}, 1)
    out({"ok": True, "result": {"dispatchId": matches[-1]["dispatchId"], "taskId": tid}})

if cmd == "worker-list":
    out({"ok": True, "result": {"workers": list(data["dispatches"].values())}})

if cmd == "worker-show":
    did = opt("--dispatch")
    d = data["dispatches"].get(did)
    if not d:
        out({"ok": False, "error": {"code": "not_found", "message": "no dispatch"}}, 1)
    if d["state"] == "working":
        d["polls"] = int(d.get("polls", 0)) + 1
        tid = d["taskId"]
        task = data["tasks"][tid]
        try:
            scenario = json.loads(SCENARIO_PATH.read_text()) if SCENARIO_PATH.is_file() else {}
        except Exception:
            scenario = {}
        phase = None
        odir = None
        spec = task["spec"]
        for line in spec.splitlines():
            if line.startswith("Phase: "):
                phase = line.split(": ", 1)[1].strip()
            elif line.startswith("Output directory: "):
                odir = Path(line.split(": ", 1)[1].strip())
        if phase is None or odir is None:
            raise RuntimeError("worker spec is missing Phase or Output directory")
        if scenario.get("hold_phase") == phase:
            save()
            out({"ok": True, "result": {"dispatchId": did, "taskId": d["taskId"], "state": "working"}})
        odir.mkdir(parents=True, exist_ok=True)

        def write_json(name, obj):
            (odir / name).write_text(json.dumps(obj, indent=2))

        if scenario.get("fail_worker_phase") == phase:
            task["status"] = "failed"
            task["result"] = json.dumps({
                "provenance": "worker_report", "outcome": "failed",
                "body": "simulated worker failure",
            })
            d["state"] = "failed"
            save()
            out({"ok": True, "result": {
                "dispatchId": did, "taskId": d["taskId"], "state": "failed",
            }})
        qphase = scenario.get("questions_phase")
        if phase == "sdd_drafting":
            draft = (
                "# SDD PROJ-123\n\n"
                "FR-1: app.txt contains feature.\n\n"
                "## Technical proposal\n\n"
                "[AI proposal: confirm] Keep the feature implementation in app.txt.\n\n"
                "![Screenshot](assets/screen.png)\n"
            )
            if "## Feedback that must be addressed" in spec:
                draft += "\nREDRAFTED\n"
            (odir / "sdd-draft.md").write_text(draft)
            write_json("drafting.json", {
                "status": "DRAFTED", "summary": "Drafted the SDD",
                "artifacts": ["sdd-draft.md", "drafting.json"],
                "evidence": ["Repository app.txt and the PO SDD were reviewed"],
                "questions": [], "proposed_sections": ["Technical proposal"],
                "open_questions": [],
            })
        elif phase == "spec_validation":
            questions_until = scenario.get("questions_until_sdd_contains")
            frozen_sdd = None
            for line in spec.splitlines():
                if line.startswith("Frozen SDD snapshot: "):
                    frozen_sdd = Path(line.split(": ", 1)[1].strip())
                    break
            missing_sdd_clarification = bool(
                questions_until and (
                    frozen_sdd is None or not frozen_sdd.is_file()
                    or questions_until not in frozen_sdd.read_text()
                )
            )
            if missing_sdd_clarification or (
                qphase == phase and "Human answers to previous questions" not in spec
            ):
                write_json("validation_report.json", {
                    "status": "QUESTIONS", "summary": "Need clarification",
                    "artifacts": ["validation_report.json", "questions.md"],
                    "evidence": ["issue snapshot checked"],
                    "questions": [{"id": "Q1", "question": "Which behavior?", "blocking": True}],
                    "requirements": [], "acceptance_criteria": [],
                })
                (odir / "questions.md").write_text("# Questions\n\n1. Which behavior?\n")
            else:
                write_json("validation_report.json", {
                    "status": "PASS", "summary": "Spec valid",
                    "artifacts": ["validation_report.json", "questions.md"],
                    "evidence": ["issue and SDD snapshots reviewed"], "questions": [],
                    "requirements": [{"id": "R1", "description": "Implement feature"}],
                    "acceptance_criteria": [
                        {"id": "AC1", "requirement_id": "R1", "criterion": "tests pass"}
                    ],
                })
                (odir / "questions.md").write_text("# Questions\n\nNone.\n")
        elif phase == "feasibility":
            (odir / "feasibility-report.md").write_text("# Feasibility\n\nPASS.\n")
            write_json("feasibility.json", {
                "status": "PASS", "summary": "Feasible",
                "artifacts": ["feasibility-report.md", "feasibility.json"],
                "evidence": ["app.txt and tests inspected"], "questions": [],
                "repository_scan": "Scanned repository files",
                "affected_components": ["app.txt"], "risks": ["Low risk"], "blockers": [],
            })
        elif phase == "planning":
            (odir / "technical-plan.md").write_text("# Technical plan\n\n1. Update app.txt\n")
            write_json("plan.json", {
                "status": "READY", "summary": "Update app.txt to feature",
                "artifacts": ["technical-plan.md", "plan.json"],
                "evidence": ["plan derived from SDD"], "questions": [],
                "implementation_steps": ["Update app.txt"],
                "test_plan": "Run unittest suite",
                "test_commands": scenario.get("test_commands") or [
                    "python3 -m unittest discover -s tests"
                ],
                "rollback_or_migration_plan": "Revert the branch commit",
                "requirements_traceability": [{"requirement": "FR-1", "steps": [1]}],
            })
        elif phase == "implementation":
            n = int(scenario.get("impl_runs", 0)) + 1
            scenario["impl_runs"] = n
            save_scenario()
            if not scenario.get("implementation_no_change"):
                wt = Path(d["worktree"])
                if n <= int(scenario.get("impl_wrong_times", 0)):
                    content = "broken\n"
                elif "## Feedback that must be addressed" in spec or "CHANGES_REQUESTED" in spec:
                    content = "feature fixed\n"
                else:
                    content = "feature\n"
                (wt / "app.txt").write_text(content)
            (odir / "implementation-report.md").write_text("# Implementation report\n\nUpdated app.txt.\n")
            write_json("changed-files.json", {
                "status": "DONE", "summary": "Updated app.txt",
                "artifacts": ["implementation-report.md", "changed-files.json"],
                "evidence": ["app.txt updated"], "questions": [],
                "changed_files": ["app.txt"],
            })
        elif phase == "independent_review":
            left = int(scenario.get("review_changes_left", 0))
            if left > 0:
                scenario["review_changes_left"] = left - 1
                save_scenario()
                write_json("review.json", {
                    "status": "CHANGES_REQUESTED", "summary": "Fix requested",
                    "artifacts": ["review-report.md", "review.json"],
                    "evidence": ["app.txt:1 diff inspected"], "questions": [],
                    "reviewer": {
                        "model": d.get("model"),
                        "provider": str(d.get("model", "")).split("/")[0],
                    },
                    "requirement_traceability": [{"requirement": "FR-1", "status": "needs fix"}],
                    "findings": [{
                        "severity": "high", "file": "app.txt", "line": 1,
                        "description": "Needs fix", "required_change": "Update app.txt",
                    }],
                })
                (odir / "review-report.md").write_text("# Review\n\nChanges requested.\n")
            else:
                write_json("review.json", {
                    "status": "APPROVED", "summary": "Approved",
                    "artifacts": ["review-report.md", "review.json"],
                    "evidence": ["app.txt:1 diff and tests verified"], "questions": [],
                    "reviewer": {
                        "model": d.get("model"),
                        "provider": str(d.get("model", "")).split("/")[0],
                    },
                    "requirement_traceability": [{"requirement": "FR-1", "status": "covered"}],
                    "findings": [],
                })
                (odir / "review-report.md").write_text("# Review\n\nApproved.\n")
        else:
            raise RuntimeError(f"unknown phase {phase}")
        task["status"] = "completed"
        task["result"] = json.dumps({
            "provenance": "worker_report", "outcome": "succeeded",
            "body": f"{phase} simulated done",
        })
        d["state"] = "succeeded"
        save()
    out({"ok": True, "result": {"dispatchId": did, "taskId": d["taskId"], "state": d["state"]}})

if cmd == "worker-stop":
    did = opt("--dispatch")
    if did in data["dispatches"]:
        data["dispatches"][did]["state"] = "stopped"
        save()
    out({"ok": True, "result": {"stopped": True}})

if cmd == "gate-create":
    task = opt("--task", "")
    q = opt("--question", "")
    options = json.loads(opt("--options", "[]"))
    gid = next_id("gate")
    data["gates"][gid] = {
        "id": gid, "gateId": gid, "taskId": task, "question": q,
        "options": options, "status": "pending", "resolution": None,
    }
    save()
    out({"ok": True, "result": {"gateId": gid, "id": gid}})

if cmd == "gate-list":
    out({"ok": True, "result": {"gates": list(data["gates"].values())}})

if cmd == "gate-resolve":
    gid = opt("--id")
    res = opt("--resolution", "")
    g = data["gates"].get(gid)
    if not g:
        out({"ok": False, "error": {"code": "not_found", "message": "gate not found"}}, 1)
    g["status"] = "resolved"
    g["resolution"] = res
    save()
    out({"ok": True, "result": {"id": gid, "status": "resolved", "resolution": res}})

out({"ok": False, "error": {"code": "invalid_argument", "message": f"unknown orchestration command {cmd}"}}, 2)
'''


class MockServer:
    def __init__(self, fail_notification_times=0, jira_attachments=None,
                 fail_jira_attachment_times=0):
        self.log = []
        self.requests = []
        self.prs = []
        self.mrs = []
        self.fail_notification_times = fail_notification_times
        self.fail_jira_attachment_times = fail_jira_attachment_times
        self.jira_attachment_data = {}
        self.jira_attachment_uploads = []
        self.issues = {
            "1": {
                "title": "Add feature", "state": "open",
                "html_url": "https://github.com/acme/widgets/issues/1",
                "user": {"login": "alice"}, "assignees": [],
                "labels": [{"name": "feature"}],
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-02T00:00:00Z",
                "body": "Implement feature in app.txt",
            }
        }
        self.jira_issue = {
            "key": "PROJ-123",
            "fields": {
                "summary": "Add feature",
                "description": "Implement feature in app.txt",
                "status": {"name": "Open"},
                "issuetype": {"name": "Story"},
                "priority": {"name": "High"},
                "reporter": {"displayName": "Alice"},
                "labels": ["feature"],
                "issuelinks": [],
                "attachment": [],
                "created": "2026-01-01T00:00:00.000+0000",
                "updated": "2026-01-02T00:00:00.000+0000",
            },
        }
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send_json(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def send_bytes(self, code, content, content_type="application/octet-stream"):
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def do_GET(self):
                parent.requests.append(("GET", self.path, dict(self.headers)))
                path = urllib.parse.urlsplit(self.path).path
                if path.startswith("/secure/attachment/"):
                    attachment_id = path.split("/")[3] if len(path.split("/")) > 3 else ""
                    content = parent.jira_attachment_data.get(attachment_id)
                    if content is None:
                        self.send_json(404, {"message": "attachment not found"})
                    else:
                        self.send_bytes(200, content[0], content[1])
                elif path.startswith("/repos/acme/widgets/issues/") and path.endswith("/comments"):
                    self.send_json(200, [{
                        "user": {"login": "bob"},
                        "created_at": "2026-01-03T00:00:00Z",
                        "body": "Please proceed",
                    }])
                elif path.startswith("/repos/acme/widgets/issues/"):
                    num = path.rsplit("/", 1)[-1]
                    if num in parent.issues:
                        self.send_json(200, parent.issues[num])
                    else:
                        self.send_json(404, {"message": "not found"})
                elif path == "/repos/acme/widgets/pulls":
                    self.send_json(200, parent.prs)
                elif path.startswith("/api/v4/projects/") and path.endswith("/merge_requests"):
                    self.send_json(200, parent.mrs)
                elif path == "/rest/api/2/issue/PROJ-123":
                    self.send_json(200, parent.jira_issue)
                elif path == "/rest/api/2/issue/PROJ-123/comment":
                    self.send_json(200, {"values": [], "total": 0})
                else:
                    self.send_json(404, {"message": f"not found {path}"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw_bytes = self.rfile.read(length)
                try:
                    raw = raw_bytes.decode("utf-8")
                    body = json.loads(raw) if raw else {}
                except Exception:
                    body = raw_bytes
                parent.requests.append(("POST", self.path, dict(self.headers), body))
                path = urllib.parse.urlsplit(self.path).path
                if path == "/rest/api/2/issue/PROJ-123/attachments":
                    if parent.fail_jira_attachment_times > 0:
                        parent.fail_jira_attachment_times -= 1
                        self.send_json(500, {"error": "simulated Jira attachment failure"})
                    else:
                        match = re.search(rb'filename="([^"]+)"', raw_bytes)
                        filename = match.group(1).decode("utf-8") if match else "approved.md"
                        parent.jira_attachment_uploads.append((filename, raw_bytes))
                        self.send_json(200, [{"id": "9001", "filename": filename}])
                elif path == "/rest/api/2/issue/PROJ-123/comment":
                    self.send_json(201, {"id": "7001"})
                elif path == "/repos/acme/widgets/pulls":
                    num = len(parent.prs) + 1
                    pr = {
                        "number": num,
                        "html_url": f"https://github.com/acme/widgets/pull/{num}",
                        "title": body.get("title"), "state": "open",
                        "head": {"ref": body.get("head")},
                        "base": {"ref": body.get("base")},
                    }
                    parent.prs.append(pr)
                    self.send_json(201, pr)
                elif path.startswith("/api/v4/projects/") and path.endswith("/merge_requests"):
                    iid = len(parent.mrs) + 1
                    mr = {
                        "iid": iid, "id": 100 + iid,
                        "web_url": f"https://gitlab.example/acme/widgets/-/merge_requests/{iid}",
                        "title": body.get("title"), "state": "opened",
                        "source_branch": body.get("source_branch"),
                        "target_branch": body.get("target_branch"),
                    }
                    parent.mrs.append(mr)
                    self.send_json(201, mr)
                elif path in ("/googlechat", "/teams") or (
                    path.startswith("/bot") and path.endswith("/sendMessage")
                ):
                    if parent.fail_notification_times > 0:
                        parent.fail_notification_times -= 1
                        self.send_json(500, {"error": "simulated webhook failure"})
                    else:
                        if path == "/teams":
                            self.send_json(200, "1")
                        elif path.startswith("/bot"):
                            self.send_json(200, {"ok": True, "result": {"message_id": 42}})
                        else:
                            self.send_json(200, {"name": "spaces/AAA/messages/msg-1"})
                else:
                    self.send_json(404, {"message": f"not found {path}"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        for index, item in enumerate(jira_attachments or [], start=1):
            attachment_id = str(item.get("id") or index)
            filename = str(item.get("filename") or f"attachment-{index}.bin")
            mime_type = str(item.get("mime_type") or item.get("mimeType") or "application/octet-stream")
            content = item.get("content", b"")
            if isinstance(content, str):
                content = content.encode("utf-8")
            self.jira_attachment_data[attachment_id] = (content, mime_type)
            self.jira_issue["fields"]["attachment"].append({
                "id": attachment_id,
                "filename": filename,
                "mimeType": mime_type,
                "size": len(content),
                "created": item.get("created") or f"2026-01-01T00:00:{index:02d}.000+0000",
                "author": {"displayName": item.get("author") or "Product Owner"},
                "content": (
                    f"http://127.0.0.1:{self.port}/secure/attachment/"
                    f"{urllib.parse.quote(attachment_id)}/{urllib.parse.quote(filename)}"
                ),
            })
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


def run_cmd(cmd, cwd, env, check=True, timeout=120):
    proc = subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True, timeout=timeout)
    if check and proc.returncode != 0:
        print("FAILED CMD:", cmd)
        print("STDOUT:", proc.stdout)
        print("STDERR:", proc.stderr)
        raise AssertionError(f"command failed rc={proc.returncode}: {cmd}")
    return proc


def _save_json(path, obj):
    Path(path).write_text(json.dumps(obj, indent=2))


def _load_json(path):
    return json.loads(Path(path).read_text())


def wait_for(predicate, timeout=10, interval=0.05, description="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {description}")


@contextlib.contextmanager
def scenario_env(name, scenario=None, config_extra=None, origin_url="https://github.com/acme/widgets.git",
                 issue="1", fail_notification_times=0, sdd_rel="docs/specs/001-feature.md",
                 jira_attachments=None, fail_jira_attachment_times=0):
    server = MockServer(
        fail_notification_times=fail_notification_times,
        jira_attachments=jira_attachments,
        fail_jira_attachment_times=fail_jira_attachment_times,
    )
    base = Path(tempfile.mkdtemp(prefix=f"factory-{name}-", dir="/tmp/opencode"))
    try:
        factory = base / "factory"
        factory.mkdir()
        for item in ["adapters", "scripts", "factory-spec", "config"]:
            shutil.copytree(FACTORY_REPO / item, factory / item)
        for rel in ["adapters/orca/bin/factory-start", "adapters/orca/bin/factory-resume",
                    "adapters/orca/bin/start-spec-validator"]:
            (factory / rel).chmod(0o755)
        for rel in ["scripts/factory_coordinator.py", "scripts/publish_scm.py",
                    "scripts/fetch_issue.py", "scripts/find_sdd.py", "scripts/jira_sdd.py",
                    "scripts/notify.py"]:
            (factory / rel).chmod(0o755)
        bin_dir = base / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "orca-ide"
        fake.write_text(FAKE_ORCA)
        fake.chmod(0o755)
        orca_state = base / "orca-state.json"
        scenario_file = base / "scenario.json"
        _save_json(scenario_file, scenario or {})

        config = {
            "GITHUB_TOKEN": "test-gh-token",
            "GITHUB_HOST": "github.com",
            "GITHUB_API_URL": "http://127.0.0.1:{port}",
            "GITLAB_TOKEN": "test-gl-token",
            "GITLAB_BASE_URL": "https://gitlab.example",
            "JIRA_BASE_URL": "http://127.0.0.1:{port}",
            "JIRA_TOKEN": "test-jira-token",
            "NOTIFICATION_PROVIDER": "google_chat",
            "GOOGLE_CHAT_WEBHOOK_URL": "http://127.0.0.1:{port}/googlechat",
            "DEFAULT_BASE_BRANCH": "main",
            "FACTORY_POLL_INTERVAL_SECONDS": "0.01",
            "FACTORY_BACKOFF_SECONDS": "0",
            "FACTORY_PHASE_TIMEOUT_SECONDS": "20",
        }
        for key, value in (config_extra or {}).items():
            if value is None:
                config.pop(key, None)
            else:
                config[key] = value
        env_file = factory / "config" / "factory.env"
        env_file.write_text("\n".join(
            f"{key}={str(value).replace('{port}', str(server.port))}"
            for key, value in config.items()
        ) + "\n")

        target = base / "widgets"
        run_cmd(["git", "init", "-q", "-b", "main", str(target)], cwd=base, env=os.environ)
        run_cmd(["git", "-C", str(target), "remote", "add", "origin", origin_url],
                cwd=base, env=os.environ)
        sdd_path = target / sdd_rel if sdd_rel else None
        if sdd_path:
            sdd_path.parent.mkdir(parents=True, exist_ok=True)
            sdd_path.write_text("# Spec 001\n\nFR-1: app.txt contains feature.\n")
        (target / "app.txt").write_text("base\n")
        (target / "tests").mkdir()
        (target / "tests/test_app.py").write_text(
            "import unittest\nfrom pathlib import Path\n\nclass T(unittest.TestCase):\n"
            "    def test_feature(self):\n"
            "        self.assertIn('feature', Path('app.txt').read_text())\n"
        )
        run_cmd(["git", "-C", str(target), "add", "."], cwd=base, env=os.environ)
        run_cmd(["git", "-C", str(target), "-c", "user.name=T", "-c", "user.email=t@e",
                 "commit", "-qm", "init"], cwd=base, env=os.environ)
        bare = base / "remote.git"
        run_cmd(["git", "init", "-q", "--bare", str(bare)], cwd=base, env=os.environ)

        env = {
            k: v for k, v in os.environ.items()
            if not k.startswith((
                "GITHUB_", "GITLAB_", "JIRA_", "NOTIFICATION_", "TEAMS_", "GOOGLE_",
                "TELEGRAM_", "FACTORY_", "FAKE_ORCA_", "GIT_CONFIG_",
            ))
        }
        env.update({
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FACTORY_ENV_FILE": str(env_file),
            "FAKE_ORCA_STATE": str(orca_state),
            "FAKE_ORCA_SCENARIO": str(scenario_file),
            "FAKE_ORCA_TARGET": str(target),
            "FAKE_ORCA_WORKTREES": str(base / "worktrees"),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.file://{bare}.insteadOf",
            "GIT_CONFIG_VALUE_0": origin_url,
        })
        # Run namespace is derived from the origin host/repo, not the protocol.
        parsed = urllib.parse.urlsplit(origin_url)
        host = parsed.hostname or parsed.netloc
        path = parsed.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        # Match factory-common.sh: host is without port; GitLab/GitHub path as-is.
        repo_id = f"{host.lower()}__{path.replace('/', '__')}"
        run_dir = factory / ".factory" / "runs" / repo_id / issue.replace("#", "")
        ctx = {
            "base": base, "factory": factory, "target": target, "bare": bare,
            "env": env, "server": server, "run_dir": run_dir, "issue": issue,
            "orca_state": orca_state, "scenario_file": scenario_file,
            "sdd_path": sdd_path, "config": config,
        }
        yield ctx
    finally:
        server.close()
        if not os.environ.get("FACTORY_TEST_KEEP"):
            shutil.rmtree(base, ignore_errors=True)


def start(c, *extra, check=True):
    # Deliberately omit --objective: workdir + issue must be sufficient.
    cmd = [
        "adapters/orca/bin/factory-start",
        "--workdir", str(c["target"]), "--issue", c["issue"],
    ] + list(extra)
    return run_cmd(cmd, cwd=c["factory"], env=c["env"], check=check)


def resume(c, *args, check=True):
    cmd = [
        "adapters/orca/bin/factory-resume",
        "--workdir", str(c["target"]), "--issue", c["issue"],
    ] + list(args)
    return run_cmd(cmd, cwd=c["factory"], env=c["env"], check=check)


def state(c):
    return _load_json(c["run_dir"] / "state.json")


def orca_state(c):
    p = c["orca_state"]
    return _load_json(p) if Path(p).is_file() else {"tasks": {}, "dispatches": {}}


def scenario_state(c):
    return _load_json(c["scenario_file"])


def update_scenario(c, **changes):
    sc = scenario_state(c)
    for key, value in changes.items():
        if value is None:
            sc.pop(key, None)
        else:
            sc[key] = value
    _save_json(c["scenario_file"], sc)


def test_happy_path():
    with scenario_env("happy") as c:
        out = start(c)
        assert "WAITING_FOR_HUMAN (planning / approval)" in out.stdout, out.stdout
        st = state(c)
        assert st["pending_gate"]["phase"] == "planning"
        run_json = _load_json(c["run_dir"] / "run.json")
        assert run_json["objective"] == "Deliver #1: Add feature"
        assert st["phases"]["sdd_drafting"]["status"] == "SKIPPED"
        assert st["phases"]["spec_validation"]["status"] == "COMPLETED"
        assert st["phases"]["feasibility"]["status"] == "COMPLETED"

        out = resume(c, "--approve")
        assert "WAITING_FOR_HUMAN (mr_creation / approval)" in out.stdout, out.stdout
        st = state(c)
        assert st["phases"]["planning"]["status"] == "APPROVED"
        assert st["phases"]["implementation"]["status"] == "COMPLETED"
        assert st["phases"]["testing"]["status"] == "COMPLETED"
        assert st["phases"]["independent_review"]["status"] == "COMPLETED"
        assert not c["server"].prs

        out = resume(c, "--approve")
        assert "Status: COMPLETED" in out.stdout, out.stdout
        st = state(c)
        assert st["status"] == "COMPLETED" and st["current_phase"] == "completed"
        mr = _load_json(c["run_dir"] / "outputs/mr_creation/merge-request.json")
        assert mr["url"] == "https://github.com/acme/widgets/pull/1"
        assert mr["provider"] == "github" and mr["existing"] is False
        desc = (c["run_dir"] / "outputs/mr_creation/merge-request-description.md").read_text()
        assert "SDD snapshot SHA-256" in desc and "Human review estimate" in desc
        assert "Test evidence" in desc and "Independent review" in desc
        receipt = _load_json(c["run_dir"] / "outputs/notification/notification.json")
        assert receipt["provider"] == "google_chat" and receipt["http_status"] == 200
        branches = run_cmd(["git", "--git-dir", str(c["bare"]), "branch"],
                           cwd=c["base"], env=os.environ).stdout
        assert "factory/1-" in branches
        # Push used the configured logical origin and Basic auth header, never argv.
        push_reqs = [r for r in c["server"].requests if r[0] == "POST" and r[1] == "/repos/acme/widgets/pulls"]
        assert len(push_reqs) == 1

        # Idempotent second resume does not resend notification or create another PR.
        posts_before = len([r for r in c["server"].requests if r[0] == "POST"])
        out = resume(c)
        assert "Status: COMPLETED" in out.stdout
        assert len([r for r in c["server"].requests if r[0] == "POST"]) == posts_before


def test_questions_gate_and_review_cycle():
    sc = {"questions_phase": "spec_validation", "review_changes_left": 1}
    with scenario_env("questions-review", scenario=sc) as c:
        out = start(c)
        assert "WAITING_FOR_HUMAN (spec_validation / questions)" in out.stdout, out.stdout
        st = state(c)
        assert st["pending_gate"]["kind"] == "questions"
        assert st["pending_gate"]["question"].find("Which behavior?") >= 0

        out = resume(c, "--answer", "Use option A")
        assert "WAITING_FOR_HUMAN (planning / approval)" in out.stdout, out.stdout
        st = state(c)
        assert st["phases"]["spec_validation"]["status"] == "COMPLETED"
        assert len(st["phases"]["spec_validation"]["human_answers"]) == 1
        assert len(st["phases"]["spec_validation"]["attempts"]) == 2

        out = resume(c, "--approve")
        assert "WAITING_FOR_HUMAN (mr_creation / approval)" in out.stdout, out.stdout
        st = state(c)
        assert st["review_cycles"] == 1
        assert st["phases"]["implementation"]["status"] == "COMPLETED"
        assert len(st["phases"]["implementation"]["attempts"]) == 2
        assert len(st["phases"]["testing"]["attempts"]) == 2
        assert len(st["phases"]["independent_review"]["attempts"]) == 2
        hist_review = _load_json(
            c["run_dir"] / "outputs/history/independent_review/attempt-1/review.json"
        )
        assert hist_review["status"] == "CHANGES_REQUESTED"
        latest_review = _load_json(c["run_dir"] / "outputs/independent_review/review.json")
        assert latest_review["status"] == "APPROVED"
        changed = _load_json(c["run_dir"] / "outputs/implementation/changed-files.json")
        assert changed["orchestrator_git_capture"]["head_commit"] == st["implementation"]["head_commit"]
        assert st["implementation"]["head_commit"] != st["implementation"]["base_commit"]
        assert len(st["implementation"]["commits"]) >= 2

        out = resume(c, "--approve")
        assert "Status: COMPLETED" in out.stdout, out.stdout
        st = state(c)
        assert st["status"] == "COMPLETED"
        assert len(c["server"].prs) == 1
        commits = run_cmd(
            ["git", "--git-dir", str(c["bare"]), "log", "--oneline", "--all"],
            cwd=c["base"], env=os.environ,
        ).stdout
        assert len(commits.strip().splitlines()) >= 2


def test_review_exhaustion_blocks():
    sc = {"review_changes_left": 99}
    with scenario_env("review-exhausted", scenario=sc) as c:
        start(c)
        out = resume(c, "--approve", check=False)
        assert out.returncode == 1, (out.stdout, out.stderr)
        st = state(c)
        assert st["status"] == "BLOCKED"
        assert st["phases"]["independent_review"]["status"] == "BLOCKED"
        assert st["review_cycles"] == 2
        assert "max review cycles" in st["last_error"]["reason"].lower()
        assert not c["server"].prs
        branches = run_cmd(["git", "--git-dir", str(c["bare"]), "branch"],
                           cwd=c["base"], env=os.environ).stdout
        assert branches.strip() == ""


def test_test_failure_loops_to_implementation():
    sc = {"impl_wrong_times": 1}
    with scenario_env("test-loop", scenario=sc) as c:
        start(c)
        out = resume(c, "--approve")
        assert "WAITING_FOR_HUMAN (mr_creation / approval)" in out.stdout, out.stdout
        st = state(c)
        assert len(st["phases"]["implementation"]["attempts"]) == 2
        assert len(st["phases"]["testing"]["attempts"]) == 2
        first_test = _load_json(
            c["run_dir"] / "outputs/history/testing/attempt-1/test-results.json"
        )
        latest_test = _load_json(c["run_dir"] / "outputs/testing/test-results.json")
        assert first_test["status"] == "FAIL"
        assert latest_test["status"] == "PASS"
        app = (st["implementation"]["worktree"])
        assert Path(app, "app.txt").read_text().strip() == "feature fixed"
        out = resume(c, "--approve")
        assert "Status: COMPLETED" in out.stdout, out.stdout


def test_planning_rejection_blocks_without_implementation():
    with scenario_env("plan-reject") as c:
        start(c)
        out = resume(c, "--reject", "--answer", "Plan is too risky", check=False)
        assert out.returncode == 1, (out.stdout, out.stderr)
        st = state(c)
        assert st["status"] == "BLOCKED"
        assert st["phases"]["planning"]["status"] == "BLOCKED"
        assert st["human_decisions"][-1]["decision"] == "reject"
        assert not st.get("implementation")
        assert not c["server"].prs


def test_mr_rejection_blocks_publication():
    with scenario_env("mr-reject") as c:
        start(c)
        resume(c, "--approve")
        out = resume(c, "--reject", "--answer", "Not ready to publish", check=False)
        assert out.returncode == 1, (out.stdout, out.stderr)
        st = state(c)
        assert st["status"] == "BLOCKED"
        assert st["phases"]["mr_creation"]["status"] == "BLOCKED"
        assert not c["server"].prs
        branches = run_cmd(["git", "--git-dir", str(c["bare"]), "branch"],
                           cwd=c["base"], env=os.environ).stdout
        assert branches.strip() == ""


def test_notification_retry_is_idempotent_for_publication():
    with scenario_env("notify-retry", fail_notification_times=1) as c:
        start(c)
        resume(c, "--approve")
        out = resume(c, "--approve", check=False)
        assert out.returncode == 1, (out.stdout, out.stderr)
        st = state(c)
        assert st["status"] == "FAILED"
        assert st["current_phase"] == "notification"
        assert len(c["server"].prs) == 1

        out = resume(c, "--retry")
        assert "Status: COMPLETED" in out.stdout, out.stdout
        st = state(c)
        assert st["status"] == "COMPLETED"
        assert len(c["server"].prs) == 1
        posts = [r for r in c["server"].requests if r[0] == "POST" and r[1] == "/googlechat"]
        assert len(posts) == 2
        receipt = _load_json(c["run_dir"] / "outputs/notification/notification.json")
        assert receipt["http_status"] == 200


def test_teams_notification_payload():
    config_extra = {
        "NOTIFICATION_PROVIDER": "teams",
        "TEAMS_WEBHOOK_URL": "http://127.0.0.1:{port}/teams",
        "GOOGLE_CHAT_WEBHOOK_URL": None,
    }
    with scenario_env("teams", config_extra=config_extra) as c:
        start(c)
        resume(c, "--approve")
        out = resume(c, "--approve")
        assert "Status: COMPLETED" in out.stdout, out.stdout
        posts = [r for r in c["server"].requests if r[0] == "POST" and r[1] == "/teams"]
        assert len(posts) == 1
        payload = posts[0][3]
        assert payload["@type"] == "MessageCard"
        assert "pull/1" in payload["text"]
        receipt = _load_json(c["run_dir"] / "outputs/notification/notification.json")
        assert receipt["provider"] == "teams" and receipt["http_status"] == 200


def test_telegram_notification_payload():
    # Telegram is inferred when it is the only configured channel and needs no
    # NOTIFICATION_PROVIDER; token and chat id must never leak into artifacts.
    config_extra = {
        "NOTIFICATION_PROVIDER": None,
        "GOOGLE_CHAT_WEBHOOK_URL": None,
        "TELEGRAM_BOT_TOKEN": "123456:test-secret-token",
        "TELEGRAM_CHAT_ID": "987654321",
        "TELEGRAM_API_BASE_URL": "http://127.0.0.1:{port}",
    }
    with scenario_env("telegram", config_extra=config_extra) as c:
        start(c)
        resume(c, "--approve")
        out = resume(c, "--approve")
        assert "Status: COMPLETED" in out.stdout, out.stdout
        run_json = _load_json(c["run_dir"] / "run.json")
        assert run_json["notification_provider"] == "telegram"
        posts = [
            r for r in c["server"].requests
            if r[0] == "POST" and r[1] == "/bot123456:test-secret-token/sendMessage"
        ]
        assert len(posts) == 1
        payload = posts[0][3]
        assert payload["chat_id"] == "987654321"
        assert "pull/1" in payload["text"]
        receipt_path = c["run_dir"] / "outputs/notification/notification.json"
        receipt = _load_json(receipt_path)
        assert receipt["provider"] == "telegram" and receipt["http_status"] == 200
        assert json.loads(receipt["response"])["message_id"] == 42
        receipt_raw = receipt_path.read_text()
        assert "test-secret-token" not in receipt_raw
        assert "987654321" not in receipt_raw
        assert "test-secret-token" not in (c["run_dir"] / "state.json").read_text()


def test_gitlab_merge_request():
    # Start the server first so the GitLab origin and API base share its port.
    server = MockServer()
    base = Path(tempfile.mkdtemp(prefix="factory-gitlab-", dir="/tmp/opencode"))
    try:
        origin_url = f"http://127.0.0.1:{server.port}/acme/widgets.git"
        factory = base / "factory"
        factory.mkdir()
        for item in ["adapters", "scripts", "factory-spec", "config"]:
            shutil.copytree(FACTORY_REPO / item, factory / item)
        for rel in ["adapters/orca/bin/factory-start", "adapters/orca/bin/factory-resume",
                    "adapters/orca/bin/start-spec-validator"]:
            (factory / rel).chmod(0o755)
        for rel in ["scripts/factory_coordinator.py", "scripts/publish_scm.py",
                    "scripts/fetch_issue.py", "scripts/find_sdd.py", "scripts/notify.py"]:
            (factory / rel).chmod(0o755)
        bin_dir = base / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "orca-ide"
        fake.write_text(FAKE_ORCA)
        fake.chmod(0o755)
        _save_json(base / "scenario.json", {})
        config = {
            "GITHUB_TOKEN": "test-gh-token",
            "GITHUB_HOST": "github.com",
            "GITHUB_API_URL": f"http://127.0.0.1:{server.port}",
            "GITLAB_TOKEN": "test-gl-token",
            "GITLAB_BASE_URL": f"http://127.0.0.1:{server.port}",
            "JIRA_BASE_URL": f"http://127.0.0.1:{server.port}",
            "JIRA_TOKEN": "test-jira-token",
            "NOTIFICATION_PROVIDER": "google_chat",
            "GOOGLE_CHAT_WEBHOOK_URL": f"http://127.0.0.1:{server.port}/googlechat",
            "DEFAULT_BASE_BRANCH": "main",
            "FACTORY_POLL_INTERVAL_SECONDS": "0.01",
            "FACTORY_BACKOFF_SECONDS": "0",
            "FACTORY_PHASE_TIMEOUT_SECONDS": "20",
        }
        env_file = factory / "config" / "factory.env"
        env_file.write_text("\n".join(f"{k}={v}" for k, v in config.items()) + "\n")
        target = base / "widgets"
        run_cmd(["git", "init", "-q", "-b", "main", str(target)], cwd=base, env=os.environ)
        run_cmd(["git", "-C", str(target), "remote", "add", "origin", origin_url],
                cwd=base, env=os.environ)
        (target / "docs/specs/PROJ-123").mkdir(parents=True)
        (target / "docs/specs/PROJ-123/spec.md").write_text("# Spec\n\nFR-1: feature\n")
        (target / "app.txt").write_text("base\n")
        (target / "tests").mkdir()
        (target / "tests/test_app.py").write_text(
            "import unittest\nfrom pathlib import Path\n\nclass T(unittest.TestCase):\n"
            "    def test_feature(self):\n"
            "        self.assertIn('feature', Path('app.txt').read_text())\n"
        )
        run_cmd(["git", "-C", str(target), "add", "."], cwd=base, env=os.environ)
        run_cmd(["git", "-C", str(target), "-c", "user.name=T", "-c", "user.email=t@e",
                 "commit", "-qm", "init"], cwd=base, env=os.environ)
        bare = base / "remote.git"
        run_cmd(["git", "init", "-q", "--bare", str(bare)], cwd=base, env=os.environ)
        env = {
            k: v for k, v in os.environ.items()
            if not k.startswith((
                "GITHUB_", "GITLAB_", "JIRA_", "NOTIFICATION_", "TEAMS_", "GOOGLE_",
                "TELEGRAM_", "FACTORY_", "FAKE_ORCA_", "GIT_CONFIG_",
            ))
        }
        env.update({
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FACTORY_ENV_FILE": str(env_file),
            "FAKE_ORCA_STATE": str(base / "orca-state.json"),
            "FAKE_ORCA_SCENARIO": str(base / "scenario.json"),
            "FAKE_ORCA_TARGET": str(target),
            "FAKE_ORCA_WORKTREES": str(base / "worktrees"),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.file://{bare}.insteadOf",
            "GIT_CONFIG_VALUE_0": origin_url,
        })
        # Host matching ignores the port in both factory-common.sh and here.
        # GitLab has no GitHub Issues; use a Jira issue key with the GitLab origin.
        run_dir = factory / ".factory/runs/127.0.0.1__acme__widgets/PROJ-123"
        c = {
            "base": base, "factory": factory, "target": target, "bare": bare,
            "env": env, "server": server, "run_dir": run_dir, "issue": "PROJ-123",
            "orca_state": base / "orca-state.json",
            "scenario_file": base / "scenario.json",
        }
        start(c)
        resume(c, "--approve")
        out = resume(c, "--approve")
        assert "Status: COMPLETED" in out.stdout, out.stdout
        mr = _load_json(run_dir / "outputs/mr_creation/merge-request.json")
        assert mr["provider"] == "gitlab" and mr["kind"] == "merge_request"
        assert mr["url"].endswith("/merge_requests/1")
        posts = [r for r in server.requests if r[0] == "POST" and "/merge_requests" in r[1]]
        assert len(posts) == 1
        headers = {k.lower(): v for k, v in posts[0][2].items()}
        assert headers.get("private-token") == "test-gl-token"
        assert "test-gl-token" not in posts[0][1]
    finally:
        server.close()
        if not os.environ.get("FACTORY_TEST_KEEP"):
            shutil.rmtree(base, ignore_errors=True)


def test_jira_issue_to_github_pr():
    with scenario_env("jira", issue="PROJ-123", sdd_rel="docs/specs/PROJ-123/spec.md") as c:
        out = start(c)
        assert "for PROJ-123 (jira)" in out.stdout, out.stdout
        assert "WAITING_FOR_HUMAN (planning / approval)" in out.stdout, out.stdout
        issue = _load_json(c["run_dir"] / "inputs/issue.json")
        assert issue["tracker"] == "jira" and issue["key"] == "PROJ-123"
        assert "Implement feature in app.txt" in (c["run_dir"] / "inputs/issue.md").read_text()
        resume(c, "--approve")
        out = resume(c, "--approve")
        assert "Status: COMPLETED" in out.stdout, out.stdout
        assert len(c["server"].prs) == 1
        auth = [r for r in c["server"].requests if r[0] == "GET" and "/rest/api/2/issue/PROJ-123" in r[1]]
        assert auth and auth[0][2].get("Authorization") == "Bearer test-jira-token"


def _jira_attachment(attachment_id, filename, content, mime_type, created):
    return {
        "id": str(attachment_id),
        "filename": filename,
        "content": content,
        "mime_type": mime_type,
        "created": created,
        "author": "Product Owner",
    }


def _approve_initial_sdd(c):
    source = c["target"] / "specs" / c["issue"] / "spec.md"
    content = source.read_text()
    assert "[AI proposal: confirm]" in content
    source.write_text(content.replace(
        "[AI proposal: confirm] Keep the feature implementation in app.txt.",
        "Confirmed: keep the feature implementation in app.txt.",
    ))
    return source


def test_jira_attachment_sdd_flow():
    screen = b"\x89PNG\r\nscreen-bytes"
    attachments = [
        _jira_attachment(
            "101", "SDD.md", "Older PO requirements", "text/markdown",
            "2026-01-01T00:00:00.000+0000",
        ),
        _jira_attachment(
            "102", "SDD.md", "Newer PO requirements and success criteria", "text/markdown",
            "2026-02-01T00:00:00.000+0000",
        ),
        _jira_attachment(
            "103", "screen.png", screen, "image/png",
            "2026-02-01T00:01:00.000+0000",
        ),
        _jira_attachment(
            "104", "notes.txt", "ignore me", "text/plain",
            "2026-02-01T00:02:00.000+0000",
        ),
    ]
    with scenario_env(
        "jira-attachment", issue="PROJ-123", sdd_rel=None, jira_attachments=attachments,
    ) as c:
        out = start(c)
        assert "WAITING_FOR_HUMAN (sdd_drafting / approval)" in out.stdout, out.stdout
        run_json = _load_json(c["run_dir"] / "run.json")
        assert run_json["sdd_mode"] == "jira_attachment"
        assert run_json["sdd_sha256"] is None
        assert run_json["sdd_approved_at"] is None
        assert run_json["po_sdd_snapshot"] == str(c["run_dir"] / "inputs/po-sdd.md")
        assert run_json["po_sdd_sha256"]
        assert (c["run_dir"] / "inputs/po-sdd.md").read_text() == \
            "Newer PO requirements and success criteria"
        assert (c["target"] / "specs/PROJ-123/spec.md").read_text() == \
            (c["run_dir"] / "outputs/sdd_drafting/sdd-draft.md").read_text()
        assert (c["target"] / "specs/PROJ-123/assets/screen.png").read_bytes() == screen
        assert (c["run_dir"] / "inputs/assets/screen.png").read_bytes() == screen
        downloaded_paths = [
            request[1] for request in c["server"].requests
            if request[0] == "GET" and request[1].startswith("/secure/attachment/")
        ]
        assert any("/102/" in path for path in downloaded_paths)
        assert any("/103/" in path for path in downloaded_paths)
        assert not any("/104/" in path for path in downloaded_paths)
        assert not (c["run_dir"] / "inputs/sdd.md").exists()

        failed = resume(c, "--approve", check=False)
        assert failed.returncode == 2, (failed.stdout, failed.stderr)
        assert "[AI proposal: confirm]" in failed.stderr
        assert state(c)["pending_gate"]["phase"] == "sdd_drafting"
        assert not [
            request for request in c["server"].requests
            if request[0] == "POST" and request[1].startswith("/rest/api/2/issue/PROJ-123/")
        ]

        approved_source = _approve_initial_sdd(c)
        approved_content = approved_source.read_text()
        out = resume(c, "--approve")
        assert "WAITING_FOR_HUMAN (planning / approval)" in out.stdout, out.stdout
        run_json = _load_json(c["run_dir"] / "run.json")
        assert run_json["sdd_sha256"]
        assert run_json["sdd_approved_at"]
        assert (c["run_dir"] / "inputs/sdd.md").read_text() == approved_content
        st = state(c)
        assert st["phases"]["sdd_drafting"]["status"] == "APPROVED"
        assert st["sdd_writeback"]["status"] == "succeeded"
        attachment_posts = [
            request for request in c["server"].requests
            if request[0] == "POST" and request[1] == "/rest/api/2/issue/PROJ-123/attachments"
        ]
        comment_posts = [
            request for request in c["server"].requests
            if request[0] == "POST" and request[1] == "/rest/api/2/issue/PROJ-123/comment"
        ]
        assert len(attachment_posts) == 1
        assert len(comment_posts) == 1
        headers = {key.lower(): value for key, value in attachment_posts[0][2].items()}
        assert headers.get("x-atlassian-token") == "no-check"
        assert b"PROJ-123-SDD-approved-" in attachment_posts[0][3]
        assert b"SHA-256:" in comment_posts[0][3]["body"].encode()

        out = resume(c, "--approve")
        assert "WAITING_FOR_HUMAN (mr_creation / approval)" in out.stdout, out.stdout
        out = resume(c, "--approve")
        assert "Status: COMPLETED" in out.stdout, out.stdout
        branch = state(c)["implementation"]["branch"]
        branch_sdd = run_cmd(
            ["git", "--git-dir", str(c["bare"]), "show",
             f"{branch}:specs/PROJ-123/spec.md"],
            cwd=c["base"], env=os.environ,
        ).stdout
        assert branch_sdd == approved_content
        asset = subprocess.run(
            ["git", "--git-dir", str(c["bare"]), "show",
             f"{branch}:specs/PROJ-123/assets/screen.png"],
            cwd=c["base"], env=os.environ, capture_output=True, check=True,
        )
        assert asset.stdout == screen


def test_jira_multiple_md_attachments_requires_choice():
    attachments = [
        _jira_attachment("201", "First.md", "First PO SDD", "text/markdown", "2026-01-01"),
        _jira_attachment("202", "Second.markdown", "Second PO SDD", "text/markdown", "2026-01-02"),
    ]
    with scenario_env(
        "jira-multiple-sdd", issue="PROJ-123", sdd_rel=None, jira_attachments=attachments,
    ) as c:
        failed = start(c, check=False)
        assert failed.returncode == 2, (failed.stdout, failed.stderr)
        assert "First.md" in failed.stderr and "Second.markdown" in failed.stderr
        assert "--sdd-attachment NAME" in failed.stderr
        assert not (c["run_dir"] / "run.json").exists()

        out = start(c, "--sdd-attachment", "second.MARKDOWN")
        assert "WAITING_FOR_HUMAN (sdd_drafting / approval)" in out.stdout, out.stdout
        assert (c["run_dir"] / "inputs/po-sdd.md").read_text() == "Second PO SDD"


def test_jira_without_sdd_attachment_fails():
    with scenario_env("jira-no-sdd", issue="PROJ-123", sdd_rel=None) as c:
        failed = start(c, check=False)
        assert failed.returncode == 1, (failed.stdout, failed.stderr)
        assert "No Markdown SDD attached to PROJ-123" in failed.stderr
        assert "attach one in Jira or pass --sdd PATH" in failed.stderr
        assert not (c["run_dir"] / "run.json").exists()


def test_sdd_draft_reject_redrafts():
    attachments = [
        _jira_attachment("301", "SDD.md", "PO business requirements", "text/markdown", "2026-01-01"),
    ]
    with scenario_env(
        "sdd-redraft", issue="PROJ-123", sdd_rel=None, jira_attachments=attachments,
    ) as c:
        start(c)
        out = resume(c, "--reject", "--answer", "Add error handling")
        assert "WAITING_FOR_HUMAN (sdd_drafting / approval)" in out.stdout, out.stdout
        st = state(c)
        assert len(st["phases"]["sdd_drafting"]["attempts"]) == 2
        latest = st["phases"]["sdd_drafting"]["attempts"][-1]
        task_spec = Path(latest["task_spec_path"]).read_text()
        assert "Add error handling" in task_spec
        assert "## Feedback that must be addressed" in task_spec
        source = c["target"] / "specs/PROJ-123/spec.md"
        assert "REDRAFTED" in source.read_text()
        backup = c["run_dir"] / "outputs/history/sdd_drafting/repo-version-before-attempt-2.md"
        assert backup.is_file()


def test_reopen_sdd_after_validation_questions():
    attachments = [
        _jira_attachment("401", "SDD.md", "PO requirements and success criteria", "text/markdown", "2026-01-01"),
    ]
    with scenario_env(
        "sdd-reopen", scenario={"questions_until_sdd_contains": "CLARIFIED"},
        issue="PROJ-123", sdd_rel=None, jira_attachments=attachments,
    ) as c:
        start(c)
        _approve_initial_sdd(c)
        out = resume(c, "--approve")
        assert "WAITING_FOR_HUMAN (spec_validation / questions)" in out.stdout, out.stdout
        assert state(c)["phases"]["spec_validation"]["status"] == "WAITING_FOR_HUMAN"

        out = resume(c, "--reopen-sdd")
        assert "WAITING_FOR_HUMAN (sdd_drafting / approval)" in out.stdout, out.stdout
        run_json = _load_json(c["run_dir"] / "run.json")
        assert run_json["sdd_sha256"] is None
        assert state(c)["current_phase"] == "sdd_drafting"

        source = c["target"] / "specs/PROJ-123/spec.md"
        source.write_text(source.read_text() + "\nCLARIFIED\n")
        out = resume(c, "--approve")
        assert "WAITING_FOR_HUMAN (planning / approval)" in out.stdout, out.stdout
        st = state(c)
        assert st["phases"]["spec_validation"]["human_answers"] == []
        attachments_posts = [
            request for request in c["server"].requests
            if request[0] == "POST" and request[1] == "/rest/api/2/issue/PROJ-123/attachments"
        ]
        assert len(attachments_posts) == 2
        assert attachments_posts[0][3] != attachments_posts[1][3]

    with scenario_env("reopen-local") as c:
        start(c)
        failed = resume(c, "--reopen-sdd", check=False)
        assert failed.returncode == 2, (failed.stdout, failed.stderr)
        assert "--reopen-sdd is only available" in failed.stderr


def test_jira_writeback_failure_does_not_block():
    attachments = [
        _jira_attachment("501", "SDD.md", "PO requirements", "text/markdown", "2026-01-01"),
    ]
    with scenario_env(
        "jira-writeback-failure", issue="PROJ-123", sdd_rel=None,
        jira_attachments=attachments, fail_jira_attachment_times=1,
    ) as c:
        start(c)
        _approve_initial_sdd(c)
        out = resume(c, "--approve")
        assert "WAITING_FOR_HUMAN (planning / approval)" in out.stdout, out.stdout
        st = state(c)
        assert st["sdd_writeback"]["status"] == "failed"


def test_sdd_change_blocks_implementation():
    with scenario_env("sdd-change") as c:
        start(c)
        c["sdd_path"].write_text("# Spec changed\n\nFR-1: something else.\n")
        out = resume(c, "--approve", check=False)
        assert out.returncode == 1, (out.stdout, out.stderr)
        st = state(c)
        assert st["status"] == "BLOCKED"
        assert "SDD" in st["last_error"]["reason"]
        assert not c["server"].prs


def test_empty_diff_is_rejected():
    with scenario_env("empty-diff") as c:
        start(c)
        update_scenario(c, implementation_no_change=True)
        out = resume(c, "--approve", check=False)
        assert out.returncode == 1, (out.stdout, out.stderr)
        st = state(c)
        assert st["status"] == "FAILED"
        assert st["phases"]["implementation"]["status"] == "FAILED"
        assert len(st["phases"]["implementation"]["attempts"]) == 3
        assert "no git changes" in st["last_error"]["reason"]
        assert not c["server"].prs


def test_prepare_only_then_resume():
    with scenario_env("no-worker") as c:
        out = start(c, "--no-worker")
        assert "Coordinator not started" in out.stdout, out.stdout
        assert orca_state(c)["tasks"] == {}
        st = state(c)
        assert st["status"] == "IN_PROGRESS"
        assert st["current_phase"] == "spec_validation"
        out = resume(c)
        assert "WAITING_FOR_HUMAN (planning / approval)" in out.stdout, out.stdout
        assert state(c)["phases"]["spec_validation"]["status"] == "COMPLETED"


def test_interrupted_worker_resumes_without_duplicates():
    sc = {"hold_phase": "spec_validation"}
    with scenario_env("interrupt", scenario=sc) as c:
        cmd = [
            "adapters/orca/bin/factory-start",
            "--workdir", str(c["target"]), "--issue", c["issue"],
        ]
        proc = subprocess.Popen(cmd, cwd=c["factory"], env=c["env"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def dispatched_saved():
            p = c["run_dir"] / "state.json"
            if not p.is_file():
                return False
            st = _load_json(p)
            attempts = st.get("phases", {}).get("spec_validation", {}).get("attempts") or []
            return bool(attempts and attempts[0].get("dispatch_id"))

        wait_for(dispatched_saved, timeout=10, description="dispatch to be persisted")
        assert proc.poll() is None
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        before = orca_state(c)
        assert len(before["tasks"]) == 1
        assert len(before["dispatches"]) == 1
        update_scenario(c, hold_phase=None)
        out = resume(c)
        assert "WAITING_FOR_HUMAN (planning / approval)" in out.stdout, out.stdout
        after = orca_state(c)
        spec_tasks = [t for t in after["tasks"].values()
                      if "spec_validation" in t.get("task_title", "")]
        assert len(spec_tasks) == 1
        spec_dispatches = [d for d in after["dispatches"].values()
                           if d["taskId"] == spec_tasks[0]["id"]]
        assert len(spec_dispatches) == 1
        # Later phases create their own tasks; spec_validation was adopted, not duplicated.
        assert len(after["tasks"]) == 3
        st = state(c)
        attempt = st["phases"]["spec_validation"]["attempts"][0]
        assert attempt["attempt"] == 1 and attempt["status"] == "succeeded"


def test_worker_failure_retries_and_blocks():
    with scenario_env("worker-fail") as c:
        start(c)
        update_scenario(c, fail_worker_phase="implementation")
        out = resume(c, "--approve", check=False)
        assert out.returncode == 1, (out.stdout, out.stderr)
        st = state(c)
        assert st["status"] == "FAILED"
        assert st["phases"]["implementation"]["failures"] == 3
        assert len(st["phases"]["implementation"]["attempts"]) == 3
        assert not c["server"].prs


def test_test_command_validation():
    sys.path.insert(0, str(FACTORY_REPO / "scripts"))
    import factory_coordinator as fc

    assert fc.validate_test_command("python3 -m unittest discover -s tests")
    assert fc.validate_test_command("npm test -- --watch=false")
    bad_commands = [
        "pytest; rm -rf /",
        "python3 -c 'print(1)' && echo hi",
        "python3 $(whoami)",
        "/bin/bash run.sh",
        "rm -rf /",
        "python3 -m pytest > out.txt",
        "bash -c 'echo hi | cat'",
        "",
    ]
    for bad in bad_commands:
        try:
            fc.validate_test_command(bad)
        except fc.AttemptValidationError:
            continue
        raise AssertionError(f"expected command rejection: {bad!r}")


def test_inline_test_commands_rejected():
    sys.path.insert(0, str(FACTORY_REPO / "scripts"))
    import factory_coordinator as fc

    rejected = [
        "python3 -c pass",
        "python3 -Bc pass",
        "python3",
        "node -e 1",
        "node --eval=1",
        "bash -c true",
        "sh -ec true",
        "bash",
        "php -r echo",
    ]
    for bad in rejected:
        try:
            fc.validate_test_command(bad)
        except fc.AttemptValidationError:
            continue
        raise AssertionError(f"expected command rejection: {bad!r}")
    accepted = [
        "python3 -m unittest discover -s tests",
        "python3 -m pytest -q -c pytest.ini",
        "npm test -- --watch=false",
        "bash scripts/test.sh",
        "node test/run.js",
    ]
    for good in accepted:
        assert fc.validate_test_command(good), good


def test_detect_test_count():
    sys.path.insert(0, str(FACTORY_REPO / "scripts"))
    import factory_coordinator as fc

    cases = [
        ("===== 5 passed in 0.1s =====", 5),
        ("5 passed in 0.12s", 5),
        ("3 passed, 1 skipped in 0.20s", 3),
        ("2 failed, 4 passed, 1 warning in 1.02s", 6),
        ("no tests ran in 0.01s", 0),
        ("=================== no tests ran ===================", 0),
        ("Ran 3 tests in 0.01s\n\nOK\n", 3),
        ("Ran 0 tests in 0.00s\n\nOK\n", 0),
        ("Tests run: 7, Failures: 1, Errors: 0, Skipped: 0", 7),
        ("test result: ok. 2 passed; 0 failed\n"
         "test result: ok. 3 passed; 0 failed", 5),
        ("?   \texample/pkg/a\t[no test files]\n"
         "?   \texample/pkg/b\t[no test files]", 0),
        ("Tests:       5 passed, 5 total", 5),
        ("42 passing (1s)", 42),
        ("10 examples, 2 failures", 10),
        ("OK (9 tests, 9 assertions)", 9),
        ("Passed!  - Failed: 1, Passed: 4, Skipped: 0", 5),
        ("Total tests: 11", 11),
        ("Passed!  - Failed: 1, Passed: 4, Skipped: 0\nTotal tests: 5", 5),
        ("some unrecognised output", None),
    ]
    for output, expected in cases:
        got = fc.detect_test_count(output)
        assert got == expected, f"detect_test_count({output!r}) = {got}, want {expected}"


def _unit_factory(base):
    sys.path.insert(0, str(FACTORY_REPO / "scripts"))
    import factory_coordinator as fc
    run_dir = Path(base) / "run"
    (run_dir / "inputs").mkdir(parents=True)
    _save_json(run_dir / "run.json", {})
    return fc.Factory(run_dir)


def test_run_test_commands_evidence():
    base = Path(tempfile.mkdtemp(prefix="factory-testevidence-", dir="/tmp/opencode"))
    try:
        factory = _unit_factory(base)
        worktree = base / "wt"
        (worktree / "tests").mkdir(parents=True)
        (worktree / "checks.py").write_text("print('custom checks done')\n")
        (worktree / "zero.py").write_text("print('Ran 0 tests in 0.0s\\n\\nOK')\n")
        out_dir = base / "out"

        results, failures = factory._run_test_commands(
            ["python3 zero.py"], worktree, out_dir, 1
        )
        assert results[0]["tests_detected"] == 0
        assert results[0]["status"] == "FAIL"
        assert "ran no tests" in failures[0]["output_tail"]

        results, failures = factory._run_test_commands(
            ["python3 checks.py"], worktree, out_dir, 1
        )
        assert results[0]["tests_detected"] is None
        assert results[0]["status"] == "PASS" and not failures

        os.environ["FACTORY_REQUIRE_TEST_EVIDENCE"] = "1"
        try:
            results, failures = factory._run_test_commands(
                ["python3 checks.py"], worktree, out_dir, 1
            )
            assert results[0]["status"] == "FAIL"
            assert "could not confirm" in failures[0]["output_tail"]
        finally:
            del os.environ["FACTORY_REQUIRE_TEST_EVIDENCE"]
    finally:
        if not os.environ.get("FACTORY_TEST_KEEP"):
            shutil.rmtree(base, ignore_errors=True)


def test_review_gate_validation():
    sys.path.insert(0, str(FACTORY_REPO / "scripts"))
    import factory_coordinator as fc
    base = Path(tempfile.mkdtemp(prefix="factory-review-", dir="/tmp/opencode"))
    try:
        factory = _unit_factory(base)
        run_dir = factory.run_dir
        (run_dir / "inputs" / "sdd.md").write_text(
            "# Spec\n\nFR-1: feature.\nFR-10: another feature.\nAC-2: tests pass.\n"
        )
        impl_dir = run_dir / "outputs" / "implementation"
        impl_dir.mkdir(parents=True)
        _save_json(impl_dir / "changed-files-authoritative.json", {
            "files": [{"status": "M", "path": "app.txt"}],
        })
        out_dir = base / "out"
        out_dir.mkdir()
        (out_dir / "review-report.md").write_text("# Review\n")

        def review_json(**overrides):
            obj = {
                "status": "APPROVED", "summary": "Approved",
                "artifacts": ["review.json"],
                "evidence": ["app.txt:1 verified"], "questions": [],
                "reviewer": {"model": "other/model", "provider": "other"},
                "requirement_traceability": [
                    {"id": "FR-1"}, {"id": "FR-10"}, {"id": "AC-2"}
                ],
                "findings": [],
            }
            obj.update(overrides)
            return obj

        attempt = {"attempt": 1, "model": "other/model"}

        def expect_error(obj, needle):
            _save_json(out_dir / "review.json", obj)
            try:
                factory.validate_review(attempt, out_dir)
            except fc.AttemptValidationError as exc:
                assert needle in str(exc), f"{needle!r} not in {exc}"
                return
            raise AssertionError(f"expected validation error containing {needle!r}")

        _save_json(out_dir / "review.json", review_json())
        result = factory.validate_review(attempt, out_dir)
        assert result["action"] == "advance"

        expect_error(
            review_json(findings=[{"severity": "high", "file": "app.txt", "line": 1,
                                   "description": "bug", "required_change": "fix"}]),
            "unresolved high",
        )
        expect_error(
            review_json(findings=[{"severity": "blocker", "file": "app.txt"}]),
            "severity",
        )
        _save_json(out_dir / "review.json", review_json(
            findings=[{"severity": "medium", "file": "app.txt", "line": 2,
                       "description": "nit", "required_change": "none"}]))
        assert factory.validate_review(attempt, out_dir)["action"] == "advance"

        expect_error(
            review_json(requirement_traceability=[{"id": "FR-1"}]),
            "AC-2",
        )
        _save_json(out_dir / "review.json", review_json(
            requirement_traceability=[{"id": "FR-10"}, {"id": "AC-2"}]))
        try:
            factory.validate_review(attempt, out_dir)
        except fc.AttemptValidationError as exc:
            assert "FR-1" in str(exc) and "FR-10" not in str(exc), str(exc)
        else:
            raise AssertionError("expected missing FR-1 traceability rejection")
        expect_error(
            review_json(evidence=["read the diff"]),
            "changed file",
        )
    finally:
        if not os.environ.get("FACTORY_TEST_KEEP"):
            shutil.rmtree(base, ignore_errors=True)


def test_testing_unverified_evidence_flow():
    with scenario_env(
        "unverified-evidence",
        scenario={"test_commands": ["python3 checks.py"]},
    ) as c:
        (c["target"] / "checks.py").write_text("print('custom checks done')\n")
        run_cmd(["git", "-C", str(c["target"]), "add", "checks.py"],
                cwd=c["base"], env=os.environ)
        run_cmd(["git", "-C", str(c["target"]), "-c", "user.name=T",
                 "-c", "user.email=t@e", "commit", "-qm", "add checks"],
                cwd=c["base"], env=os.environ)
        start(c)
        out = resume(c, "--approve")
        assert "WAITING_FOR_HUMAN (mr_creation / approval)" in out.stdout, out.stdout
        results = _load_json(c["run_dir"] / "outputs/testing/test-results.json")
        assert results["status"] == "PASS"
        assert results["test_evidence"] == "unverified"
        assert results["commands"][0]["tests_detected"] is None

    with scenario_env(
        "required-evidence",
        scenario={"test_commands": ["python3 checks.py"]},
        config_extra={"FACTORY_REQUIRE_TEST_EVIDENCE": "1"},
    ) as c:
        (c["target"] / "checks.py").write_text("print('custom checks done')\n")
        run_cmd(["git", "-C", str(c["target"]), "add", "checks.py"],
                cwd=c["base"], env=os.environ)
        run_cmd(["git", "-C", str(c["target"]), "-c", "user.name=T",
                 "-c", "user.email=t@e", "commit", "-qm", "add checks"],
                cwd=c["base"], env=os.environ)
        start(c)
        out = resume(c, "--approve", check=False)
        assert out.returncode == 1, (out.stdout, out.stderr)
        st = state(c)
        assert st["status"] == "BLOCKED"
        results = _load_json(
            c["run_dir"] / "outputs/history/testing/attempt-1/test-results.json"
        )
        assert results["status"] == "FAIL"
        assert "could not confirm" in results["failures"][0]["output_tail"]


def test_testing_zero_detected_tests_fails():
    with scenario_env(
        "zero-tests",
        scenario={"test_commands": ["python3 zero.py"]},
    ) as c:
        (c["target"] / "zero.py").write_text("print('Ran 0 tests in 0.0s\\n\\nOK')\n")
        run_cmd(["git", "-C", str(c["target"]), "add", "zero.py"],
                cwd=c["base"], env=os.environ)
        run_cmd(["git", "-C", str(c["target"]), "-c", "user.name=T",
                 "-c", "user.email=t@e", "commit", "-qm", "add zero"],
                cwd=c["base"], env=os.environ)
        start(c)
        out = resume(c, "--approve", check=False)
        assert out.returncode == 1, (out.stdout, out.stderr)
        st = state(c)
        assert st["status"] == "BLOCKED"
        results = _load_json(
            c["run_dir"] / "outputs/history/testing/attempt-1/test-results.json"
        )
        assert results["status"] == "FAIL"
        assert results["commands"][0]["tests_detected"] == 0
        assert "ran no tests" in results["failures"][0]["output_tail"]


def main():
    tests = [
        test_happy_path,
        test_questions_gate_and_review_cycle,
        test_review_exhaustion_blocks,
        test_test_failure_loops_to_implementation,
        test_planning_rejection_blocks_without_implementation,
        test_mr_rejection_blocks_publication,
        test_notification_retry_is_idempotent_for_publication,
        test_teams_notification_payload,
        test_telegram_notification_payload,
        test_gitlab_merge_request,
        test_jira_issue_to_github_pr,
        test_jira_attachment_sdd_flow,
        test_jira_multiple_md_attachments_requires_choice,
        test_jira_without_sdd_attachment_fails,
        test_sdd_draft_reject_redrafts,
        test_reopen_sdd_after_validation_questions,
        test_jira_writeback_failure_does_not_block,
        test_sdd_change_blocks_implementation,
        test_empty_diff_is_rejected,
        test_prepare_only_then_resume,
        test_interrupted_worker_resumes_without_duplicates,
        test_worker_failure_retries_and_blocks,
        test_test_command_validation,
        test_inline_test_commands_rejected,
        test_detect_test_count,
        test_run_test_commands_evidence,
        test_review_gate_validation,
        test_testing_unverified_evidence_flow,
        test_testing_zero_detected_tests_fails,
    ]
    only = os.environ.get("FACTORY_TEST_ONLY", "").strip()
    for test in tests:
        if only and test.__name__ != only and only not in test.__name__:
            continue
        print(f"RUN {test.__name__}", flush=True)
        test()
        print(f"PASS {test.__name__}", flush=True)
    print("ALL E2E TESTS PASSED")


if __name__ == "__main__":
    main()
