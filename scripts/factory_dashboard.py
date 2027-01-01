#!/usr/bin/env python3
"""Live visual dashboard for Orca Software Factory runs.

Serves a local, read-only web UI that reads factory run artifacts
(`.factory/runs/<repo>/<issue>/`) and best-effort reads Orca orchestration
worker/task state through the Orca CLI (`orca-ide` on Linux, `orca` on macOS).

Usage examples:
  factory-dashboard --workdir ~/workspace/simple-pos --issue 1
  factory-dashboard --run-dir .factory/runs/github.com__org__repo/1
  factory-dashboard                 # latest run; all runs selectable in the UI
"""

import argparse
import datetime
import difflib
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FACTORY_ROOT = Path(__file__).resolve().parent.parent
RUNS_ROOT = FACTORY_ROOT / ".factory" / "runs"

PHASES = [
    "sdd_drafting",
    "spec_validation",
    "feasibility",
    "planning",
    "implementation",
    "testing",
    "independent_review",
    "mr_creation",
    "notification",
]

PHASE_LABELS = {
    "sdd_drafting": "SDD drafting",
    "spec_validation": "SDD validation",
    "feasibility": "Feasibility analysis",
    "planning": "Planning",
    "implementation": "Implementation",
    "testing": "Testing",
    "independent_review": "Independent review",
    "mr_creation": "MR/PR publication",
    "notification": "Notification",
}

PHASE_HINTS = {
    "sdd_drafting": "Imports the PO's business SDD (Jira attachment or GitHub issue comment) and drafts the technical sections; developer amendment and approval required.",
    "spec_validation": "Checks that the issue and SDD are sufficient and coherent.",
    "feasibility": "Assesses whether the change is viable in the repository.",
    "planning": "Prepares the technical plan and test commands; human approval is required.",
    "implementation": "Implements the change in a dedicated worktree.",
    "testing": "Runs the deterministic tests approved in the plan.",
    "independent_review": "Independent review with requirements traceability.",
    "mr_creation": "Publishes the branch and creates/updates the PR or MR after human approval.",
    "notification": "Sends a notification to the configured global channel.",
}

REPORT_CANDIDATES = {
    "sdd_drafting": ["outputs/sdd_drafting/drafting.json"],
    "spec_validation": ["outputs/spec_validation/validation_report.json"],
    "feasibility": ["outputs/feasibility/feasibility.json"],
    "planning": ["approved/plan.json", "outputs/planning/plan.json"],
    "implementation": ["outputs/implementation/changed-files.json"],
    "testing": ["outputs/testing/test-results.json"],
    "independent_review": ["outputs/independent_review/review.json"],
    "mr_creation": ["outputs/mr_creation/merge-request.json"],
    "notification": ["outputs/notification/notification.json"],
}
# Basenames used as a fallback when the canonical path is not present
# (e.g. reports archived under outputs/history/<phase>/attempt-N/).
REPORT_BASENAMES = {
    "sdd_drafting": "drafting.json",
    "spec_validation": "validation_report.json",
    "feasibility": "feasibility.json",
    "planning": "plan.json",
    "implementation": "changed-files.json",
    "testing": "test-results.json",
    "independent_review": "review.json",
    "mr_creation": "merge-request.json",
    "notification": "notification.json",
}

ARTIFACT_ROOTS = ("outputs", "approved", "inputs", "tasks", "receipts", "actions")
MAX_ARTIFACTS = 120
MAX_ARTIFACT_BYTES = 512 * 1024
MAX_EVENTS = 120

_orca_cache = {}
_orca_cache_lock = threading.Lock()
ORCA_CACHE_SECONDS = 1.5


def utc_now_iso():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default


def read_text(path, limit=MAX_ARTIFACT_BYTES):
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    if len(data) > limit:
        data = data[:limit]
    return data.decode("utf-8", errors="replace")


def discover_runs():
    runs = []
    if not RUNS_ROOT.is_dir():
        return runs
    for run_json in sorted(RUNS_ROOT.glob("*/*/run.json")):
        run_dir = run_json.parent
        try:
            rel = run_dir.relative_to(RUNS_ROOT).as_posix()
        except ValueError:
            rel = str(run_dir)
        run = read_json(run_json, {}) or {}
        state = read_json(run_dir / "state.json", {}) or {}
        runs.append({
            "id": rel,
            "run_dir": run_dir,
            "run": run,
            "state": state,
        })
    runs.sort(key=lambda item: (
        str(item["run"].get("created_at") or ""),
        item["id"],
    ), reverse=True)
    return runs


def resolve_explicit_run(run_dir):
    run_dir = Path(run_dir).expanduser().resolve()
    run = read_json(run_dir / "run.json")
    if not isinstance(run, dict):
        raise SystemExit(f"Not a factory run directory (missing run.json): {run_dir}")
    try:
        rel = run_dir.relative_to(RUNS_ROOT.resolve()).as_posix()
    except ValueError:
        rel = run_dir.name
    state = read_json(run_dir / "state.json", {}) or {}
    return {"id": rel, "run_dir": run_dir, "run": run, "state": state}


def resolve_run_from_args(workdir=None, issue=None, run_dir=None):
    runs = discover_runs()
    if run_dir:
        return runs, resolve_explicit_run(run_dir)
    if workdir or issue:
        target = Path(workdir).expanduser().resolve() if workdir else None
        issue_norm = str(issue or "").strip().lstrip("#").upper()
        matches = []
        for item in runs:
            run = item["run"]
            if target is not None:
                try:
                    if Path(str(run.get("repository") or "")).expanduser().resolve() != target:
                        continue
                except OSError:
                    continue
            if issue_norm:
                key = str(run.get("issue_key") or "").lstrip("#").upper()
                ref = str(run.get("issue_ref") or "").lstrip("#").upper()
                if issue_norm not in (key, ref):
                    continue
            matches.append(item)
        if not matches:
            raise SystemExit(
                "No matching run found"
                + (f" for workdir={workdir}" if workdir else "")
                + (f" issue={issue}" if issue else "")
                + "."
            )
        return runs, matches[0]
    if runs:
        return runs, runs[0]
    raise SystemExit(
        f"No factory runs found under {RUNS_ROOT}. Start one with factory-start first."
    )


def coordinator_is_running(run_dir):
    lock_path = Path(run_dir) / ".coordinator.lock"
    if not lock_path.exists():
        return False
    try:
        handle = open(lock_path, "a+", encoding="utf-8")
    except OSError:
        return None
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return None
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False
    finally:
        handle.close()


def _normalize_findings(raw):
    findings = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                findings.append({
                    "severity": str(
                        item.get("severity") or item.get("level") or "info"
                    ),
                    "description": str(
                        item.get("description") or item.get("message") or
                        item.get("title") or item.get("finding") or ""
                    )[:600],
                    "file": str(item.get("file") or item.get("path") or ""),
                    "line": item.get("line"),
                })
            elif item:
                findings.append({"severity": "info", "description": str(item)[:600], "file": "", "line": None})
    return findings[:12]


def _normalize_questions(raw):
    questions = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                text = item.get("question") or item.get("text") or item.get("description") or ""
                qid = item.get("id") or item.get("requirement_id") or ""
                blocking = item.get("blocking")
                suffix = ""
                if blocking is True:
                    suffix = " (blocking)"
                questions.append(f"{qid + ': ' if qid else ''}{str(text)[:600]}{suffix}")
            elif item:
                questions.append(str(item)[:600])
    return questions[:12]


def summarize_report(phase, report):
    if not isinstance(report, dict):
        return None
    status = str(report.get("status") or report.get("state") or "")
    summary = str(
        report.get("summary") or report.get("description") or
        report.get("title") or ""
    )
    link = ""
    if phase == "mr_creation":
        link = str(report.get("url") or report.get("web_url") or "")
        if not status:
            status = "CREATED" if link else ""
        if not summary:
            summary = str(report.get("title") or link)
    if phase == "notification":
        provider = report.get("provider") or ""
        http_status = report.get("http_status") or ""
        if provider or http_status:
            status = f"{provider} HTTP {http_status}".strip()
            if not summary and str(http_status).startswith("2"):
                summary = "Notification sent"
    result = {
        "status": status,
        "summary": summary[:1500],
        "findings": _normalize_findings(report.get("findings")),
        "questions": _normalize_questions(report.get("questions")),
    }
    if link:
        result["url"] = link
    for key in ("branch", "commit", "head_commit", "url", "kind", "provider", "http_status"):
        value = report.get(key)
        if value not in (None, "", []):
            result[key] = value if isinstance(value, (int, float, bool)) else str(value)[:500]
    evidence = report.get("evidence")
    if isinstance(evidence, list):
        result["evidence"] = [str(item)[:500] for item in evidence[:12]]
    if phase == "planning":
        commands = report.get("test_commands")
        if isinstance(commands, list):
            result["test_commands"] = [str(item) for item in commands[:20]]
        result["summary"] = summary[:1500] or "Plan ready for approval"
    return result


def _find_report_path(run_dir, phase):
    run_dir = Path(run_dir)
    for rel in REPORT_CANDIDATES.get(phase, []):
        path = run_dir / rel
        if path.is_file():
            return rel
    base = REPORT_BASENAMES.get(phase)
    if not base:
        return None
    for path in sorted(run_dir.rglob(base)):
        if path.is_file():
            return path.relative_to(run_dir).as_posix()
    return None


def collect_reports(run_dir):
    run_dir = Path(run_dir)
    reports = {}
    for phase in PHASES:
        rel = _find_report_path(run_dir, phase)
        if not rel:
            continue
        path = run_dir / rel
        data = read_json(path)
        summary = summarize_report(phase, data)
        if summary is not None:
            summary["path"] = rel
            summary["modified_at"] = datetime.datetime.fromtimestamp(
                path.stat().st_mtime, tz=datetime.timezone.utc
            ).isoformat()
            reports[phase] = summary
    return reports


def collect_artifacts(run_dir):
    artifacts = []
    for root_name in ARTIFACT_ROOTS:
        root = run_dir / root_name
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if path.name.startswith("."):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            artifacts.append({
                "path": path.relative_to(run_dir).as_posix(),
                "size": stat.st_size,
                "modified_at": datetime.datetime.fromtimestamp(
                    stat.st_mtime, tz=datetime.timezone.utc
                ).isoformat(),
            })
    artifacts.sort(key=lambda item: item["modified_at"], reverse=True)
    return artifacts[:MAX_ARTIFACTS]


def collect_events(run_dir):
    path = run_dir / "events.jsonl"
    events = []
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    item = {"event": "log", "message": line}
                if not isinstance(item, dict):
                    item = {"event": "log", "message": str(item)}
                events.append(item)
    except OSError:
        return []
    events = events[-MAX_EVENTS:]
    return events


def orca_cli_exe():
    """Resolve the Orca CLI executable (same order as factory_resolve_orca_cli)."""
    for candidate in (os.environ.get("FACTORY_ORCA_CLI", "").strip(),
                      os.environ.get("ORCA_CLI_COMMAND", "").strip()):
        if candidate:
            return candidate if shutil.which(candidate) else None
    if os.environ.get("ORCA_DEV_REPO_ROOT") and shutil.which("orca-dev"):
        return "orca-dev"
    if sys.platform.startswith("linux"):
        if shutil.which("orca-ide"):
            return "orca-ide"
        if os.environ.get("ORCA_TERMINAL_HANDLE") and shutil.which("orca"):
            return "orca"
    else:
        if shutil.which("orca"):
            return "orca"
        if shutil.which("orca-ide"):
            return "orca-ide"
    return None


def _run_orca_json(args, timeout=3.0):
    exe = orca_cli_exe()
    if not exe:
        return None, "Orca CLI not found on PATH"
    try:
        proc = subprocess.run(
            [exe] + args,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=os.environ,
        )
    except subprocess.TimeoutExpired:
        return None, "Orca CLI did not respond in time"
    except OSError as exc:
        return None, f"could not run Orca CLI: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return None, detail[:400] or f"Orca CLI exit {proc.returncode}"
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None, "Invalid JSON response from Orca CLI"
    if not payload.get("ok"):
        error = payload.get("error") or {}
        return None, str(error.get("message") or error.get("code") or "Orca CLI error")[:400]
    return payload.get("result") or {}, None


