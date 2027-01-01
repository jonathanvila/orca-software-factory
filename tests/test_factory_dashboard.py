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


def _post(url, payload, token=None, origin=None):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["X-Factory-Token"] = token
    if origin is not None:
        headers["Origin"] = origin
    req = urllib.request.Request(
        url + "/api/action", data=json.dumps(payload).encode(),
        headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        try:
            return exc.code, json.loads(body)
        except Exception:
            return exc.code, {"raw": body}


def _page_token(url):
    html = urllib.request.urlopen(url + "/", timeout=5).read().decode()
    match = re.search(r'name="factory-token" content="([^"]+)"', html)
    assert match, "factory-token meta tag missing"
    return match.group(1)


def _make_factory_tree(base: Path, with_stub=True):
    factory = base / "factory"
    (factory / "scripts").mkdir(parents=True)
    import shutil as _shutil
    _shutil.copy2(DASHBOARD, factory / "scripts" / "factory_dashboard.py")
    if with_stub:
        resume = factory / "adapters" / "orca" / "bin" / "factory-resume"
        resume.parent.mkdir(parents=True, exist_ok=True)
        argv_file = base / "resume-argv.txt"
        resume.write_text(
            "#!/bin/bash\n"
            f"printf '%s\\n' \"$@\" > {argv_file}\n"
            "exit 0\n"
        )
        resume.chmod(0o755)
    return factory / "scripts" / "factory_dashboard.py"


def _start_dashboard_env(script: Path, extra_args=(), extra_env=None):
    env = dict(os.environ)
    env["FACTORY_ORCA_CLI"] = "/nonexistent-orca-cli-for-test"
    for key in ("ORCA_TERMINAL_HANDLE", "ORCA_CLI_COMMAND"):
        env.pop(key, None)
    env.update(extra_env or {})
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


def _wait_file(path: Path, timeout=5.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size:
            return path.read_text()
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {path}")


def _gate_run(factory: Path, issue="7", gate="default", status="WAITING_FOR_HUMAN"):
    if gate == "default":
        gate = {
            "id": "gate_1", "phase": "planning", "kind": "approval",
            "question": "Approve the plan?", "options": ["approve", "reject"],
        }
    run_dir = make_simple_run(factory, issue=issue, status=status, gate=gate)
    run = json.loads((run_dir / "run.json").read_text())
    run["scm_remote"] = "github"
    write(run_dir / "run.json", run)
    return run_dir


def test_dashboard_actions_security_and_flow(base: Path):
    dash_script = _make_factory_tree(base)
    run_dir = _gate_run(base / "factory")
    proc, url, _lines = _start_dashboard_env(
        dash_script, extra_env={"ORCA_TERMINAL_HANDLE": "fake-handle"})
    try:
        token = _page_token(url)
        run_id = "acme__widgets/7"

        # token missing / wrong -> 403
        code, _ = _post(url, {"run": run_id, "action": "approve", "text": ""})
        assert code == 403, code
        code, _ = _post(url, {"run": run_id, "action": "approve", "text": ""},
                        token="wrong-token")
        assert code == 403, code

        # foreign Origin -> 403
        code, _ = _post(url, {"run": run_id, "action": "approve", "text": ""},
                        token=token, origin="https://evil.example.com")
        assert code == 403, code

        # actions enabled in /api/state
        state = json.loads(urllib.request.urlopen(
            url + f"/api/state?run={urllib.parse.quote(run_id)}", timeout=5).read())
        assert state["actions"]["enabled"] is True, state["actions"]

        # approve spawns the stub factory-resume with the right argv
        code, data = _post(url, {"run": run_id, "action": "approve", "text": ""},
                           token=token)
        assert code == 200, (code, data)
        assert data["ok"] and data["pid"] > 0 and data["log"].startswith("actions/")
        argv = _wait_file(base / "resume-argv.txt").splitlines()
        assert "--workdir" in argv and "--issue" in argv and "#7" in argv
        assert "--tracker" in argv and "github" in argv
        assert "--remote" in argv and argv[argv.index("--remote") + 1] == "github"
        assert argv[-1] == "--approve", argv
        actions_dir = run_dir / "actions"
        metas = list(actions_dir.glob("*-approve.json"))
        assert metas, list(actions_dir.iterdir())
        meta = json.loads(metas[0].read_text())
        assert meta["action"] == "approve" and meta["pid"] == data["pid"]
        assert (run_dir / meta["log"]).is_file()
        assert (run_dir / meta["text_file"]).is_file()

        # concurrent action while the recorded pid is alive -> 409
        meta["pid"] = os.getpid()
        metas[0].write_text(json.dumps(meta))
        code, data = _post(url, {"run": run_id, "action": "approve", "text": ""},
                           token=token)
        assert code == 409 and "already running" in data["error"], (code, data)
        metas[0].unlink()

        # action/state mismatch -> 409
        code, data = _post(url, {"run": run_id, "action": "retry", "text": ""},
                           token=token)
        assert code == 409, (code, data)

        # reject without reason -> 409; with reason -> --reject --answer-file
        code, _ = _post(url, {"run": run_id, "action": "reject", "text": "  "},
                        token=token)
        assert code == 409, code
        (base / "resume-argv.txt").unlink()
        code, data = _post(url, {"run": run_id, "action": "reject", "text": "not ready"},
                           token=token)
        assert code == 200, (code, data)
        argv = _wait_file(base / "resume-argv.txt").splitlines()
        assert "--reject" in argv and "--answer-file" in argv
        answer_path = Path(argv[argv.index("--answer-file") + 1])
        assert answer_path.read_text() == "not ready"

        # artifact endpoint can read the action log
        body = urllib.request.urlopen(
            url + f"/api/artifact?run={urllib.parse.quote(run_id)}&rel=" +
            urllib.parse.quote(data["log"]), timeout=5).read().decode()
        assert isinstance(body, str)
    finally:
        _stop(proc)


def test_dashboard_actions_questions_gate(base: Path):
    dash_script = _make_factory_tree(base)
    _gate_run(base / "factory", gate={
        "id": "gate_q", "phase": "spec_validation", "kind": "questions",
        "question": "What is N?", "options": [],
    })
    proc, url, _lines = _start_dashboard_env(
        dash_script, extra_env={"ORCA_CLI_COMMAND": "/bin/true"})
    try:
        token = _page_token(url)
        run_id = "acme__widgets/7"
        code, _ = _post(url, {"run": run_id, "action": "approve", "text": ""},
                        token=token)
        assert code == 409, code
        code, _ = _post(url, {"run": run_id, "action": "answer", "text": " "},
                        token=token)
        assert code == 409, code
        code, data = _post(url, {"run": run_id, "action": "answer", "text": "N = 3"},
                           token=token)
        assert code == 200, (code, data)
        argv = _wait_file(base / "resume-argv.txt").splitlines()
        assert "--answer-file" in argv and "--approve" not in argv
        answer_path = Path(argv[argv.index("--answer-file") + 1])
        assert answer_path.read_text() == "N = 3"
    finally:
        _stop(proc)


def test_dashboard_actions_retry_and_disabled(base: Path):
    dash_script = _make_factory_tree(base)
    factory = base / "factory"
    blocked = _gate_run(factory, issue="8", gate=None, status="BLOCKED")
    state = json.loads((blocked / "state.json").read_text())
    state["last_error"] = {"phase": "testing", "reason": "boom"}
    write(blocked / "state.json", state)

    # disabled without ORCA_TERMINAL_HANDLE / ORCA_CLI_COMMAND
    proc, url, _lines = _start_dashboard_env(dash_script)
    try:
        state = json.loads(urllib.request.urlopen(
            url + "/api/state?run=acme__widgets/8", timeout=5).read())
        assert state["actions"]["enabled"] is False
        assert "ORCA_TERMINAL_HANDLE" in state["actions"]["reason"]
        code, _ = _post(url, {"run": "acme__widgets/8", "action": "retry", "text": ""},
                        token=_page_token(url))
        assert code == 403, code
    finally:
        _stop(proc)

    # enabled -> retry passes --retry
    proc, url, _lines = _start_dashboard_env(
        dash_script, extra_env={"ORCA_TERMINAL_HANDLE": "fake"})
    try:
        code, data = _post(url, {"run": "acme__widgets/8", "action": "retry", "text": ""},
                           token=_page_token(url))
        assert code == 200, (code, data)
        argv = _wait_file(base / "resume-argv.txt").splitlines()
        assert argv[-1] == "--retry", argv
    finally:
        _stop(proc)

    # non-loopback bind -> disabled
    proc2 = subprocess.Popen(
        [sys.executable, str(dash_script), "--port", "0", "--host", "0.0.0.0", "--no-open"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**os.environ, "FACTORY_ORCA_CLI": "/nonexistent",
             "ORCA_TERMINAL_HANDLE": "fake"},
    )
    lines = []
    reader = threading.Thread(target=lambda: [lines.append(l) for l in proc2.stdout], daemon=True)
    reader.start()
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not lines:
            if proc2.poll() is not None:
                out, err = proc2.communicate()
                raise AssertionError(f"dashboard exited: {out} {err}")
            time.sleep(0.05)
        match = re.search(r"http://127\.0\.0\.1:(\d+)", "\n".join(lines))
        assert match, f"no URL in {lines}"
        url2 = f"http://127.0.0.1:{match.group(1)}"
        state = json.loads(urllib.request.urlopen(
            url2 + "/api/state?run=acme__widgets/8", timeout=5).read())
        assert state["actions"]["enabled"] is False
        assert "loopback" in state["actions"]["reason"]
        code, _ = _post(url2, {"run": "acme__widgets/8", "action": "retry", "text": ""},
                        token=_page_token(url2))
        assert code == 403, code
    finally:
        _stop(proc2)


SDD_FIXTURE = """# Spec

## 1. Context

Some intro.

Technical root cause [AI proposal: confirm]:
- bullet one
- bullet two with a wrapped
  continuation line
- bullet three

## 2. Scope

- Database/schema: none. [AI proposal: confirm]

| ID | Assumption | Validation needed |
|---|---|---|
| A-001 | The dialog is too narrow. [AI proposal: confirm] | Developer to confirm. |

## 10. Open questions

| ID | Question | Owner | Blocking? | Answer |
|---|---|---|---|---|
| Q-001 | Is the header fixed? | Product owner | Yes (blocks approval) | |
| Q-002 | Is dark mode needed? | Developer | No | |

## 12. Approval
"""


def _post_sdd(url, payload, token=None, origin=None):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["X-Factory-Token"] = token
    if origin is not None:
        headers["Origin"] = origin
    req = urllib.request.Request(
        url + "/api/sdd-edit", data=json.dumps(payload).encode(),
        headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        try:
            return exc.code, json.loads(body)
        except Exception:
            return exc.code, {"raw": body}


def _sdd_run(factory: Path, base: Path, issue="7", sdd_name="spec.md",
             gate=None, sdd_path=None):
    if gate == "default" or gate is None:
        gate = {
            "id": "g_sdd", "phase": "sdd_drafting", "kind": "approval",
            "question": "Review and amend the SDD",
            "options": ["approve", "reject"],
        }
    run_dir = make_simple_run(factory, issue=issue, status="WAITING_FOR_HUMAN", gate=gate)
    workdir = factory / "widgets"  # run.json repository = <factory>/widgets
    workdir.mkdir(exist_ok=True)
    if sdd_path is None:
        sdd = workdir / sdd_name
        sdd.write_text(SDD_FIXTURE)
    else:
        sdd = Path(sdd_path)
    run = json.loads((run_dir / "run.json").read_text())
    run["sdd_source"] = str(sdd)
    write(run_dir / "run.json", run)
    return run_dir, sdd


def _sdd_get(url, run_id):
    try:
        with urllib.request.urlopen(
                url + f"/api/sdd-review?run={urllib.parse.quote(run_id)}", timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        try:
            return exc.code, json.loads(body)
        except Exception:
            return exc.code, {"raw": body}


def test_sdd_review_and_edit(base: Path):
    dash_script = _make_factory_tree(base)
    factory = base / "factory"
    run_dir, sdd = _sdd_run(factory, base)
    # a run whose pending gate is not the SDD approval
    _sdd_run(factory, base, issue="9", gate={
        "id": "g2", "phase": "planning", "kind": "approval",
        "question": "Approve the plan?", "options": ["approve", "reject"],
    })
    # a run whose SDD path escapes the repository workdir
    outside = base / "outside.md"
    outside.write_text(SDD_FIXTURE)
    _sdd_run(factory, base, issue="10", sdd_path=outside)
    # deliberately no ORCA_TERMINAL_HANDLE/CLI: sdd-edit must still work
    proc, url, _lines = _start_dashboard_env(dash_script)
    try:
        token = _page_token(url)
        run_id = "acme__widgets/7"

        # GET payload
        code, review = _sdd_get(url, run_id)
        assert code == 200, (code, review)
        assert review["marker_count"] == 3
        assert review["path"] == str(sdd.resolve()) or review["path"] == str(sdd)
        kinds = sorted(m["kind"] for m in review["markers"])
        assert kinds == ["block", "line", "line"], kinds
        block = next(m for m in review["markers"] if m["kind"] == "block")
        assert block["section"] == "1. Context"
        assert "bullet three" in block["text"]
        assert "continuation line" in block["text"]
        line_marker = next(
            m for m in review["markers"]
            if m["kind"] == "line" and "Database/schema" in m["text"])
        cell_marker = next(
            m for m in review["markers"]
            if m["kind"] == "line" and "A-001" in m["text"])
        assert len(review["questions"]) == 2
        q1 = next(q for q in review["questions"] if q["id"] == "Q-001")
        assert "Yes" in q1["blocking"] and q1["answer"] == ""
        assert "Orca gate" not in review  # sanity: pure review payload
        assert review["sha256"] and review["content"].startswith("# Spec")

        base_sha = review["sha256"]

        # security: token and Origin
        code, _ = _post_sdd(url, {"run": run_id, "base_sha256": base_sha,
                                  "edits": [{"id": line_marker["id"], "action": "confirm"}]})
        assert code == 403, code
        code, _ = _post_sdd(url, {"run": run_id, "base_sha256": base_sha,
                                  "edits": [{"id": line_marker["id"], "action": "confirm"}]},
                            token="nope")
        assert code == 403, code
        code, _ = _post_sdd(url, {"run": run_id, "base_sha256": base_sha,
                                  "edits": [{"id": line_marker["id"], "action": "confirm"}]},
                            token=token, origin="https://evil.example.com")
        assert code == 403, code

        # confirm the plain line marker: marker + one adjacent space removed
        code, review = _post_sdd(url, {
            "run": run_id, "base_sha256": base_sha,
            "edits": [{"id": line_marker["id"], "action": "confirm"}],
        }, token=token)
        assert code == 200, (code, review)
        assert review["marker_count"] == 2
        text = sdd.read_text()
        assert "- Database/schema: none.\n" in text
        assert "[AI proposal: confirm]" not in text.splitlines()[14]

        # confirm the table-cell marker: pipes intact
        code, review = _post_sdd(url, {
            "run": run_id, "base_sha256": review["sha256"],
            "edits": [{"id": cell_marker["id"], "action": "confirm"}],
        }, token=token)
        assert code == 200, (code, review)
        assert review["marker_count"] == 1
        text = sdd.read_text()
        assert "| A-001 | The dialog is too narrow. | Developer to confirm. |" in text

        # replace on a block marker, and reject marker-containing replacement
        block = review["markers"][0]
        code, data = _post_sdd(url, {
            "run": run_id, "base_sha256": review["sha256"],
            "edits": [{"id": block["id"], "action": "replace",
                       "text": "still marked [AI proposal: confirm]"}],
        }, token=token)
        assert code == 400, (code, data)
        code, review = _post_sdd(url, {
            "run": run_id, "base_sha256": review["sha256"],
            "edits": [{"id": block["id"], "action": "replace",
                       "text": "Confirmed root cause:\n- verified by reading the code"}],
        }, token=token)
        assert code == 200, (code, review)
        assert review["marker_count"] == 0
        text = sdd.read_text()
        assert "Confirmed root cause:" in text
        assert "bullet one" not in text
        # the coordinator's own approval check now passes
        assert text.encode().count(b"[AI proposal: confirm]") == 0

        # answer with pipe + newline escaping
        code, review = _post_sdd(url, {
            "run": run_id, "base_sha256": review["sha256"],
            "answers": [{"id": "Q-001", "answer": "Yes | fixed\nnow"}],
        }, token=token)
        assert code == 200, (code, review)
        line26 = [l for l in sdd.read_text().splitlines() if l.startswith("| Q-001")][0]
        assert "Yes \\| fixed<br>now" in line26, line26
        q1 = next(q for q in review["questions"] if q["id"] == "Q-001")
        assert "fixed<br>now" in q1["answer"]

        # stale base_sha256 and unknown ids -> 409
        code, data = _post_sdd(url, {
            "run": run_id, "base_sha256": "deadbeef",
            "edits": [{"id": "m1-00000000", "action": "confirm"}],
        }, token=token)
        assert code == 409 and "changed on disk" in data["error"], (code, data)
        code, data = _post_sdd(url, {
            "run": run_id, "base_sha256": review["sha256"],
            "edits": [{"id": "m999-ffffffff", "action": "confirm"}],
        }, token=token)
        assert code == 409 and "unknown marker id" in data["error"], (code, data)
        code, data = _post_sdd(url, {
            "run": run_id, "base_sha256": review["sha256"],
            "answers": [{"id": "Q-999", "answer": "x"}],
        }, token=token)
        assert code == 409 and "unknown question id" in data["error"], (code, data)

        # wrong gate / escaped path
        code, data = _sdd_get(url, "acme__widgets/9")
        assert code == 409, (code, data)
        code, data = _sdd_get(url, "acme__widgets/10")
        assert code == 403, (code, data)

        # audit records exist with diffs
        audits = sorted((run_dir / "actions").glob("*-sdd-edit.json"))
        assert audits, "no sdd-edit audit files"
        last = json.loads(audits[-1].read_text())
        assert last["diff"].startswith("---") and "@@" in last["diff"]
        assert last["base_sha256"] and last["new_sha256"]

        # confirm_all on a fresh run -> 0 markers, coordinator check passes
        run_dir8, sdd8 = _sdd_run(factory, base, issue="8")
        code, review = _sdd_get(url, "acme__widgets/8")
        assert code == 200
        code, review = _post_sdd(url, {
            "run": "acme__widgets/8", "base_sha256": review["sha256"],
            "confirm_all": True,
        }, token=token)
        assert code == 200, (code, review)
        assert review["marker_count"] == 0
        final = sdd8.read_text()
        assert final.encode().count(b"[AI proposal: confirm]") == 0
        assert "Technical root cause:" in final  # trailing ':' kept
        audit_all = json.loads(
            sorted((run_dir8 / "actions").glob("*-sdd-edit.json"))[-1].read_text())
        assert audit_all["confirm_all"] is True

        # /api/state still reports actions disabled without an Orca terminal,
        # and /api/action approve is refused while sdd-edit worked throughout.
        state = json.loads(urllib.request.urlopen(
            url + "/api/state?run=acme__widgets/8", timeout=5).read())
        assert state["actions"]["enabled"] is False
        code, _ = _post(url, {"run": "acme__widgets/8", "action": "approve", "text": ""},
                        token=token)
        assert code == 403, code
    finally:
        _stop(proc)


SDD_SECTION_FIXTURE = """# Spec

### Affected components
[AI proposal: confirm]

| Component | File | Change |
|---|---|---|
| Widget | w.py | tweak |

#### Sub-detail
- deeper content stays in the section

### Technical constraints
[AI proposal: confirm]
- bullet a
- bullet b
[AI proposal: confirm]
- nested bullet

## Tail
Done.
"""


def test_sdd_section_markers(base: Path):
    dash_script = _make_factory_tree(base)
    factory = base / "factory"
    workdir = factory / "widgets"  # run.json repository = <factory>/widgets
    workdir.mkdir(parents=True, exist_ok=True)
    sdd = workdir / "spec.md"
    sdd.write_text(SDD_SECTION_FIXTURE)
    run_dir, sdd = _sdd_run(factory, base, issue="7", sdd_path=sdd)
    proc, url, _lines = _start_dashboard_env(dash_script)
    try:
        token = _page_token(url)
        run_id = "acme__widgets/7"

        code, review = _sdd_get(url, run_id)
        assert code == 200, (code, review)
        assert review["marker_count"] == 3
        markers = review["markers"]
        assert [m["kind"] for m in markers] == ["section"] * 3
        assert all(m["marker_line"].strip() == "[AI proposal: confirm]"
                   for m in markers)

        # table under marker: covers table + deeper #### subheading,
        # stops at the same-level ### heading
        m1 = markers[0]
        assert m1["section"] == "Affected components"
        assert m1["line"] == 4
        assert m1["text"].startswith("| Component | File | Change |")
        assert "#### Sub-detail" in m1["text"]
        assert "- deeper content stays in the section" in m1["text"]
        assert "Technical constraints" not in m1["text"]

        # bullets under marker, stops before the nested marker
        m2 = markers[1]
        assert m2["section"] == "Technical constraints"
        assert m2["text"] == "- bullet a\n- bullet b"

        # the nested marker keeps its own card, ends at the ## heading
        m3 = markers[2]
        assert m3["section"] == "Technical constraints"
        assert m3["text"] == "- nested bullet"

        # confirm m1: marker line gone, one blank left under the heading
        code, review = _post_sdd(url, {
            "run": run_id, "base_sha256": review["sha256"],
            "edits": [{"id": m1["id"], "action": "confirm"}],
        }, token=token)
        assert code == 200, (code, review)
        assert "### Affected components\n\n| Component | File | Change |" \
            in sdd.read_text()

        # confirm m2: marker line gone, blank inserted under the heading
        m2 = review["markers"][0]
        code, review = _post_sdd(url, {
            "run": run_id, "base_sha256": review["sha256"],
            "edits": [{"id": m2["id"], "action": "confirm"}],
        }, token=token)
        assert code == 200, (code, review)
        assert "### Technical constraints\n\n- bullet a\n- bullet b" \
            in sdd.read_text()

        # replace m3 (nested): covered content swapped, marker dropped
        m3 = review["markers"][0]
        code, review = _post_sdd(url, {
            "run": run_id, "base_sha256": review["sha256"],
            "edits": [{"id": m3["id"], "action": "replace",
                       "text": "Reviewed: unit tests only."}],
        }, token=token)
        assert code == 200, (code, review)
        assert review["marker_count"] == 0
        text = sdd.read_text()
        assert text.encode().count(b"[AI proposal: confirm]") == 0
        assert "- bullet b\nReviewed: unit tests only.\n\n## Tail" in text, text
    finally:
        _stop(proc)


def main():
    import shutil
    for test in (
        test_archived_report_discovery,
        test_payload_and_resume_commands,
        test_sdd_drafting_report_and_reopen_command,
        test_attention_fields_in_list_payload,
        test_rediscovery_health_and_single_instance,
        test_http_endpoints,
        test_dashboard_actions_security_and_flow,
        test_dashboard_actions_questions_gate,
        test_dashboard_actions_retry_and_disabled,
        test_sdd_review_and_edit,
        test_sdd_section_markers,
    ):
        base = Path(tempfile.mkdtemp(prefix="factory-dashboard-test-", dir="/tmp/opencode"))
        try:
            test(base)
        finally:
            shutil.rmtree(base, ignore_errors=True)
    print("test_factory_dashboard: all tests passed")


if __name__ == "__main__":
    main()
