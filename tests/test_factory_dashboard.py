#!/usr/bin/env python3
"""Focused tests for the factory dashboard payload and HTTP API.

Covers: discovery of archived phase reports (e.g. outputs/history/<phase>/
attempt-N/), payload assembly (phases, reports, resume commands, orca info),
and the HTTP endpoints served by scripts/factory_dashboard.py.
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

FACTORY_REPO = Path(__file__).resolve().parent.parent
DASHBOARD = FACTORY_REPO / "scripts" / "factory_dashboard.py"

_spec = importlib.util.spec_from_file_location("factory_dashboard_under_test", DASHBOARD)
fd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fd)


def fake_run_orca_json(args, timeout=3.0):
    return {}, None


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data)
    else:
        path.write_text(json.dumps(data, indent=2))


def make_run(base: Path) -> Path:
    run_dir = base / "runs" / "acme__widgets" / "1"
    run_dir.mkdir(parents=True)
    write(run_dir / "run.json", {
        "repository": str(base / "widgets"),
        "issue_ref": "#1",
        "issue_key": "ACME-1",
        "issue_tracker": "github",
        "sdd_mode": "local",
        "objective": "Test objective",
        "run_id": "run_dash_1",
        "created_at": "2026-01-01T00:00:00+00:00",
        "scm_web_url": "https://github.com/acme/widgets",
        "base_branch": "main",
    })
    write(run_dir / "state.json", {
        "version": 1,
        "status": "IN_PROGRESS",
        "current_phase": "spec_validation",
        "phase_order": fd.PHASES,
        "phases": {
            "spec_validation": {
                "status": "RUNNING",
                "attempts": [{
                    "attempt": 1,
                    "kind": "worker",
                    "status": "failed",
                    "phase": "spec_validation",
                    "model": "opencode/test",
                    "task_id": "task_1",
                    "dispatch_id": "ctx_1",
                    "started_at": "2026-01-01T00:00:10+00:00",
                    "finished_at": "2026-01-01T00:00:40+00:00",
                }],
                "active_attempt": 1,
                "failures": 1,
            },
        },
        "last_error": None,
        "pending_gate": None,
        "human_decisions": [],
        "review_cycles": 0,
        "implementation": {},
        "approved_plan": {},
        "updated_at": "2026-01-01T00:00:40+00:00",
    })
    # Archived report under outputs/history/<phase>/attempt-N/ (not the canonical path).
    write(run_dir / "outputs" / "history" / "spec_validation" / "attempt-1" / "validation_report.json", {
        "status": "FAIL",
        "summary": "spec mismatch",
        "findings": [{"severity": "critical", "description": "unrelated spec", "file": "sdd.md", "line": 1}],
        "questions": [],
    })
    write(run_dir / "events.jsonl",
          json.dumps({"ts": "2026-01-01T00:00:40+00:00", "event": "attempt_failed",
                      "phase": "spec_validation", "attempt": 1}) + "\n")
    return run_dir


def entry_for(run_dir: Path):
    return {"id": run_dir.parent.parent.name, "run_dir": run_dir}


def make_simple_run(base: Path, repo_id="acme__widgets", issue="7",
                    status="IN_PROGRESS", phases=None, gate=None) -> Path:
    run_dir = base / ".factory" / "runs" / repo_id / issue
    run_dir.mkdir(parents=True, exist_ok=True)
    write(run_dir / "run.json", {
        "repository": str(base / "widgets"),
        "issue_ref": f"#{issue}",
        "issue_key": f"ACME-{issue}",
        "issue_tracker": "github",
        "sdd_mode": "local",
        "objective": f"Objective {issue}",
        "run_id": "",
        "created_at": "2026-01-02T00:00:00+00:00",
    })
    write(run_dir / "state.json", {
        "version": 1,
        "status": status,
        "current_phase": "planning",
        "phase_order": fd.PHASES,
        "phases": phases or {},
        "pending_gate": gate,
        "updated_at": "2026-01-02T00:00:10+00:00",
    })
    return run_dir


def test_attention_fields_in_list_payload(base: Path):
    waiting = make_simple_run(
        base, issue="7", status="WAITING_FOR_HUMAN",
        phases={"planning": {"status": "WAITING_APPROVAL"}},
    )
    done = make_simple_run(
        base, issue="8", status="COMPLETED", repo_id="acme__widgets2",
    )
    runs = fd.list_runs_payload([
        {"id": "acme__widgets/7", "run_dir": waiting,
         "run": json.loads((waiting / "run.json").read_text())},
        {"id": "acme__widgets2/8", "run_dir": done,
         "run": json.loads((done / "run.json").read_text())},
    ])
    by_id = {r["id"]: r for r in runs}
    assert by_id["acme__widgets/7"]["needs_attention"] is True
    assert by_id["acme__widgets/7"]["waiting_for"] == "Plan approval"
    assert by_id["acme__widgets2/8"]["needs_attention"] is False
    assert by_id["acme__widgets2/8"]["active"] is False


def _start_dashboard(script: Path, extra_args=()):
    env = dict(os.environ)
    env["FACTORY_ORCA_CLI"] = "/nonexistent-orca-cli-for-test"
    proc = subprocess.Popen(
        [sys.executable, str(script), "--port", "0", "--no-open"] + list(extra_args),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
    )
    lines = []
    reader = threading.Thread(target=lambda: [lines.append(l) for l in proc.stdout], daemon=True)
    reader.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not lines:
        if proc.poll() is not None:
            out, err = proc.communicate()
            raise AssertionError(f"dashboard exited: {out} {err}")
        time.sleep(0.05)
    match = re.search(r"http://127\.0\.0\.1:(\d+)", "\n".join(lines))
    assert match, f"no URL in {lines}"
    return proc, f"http://127.0.0.1:{match.group(1)}", lines


def _stop(proc):
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def test_rediscovery_health_and_single_instance(base: Path):
    factory = base / "factory"
    (factory / "scripts").mkdir(parents=True)
    import shutil as _shutil
    _shutil.copy2(DASHBOARD, factory / "scripts" / "factory_dashboard.py")
    dash_script = factory / "scripts" / "factory_dashboard.py"

    first = make_simple_run(factory, issue="9")
    proc, url, _lines = _start_dashboard(dash_script)
    try:
        get_json = lambda path: json.loads(urllib.request.urlopen(url + path, timeout=5).read())

        health = get_json("/api/health")
        assert health["service"] == "orca-factory-dashboard"
        assert health["factory_root"] == str(factory.resolve())

        # A run created after the server started must be discovered.
        late = make_simple_run(factory, issue="10")
        ids = [r["id"] for r in get_json("/api/runs")["runs"]]
        assert "acme__widgets/10" in ids, ids
        state = get_json("/api/state?run=acme__widgets/10")
        assert state["status"] == "IN_PROGRESS"

        # A second launch on the same port must reuse the running instance.
        port = url.rsplit(":", 1)[1]
        env = dict(os.environ)
        env["FACTORY_ORCA_CLI"] = "/nonexistent-orca-cli-for-test"
        second = subprocess.run(
            [sys.executable, str(dash_script), "--port", port, "--no-open",
             "--run-dir", str(first)],
            capture_output=True, text=True, timeout=15, env=env,
        )
        assert second.returncode == 0, (second.stdout, second.stderr)
        assert f"Dashboard already running: http://127.0.0.1:{port}/?run=acme__widgets/9" \
            in second.stdout
    finally:
        _stop(proc)


def test_archived_report_discovery(base: Path):
    run_dir = make_run(base)
    reports = fd.collect_reports(run_dir)
    assert "spec_validation" in reports, reports
    report = reports["spec_validation"]
    assert report["status"] == "FAIL"
    assert report["path"] == "outputs/history/spec_validation/attempt-1/validation_report.json"
    assert report["findings"][0]["severity"] == "critical"
    assert report["findings"][0]["description"] == "unrelated spec"
    # canonical path is still preferred when present
    canonical = run_dir / "outputs" / "spec_validation" / "validation_report.json"
    write(canonical, {"status": "PASS", "summary": "ok", "findings": [], "questions": []})
    reports2 = fd.collect_reports(run_dir)
    assert reports2["spec_validation"]["status"] == "PASS"
    assert reports2["spec_validation"]["path"] == "outputs/spec_validation/validation_report.json"


def test_payload_and_resume_commands(base: Path):
    fd._run_orca_json = fake_run_orca_json
    run_dir = make_run(base)
    payload = fd.collect_run_payload(entry_for(run_dir))
    assert payload["status"] == "IN_PROGRESS"
    assert payload["current_phase"] == "spec_validation"
    drafting = payload["phases"][0]
    assert drafting["name"] == "sdd_drafting"
    assert drafting["status"] == "SKIPPED"
    assert payload["progress"] == int(round(100 / len(fd.PHASES)))
    phase = next(item for item in payload["phases"] if item["name"] == "spec_validation")
    assert phase["status"] == "RUNNING"
    assert phase["report"]["status"] == "FAIL"
    assert phase["report"]["findings"][0]["severity"] == "critical"
    assert phase["report"]["path"].startswith("outputs/history/")
    # resume commands (no gate pending -> generic resume hint)
    cmds = payload["commands"]
    assert cmds and all(c["command"].startswith("./adapters/orca/bin/factory-resume") for c in cmds)
    assert any("--workdir" in c["command"] for c in cmds)

    # with a pending approval gate, commands must offer --approve / --reject
    state = json.loads((run_dir / "state.json").read_text())
    state["pending_gate"] = {
        "id": "gate_1", "phase": "planning", "kind": "approval",
        "question": "¿Aprobar el plan?",
        "options": ["approve", "reject"],
    }
    write(run_dir / "state.json", state)
    payload2 = fd.collect_run_payload(entry_for(run_dir))
    assert payload2["pending_gate"]["kind"] == "approval"
    labels = [c["label"] for c in payload2["commands"]]
    assert "Approve" in labels and "Reject with reason" in labels
    approve_cmd = [c for c in payload2["commands"] if c["label"] == "Approve"][0]
    assert "--approve" in approve_cmd["command"]
    reject_cmd = [c for c in payload2["commands"] if c["label"] == "Reject with reason"][0]
    assert "--reject" in reject_cmd["command"] and "--answer" in reject_cmd["command"]

    # with a question gate, commands must offer --answer / --answer-file
    state["pending_gate"]["kind"] = "question"
    write(run_dir / "state.json", state)
    payload3 = fd.collect_run_payload(entry_for(run_dir))
    labels3 = [c["label"] for c in payload3["commands"]]
    assert "Answer" in labels3
    answer_cmd = [c for c in payload3["commands"] if c["label"] == "Answer"][0]
    assert "--answer" in answer_cmd["command"]
    file_cmd = [c for c in payload3["commands"] if "file" in c["label"]][0]
    assert "--answer-file" in file_cmd["command"]


def test_sdd_drafting_report_and_reopen_command(base: Path):
    fd._run_orca_json = fake_run_orca_json
    run_dir = make_run(base)
    run = json.loads((run_dir / "run.json").read_text())
    run["sdd_mode"] = "jira_attachment"
    write(run_dir / "run.json", run)
    state = json.loads((run_dir / "state.json").read_text())
    state["current_phase"] = "planning"
    state["phases"]["planning"] = {
        "status": "WAITING_APPROVAL", "attempts": [], "failures": 0,
    }
    state["pending_gate"] = {
        "id": "gate_plan", "phase": "planning", "kind": "approval",
        "question": "Approve the plan?", "options": ["approve", "reject"],
    }
    write(run_dir / "state.json", state)
    write(run_dir / "outputs/sdd_drafting/drafting.json", {
        "status": "DRAFTED",
        "summary": "Drafted the SDD",
        "artifacts": ["sdd-draft.md", "drafting.json"],
        "evidence": ["Repository inspected"],
        "questions": [],
        "proposed_sections": ["Technical proposal"],
        "open_questions": [],
    })

    payload = fd.collect_run_payload(entry_for(run_dir))
    drafting = payload["phases"][0]
    assert drafting["label"] == "SDD drafting"
    assert "developer amendment and approval required" in drafting["hint"]
    assert drafting["report"]["status"] == "DRAFTED"
    assert drafting["report"]["path"] == "outputs/sdd_drafting/drafting.json"
    assert any(
        command["label"] == "Reopen SDD for amendment"
        and "--reopen-sdd" in command["command"]
        for command in payload["commands"]
    )


def test_http_endpoints(base: Path):
    run_dir = make_run(base)
    env = dict(os.environ)
    env["FACTORY_ORCA_CLI"] = "/nonexistent-orca-cli-for-test"
    proc = subprocess.Popen(
        [sys.executable, str(DASHBOARD), "--run-dir", str(run_dir),
         "--port", "0", "--no-open"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
    )
    url = None
    try:
        # The dashboard prints the bound URL once the server is listening.
        lines = []
        reader = threading.Thread(target=lambda: [lines.append(l) for l in proc.stdout], daemon=True)
        reader.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not lines:
            if proc.poll() is not None:
                out, err = proc.communicate()
                raise AssertionError(f"dashboard exited: {out} {err}")
            time.sleep(0.05)
        match = re.search(r"http://127\.0\.0\.1:(\d+)", "\n".join(lines))
        assert match, f"no URL in {lines}"
        url = f"http://127.0.0.1:{match.group(1)}"

        get_json = lambda path: json.loads(urllib.request.urlopen(url + path, timeout=5).read())
        html = urllib.request.urlopen(url + "/", timeout=5).read().decode()
        assert "Orca Software Factory" in html

        runs = get_json("/api/runs")["runs"]
        ids = [r["id"] for r in runs]
        run_id = next((r["id"] for r in runs if r.get("objective") == "Test objective"), None)
        assert run_id, f"synthetic run not listed: {ids}"

        state = get_json(f"/api/state?run={run_id}")
        assert state["status"] == "IN_PROGRESS"
        phase = next(p for p in state["phases"] if p["name"] == "spec_validation")
        assert phase["report"]["status"] == "FAIL"
        assert phase["report"]["path"].startswith("outputs/history/")

        rel = phase["report"]["path"]
        body = urllib.request.urlopen(
            url + f"/api/artifact?run={run_id}&rel=" + urllib.request.quote(rel),
            timeout=5).read().decode()
        assert "spec mismatch" in body

        # path traversal protection
        try:
            urllib.request.urlopen(
                url + f"/api/artifact?run={run_id}&rel=..%2F..%2Fconfig%2Ffactory.env",
                timeout=5)
            raise AssertionError("traversal should be rejected")
        except urllib.error.HTTPError:
            pass
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def main():
    import shutil
    for test in (
        test_archived_report_discovery,
        test_payload_and_resume_commands,
        test_sdd_drafting_report_and_reopen_command,
        test_attention_fields_in_list_payload,
        test_rediscovery_health_and_single_instance,
        test_http_endpoints,
    ):
        base = Path(tempfile.mkdtemp(prefix="factory-dashboard-test-", dir="/tmp/opencode"))
        try:
            test(base)
        finally:
            shutil.rmtree(base, ignore_errors=True)
    print("test_factory_dashboard: all tests passed")


if __name__ == "__main__":
    main()