def collect_orca_info(orca_run_id):
    if not orca_run_id:
        return {"workers": [], "tasks": [], "error": "run_id unavailable"}
    now = time.monotonic()
    with _orca_cache_lock:
        cached = _orca_cache.get(orca_run_id)
        if cached and now - cached["at"] < ORCA_CACHE_SECONDS:
            return cached["data"]
    workers_raw, worker_err = _run_orca_json([
        "orchestration", "worker-list", "--run", orca_run_id, "--json",
    ])
    tasks_raw, task_err = _run_orca_json([
        "orchestration", "task-list", "--run", orca_run_id, "--json",
    ])
    workers = []
    if workers_raw:
        for worker in workers_raw.get("workers") or []:
            if not isinstance(worker, dict):
                continue
            workers.append({
                "dispatch_id": str(worker.get("dispatchId") or ""),
                "task_id": str(worker.get("taskId") or ""),
                "state": str(worker.get("state") or ""),
                "outcome": str(worker.get("outcome") or ""),
                "liveness": str(worker.get("liveness") or ""),
                "agent": str(worker.get("agent") or ""),
                "terminal_state": str(worker.get("terminalState") or ""),
                "activity": str(worker.get("activity") or ""),
                "last_activity": str(worker.get("lastActivity") or ""),
                "host": str(worker.get("host") or ""),
            })
    tasks = []
    if tasks_raw:
        for task in tasks_raw.get("tasks") or []:
            if not isinstance(task, dict):
                continue
            tasks.append({
                "task_id": str(task.get("id") or ""),
                "title": str(task.get("title") or task.get("task_title") or ""),
                "status": str(task.get("status") or ""),
                "dispatch_id": str(task.get("dispatchId") or ""),
                "assignee": str(task.get("assignee") or ""),
            })
    data = {
        "workers": workers,
        "tasks": tasks,
        "error": worker_err or task_err or None,
    }
    with _orca_cache_lock:
        _orca_cache[orca_run_id] = {"at": now, "data": data}
    return data


def build_resume_commands(run, state):
    repository = str(run.get("repository") or "")
    issue_ref = str(run.get("issue_ref") or run.get("issue_key") or "")
    tracker = str(run.get("issue_tracker") or "")
    base = (
        f"./adapters/orca/bin/factory-resume --workdir {shlex.quote(repository)} "
        f"--issue {shlex.quote(issue_ref)}"
    )
    if tracker:
        base += f" --tracker {shlex.quote(tracker)}"
    if run.get("scm_remote"):
        base += f" --remote {shlex.quote(str(run['scm_remote']))}"
    gate = state.get("pending_gate") or {}
    commands = []
    if gate:
        if gate.get("kind") == "approval":
            commands = [
                {"label": "Approve", "command": f"{base} --approve"},
                {"label": "Reject with reason", "command": f"{base} --reject --answer \"reason\""},
            ]
        else:
            commands = [
                {"label": "Answer", "command": f"{base} --answer \"answer\""},
                {"label": "Answer from file", "command": f"{base} --answer-file /path/to/answer.md"},
            ]
    status = str(state.get("status") or "")
    if status in ("BLOCKED", "FAILED"):
        commands.append({"label": "Retry phase", "command": f"{base} --retry"})
    implementation = (state.get("phases") or {}).get("implementation") or {}
    if run.get("sdd_mode") in ("jira_attachment", "github_comment") and \
            (gate.get("phase") in {"spec_validation", "feasibility", "planning"}) and \
            not implementation.get("attempts"):
        commands.append({
            "label": "Reopen SDD for amendment",
            "command": f"{base} --reopen-sdd",
        })
    if not commands:
        commands.append({"label": "Resume / check gate in Orca", "command": base})
    return commands


def collect_run_payload(entry):
    run_dir = Path(entry["run_dir"])
    run = entry.get("run") if isinstance(entry.get("run"), dict) else read_json(run_dir / "run.json", {}) or {}
    state = read_json(run_dir / "state.json", {}) or entry.get("state") or {}
    phases_state = state.get("phases") if isinstance(state.get("phases"), dict) else {}
    reports = collect_reports(run_dir)
    phases = []
    complete_count = 0
    for name in PHASES:
        ps = phases_state.get(name) if isinstance(phases_state.get(name), dict) else {}
        attempts = ps.get("attempts") if isinstance(ps.get("attempts"), list) else []
        active_no = ps.get("active_attempt")
        active_attempt = None
        if active_no is not None:
            for item in attempts:
                if isinstance(item, dict) and item.get("attempt") == active_no:
                    active_attempt = item
                    break
        missing_draft_state = name == "sdd_drafting" and name not in phases_state
        status = str(ps.get("status") or ("SKIPPED" if missing_draft_state else "pending"))
        if status in ("COMPLETED", "APPROVED", "SKIPPED"):
            complete_count += 1
        report = reports.get(name)
        phases.append({
            "name": name,
            "label": PHASE_LABELS.get(name, name),
            "hint": PHASE_HINTS.get(name, ""),
            "status": status,
            "attempts": len(attempts),
            "failures": int(ps.get("failures") or 0),
            "active_attempt": active_attempt,
            "report": report,
            "result_status": str((ps.get("result") or {}).get("status") or "") if isinstance(ps.get("result"), dict) else "",
        })
    status = str(state.get("status") or "IN_PROGRESS")
    if status == "COMPLETED":
        progress = 100
    else:
        progress = int(round(100 * complete_count / max(len(PHASES), 1)))
    current_phase = str(state.get("current_phase") or "")
    active_attempt = None
    for phase in phases:
        if phase["name"] == current_phase and phase["active_attempt"]:
            active_attempt = dict(phase["active_attempt"])
            active_attempt["phase"] = phase["name"]
            active_attempt["phase_label"] = phase["label"]
            break
    if active_attempt is None:
        for phase in phases:
            if phase["active_attempt"]:
                active_attempt = dict(phase["active_attempt"])
                active_attempt["phase"] = phase["name"]
                active_attempt["phase_label"] = phase["label"]
                break
    orca_run_id = str(run.get("run_id") or "")
    orca = collect_orca_info(orca_run_id)
    return {
        "id": entry["id"],
        "generated_at": utc_now_iso(),
        "run": {
            "issue_key": run.get("issue_key"),
            "issue_ref": run.get("issue_ref"),
            "issue_tracker": run.get("issue_tracker"),
            "issue_url": run.get("issue_url"),
            "objective": run.get("objective"),
            "repository": run.get("repository"),
            "factory_root": run.get("factory_root"),
            "scm_provider": run.get("scm_provider"),
            "scm_repository": run.get("scm_repository"),
            "scm_web_url": run.get("scm_web_url"),
            "base_branch": run.get("base_branch"),
            "notification_provider": run.get("notification_provider"),
            "run_id": run.get("run_id"),
            "created_at": run.get("created_at"),
            "sdd_source": run.get("sdd_source"),
            "sdd_mode": run.get("sdd_mode"),
        },
        "run_dir": str(run_dir),
        "status": status,
        "current_phase": current_phase,
        "current_phase_label": PHASE_LABELS.get(current_phase, current_phase),
        "progress": progress,
        "phases": phases,
        "pending_gate": state.get("pending_gate"),
        "last_error": state.get("last_error"),
        "review_cycles": int(state.get("review_cycles") or 0),
        "human_decisions": (state.get("human_decisions") or [])[-10:],
        "implementation": state.get("implementation") or {},
        "approved_plan": state.get("approved_plan") or {},
        "sdd_writeback": state.get("sdd_writeback") or {},
        "updated_at": state.get("updated_at"),
        "coordinator_active": coordinator_is_running(run_dir),
        "active_attempt": active_attempt,
        "orca": orca,
        "events": collect_events(run_dir),
        "artifacts": collect_artifacts(run_dir),
        "commands": build_resume_commands(run, state),
    }


def run_attention_info(state):
    """Derive needs_attention / waiting_for / active from state.json values."""
    status = str(state.get("status") or "")
    gate = state.get("pending_gate") if isinstance(state.get("pending_gate"), dict) else {}
    phases = state.get("phases") if isinstance(state.get("phases"), dict) else {}
    waiting_phase = gate.get("phase") or None
    kind = str(gate.get("kind") or "")
    waiting_status = ""
    for name in PHASES:
        phase_status = str((phases.get(name) or {}).get("status") or "")
        if phase_status.startswith("WAITING"):
            waiting_status = phase_status
            waiting_phase = waiting_phase or name
            break
    needs_attention = bool(waiting_phase) or status in ("BLOCKED", "FAILED")
    waiting_for = ""
    if waiting_phase:
        short = {"planning": "Plan", "mr_creation": "MR", "sdd_drafting": "SDD"}
        label = short.get(waiting_phase) or PHASE_LABELS.get(waiting_phase, waiting_phase)
        if not kind:
            kind = "approval" if waiting_status.endswith("APPROVAL") else "questions"
        if kind in ("questions", "question"):
            waiting_for = "Answer questions"
        elif kind == "approval":
            waiting_for = f"{label} approval"
        else:
            waiting_for = "Human input required"
    elif status in ("BLOCKED", "FAILED"):
        waiting_for = "Retry or review the failure"
    active = status in ("IN_PROGRESS", "RUNNING")
    return needs_attention, waiting_for, active


def list_runs_payload(entries):
    runs = []
    for entry in entries:
        run = entry.get("run") or {}
        state = read_json(Path(entry["run_dir"]) / "state.json", {}) or entry.get("state") or {}
        needs_attention, waiting_for, active = run_attention_info(state)
        runs.append({
            "id": entry["id"],
            "issue_ref": run.get("issue_ref") or run.get("issue_key") or entry["id"],
            "objective": run.get("objective") or "",
            "repository": run.get("repository") or "",
            "scm_web_url": run.get("scm_web_url") or "",
            "status": state.get("status") or "IN_PROGRESS",
            "current_phase": state.get("current_phase") or "",
            "updated_at": state.get("updated_at") or run.get("created_at") or "",
            "created_at": run.get("created_at") or "",
            "needs_attention": needs_attention,
            "waiting_for": waiting_for,
            "active": active,
        })
    return runs


INDEX_HTML = r"""<!doctype html>
<html lang="en-GB">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Orca Software Factory — Progress</title>
<style>
:root {
  color-scheme: light dark;
  --bg: #f4f6fb;
  --panel: #ffffff;
  --panel-2: #f8fafc;
  --border: #dce3ee;
  --text: #172033;
  --muted: #64748b;
  --faint: #94a3b8;
  --accent: #4f46e5;
  --accent-soft: #eef2ff;
  --ok: #15803d;
  --ok-bg: #dcfce7;
  --run: #1d4ed8;
  --run-bg: #dbeafe;
  --wait: #b45309;
  --wait-bg: #fef3c7;
  --fail: #b91c1c;
  --fail-bg: #fee2e2;
  --blocked: #9f1239;
  --blocked-bg: #ffe4e6;
  --pending: #64748b;
  --pending-bg: #e2e8f0;
  --shadow: 0 8px 30px rgba(15, 23, 42, .07);
  --radius: 16px;
  --mono: ui-monospace, SFMono-Regular, Menlo, Cairo, monospace;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0b1120;
    --panel: #111a2e;
    --panel-2: #0e1628;
    --border: #22304a;
    --text: #e5edf9;
    --muted: #94a3b8;
    --faint: #64748b;
    --accent: #818cf8;
    --accent-soft: #1e2452;
    --ok: #4ade80;
    --ok-bg: #103222;
    --run: #60a5fa;
    --run-bg: #122a4d;
    --wait: #fbbf24;
    --wait-bg: #3a2a0b;
    --fail: #f87171;
    --fail-bg: #3c1515;
    --blocked: #fb7185;
    --blocked-bg: #3b1220;
    --pending: #94a3b8;
    --pending-bg: #1b2740;
    --shadow: 0 12px 40px rgba(0, 0, 0, .28);
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  font-size: 14px;
  line-height: 1.45;
}
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
code, pre, .mono { font-family: var(--mono); }
.topbar {
  position: sticky; top: 0; z-index: 20;
  display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
  padding: 12px 22px;
  background: color-mix(in srgb, var(--panel) 88%, transparent);
  backdrop-filter: blur(10px);
  border-bottom: 1px solid var(--border);
}
.brand { display: flex; align-items: center; gap: 10px; font-weight: 800; letter-spacing: -.02em; font-size: 16px; }
.brand .logo {
  width: 28px; height: 28px; border-radius: 9px; display: grid; place-items: center;
  background: linear-gradient(135deg, #6366f1, #22d3ee); color: white; font-size: 15px;
}
.run-select {
  margin-left: auto; display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
}
select, button {
  font: inherit; color: var(--text); background: var(--panel-2);
  border: 1px solid var(--border); border-radius: 10px; padding: 7px 10px;
}
button { cursor: pointer; }
button:hover { border-color: var(--accent); }
button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
.live { display: inline-flex; align-items: center; gap: 6px; color: var(--muted); font-size: 12px; white-space: nowrap; }
.live .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--ok); box-shadow: 0 0 0 3px color-mix(in srgb, var(--ok) 20%, transparent); }
.live.stale .dot { background: var(--fail); box-shadow: none; }
.wrap { max-width: 1420px; margin: 0 auto; padding: 20px 22px 50px; }
.banner {
  display: none; margin-bottom: 14px; padding: 10px 14px; border-radius: 12px;
  border: 1px solid var(--border); background: var(--panel); color: var(--muted);
}
.banner.show { display: block; }
.hero {
  background: var(--panel); border: 1px solid var(--border); border-radius: var(--radius);
  padding: 20px 22px; box-shadow: var(--shadow); margin-bottom: 18px;
}
.hero-top { display: flex; gap: 16px; align-items: flex-start; justify-content: space-between; flex-wrap: wrap; }
.hero h1 { margin: 0 0 4px; font-size: 20px; letter-spacing: -.02em; }
.hero .objective { color: var(--muted); margin: 0 0 12px; max-width: 900px; }
.chips { display: flex; flex-wrap: wrap; gap: 8px; }
.chip {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 4px 9px; border-radius: 999px; background: var(--panel-2);
  border: 1px solid var(--border); color: var(--muted); font-size: 12px;
}
.chip b { color: var(--text); font-weight: 600; }
.status-pill {
  display: inline-flex; align-items: center; gap: 7px; padding: 7px 12px;
  border-radius: 999px; font-weight: 700; font-size: 13px; white-space: nowrap;
}
.st-completed, .st-approved, .st-skipped { color: var(--ok); background: var(--ok-bg); }
.st-running, .st-in_progress { color: var(--run); background: var(--run-bg); }
.st-waiting_for_human, .st-waiting_approval, .st-retrying { color: var(--wait); background: var(--wait-bg); }
.st-failed, .st-blocked, .st-changes_requested { color: var(--fail); background: var(--fail-bg); }
.st-pending { color: var(--pending); background: var(--pending-bg); }
.progress-row { display: flex; align-items: center; gap: 12px; margin-top: 16px; }
.progress-track { flex: 1; height: 9px; border-radius: 999px; background: var(--pending-bg); overflow: hidden; }
.progress-fill { height: 100%; border-radius: 999px; background: linear-gradient(90deg, #6366f1, #22d3ee); transition: width .4s ease; }
.progress-label { font-weight: 700; font-size: 13px; min-width: 40px; text-align: right; }
.grid { display: grid; grid-template-columns: minmax(330px, 430px) minmax(0, 1fr); gap: 18px; align-items: start; }
@media (max-width: 950px) { .grid { grid-template-columns: 1fr; } }
.card {
  background: var(--panel); border: 1px solid var(--border); border-radius: var(--radius);
  box-shadow: var(--shadow); padding: 16px 18px; margin-bottom: 18px;
}
.card h2 {
  margin: 0 0 12px; font-size: 13px; text-transform: uppercase;
  letter-spacing: .08em; color: var(--muted);
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
}
.card h2 .count { color: var(--faint); font-weight: 500; letter-spacing: 0; text-transform: none; }
.phase-list { list-style: none; padding: 0; margin: 0; }
.phase {
  position: relative; display: flex; gap: 12px; padding: 11px 10px;
  border-radius: 12px; border: 1px solid transparent;
}
.phase + .phase { margin-top: 4px; }
.phase.current { background: var(--accent-soft); border-color: color-mix(in srgb, var(--accent) 35%, transparent); }
.phase:not(:last-child)::after {
  content: ""; position: absolute; left: 25px; top: 40px; bottom: -8px;
  width: 2px; background: var(--border);
}
.phase-step {
  flex: 0 0 30px; height: 30px; border-radius: 50%; display: grid; place-items: center;
  font-weight: 700; font-size: 12px; background: var(--pending-bg); color: var(--pending);
  position: relative; z-index: 1; border: 1px solid var(--border);
}
.phase.st-completed .phase-step, .phase.st-approved .phase-step, .phase.st-skipped .phase-step { background: var(--ok); color: #fff; border-color: transparent; }
.phase.st-running .phase-step, .phase.st-in_progress .phase-step { background: var(--run); color: #fff; border-color: transparent; }
.phase.st-waiting_for_human .phase-step, .phase.st-waiting_approval .phase-step { background: var(--wait); color: #fff; border-color: transparent; }
.phase.st-failed .phase-step, .phase.st-blocked .phase-step, .phase.st-changes_requested .phase-step { background: var(--fail); color: #fff; border-color: transparent; }
.phase-main { min-width: 0; flex: 1; }
.phase-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.phase-name { font-weight: 700; }
.phase-status { font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 999px; }
.phase-hint { color: var(--muted); font-size: 12px; margin-top: 2px; }
.phase-meta { color: var(--faint); font-size: 11px; margin-top: 5px; display: flex; flex-wrap: wrap; gap: 8px; }
.phase-report { margin-top: 7px; padding: 8px 10px; border-radius: 9px; background: var(--panel-2); border: 1px solid var(--border); font-size: 12px; }
.phase-report .report-status { font-weight: 700; margin-right: 6px; }
.phase-report .report-summary { color: var(--muted); overflow-wrap: anywhere; white-space: pre-wrap; max-height: 120px; overflow: auto; }
.phase-report .findings { margin: 6px 0 0; padding-left: 18px; color: var(--fail); font-size: 12px; }
.gate-card {
  border-color: color-mix(in srgb, var(--wait) 55%, var(--border));
  background: linear-gradient(180deg, color-mix(in srgb, var(--wait-bg) 55%, var(--panel)), var(--panel));
}
.gate-question { white-space: pre-wrap; overflow-wrap: anywhere; background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; margin: 8px 0 12px; }
.cmd { display: flex; gap: 8px; align-items: stretch; margin-top: 8px; }
.cmd code { flex: 1; display: block; padding: 8px 10px; border-radius: 9px; background: var(--panel-2); border: 1px solid var(--border); overflow-x: auto; white-space: nowrap; font-size: 12px; }
.cmd-label { font-size: 12px; color: var(--muted); margin-bottom: 2px; }
.cmd button { padding: 7px 10px; flex: 0 0 auto; }
textarea.action-text {
  font: inherit; color: var(--text); background: var(--panel-2);
  border: 1px solid var(--border); border-radius: 10px; padding: 8px 10px;
  width: 100%; min-height: 70px; resize: vertical; margin-top: 10px;
}
button[disabled], textarea[disabled] { opacity: .55; cursor: not-allowed; }
.action-log {
  margin-top: 10px; padding: 10px 12px; border-radius: 10px;
  border: 1px solid var(--border); background: var(--panel-2);
  font-family: var(--mono); font-size: 12px; max-height: 240px; overflow: auto;
  white-space: pre-wrap; overflow-wrap: anywhere;
}
.sdd-review-head { margin: 10px 0 6px; }
.sdd-marker {
  margin-top: 10px; padding: 10px 12px; border-radius: 10px;
  border: 1px solid var(--border); background: var(--panel);
}
.sdd-marker-head { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.sdd-marker-text {
  margin: 8px 0 0; padding: 8px 10px; border-radius: 9px;
  background: var(--panel-2); border: 1px solid var(--border);
  font-family: var(--mono); font-size: 12px; white-space: pre-wrap; overflow-wrap: anywhere;
}
.sdd-question { margin-top: 8px; }
.error-box { border: 1px solid color-mix(in srgb, var(--fail) 45%, var(--border)); background: color-mix(in srgb, var(--fail-bg) 45%, var(--panel)); border-radius: 12px; padding: 12px 14px; margin-bottom: 14px; }
.error-box .title { font-weight: 700; color: var(--fail); margin-bottom: 4px; }
.error-box .reason { white-space: pre-wrap; overflow-wrap: anywhere; }
.worker {
  padding: 11px 12px; border: 1px solid var(--border); border-radius: 12px;
  background: var(--panel-2); margin-top: 8px;
}
.worker.active { border-color: color-mix(in srgb, var(--run) 45%, var(--border)); background: color-mix(in srgb, var(--run-bg) 35%, var(--panel)); }
.worker-top { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.worker-title { font-weight: 700; }
.worker-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 6px 14px; margin-top: 8px; font-size: 12px; }
.kv .k { color: var(--faint); display: block; font-size: 10px; text-transform: uppercase; letter-spacing: .06em; }
.kv .v { overflow-wrap: anywhere; }
.muted { color: var(--muted); }
.small { font-size: 12px; }
.empty { color: var(--muted); padding: 8px 0; }
details.report-extra { margin-top: 8px; }
details.report-extra summary { cursor: pointer; color: var(--muted); font-size: 12px; }
.finding { margin-top: 6px; padding: 6px 8px; border-left: 3px solid var(--fail); background: var(--panel-2); border-radius: 6px; }
.finding .sev { font-weight: 700; font-size: 11px; color: var(--fail); text-transform: uppercase; }
.evidence-list { margin: 6px 0 0; padding-left: 18px; font-size: 12px; color: var(--muted); }
.artifacts { display: flex; flex-wrap: wrap; gap: 8px; }
.artifact-btn { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; }
.artifact-btn .size { color: var(--faint); }
.timeline { list-style: none; margin: 0; padding: 0; }
.timeline li { display: flex; gap: 10px; padding: 7px 0; border-bottom: 1px dashed var(--border); font-size: 12px; }
.timeline li:last-child { border-bottom: 0; }
.timeline .time { flex: 0 0 138px; color: var(--faint); font-family: var(--mono); font-size: 11px; }
.timeline .event { min-width: 0; overflow-wrap: anywhere; }
.timeline .event b { margin-right: 6px; }
.timeline .detail { color: var(--muted); }
.toast {
  position: fixed; bottom: 20px; left: 50%; transform: translateX(-50%) translateY(20px);
  background: #111827; color: #fff; padding: 9px 14px; border-radius: 999px;
  opacity: 0; pointer-events: none; transition: .2s ease; z-index: 50; font-size: 13px;
}
.toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
.modal-backdrop {
  position: fixed; inset: 0; background: rgba(2, 6, 23, .62); backdrop-filter: blur(4px);
  display: none; align-items: center; justify-content: center; padding: 24px; z-index: 40;
}
.modal-backdrop.show { display: flex; }
.modal {
  width: min(980px, 100%); max-height: 86vh; display: flex; flex-direction: column;
  background: var(--panel); border: 1px solid var(--border); border-radius: var(--radius);
  box-shadow: 0 24px 80px rgba(0, 0, 0, .4); overflow: hidden;
}
.modal-head { display: flex; align-items: center; gap: 10px; padding: 12px 16px; border-bottom: 1px solid var(--border); }
.modal-head .path { font-family: var(--mono); font-size: 12px; overflow-wrap: anywhere; flex: 1; }
.modal pre { margin: 0; padding: 16px; overflow: auto; flex: 1; background: var(--panel-2); font-size: 12px; line-height: 1.5; white-space: pre-wrap; overflow-wrap: anywhere; }
.section-desc { color: var(--muted); font-size: 12px; margin: -4px 0 10px; }
.runs-summary { color: var(--muted); font-size: 12px; white-space: nowrap; }
.runs-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 16px; }
.run-card {
  background: var(--panel); border: 1px solid var(--border); border-radius: var(--radius);
  box-shadow: var(--shadow); padding: 16px 18px; cursor: pointer;
  display: flex; flex-direction: column; gap: 8px;
}
.run-card:hover { border-color: var(--accent); }
.run-card.attention { border-color: color-mix(in srgb, var(--wait) 55%, var(--border)); }
.run-card .run-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
.run-card .run-issue { font-weight: 700; font-size: 15px; }
.run-card .run-objective { color: var(--muted); font-size: 13px; }
.run-card .run-meta { color: var(--faint); font-size: 12px; display: flex; flex-wrap: wrap; gap: 10px; }
.need-badge {
  display: inline-flex; align-items: center; gap: 6px; padding: 5px 10px;
  border-radius: 999px; font-weight: 700; font-size: 12px;
  color: var(--wait); background: var(--wait-bg);
}
@media (max-width: 650px) {
  .wrap { padding: 14px 12px 40px; }
  .topbar { padding: 10px 12px; }
  .run-select { margin-left: 0; width: 100%; }
  .run-select select { flex: 1; min-width: 0; }
  .timeline .time { flex-basis: 95px; }
}
</style>
</head>
<body>
<header class="topbar">
  <div class="brand"><span class="logo">◆</span> Orca Software Factory</div>
  <button id="all-runs-btn" title="Show all runs">← All runs</button>
  <span class="runs-summary" id="runs-summary"></span>
  <div class="run-select">
    <select id="run-select" title="Select run"></select>
    <button id="refresh-btn" title="Refresh now">Refresh</button>
    <span class="live" id="live-indicator"><span class="dot"></span><span id="live-text">Live</span></span>
  </div>
</header>
<main class="wrap">
  <div class="banner" id="banner"></div>
  <div id="content"><div class="card"><div class="empty">Loading dashboard…</div></div></div>
</main>
<div class="toast" id="toast"></div>
<div class="modal-backdrop" id="modal-backdrop">
  <div class="modal">
    <div class="modal-head">
      <div class="path" id="modal-path"></div>
      <button id="modal-close">Close</button>
    </div>
    <pre id="modal-body"></pre>
  </div>
</div>
<script>
const STATUS_LABELS = {
  IN_PROGRESS: 'In progress',
  WAITING_FOR_HUMAN: 'Waiting for a person',
  COMPLETED: 'Completed',
  BLOCKED: 'Blocked',
  FAILED: 'Failed',
  RUNNING: 'Running',
  APPROVED: 'Approved',
  SKIPPED: 'Skipped',
  WAITING_APPROVAL: 'Waiting for approval',
  RETRYING: 'Retrying',
  CHANGES_REQUESTED: 'Changes requested',
  PENDING: 'Pending',
  pending: 'Pending',
  PASS: 'PASS',
  FAIL: 'FAIL'
};
const STATUS_ICONS = {
  COMPLETED: '✓', APPROVED: '✓', SKIPPED: '✓', RUNNING: '●', IN_PROGRESS: '●',
  WAITING_FOR_HUMAN: '⏸', WAITING_APPROVAL: '⏸', RETRYING: '↻',
  FAILED: '✕', BLOCKED: '✕', CHANGES_REQUESTED: '✕'
};
const PHASE_TITLES = {
  sdd_drafting: 'SDD drafting',
  spec_validation: 'SDD validation',
  feasibility: 'Feasibility analysis',
  planning: 'Planning',
  implementation: 'Implementation',
  testing: 'Testing',
  independent_review: 'Independent review',
  mr_creation: 'MR/PR publication',
  notification: 'Notification'
};
const app = {
  runs: [], runId: null, data: null, loading: false,
  lastOk: 0, timer: null, artifactReq: 0,
};
function phaseTitle(name) { return PHASE_TITLES[name] || name || '—'; }

function esc(value) {
  return String(value == null ? '' : value)
    .replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;').replaceAll("'", '&#39;');
}
function statusLabel(status) { return STATUS_LABELS[status] || status || 'Unknown'; }
function statusClass(status) {
  const s = String(status || 'pending').toLowerCase().replace(/[^a-z_]/g, '_');
  return 'st-' + s;
}
function statusIcon(status) {
  return STATUS_ICONS[status] || (STATUS_ICONS[String(status || '').toUpperCase()]) || '·';
}
function fmtDate(iso, withDate = true) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso);
  const opts = withDate
    ? { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', second: '2-digit' }
    : { hour: '2-digit', minute: '2-digit', second: '2-digit' };
  return new Intl.DateTimeFormat('en-GB', opts).format(d);
}
function fmtBytes(n) {
  if (n == null) return '';
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
  return (n / (1024 * 1024)).toFixed(1) + ' MB';
}
function duration(start, end) {
  if (!start) return '';
  const a = new Date(start).getTime();
  const b = end ? new Date(end).getTime() : Date.now();
  if (isNaN(a) || isNaN(b)) return '';
  const sec = Math.max(0, Math.round((b - a) / 1000));
  if (sec < 60) return sec + 's';
  const min = Math.floor(sec / 60);
  if (min < 60) return min + 'm ' + (sec % 60) + 's';
  return Math.floor(min / 60) + 'h ' + (min % 60) + 'm';
}
function toast(text) {
  const el = document.getElementById('toast');
  el.textContent = text;
  el.classList.add('show');
  setTimeout(() => el.classList.remove('show'), 1400);
}
async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast('Command copied');
  } catch (e) {
    const ta = document.createElement('textarea');
    ta.value = text; document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); toast('Command copied'); }
    catch (_) { toast('Could not copy'); }
    ta.remove();
  }
}

const FACTORY_TOKEN = document.querySelector('meta[name="factory-token"]')?.content || '';

async function api(path) {
  const res = await fetch(path, {
    cache: 'no-store',
    headers: { 'Accept': 'application/json' },
  });
  if (!res.ok) throw new Error('HTTP ' + res.status);
  return res.json();
}

async function postAction(action, text) {
  const res = await fetch('/api/action', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-Factory-Token': FACTORY_TOKEN,
    },
    body: JSON.stringify({ run: app.runId, action: action, text: text || '' }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
  return data;
}

async function submitFactoryAction(btn) {
  const action = btn.dataset.factoryAction;
  const srcId = btn.dataset.textSource;
  const text = srcId ? ((document.getElementById(srcId) || {}).value || '') : '';
  if ((action === 'reject' || action === 'answer') && !text.trim()) {
    showBanner('A text is required for "' + action + '".');
    return;
  }
  const labels = {
    approve: 'Approve this step?',
    reject: 'Reject with this reason?',
    answer: 'Send this answer?',
    retry: 'Retry the current phase?',
  };
  if (!window.confirm(labels[action] || ('Run action ' + action + '?'))) return;
  btn.disabled = true;
  try {
    const res = await postAction(action, text);
    app.actionLog = { rel: res.log, pid: res.pid };
    const st = document.getElementById('action-status');
    if (st) st.textContent = 'Submitted — coordinator started (pid ' + res.pid + ').';
    const lg = document.getElementById('action-log');
    if (lg) { lg.style.display = 'block'; lg.textContent = ''; }
    pollActionLog();
    setTimeout(() => { refresh(); }, 800);
  } catch (e) {
    showBanner('Action failed: ' + e.message);
    btn.disabled = false;
  }
}

async function pollActionLog() {
  if (!app.actionLog) return;
  try {
    const res = await fetch(
      `/api/artifact?run=${encodeURIComponent(app.runId)}&rel=${encodeURIComponent(app.actionLog.rel)}`,
      { cache: 'no-store' });
    if (res.ok) {
      const el = document.getElementById('action-log');
      if (el) {
        el.style.display = 'block';
        el.textContent = await res.text();
        el.scrollTop = el.scrollHeight;
      }
    }
  } catch (_) {}
}

// ---------- SDD review (sdd_drafting approval gate) ----------
async function loadSddReview() {
  const el = document.getElementById('sdd-review');
  if (!el) return;
  try {
    const res = await fetch(`/api/sdd-review?run=${encodeURIComponent(app.runId)}`,
      { cache: 'no-store' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      renderSddReviewError(data.error || ('HTTP ' + res.status));
      return;
    }
    app.sdd = data;
    renderSddReview();
  } catch (e) {
    renderSddReviewError(e.message);
  }
}

function renderSddReviewError(message) {
  const el = document.getElementById('sdd-review');
  if (!el) return;
  el.innerHTML = `
    <div class="small" style="color:var(--fail)">${esc(message)}</div>
    <div class="row" style="margin-top:8px"><button data-sdd-reload>Reload</button></div>`;
  bindDynamicActions();
}

function _sddApproveState(markerCount) {
  const btn = document.getElementById('gate-approve-btn');
  const note = document.getElementById('gate-approve-note');
  if (!btn) return;
  if (markerCount > 0) {
    btn.disabled = true;
    if (note) note.textContent = `Confirm or edit the ${markerCount} remaining AI proposals first`;
    return;
  }
  const acts = (app.data && app.data.actions) || {};
  btn.disabled = !acts.enabled;
  if (note) note.textContent = acts.enabled ? '' : (acts.reason || '');
}

function renderSddReview() {
  const el = document.getElementById('sdd-review');
  const d = app.sdd;
  if (!el || !d) return;
  const markers = d.markers || [];
  const questions = d.questions || [];
  const openQ = questions.filter(q => !String(q.answer || '').trim()).length;
  const blockingQ = questions.filter(q =>
    /yes/i.test(String(q.blocking || '')) && !String(q.answer || '').trim()).length;
  let html = `
    <div class="sdd-review-head">
      🤖 <b>${d.marker_count}</b> AI proposal${d.marker_count === 1 ? '' : 's'} to confirm
      · ${openQ} open question${openQ === 1 ? '' : 's'} (${blockingQ} blocking, unanswered)
    </div>`;
  if (blockingQ) {
    html += `<div class="small" style="color:var(--wait);margin-top:4px">⚠ ${blockingQ} blocking question(s) still have no answer.</div>`;
  }
  html += markers.map(mk => `
    <div class="sdd-marker" data-mid="${esc(mk.id)}">
      <div class="sdd-marker-head">
        <span class="chip">${esc(mk.section || '—')}</span>
        <span class="small muted">line ${mk.line} · ${mk.kind === 'section' ? 'whole section' : esc(mk.kind)}</span>
      </div>
      <pre class="sdd-marker-text">${esc(mk.text)}</pre>
      <div class="sdd-marker-edit" style="display:none">
        <textarea class="action-text" style="min-height:110px"></textarea>
        <div class="row" style="margin-top:6px">
          <button class="primary" data-sdd-save="${esc(mk.id)}">Save</button>
          <button data-sdd-cancel="${esc(mk.id)}">Cancel</button>
        </div>
      </div>
      <div class="row sdd-marker-actions" style="margin-top:8px">
        <button class="primary" data-sdd-confirm="${esc(mk.id)}">Confirm</button>
        <button data-sdd-edit="${esc(mk.id)}">Edit</button>
      </div>
    </div>`).join('');
  if (questions.length) {
    html += `<h3 style="margin:14px 0 6px;font-size:13px">Open questions</h3>` +
      questions.map(q => `
        <div class="sdd-question">
          <div class="small"><b>${esc(q.id)}</b> ${esc(q.question)}
            <span class="muted">· ${esc(q.owner)} · Blocking: ${esc(q.blocking)}</span></div>
          <textarea class="action-text" id="qa-${esc(q.id)}" placeholder="Answer"
            style="min-height:40px">${esc(q.answer || '')}</textarea>
        </div>`).join('') +
      `<div class="row" style="margin-top:8px"><button data-sdd-answers>Save answers</button></div>`;
  }
  html += `
    <div class="row" style="margin-top:12px">
      <button data-sdd-confirm-all ${d.marker_count ? '' : 'disabled'}>Confirm all remaining</button>
    </div>
    <details style="margin-top:10px">
      <summary class="small muted" style="cursor:pointer">View full SDD</summary>
      <pre class="action-log" style="max-height:420px">${esc(d.content || '')}</pre>
    </details>`;
  el.innerHTML = html;
  _sddApproveState(d.marker_count);
  bindDynamicActions();
}

async function postSddEdit(payload) {
  const res = await fetch('/api/sdd-edit', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-Factory-Token': FACTORY_TOKEN,
    },
    body: JSON.stringify(Object.assign(
      { run: app.runId, base_sha256: (app.sdd || {}).sha256 || '' }, payload)),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    if (res.status === 409) {
      renderSddReviewError(data.error || 'The SDD changed on disk since you loaded it — reload');
      return null;
    }
    throw new Error(data.error || ('HTTP ' + res.status));
  }
  app.sdd = data;
  renderSddReview();
  return data;
}

async function sddButtonAction(btn) {
  const id = btn.dataset.sddConfirm;
  const marker = (app.sdd.markers || []).find(m => m.id === id);
  if (!marker) return;
  try {
    await postSddEdit({ edits: [{ id: id, action: 'confirm' }] });
  } catch (e) { showBanner('SDD edit failed: ' + e.message); }
}

async function sddSaveEdit(card) {
  const id = card.dataset.mid;
  const text = card.querySelector('.sdd-marker-edit textarea').value;
  app.sddEditing = false;
  try {
    const res = await postSddEdit({ edits: [{ id: id, action: 'replace', text: text }] });
    if (res === null) app.sddEditing = true; // stale file shown; keep editing state off
  } catch (e) {
    app.sddEditing = true;
    showBanner('SDD edit failed: ' + e.message);
  }
}

async function sddConfirmAll() {
  const n = (app.sdd || {}).marker_count || 0;
  if (!n) return;
  if (!window.confirm(
      `This accepts every AI proposal as written (${n} remaining). Continue?`)) return;
  try {
    await postSddEdit({ confirm_all: true });
  } catch (e) { showBanner('SDD edit failed: ' + e.message); }
}

async function sddSaveAnswers() {
  const answers = ((app.sdd || {}).questions || [])
    .map(q => {
      const ta = document.getElementById('qa-' + q.id);
      return { id: q.id, answer: ta ? ta.value : '' };
    })
    .filter(a => a.answer.trim());
  if (!answers.length) { showBanner('No answers to save.'); return; }
  try {
    await postSddEdit({ answers: answers });
  } catch (e) { showBanner('Saving answers failed: ' + e.message); }
}

function showBanner(text) {
  const el = document.getElementById('banner');
  if (!text) { el.classList.remove('show'); return; }
  el.textContent = text;
  el.classList.add('show');
}

function resolveSelection(data) {
  const params = new URLSearchParams(location.search);
  let wanted = params.get('run');
  let stored = null;
  try { stored = localStorage.getItem('factory-dashboard-run'); } catch (_) {}
  if (wanted === null) wanted = stored;
  if (wanted === null) wanted = data.default_run || '';
  if (wanted && !app.runs.some(r => r.id === wanted)) wanted = data.default_run || '';
  app.runId = wanted || null;
}

function renderRunSelect() {
  const select = document.getElementById('run-select');
  if (document.activeElement === select) return;
  if (!app.runs.length) {
    select.innerHTML = '<option value="">No runs</option>';
    select.disabled = true;
    return;
  }
  select.disabled = false;
  const options = ['<option value="">◆ All runs</option>'].concat(app.runs.map(r => {
    const label = `${r.issue_ref} · ${r.objective || r.id} — ${statusLabel(r.status)}`;
    return `<option value="${esc(r.id)}"${r.id === app.runId ? ' selected' : ''}>${esc(label)}</option>`;
  }));
  select.innerHTML = options.join('');
  select.value = app.runId || '';
}

function updateHeaderCounts() {
  const total = app.runs.length;
  const active = app.runs.filter(r => r.active).length;
  const attention = app.runs.filter(r => r.needs_attention).length;
  document.getElementById('runs-summary').textContent =
    `${total} run${total === 1 ? '' : 's'} · ${active} active · ${attention} need attention`;
  document.title = (attention ? `(${attention}) ` : '') + 'Orca Software Factory';
}

function fmtRel(iso) {
  if (!iso) return '—';
  const d = new Date(iso).getTime();
  if (isNaN(d)) return String(iso);
  const sec = Math.max(0, Math.round((Date.now() - d) / 1000));
  if (sec < 60) return sec + 's ago';
  const min = Math.floor(sec / 60);
  if (min < 60) return min + 'm ago';
  const hr = Math.floor(min / 60);
  if (hr < 24) return hr + 'h ago';
  return Math.floor(hr / 24) + 'd ago';
}

function shortRepo(path) {
  const txt = String(path || '').replace(/[/\\]+$/, '');
  return txt.split(/[/\\]/).pop() || txt || '—';
}

function renderOverview() {
  const sorted = app.runs.slice().sort((a, b) =>
    (b.needs_attention ? 1 : 0) - (a.needs_attention ? 1 : 0) ||
    (b.active ? 1 : 0) - (a.active ? 1 : 0) ||
    String(b.updated_at || '').localeCompare(String(a.updated_at || '')));
  const cards = sorted.map(r => `
    <div class="run-card ${r.needs_attention ? 'attention' : ''}" data-runid="${esc(r.id)}" role="button" tabindex="0">
      <div class="run-head">
        <span class="run-issue">${esc(r.issue_ref || r.id)}</span>
        <span class="status-pill ${statusClass(r.status)}">${statusIcon(r.status)} ${esc(statusLabel(r.status))}</span>
      </div>
      ${r.needs_attention ? `<span class="need-badge">⚠ Needs you: ${esc(r.waiting_for || 'action required')}</span>` : ''}
      <div class="run-objective">${esc(r.objective || '')}</div>
      <div class="run-meta">
        <span>${esc(shortRepo(r.repository))}</span>
        <span>${esc(phaseTitle(r.current_phase))}</span>
        <span>updated ${esc(fmtRel(r.updated_at))}</span>
      </div>
    </div>`).join('');
  document.getElementById('content').innerHTML = `
    <section class="card">
      <h2>All runs <span class="count">${sorted.length} run${sorted.length === 1 ? '' : 's'}</span></h2>
      <div class="section-desc">Every factory run under this factory's .factory/runs, updating live.</div>
    </section>
    <div class="runs-grid">${cards || '<div class="card"><div class="empty">No factory runs yet.</div></div>'}</div>`;
  bindDynamicActions();
}

function showOverview() {
  app.runId = null;
  updateUrl();
  renderRunSelect();
  renderOverview();
}

function updateUrl() {
  const url = new URL(location.href);
  if (app.runId) url.searchParams.set('run', app.runId);
  else url.searchParams.delete('run');
  history.replaceState(null, '', url);
  try { localStorage.setItem('factory-dashboard-run', app.runId || ''); } catch (_) {}
}

async function refresh() {
  if (!app.runId || app.loading) return;
  app.loading = true;
  try {
    const data = await api('/api/state?run=' + encodeURIComponent(app.runId));
    app.data = data;
    app.lastOk = Date.now();
    const live = document.getElementById('live-indicator');
    live.classList.remove('stale');
    document.getElementById('live-text').textContent = 'Live · ' + new Date().toLocaleTimeString('en-GB');
    showBanner('');
    if (app.actionLog && !data.pending_gate && !['BLOCKED', 'FAILED'].includes(data.status)) {
      await pollActionLog();
      app.actionLog = null;
    }
    if (app.sddEditing) return;
    render(data);
    const gate = data.pending_gate;
    if (gate && gate.phase === 'sdd_drafting' && gate.kind === 'approval') {
      loadSddReview();
    } else {
      app.sdd = null;
    }
  } catch (e) {
    const live = document.getElementById('live-indicator');
    live.classList.add('stale');
    document.getElementById('live-text').textContent = 'Offline';
    showBanner('Could not update the local server status: ' + e.message);
  } finally {
    app.loading = false;
  }
}

function renderHero(d) {
  const r = d.run || {};
  const status = d.status;
  const writeback = d.sdd_writeback || {};
  const issueTitle = `${r.issue_ref || r.issue_key || ''} — ${r.objective || ''}`;
  const issueLink = r.issue_url
    ? `<a href="${esc(r.issue_url)}" target="_blank" rel="noopener">${esc(r.issue_ref || r.issue_key)}</a>`
    : esc(r.issue_ref || r.issue_key || '—');
  const repoTxt = r.scm_repository || '';
  const repoLink = r.scm_web_url
    ? `<a href="${esc(r.scm_web_url)}" target="_blank" rel="noopener">${esc(repoTxt || r.scm_web_url)}</a>`
    : esc(repoTxt || '—');
  const coords = d.coordinator_active === true
    ? '<span class="chip"><b>Coordinator</b> active</span>'
    : d.coordinator_active === false
      ? '<span class="chip"><b>Coordinator</b> inactive</span>'
      : '';
  const phase = d.current_phase_label || d.current_phase || '—';
  const sddChip = (r.sdd_mode === 'jira_attachment' || r.sdd_mode === 'github_comment') && writeback.status
    ? `<span class="chip"><b>${r.sdd_mode === 'jira_attachment' ? 'Jira SDD' : 'GitHub SDD'}</b> ${esc(writeback.status)}</span>`
    : '';
  return `
  <section class="hero">
    <div class="hero-top">
      <div>
        <h1>${issueLink} <span class="muted" style="font-weight:500;font-size:14px">· ${esc(r.issue_tracker || '')}</span></h1>
        <p class="objective">${esc(r.objective || issueTitle)}</p>
        <div class="chips">
          <span class="chip"><b>Repository</b> ${repoLink}</span>
          <span class="chip"><b>Phase</b> ${esc(phase)}</span>
          <span class="chip"><b>Base branch</b> ${esc(r.base_branch || '—')}</span>
          <span class="chip"><b>Notification</b> ${esc(r.notification_provider || '—')}</span>
          <span class="chip"><b>Orca Run</b> ${esc(r.run_id || '—')}</span>
          ${sddChip}
          ${coords}
        </div>
      </div>
      <span class="status-pill ${statusClass(status)}">${statusIcon(status)} ${esc(statusLabel(status))}</span>
    </div>
    <div class="progress-row">
      <div class="progress-track"><div class="progress-fill" style="width:${Math.max(0, Math.min(100, d.progress || 0))}%"></div></div>
      <span class="progress-label">${d.progress || 0}%</span>
    </div>
    <div class="small muted" style="margin-top:8px">
      Updated: ${esc(fmtDate(d.updated_at || d.generated_at))} · SDD: ${esc(r.sdd_source || '—')}
    </div>
  </section>`;
}

function renderPhase(phase, currentPhase) {
  const st = phase.status || 'pending';
  const isCurrent = phase.name === currentPhase && st !== 'pending' && st !== 'COMPLETED' && st !== 'APPROVED' && st !== 'SKIPPED';
  const cls = `phase ${isCurrent ? 'current' : ''} st-${String(st).toLowerCase().replace(/[^a-z_]/g, '_')}`;
  const meta = [];
  if (phase.attempts) meta.push(`${phase.attempts} attempt${phase.attempts === 1 ? '' : 's'}`);
  if (phase.failures) meta.push(`${phase.failures} failure${phase.failures === 1 ? '' : 's'}`);
  const attempt = phase.active_attempt;
  if (attempt && attempt.started_at) {
    meta.push(`started ${fmtDate(attempt.started_at)}`);
  }
  if (attempt && attempt.model) meta.push(`model ${attempt.model}`);
  let reportHtml = '';
  if (phase.report) {
    const rep = phase.report;
    const findings = (rep.findings || []).slice(0, 3).map(f =>
      `<li><b>${esc(f.severity)}</b>: ${esc(f.description)}${f.file ? ' <span class="muted">(' + esc(f.file) + ')</span>' : ''}</li>`
    ).join('');
    const questions = (rep.questions || []).slice(0, 3).map(q => `<li>${esc(q)}</li>`).join('');
    reportHtml = `
      <div class="phase-report">
        <div><span class="report-status">${esc(rep.status || '')}</span><span class="report-summary">${esc(rep.summary || '')}</span></div>
        ${questions ? `<details class="report-extra"><summary>Questions (${(rep.questions || []).length})</summary><ul class="findings" style="color:var(--wait)">${questions}</ul></details>` : ''}
        ${findings ? `<details class="report-extra" open><summary>Findings (${(rep.findings || []).length})</summary><ul class="findings">${findings}</ul></details>` : ''}
        ${rep.path ? `<div class="small muted" style="margin-top:6px"><a href="#" data-artifact="${esc(rep.path)}">View report</a></div>` : ''}
      </div>`;
  }
  return `
    <li class="${cls}">
      <div class="phase-step">${esc(isCurrent || st === 'pending' ? '' : statusIcon(st)) || (isCurrent ? '●' : '')}</div>
      <div class="phase-main">
        <div class="phase-head">
          <span class="phase-name">${esc(phase.label)}</span>
          <span class="phase-status ${statusClass(st)}">${esc(statusLabel(st))}</span>
        </div>
        <div class="phase-hint">${esc(phase.hint || '')}</div>
        ${meta.length ? `<div class="phase-meta">${meta.map(m => `<span>${esc(m)}</span>`).join('')}</div>` : ''}
        ${reportHtml}
      </div>
    </li>`;
}

function gateCommandsDetails(d) {
  const commands = (d.commands || []);
  if (!commands.length) return '';
  return `
    <details style="margin-top:12px">
      <summary class="small muted" style="cursor:pointer">Copy-paste commands</summary>
      ${commands.map(c => `
        <div class="cmd-label">${esc(c.label)}</div>
        <div class="cmd"><code>${esc(c.command)}</code><button data-copy="${esc(c.command)}">Copy</button></div>
      `).join('')}
    </details>`;
}

function actionArea(d) {
  const actions = d.actions || {};
  const note = actions.enabled ? '' :
    `<div class="small muted" style="margin-top:8px">${esc(actions.reason || 'Actions are disabled on this dashboard.')}</div>`;
  return `
    ${note}
    <div id="action-status" class="small" style="margin-top:10px"></div>
    <pre id="action-log" class="action-log" style="display:none"></pre>`;
}

function renderGate(d) {
  const gate = d.pending_gate;
  const canAct = !!(d.actions && d.actions.enabled);
  if (gate) {
    const dis = canAct ? '' : 'disabled';
    const sddGate = gate.phase === 'sdd_drafting' && gate.kind === 'approval';
    let controls = '';
    if (gate.kind === 'approval') {
      controls = `
        <div class="row" style="margin-top:12px">
          <button class="primary" data-factory-action="approve" id="gate-approve-btn" ${dis}>Approve</button>
          <span id="gate-approve-note" class="small muted" style="align-self:center"></span>
        </div>
        <textarea id="gate-action-text" class="action-text" placeholder="Reason for rejection" ${dis}></textarea>
        <div class="row" style="margin-top:8px">
          <button data-factory-action="reject" data-text-source="gate-action-text" ${dis}>Reject with reason</button>
        </div>`;
    } else {
      controls = `
        <textarea id="gate-action-text" class="action-text" placeholder="Your answers" ${dis}></textarea>
        <div class="row" style="margin-top:8px">
          <button class="primary" data-factory-action="answer" data-text-source="gate-action-text" ${dis}>Send answers</button>
        </div>`;
    }
    return `
      <section class="card gate-card">
        <h2>⏸ Human action required <span class="count">${esc(gate.phase || '')} · ${esc(gate.kind || '')}</span></h2>
        <div class="gate-question">${esc(gate.question || 'The run is waiting for a human decision.')}</div>
        ${gate.id ? `<div class="small muted">Orca gate: <span class="mono">${esc(gate.id)}</span></div>` : ''}
        ${sddGate ? '<div id="sdd-review"><div class="small muted">Loading SDD review…</div></div>' : ''}
        ${controls}
        ${actionArea(d)}
        ${gateCommandsDetails(d)}
      </section>`;
  }
  const status = d.status;
  if (status === 'BLOCKED' || status === 'FAILED') {
    const err = d.last_error || {};
    const dis = canAct ? '' : 'disabled';
    return `
      <section class="error-box">
        <div class="title">${status === 'BLOCKED' ? 'Run blocked' : 'Run failed'}${err.phase ? ' in ' + esc(err.phase) : ''}</div>
        <div class="reason">${esc(err.reason || 'No details available')}</div>
        <div class="row" style="margin-top:10px">
          <button class="primary" data-factory-action="retry" ${dis}>Retry phase</button>
        </div>
        ${actionArea(d)}
        ${gateCommandsDetails(d)}
      </section>`;
  }
  if (status === 'COMPLETED') {
    const mr = (d.phases || []).find(p => p.name === 'mr_creation')?.report || {};
    const notif = (d.phases || []).find(p => p.name === 'notification')?.report || {};
    return `
      <section class="card">
        <h2>✅ Workflow completed</h2>
        ${mr.url ? `<div>${esc(mr.kind || 'MR/PR')}: <a href="${esc(mr.url)}" target="_blank" rel="noopener">${esc(mr.url)}</a></div>` : ''}
        ${notif.status ? `<div class="small muted" style="margin-top:6px">Notification: ${esc(notif.status)}</div>` : ''}
      </section>`;
  }
  return '';
}

function renderWorkers(d) {
  const attempt = d.active_attempt;
  const orca = d.orca || {};
  const workers = orca.workers || [];
  const tasks = orca.tasks || [];
  const taskById = {};
  tasks.forEach(t => { if (t.task_id) taskById[t.task_id] = t; });
  let html = '';
  if (attempt) {
    const status = attempt.status || 'running';
    html += `
      <div class="worker active">
        <div class="worker-top">
          <span class="worker-title">Active attempt · ${esc(attempt.phase_label || attempt.phase || '')}</span>
          <span class="phase-status ${statusClass(status)}">${esc(statusLabel(status))}</span>
        </div>
        <div class="worker-grid">
          <div class="kv"><span class="k">Model</span><span class="v">${esc(attempt.model || '—')}</span></div>
          <div class="kv"><span class="k">Started</span><span class="v">${esc(fmtDate(attempt.started_at))} (${esc(duration(attempt.started_at))})</span></div>
          <div class="kv"><span class="k">Orca Task</span><span class="v mono">${esc(attempt.task_id || '—')}</span></div>
          <div class="kv"><span class="k">Dispatch</span><span class="v mono">${esc(attempt.dispatch_id || '—')}</span></div>
          <div class="kv"><span class="k">Worktree</span><span class="v mono">${esc(attempt.worktree || '—')}</span></div>
        </div>
      </div>`;
  }
  if (workers.length) {
    const sorted = workers.slice().sort((a, b) => {
      const am = attempt && a.dispatch_id === attempt.dispatch_id ? 0 : 1;
      const bm = attempt && b.dispatch_id === attempt.dispatch_id ? 0 : 1;
      return am - bm;
    });
    html += sorted.map(w => {
      const task = taskById[w.task_id] || {};
      const isActive = attempt && w.dispatch_id === attempt.dispatch_id;
      return `
        <div class="worker ${isActive ? 'active' : ''}">
          <div class="worker-top">
            <span class="worker-title">${esc(task.title || w.task_id || w.dispatch_id || 'Worker')}</span>
            <span class="phase-status ${statusClass(w.outcome || w.state || 'pending')}">${esc(w.outcome || w.state || '—')}</span>
            ${w.liveness ? `<span class="chip">${esc(w.liveness)}</span>` : ''}
          </div>
          <div class="worker-grid">
            <div class="kv"><span class="k">Agent</span><span class="v">${esc(w.agent || '—')}</span></div>
            <div class="kv"><span class="k">Task status</span><span class="v">${esc(task.status || '—')}</span></div>
            <div class="kv"><span class="k">Worker state</span><span class="v">${esc(w.state || '—')}${w.activity ? ' · ' + esc(w.activity) : ''}</span></div>
            <div class="kv"><span class="k">Last activity</span><span class="v">${esc(w.last_activity || '—')}</span></div>
            <div class="kv"><span class="k">Terminal</span><span class="v">${esc(w.terminal_state || '—')}</span></div>
            <div class="kv"><span class="k">Dispatch</span><span class="v mono">${esc(w.dispatch_id || '—')}</span></div>
          </div>
        </div>`;
    }).join('');
  }
  if (!html) html = '<div class="empty">No active workers on Orca for this run.</div>';
  if (orca.error) html += `<div class="small muted" style="margin-top:10px">Orca CLI: ${esc(orca.error)}</div>`;
  return `
    <section class="card">
      <h2>Orca Workers <span class="count">${workers.length} in the Run</span></h2>
      ${html}
    </section>`;
}

function renderImplementation(d) {
  const impl = d.implementation || {};
  const plan = d.approved_plan || {};
  if (!impl.branch && !impl.worktree && !plan.plan_hash) return '';
  const items = [];
  if (impl.branch) items.push(`<div class="kv"><span class="k">Branch</span><span class="v mono">${esc(impl.branch)}</span></div>`);
  if (impl.worktree) items.push(`<div class="kv"><span class="k">Worktree</span><span class="v mono">${esc(impl.worktree)}</span></div>`);
  if (impl.diff_stat) items.push(`<div class="kv"><span class="k">Diff</span><span class="v mono">${esc(impl.diff_stat)}</span></div>`);
  if ((impl.changed_files || []).length) items.push(`<div class="kv"><span class="k">Files</span><span class="v">${impl.changed_files.length} changed</span></div>`);
  if (plan.plan_hash) items.push(`<div class="kv"><span class="k">Approved plan</span><span class="v mono">${esc(String(plan.plan_hash).slice(0, 12))}…</span></div>`);
  if (!items.length) return '';
  return `
    <section class="card">
      <h2>Implementation and approved plan</h2>
      <div class="worker-grid">${items.join('')}</div>
    </section>`;
}

function renderArtifacts(d) {
  const artifacts = d.artifacts || [];
  const buttons = artifacts.slice(0, 80).map(a => `
    <button class="artifact-btn" data-artifact="${esc(a.path)}" title="${esc(a.path)}">
      <span>📄</span><span>${esc(a.path)}</span><span class="size">${esc(fmtBytes(a.size))}</span>
    </button>`).join('');
  return `
    <section class="card">
      <h2>Artefacts <span class="count">${artifacts.length} files</span></h2>
      <div class="section-desc">Outputs, approved plan, input snapshots and run tasks.</div>
      <div class="artifacts">${buttons || '<span class="empty">No artefacts yet.</span>'}</div>
    </section>`;
}

function renderEventDetail(ev) {
  const parts = [];
  for (const [k, v] of Object.entries(ev)) {
    if (k === 'ts' || k === 'event' || v == null || v === '') continue;
    if (typeof v === 'object') {
      try { parts.push(`${k}=${JSON.stringify(v).slice(0, 300)}`); }
      catch (_) { parts.push(`${k}=${String(v).slice(0, 300)}`); }
    } else {
      parts.push(`${k}=${String(v).slice(0, 300)}`);
    }
  }
  return parts.join(' · ');
}
function renderTimeline(d) {
  const events = (d.events || []).slice().reverse().slice(0, 70);
  const items = events.map(ev => `
    <li>
      <span class="time" title="${esc(ev.ts || '')}">${esc(fmtDate(ev.ts, false))}</span>
      <span class="event"><b>${esc(ev.event || 'event')}</b><span class="detail">${esc(renderEventDetail(ev))}</span></span>
    </li>`).join('');
  return `
    <section class="card">
      <h2>Activity <span class="count">last ${events.length} events</span></h2>
      <ul class="timeline">${items || '<li class="empty">No events yet.</li>'}</ul>
    </section>`;
}

function render(d) {
  const content = document.getElementById('content');
  content.innerHTML = `
    ${renderHero(d)}
    ${renderGate(d)}
    <div class="grid">
      <div>
        <section class="card">
          <h2>Workflow phases <span class="count">${d.phases.filter(p => ['COMPLETED','APPROVED','SKIPPED'].includes(p.status)).length}/${d.phases.length}</span></h2>
          <ul class="phase-list">${d.phases.map(p => renderPhase(p, d.current_phase)).join('')}</ul>
        </section>
        ${renderImplementation(d)}
      </div>
      <div>
        ${renderWorkers(d)}
        ${renderArtifacts(d)}
        ${renderTimeline(d)}
      </div>
    </div>`;
  bindDynamicActions();
}

function bindDynamicActions() {
  document.querySelectorAll('[data-copy]').forEach(btn => {
    if (btn.dataset.bound) return;
    btn.dataset.bound = '1';
    btn.addEventListener('click', () => copyText(btn.dataset.copy || ''));
  });
  document.querySelectorAll('[data-artifact]').forEach(btn => {
    if (btn.dataset.bound) return;
    btn.dataset.bound = '1';
    btn.addEventListener('click', (ev) => {
      ev.preventDefault();
      openArtifact(btn.dataset.artifact || '');
    });
  });
  document.querySelectorAll('[data-runid]').forEach(card => {
    if (card.dataset.bound) return;
    card.dataset.bound = '1';
    const open = () => {
      app.runId = card.dataset.runid || null;
      updateUrl();
      renderRunSelect();
      refresh();
    };
    card.addEventListener('click', open);
    card.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); open(); }
    });
  });
  document.querySelectorAll('[data-factory-action]').forEach(btn => {
    if (btn.dataset.bound) return;
    btn.dataset.bound = '1';
    btn.addEventListener('click', () => submitFactoryAction(btn));
  });
  document.querySelectorAll('[data-sdd-confirm]').forEach(btn => {
    if (btn.dataset.bound) return;
    btn.dataset.bound = '1';
    btn.addEventListener('click', () => sddButtonAction(btn));
  });
  document.querySelectorAll('[data-sdd-edit]').forEach(btn => {
    if (btn.dataset.bound) return;
    btn.dataset.bound = '1';
    btn.addEventListener('click', () => {
      const card = btn.closest('.sdd-marker');
      if (!card) return;
      const mk = (app.sdd.markers || []).find(m => m.id === card.dataset.mid);
      const box = card.querySelector('.sdd-marker-edit');
      box.style.display = 'block';
      box.querySelector('textarea').value = mk ? mk.text : '';
      card.querySelector('.sdd-marker-actions').style.display = 'none';
      app.sddEditing = true;
    });
  });
  document.querySelectorAll('[data-sdd-save]').forEach(btn => {
    if (btn.dataset.bound) return;
    btn.dataset.bound = '1';
    btn.addEventListener('click', () => {
      const card = btn.closest('.sdd-marker');
      if (card) sddSaveEdit(card);
    });
  });
  document.querySelectorAll('[data-sdd-cancel]').forEach(btn => {
    if (btn.dataset.bound) return;
    btn.dataset.bound = '1';
    btn.addEventListener('click', () => {
      app.sddEditing = false;
      renderSddReview();
    });
  });
  document.querySelectorAll('[data-sdd-answers]').forEach(btn => {
    if (btn.dataset.bound) return;
    btn.dataset.bound = '1';
    btn.addEventListener('click', () => sddSaveAnswers());
  });
  document.querySelectorAll('[data-sdd-confirm-all]').forEach(btn => {
    if (btn.dataset.bound) return;
    btn.dataset.bound = '1';
    btn.addEventListener('click', () => sddConfirmAll());
  });
  document.querySelectorAll('[data-sdd-reload]').forEach(btn => {
    if (btn.dataset.bound) return;
    btn.dataset.bound = '1';
    btn.addEventListener('click', () => loadSddReview());
  });
}

async function openArtifact(relPath) {
  const req = ++app.artifactReq;
  const modal = document.getElementById('modal-backdrop');
  document.getElementById('modal-path').textContent = relPath;
  document.getElementById('modal-body').textContent = 'Loading…';
  modal.classList.add('show');
  try {
    const res = await fetch(`/api/artifact?run=${encodeURIComponent(app.runId)}&rel=${encodeURIComponent(relPath)}`, {cache: 'no-store'});
    if (req !== app.artifactReq) return;
    if (!res.ok) throw new Error('HTTP ' + res.status);
    let text = await res.text();
    try {
      const parsed = JSON.parse(text);
      text = JSON.stringify(parsed, null, 2);
    } catch (_) {}
    document.getElementById('modal-body').textContent = text;
  } catch (e) {
    if (req === app.artifactReq) {
      document.getElementById('modal-body').textContent = 'Could not load the artefact: ' + e.message;
    }
  }
}

document.getElementById('modal-close').addEventListener('click', () => {
  document.getElementById('modal-backdrop').classList.remove('show');
});
document.getElementById('modal-backdrop').addEventListener('click', (ev) => {
  if (ev.target.id === 'modal-backdrop') ev.currentTarget.classList.remove('show');
});
document.addEventListener('keydown', (ev) => {
  if (ev.key === 'Escape') document.getElementById('modal-backdrop').classList.remove('show');
});
document.getElementById('refresh-btn').addEventListener('click', () => {
  if (app.runId) refresh(); else tick();
});
document.getElementById('all-runs-btn').addEventListener('click', () => showOverview());
document.getElementById('run-select').addEventListener('change', async (ev) => {
  app.runId = ev.target.value || null;
  updateUrl();
  renderRunSelect();
  if (app.runId) await refresh();
  else renderOverview();
});

async function tick() {
  try {
    const data = await api('/api/runs');
    app.runs = data.runs || [];
    updateHeaderCounts();
    renderRunSelect();
    if (!app.runId) {
      renderOverview();
      document.getElementById('live-indicator').classList.remove('stale');
      document.getElementById('live-text').textContent = 'Live · ' + new Date().toLocaleTimeString('en-GB');
      showBanner('');
    }
  } catch (e) {
    if (!app.runId) {
      document.getElementById('live-indicator').classList.add('stale');
      document.getElementById('live-text').textContent = 'Offline';
      showBanner('Could not update the local server status: ' + e.message);
    }
  }
  await refresh();
  await pollActionLog();
}

async function boot() {
  try {
    const data = await api('/api/runs');
    app.runs = data.runs || [];
    resolveSelection(data);
    updateHeaderCounts();
    renderRunSelect();
    updateUrl();
    if (app.runId) await refresh();
    else renderOverview();
  } catch (e) {
    showBanner('Could not load the dashboard: ' + e.message);
    document.getElementById('content').innerHTML = '<div class="card"><div class="empty">Could not load the dashboard.</div></div>';
  }
  app.timer = setInterval(() => {
    if (!document.hidden) tick();
  }, 2000);
}
boot();
</script>
</body>
</html>
"""


def open_in_orca(url):
    exe = orca_cli_exe()
    if not exe:
        print("Orca CLI is unavailable; open the URL in your browser.", flush=True)
        return
    try:
        open_proc = subprocess.run(
            [exe, "browser", "tab", "create", "--url", url,
             "--worktree", f"path:{FACTORY_ROOT}", "--focus", "--json"],
            capture_output=True, text=True, timeout=12,
        )
        if open_proc.returncode == 0:
            print("Opened in a tab in Orca's embedded browser.", flush=True)
        else:
            detail = (open_proc.stderr or open_proc.stdout or "").strip()[:300]
            print(f"Could not open automatically in Orca ({detail}). Open the URL in a browser.", flush=True)
    except Exception as exc:
        print(f"Could not open automatically in Orca ({exc}). Open the URL in a browser.", flush=True)


def _existing_dashboard_url(host, port):
    """URL of an already-running factory dashboard on host:port, else None."""
    url = f"http://{host}:{port}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=1) as response:
            data = json.loads(response.read().decode("utf-8"))
    except Exception:
        return None
    if data.get("service") != "orca-factory-dashboard":
        return None
    if str(data.get("factory_root") or "") != str(FACTORY_ROOT):
        return None
    return f"http://{host}:{port}"


LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
MAX_ACTION_BODY_BYTES = 64 * 1024


def actions_capability(loopback=True):
    if not loopback:
        return {"enabled": False, "reason": "Actions disabled on non-loopback bind."}
    if not (os.environ.get("ORCA_TERMINAL_HANDLE") or os.environ.get("ORCA_CLI_COMMAND")):
        return {
            "enabled": False,
            "reason": "Start the dashboard from an Orca terminal to act from here "
                      "(ORCA_TERMINAL_HANDLE is not set).",
        }
    return {"enabled": True, "reason": ""}


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False
    return True


def _running_action(run_dir):
    actions_dir = Path(run_dir) / "actions"
    if not actions_dir.is_dir():
        return None
    for meta_path in sorted(actions_dir.glob("*.json")):
        meta = read_json(meta_path)
        if isinstance(meta, dict) and meta.get("pid") and _pid_alive(meta["pid"]):
            return meta
    return None


def build_action_argv(run, action, text_file=None):
    argv = [
        str(FACTORY_ROOT / "adapters" / "orca" / "bin" / "factory-resume"),
        "--workdir", str(run.get("repository") or ""),
        "--issue", str(run.get("issue_ref") or run.get("issue_key") or ""),
    ]
    if run.get("issue_tracker"):
        argv += ["--tracker", str(run["issue_tracker"])]
    if run.get("scm_remote"):
        argv += ["--remote", str(run["scm_remote"])]
    if action == "approve":
        argv.append("--approve")
    elif action == "reject":
        argv += ["--reject", "--answer-file", str(text_file)]
    elif action == "answer":
        argv += ["--answer-file", str(text_file)]
    elif action == "retry":
        argv.append("--retry")
    return argv


def validate_action(state, action, text):
    """Return an error string when the action does not match the run state."""
    gate = state.get("pending_gate") if isinstance(state.get("pending_gate"), dict) else {}
    status = str(state.get("status") or "")
    if gate:
        kind = str(gate.get("kind") or "")
        if kind == "approval":
            if action == "approve":
                return None
            if action == "reject":
                return None if text.strip() else "a reject reason is required"
            return f"the pending gate is an approval gate; use approve or reject"
        if action == "answer":
            return None if text.strip() else "an answer text is required"
        if action == "reject":
            offered = any(
                "reject" in str(opt).lower() for opt in (gate.get("options") or [])
            )
            if offered:
                return None if text.strip() else "a reject reason is required"
            return "the pending questions gate does not offer reject"
        return "the pending gate needs an answer; use answer"
    if action == "retry":
        if status in ("BLOCKED", "FAILED"):
            return None
        return f"the run is {status or 'IN_PROGRESS'}, not BLOCKED or FAILED"
    return f"no human gate is pending; '{action}' does not apply now"


SDD_MARKER = "[AI proposal: confirm]"  # must match factory_coordinator's literal
_HEADING_RE = re.compile(r"^#{1,6}\s")
_BULLET_RE = re.compile(r"^\s*(?:[-*+] |\d+\.\s)")
# a line that is ONLY the marker (optionally wrapped in _ / * emphasis)
_SECTION_MARKER_RE = re.compile(r"^[_*\s]*" + re.escape(SDD_MARKER) + r"[_*\s]*$")


def _heading_level(line):
    return len(line) - len(line.lstrip("#"))


class SddEditError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _sdd_source_path(run):
    """The SDD under review: the same run.json sdd_source the coordinator's
    _validate_sdd_source_for_approval reads."""
    return Path(str(run.get("sdd_source") or ""))


def _resolve_sdd_source(run):
    """Resolve the SDD path and reject symlink/parent escapes: it must be a
    regular file inside the run's repository workdir."""
    source = _sdd_source_path(run)
    workdir = Path(str(run.get("repository") or "")).resolve()
    resolved = source.resolve()
    try:
        resolved.relative_to(workdir)
    except ValueError:
        raise SddEditError(403, f"SDD path is outside the repository workdir: {resolved}")
    if not resolved.is_file():
        raise SddEditError(409, f"SDD file not found: {resolved}")
    return resolved


def _require_sdd_gate(state):
    gate = state.get("pending_gate") if isinstance(state.get("pending_gate"), dict) else {}
    if not (gate.get("phase") == "sdd_drafting" and gate.get("kind") == "approval"):
        raise SddEditError(409, "the pending gate is not the SDD approval gate")
    return gate


def parse_sdd_markers(text):
    """Return [{id, line, end, section, kind, text, context_before, context_after}]."""
    lines = text.split("\n")
    sections = []
    for idx, line in enumerate(lines):
        if _HEADING_RE.match(line):
            sections.append((idx, line.lstrip("#").strip(), _heading_level(line)))
    markers = []
    for idx, line in enumerate(lines):
        if SDD_MARKER not in line:
            continue
        section = ""
        level = 1
        for sidx, title, lvl in sections:
            if sidx < idx:
                section = title
                level = lvl
            else:
                break
        marker_line = line
        if _SECTION_MARKER_RE.match(line):
            kind = "section"
            start = idx + 1
            if start < len(lines) and not lines[start].strip():
                start += 1  # skip a single blank line right after the marker
            j = start
            while j < len(lines):
                l = lines[j]
                if SDD_MARKER in l:
                    break  # a nested marker keeps its own card
                if _HEADING_RE.match(l) and _heading_level(l) <= level:
                    break  # a same-or-higher-level heading ends the section
                j += 1
            end = j - 1
            while end >= start and not lines[end].strip():
                end -= 1  # trailing blanks stay outside the covered content
            span = "\n".join(lines[start:end + 1]) if end >= start else ""
        else:
            cleaned = line.replace(SDD_MARKER, "", 1).rstrip()
            kind = "line"
            end = idx
            if cleaned.endswith(":") and idx + 1 < len(lines) and _BULLET_RE.match(lines[idx + 1]):
                kind = "block"
                j = idx + 1
                while j < len(lines) and lines[j].strip() and not _HEADING_RE.match(lines[j]):
                    j += 1
                end = j - 1
            span = "\n".join(lines[idx:end + 1])
        digest = hashlib.sha1(
            (marker_line + "\n" + span).encode("utf-8")).hexdigest()[:8]
        markers.append({
            "id": f"m{idx + 1}-{digest}",
            "line": idx + 1,
            "end": end + 1,
            "section": section,
            "kind": kind,
            "text": span,
            "marker_line": marker_line,
            "context_before": "\n".join(lines[max(0, idx - 3):idx]),
            "context_after": "\n".join(lines[end + 1:end + 4]),
        })
    return markers


def parse_open_questions(text):
    """Parse the `| ID | Question | Owner | Blocking? | Answer |` table under the
    Open questions heading -> [{id, question, owner, blocking, answer, line}]."""
    lines = text.split("\n")
    start = None
    for idx, line in enumerate(lines):
        if _HEADING_RE.match(line) and "open questions" in line.lower():
            start = idx
            break
    if start is None:
        return []
    header = None
    for idx in range(start + 1, len(lines)):
        line = lines[idx]
        if _HEADING_RE.match(line):
            break
        if line.lstrip().startswith("|") and "answer" in line.lower():
            header = idx
            break
    if header is None:
        return []
    questions = []
    for idx in range(header + 2, len(lines)):
        line = lines[idx]
        if not line.lstrip().startswith("|"):
            break
        cells = [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
        if len(cells) < 5:
            cells += [""] * (5 - len(cells))
        if not cells[0]:
            continue
        questions.append({
            "id": cells[0],
            "question": cells[1],
            "owner": cells[2],
            "blocking": cells[3],
            "answer": cells[4],
            "line": idx + 1,
        })
    return questions


def sdd_review_payload(run, state):
    _require_sdd_gate(state)
    source = _resolve_sdd_source(run)
    data = source.read_bytes()
    text = data.decode("utf-8")
    markers = parse_sdd_markers(text)
    for mk in markers:
        mk.pop("end", None)
    return {
        "path": str(source),
        "sha256": hashlib.sha256(data).hexdigest(),
        "marker_count": len(markers),
        "markers": markers,
        "questions": parse_open_questions(text),
        "content": text,
    }


def _remove_marker_from_line(line):
    idx = line.find(SDD_MARKER)
    if idx == -1:
        return line
    end = idx + len(SDD_MARKER)
    if idx > 0 and line[idx - 1] == " ":
        return line[:idx - 1] + line[end:]
    if end < len(line) and line[end] == " ":
        return line[:idx] + line[end + 1:]
    return line[:idx] + line[end:]


def _set_answer_cell(line, answer):
    safe = re.sub(r"\r\n|\r|\n", "<br>", answer.strip()).replace("|", "\\|")
    cells = [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
    if len(cells) < 5:
        cells += [""] * (5 - len(cells))
    cells[4] = safe
    return "| " + " | ".join(cells) + " |"


def apply_sdd_edit(source, base_sha256, edits, answers, confirm_all):
    data = source.read_bytes()
    current_sha = hashlib.sha256(data).hexdigest()
    if current_sha != base_sha256:
        raise SddEditError(
            409, "The SDD changed on disk since you loaded it — reload")
    newline = "\r\n" if b"\r\n" in data else "\n"
    text = data.decode("utf-8")
    lines = text.split(newline)
    markers = parse_sdd_markers(text)
    questions = parse_open_questions(text)
    ops = []
    if confirm_all:
        ops.extend(("confirm", mk, None) for mk in markers)
    for edit in edits or []:
        mk = next((m for m in markers if m["id"] == edit.get("id")), None)
        if mk is None:
            raise SddEditError(
                409, f"unknown marker id {edit.get('id')!r} — reload the review")
        action = edit.get("action")
        if action == "confirm":
            ops.append(("confirm", mk, None))
        elif action == "replace":
            new_text = str(edit.get("text") or "")
            if SDD_MARKER in new_text:
                raise SddEditError(
                    400, "replacement text must not contain the AI-proposal marker")
            ops.append(("replace", mk, new_text))
        else:
            raise SddEditError(400, f"unknown edit action {action!r}")
    for ans in answers or []:
        q = next((x for x in questions if x["id"] == ans.get("id")), None)
        if q is None:
            raise SddEditError(
                409, f"unknown question id {ans.get('id')!r} — reload the review")
        ops.append(("answer", q, str(ans.get("answer") or "")))
    def tidy_under_heading(i):
        # after a section edit, keep exactly one blank line between a heading
        # and the content that follows it
        if i > 0 and _HEADING_RE.match(lines[i - 1]):
            while i + 1 < len(lines) and not lines[i].strip() and not lines[i + 1].strip():
                del lines[i]
            if i < len(lines) and lines[i].strip():
                lines.insert(i, "")

    for kind, item, payload in sorted(ops, key=lambda op: op[1]["line"], reverse=True):
        idx = item["line"] - 1
        if kind == "confirm":
            if item["kind"] == "section":
                del lines[idx]
                tidy_under_heading(idx)
            else:
                lines[idx] = _remove_marker_from_line(lines[idx])
        elif kind == "replace":
            lines[idx:item["end"]] = payload.split("\n") if payload else [""]
            if item["kind"] == "section":
                tidy_under_heading(idx)
        elif kind == "answer":
            lines[idx] = _set_answer_cell(lines[idx], payload)
    new_text = newline.join(lines)
    diff = "\n".join(difflib.unified_diff(
        text.splitlines(), new_text.splitlines(),
        fromfile=str(source), tofile=str(source), lineterm=""))
    tmp = source.with_name(source.name + ".tmp-dash")
    tmp.write_text(new_text, encoding="utf-8", newline="")
    os.replace(tmp, source)
    return new_text, diff, hashlib.sha256(new_text.encode("utf-8")).hexdigest()


def serve(args):
    action_token = secrets.token_urlsafe(32)
    loopback = str(args.host) in LOOPBACK_HOSTS
    explicit_entry = None
    if args.run_dir or args.workdir or args.issue:
        _, explicit_entry = resolve_run_from_args(
            workdir=args.workdir, issue=args.issue, run_dir=args.run_dir,
        )
    default_id = explicit_entry["id"] if explicit_entry else None

    def current_runs():
        runs = discover_runs()
        if explicit_entry is not None and \
                explicit_entry["run_dir"] not in [entry["run_dir"] for entry in runs]:
            runs.insert(0, explicit_entry)
        return runs, {entry["id"]: entry for entry in runs}

    class Handler(BaseHTTPRequestHandler):
        server_version = "FactoryDashboard/1.0"

        def log_message(self, fmt, *values):
            if args.verbose:
                super().log_message(fmt, *values)

        def _send(self, code, content_type, body):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, code, obj):
            self._send(code, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False))

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)
            try:
                if path in ("/", "/index.html"):
                    html = INDEX_HTML.replace(
                        "</head>",
                        f'<meta name="factory-token" content="{action_token}">\n</head>',
                        1,
                    )
                    self._send(200, "text/html; charset=utf-8", html)
                    return
                if path == "/api/health":
                    self._send_json(200, {
                        "ok": True,
                        "time": utc_now_iso(),
                        "service": "orca-factory-dashboard",
                        "factory_root": str(FACTORY_ROOT),
                    })
                    return
                if path == "/api/runs":
                    runs, _runs_map = current_runs()
                    self._send_json(200, {
                        "runs": list_runs_payload(runs),
                        "default_run": default_id,
                    })
                    return
                if path == "/api/state":
                    _runs, runs_map = current_runs()
                    run_id = (query.get("run") or [default_id])[0]
                    entry = runs_map.get(run_id)
                    if not entry:
                        self._send_json(404, {"error": "run not found"})
                        return
                    payload = collect_run_payload(entry)
                    payload["actions"] = actions_capability(loopback)
                    self._send_json(200, payload)
                    return
                if path == "/api/sdd-review":
                    _runs, runs_map = current_runs()
                    run_id = (query.get("run") or [default_id])[0]
                    entry = runs_map.get(run_id)
                    if not entry:
                        self._send_json(404, {"error": "run not found"})
                        return
                    run_dir = Path(entry["run_dir"])
                    run = entry.get("run") if isinstance(entry.get("run"), dict) \
                        else read_json(run_dir / "run.json", {}) or {}
                    state = read_json(run_dir / "state.json", {}) or {}
                    try:
                        self._send_json(200, sdd_review_payload(run, state))
                    except SddEditError as exc:
                        self._send_json(exc.code, {"error": exc.message})
                    return
                if path == "/api/artifact":
                    _runs, runs_map = current_runs()
                    run_id = (query.get("run") or [default_id])[0]
                    rel = (query.get("rel") or [""])[0]
                    entry = runs_map.get(run_id)
                    if not entry:
                        self._send_json(404, {"error": "run not found"})
                        return
                    run_dir = Path(entry["run_dir"]).resolve()
                    if not rel or rel.startswith("/") or "\\" in rel:
                        self._send_json(400, {"error": "invalid artifact path"})
                        return
                    candidate = (run_dir / rel).resolve()
                    try:
                        candidate.relative_to(run_dir)
                    except ValueError:
                        self._send_json(403, {"error": "path outside run directory"})
                        return
                    allowed = any(
                        candidate == (run_dir / root) or (run_dir / root) in candidate.parents
                        for root in ARTIFACT_ROOTS
                    )
                    if not allowed or not candidate.is_file():
                        self._send_json(404, {"error": "artifact not found"})
                        return
                    text = read_text(candidate)
                    if text is None:
                        self._send_json(500, {"error": "could not read artifact"})
                        return
                    self._send(200, "text/plain; charset=utf-8", text)
                    return
                self._send_json(404, {"error": "not found"})
            except BrokenPipeError:
                pass
            except Exception as exc:  # keep the dashboard alive on unexpected data
                self._send_json(500, {"error": str(exc)[:400]})

        def _request_host_ok(self):
            port = self.server.server_address[1]
            for header in ("Host", "Origin"):
                raw = self.headers.get(header)
                if not raw:
                    if header == "Host":
                        return False
                    continue
                netloc = urllib.parse.urlsplit(raw if "://" in raw else f"//{raw}").netloc
                host = netloc.rsplit(":", 1)[0].strip("[]") if ":" in netloc else netloc.strip("[]")
                if not netloc.endswith(f":{port}") and ":" in netloc:
                    return False
                if host not in LOOPBACK_HOSTS and host != host_for_url:
                    return False
            return True

        def do_POST(self):
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/api/sdd-edit":
                self._handle_sdd_edit()
                return
            if parsed.path != "/api/action":
                self._send_json(404, {"error": "not found"})
                return
            try:
                cap = actions_capability(loopback)
                if not cap["enabled"]:
                    self._send_json(403, {"error": cap["reason"]})
                    return
                if not hmac.compare_digest(self.headers.get("X-Factory-Token") or "", action_token):
                    self._send_json(403, {"error": "missing or invalid action token"})
                    return
                if not self._request_host_ok():
                    self._send_json(403, {"error": "Host/Origin does not match this dashboard"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if length > MAX_ACTION_BODY_BYTES:
                    self._send_json(413, {"error": "request body too large"})
                    return
                body = self.rfile.read(length) if length else b""
                try:
                    payload = json.loads(body.decode("utf-8")) if body else {}
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._send_json(400, {"error": "invalid JSON body"})
                    return
                if not isinstance(payload, dict):
                    self._send_json(400, {"error": "invalid JSON body"})
                    return
                run_id = str(payload.get("run") or "")
                action = str(payload.get("action") or "").strip()
                text = str(payload.get("text") or "")
                if action not in ("approve", "reject", "answer", "retry"):
                    self._send_json(400, {"error": f"unknown action {action!r}"})
                    return
                _runs, runs_map = current_runs()
                entry = runs_map.get(run_id)
                if not entry:
                    self._send_json(404, {"error": "run not found"})
                    return
                run_dir = Path(entry["run_dir"])
                run = entry.get("run") if isinstance(entry.get("run"), dict) \
                    else read_json(run_dir / "run.json", {}) or {}
                state = read_json(run_dir / "state.json", {}) or {}
                problem = validate_action(state, action, text)
                if problem:
                    self._send_json(409, {"error": problem})
                    return
                running = _running_action(run_dir)
                if running:
                    self._send_json(409, {
                        "error": f"an action is already running for this run (pid {running.get('pid')})"
                    })
                    return
                actions_dir = run_dir / "actions"
                actions_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                base_name = f"{stamp}-{action}"
                text_rel = f"actions/{base_name}.txt"
                log_rel = f"actions/{base_name}.log"
                text_path = run_dir / text_rel
                log_path = run_dir / log_rel
                text_path.write_text(text, encoding="utf-8")
                argv = build_action_argv(run, action, text_path)
                log_handle = open(log_path, "ab")
                try:
                    proc = subprocess.Popen(
                        argv,
                        stdin=subprocess.DEVNULL,
                        stdout=log_handle,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                        cwd=str(FACTORY_ROOT),
                    )
                finally:
                    log_handle.close()
                meta = {
                    "action": action,
                    "at": utc_now_iso(),
                    "pid": proc.pid,
                    "log": log_rel,
                    "text_file": text_rel,
                    "argv": argv[1:],
                }
                (run_dir / "actions" / f"{base_name}.json").write_text(
                    json.dumps(meta, indent=2) + "\n", encoding="utf-8"
                )
                self._send_json(200, {"ok": True, "pid": proc.pid, "log": log_rel})
            except BrokenPipeError:
                pass
            except Exception as exc:  # keep the dashboard alive on unexpected data
                self._send_json(500, {"error": str(exc)[:400]})

        def _handle_sdd_edit(self):
            try:
                if not loopback:
                    self._send_json(403, {"error": "SDD editing disabled on non-loopback bind"})
                    return
                if not hmac.compare_digest(
                        self.headers.get("X-Factory-Token") or "", action_token):
                    self._send_json(403, {"error": "missing or invalid action token"})
                    return
                if not self._request_host_ok():
                    self._send_json(403, {"error": "Host/Origin does not match this dashboard"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if length > MAX_ACTION_BODY_BYTES:
                    self._send_json(413, {"error": "request body too large"})
                    return
                body = self.rfile.read(length) if length else b""
                try:
                    payload = json.loads(body.decode("utf-8")) if body else {}
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._send_json(400, {"error": "invalid JSON body"})
                    return
                if not isinstance(payload, dict):
                    self._send_json(400, {"error": "invalid JSON body"})
                    return
                run_id = str(payload.get("run") or "")
                _runs, runs_map = current_runs()
                entry = runs_map.get(run_id)
                if not entry:
                    self._send_json(404, {"error": "run not found"})
                    return
                run_dir = Path(entry["run_dir"])
                run = entry.get("run") if isinstance(entry.get("run"), dict) \
                    else read_json(run_dir / "run.json", {}) or {}
                state = read_json(run_dir / "state.json", {}) or {}
                try:
                    _require_sdd_gate(state)
                    source = _resolve_sdd_source(run)
                    edits = payload.get("edits") or []
                    answers = payload.get("answers") or []
                    confirm_all = bool(payload.get("confirm_all"))
                    if not (edits or answers or confirm_all):
                        raise SddEditError(400, "nothing to apply")
                    new_text, diff, new_sha = apply_sdd_edit(
                        source, str(payload.get("base_sha256") or ""),
                        edits, answers, confirm_all)
                except SddEditError as exc:
                    self._send_json(exc.code, {"error": exc.message})
                    return
                actions_dir = run_dir / "actions"
                actions_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                audit = {
                    "at": utc_now_iso(),
                    "base_sha256": str(payload.get("base_sha256") or ""),
                    "new_sha256": new_sha,
                    "confirm_all": confirm_all,
                    "edits": edits,
                    "answers": answers,
                    "diff": diff,
                }
                (actions_dir / f"{stamp}-sdd-edit.json").write_text(
                    json.dumps(audit, indent=2) + "\n", encoding="utf-8")
                try:
                    self._send_json(200, sdd_review_payload(run, state))
                except SddEditError as exc:
                    self._send_json(exc.code, {"error": exc.message})
            except BrokenPipeError:
                pass
            except Exception as exc:  # keep the dashboard alive on unexpected data
                self._send_json(500, {"error": str(exc)[:400]})

    bind_host = args.host
    port = args.port
    host_for_url = "127.0.0.1" if bind_host in ("0.0.0.0", "::") else bind_host

    def page_url(base_url):
        if default_id:
            return f"{base_url}/?run={urllib.parse.quote(default_id)}"
        return f"{base_url}/"

    should_open = args.open
    if should_open is None:
        should_open = bool(os.environ.get("ORCA_TERMINAL_HANDLE"))

    if port != 0:
        existing = _existing_dashboard_url(host_for_url, port)
        if existing:
            url = page_url(existing)
            cap = actions_capability(loopback)
            note = "actions enabled" if cap["enabled"] else f"actions disabled ({cap['reason']})"
            print(f"Dashboard already running: {url} — that instance: {note}", flush=True)
            if should_open:
                open_in_orca(url)
            return 0

    httpd = None
    last_error = None
    for candidate_port in ([0] if port == 0 else range(port, port + 21)):
        try:
            httpd = ThreadingHTTPServer((bind_host, candidate_port), Handler)
            break
        except OSError as exc:
            last_error = exc
            if port == 0:
                break
            continue
    if httpd is None:
        print(f"Error: could not bind dashboard on {bind_host}:{port}: {last_error}", file=sys.stderr)
        return 2
    httpd.daemon_threads = True
    actual_port = httpd.server_address[1]
    url = page_url(f"http://{host_for_url}:{actual_port}")
    print(f"Orca Software Factory dashboard: {url}", flush=True)
    if default_id:
        print(f"Run: {default_id} (Ctrl+C to stop the dashboard)", flush=True)
    else:
        print("All runs (Ctrl+C to stop the dashboard)", flush=True)

    if should_open:
        open_in_orca(url)
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nDashboard stopped.", flush=True)
    finally:
        httpd.server_close()
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", default="", help="explicit .factory/runs/<repo>/<issue> directory")
    parser.add_argument("--workdir", "--repo", dest="workdir", default="", help="target repository working folder")
    parser.add_argument("--issue", default="", help="issue ID used with --workdir")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="port (default 8765; 0 chooses a free port)")
    parser.add_argument("--open", dest="open", action="store_true", default=None,
                        help="open the dashboard in Orca's embedded browser")
    parser.add_argument("--no-open", dest="open", action="store_false",
                        help="do not open the dashboard automatically")
    parser.add_argument("--verbose", action="store_true", help="log HTTP requests")
    args = parser.parse_args()
    try:
        return serve(args)
    except SystemExit as exc:
        if exc.code:
            print(str(exc), file=sys.stderr)
            return exc.code if isinstance(exc.code, int) else 1
        return 0


if __name__ == "__main__":
    sys.exit(main())
