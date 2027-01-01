#!/usr/bin/env python3
"""End-to-end coordinator for the Orca-software-factory workflow.

The coordinator reads the frozen run metadata in `.factory/runs/<repo>/<issue>/`
and drives phases in order: spec validation, feasibility, planning + human
approval, implementation in a dedicated worktree, deterministic testing,
independent review with bounded cycles, human-approved MR/PR publication and
notification.

All state transitions are persisted atomically so an interrupted run can be
resumed without creating duplicate Runs, Tasks, workers or MRs.
"""

import argparse
import datetime
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import publish_scm  # noqa: E402
import github_sdd  # noqa: E402
import jira_sdd  # noqa: E402

PHASE_ORDER = [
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

PHASE_MODEL_ROLE = {
    "sdd_drafting": "architect",
    "spec_validation": "spec_validator",
    "feasibility": "architect",
    "planning": "architect",
    "implementation": "developer",
    "independent_review": "independent_reviewer",
}

PHASE_TIMEOUT_MINUTES = {
    "sdd_drafting": 30,
    "spec_validation": 10,
    "feasibility": 30,
    "planning": 45,
    "implementation": 180,
    "testing": 90,
    "independent_review": 45,
    "mr_creation": 10,
    "notification": 5,
}

TERMINAL_WORKER_STATES = {
    "succeeded", "failed", "cancelled", "canceled", "stopped", "abandoned",
    "timed_out", "timeout", "completed", "lost",
}

# The first JSON each phase validator reads; used by the "completion by
# outputs" fallback for workers that cannot send worker_done.
PHASE_PRIMARY_OUTPUT = {
    "sdd_drafting": "drafting.json",
    "spec_validation": "validation_report.json",
    "feasibility": "feasibility.json",
    "planning": "plan.json",
    "implementation": "changed-files.json",
    "independent_review": "review.json",
}

DEFAULT_TEST_ALLOWLIST = [
    "pytest", "python", "python3", "npm", "pnpm", "yarn", "mvn", "mvnw",
    "gradle", "gradlew", "go", "cargo", "dotnet", "make", "node", "bash",
    "sh", "phpunit", "php", "composer", "bundle", "rake", "rspec", "tox",
    "nox",
]

SHELL_META_CHARS = set(";|&><`$()\n\r")


class CoordinatorError(Exception):
    pass


class AttemptValidationError(Exception):
    """An agent attempt completed but its outputs contract is not satisfied."""


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def atomic_write(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def atomic_write_bytes(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def atomic_write_json(path, obj):
    atomic_write(path, json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        if default is not None:
            return default
        raise


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_env_file(path, override=False):
    if not path or not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export "):].strip()
            if not key or not key.replace("_", "").isalnum():
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if override or key not in os.environ:
                os.environ[key] = value


def env_int(name, default):
    try:
        value = os.environ.get(name, "").strip()
        return int(value) if value else default
    except ValueError:
        return default


def env_float(name, default):
    try:
        value = os.environ.get(name, "").strip()
        return float(value) if value else default
    except ValueError:
        return default


def parse_backoff():
    raw = os.environ.get("FACTORY_BACKOFF_SECONDS", "").strip()
    if not raw:
        return [10.0, 30.0, 90.0]
    values = []
    for part in raw.split(","):
        try:
            values.append(max(0.0, float(part.strip())))
        except ValueError:
            pass
    return values or [0.0]


def split_allowlist():
    raw = os.environ.get("FACTORY_TEST_ALLOWLIST", "").strip()
    if raw:
        return [item.strip() for item in raw.split(",") if item.strip()]
    return list(DEFAULT_TEST_ALLOWLIST)


REVIEW_SEVERITIES = {"critical", "high", "medium", "low", "info"}


def blocking_review_severities():
    raw = os.environ.get("FACTORY_REVIEW_BLOCKING_SEVERITIES", "").strip()
    if not raw:
        return {"critical", "high"}
    values = {part.strip().lower() for part in raw.split(",") if part.strip()}
    return values or {"critical", "high"}


def parse_models(factory_root):
    roles = {}
    agent_cli = "opencode2"
    path = Path(factory_root) / "factory-spec" / "models.yaml"
    if not path.is_file():
        return roles, agent_cli
    in_roles = False
    current = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if re.match(r"^agent_cli\s*:", line):
            agent_cli = line.split(":", 1)[1].strip().strip("\"'") or agent_cli
            continue
        if re.match(r"^roles\s*:", line):
            in_roles = True
            continue
        if in_roles and line and not line.startswith(" "):
            break
        if not in_roles:
            continue
        role_match = re.match(r"^  ([A-Za-z0-9_]+):\s*$", line)
        if role_match:
            current = role_match.group(1)
            continue
        model_match = re.match(r"^    model:\s*(.+?)\s*$", line)
        if model_match and current:
            roles[current] = model_match.group(1).strip().strip("\"'")
    return roles, agent_cli


def model_for_role(factory_root, role):
    roles, _ = parse_models(factory_root)
    env_key = "FACTORY_" + re.sub(r"[^A-Za-z0-9]", "_", role).upper() + "_MODEL"
    return os.environ.get(env_key) or roles.get(role) or ""


# Orca agents that accept a per-launch `--model` selector. Agents not listed
# (e.g. devin, zcode, kiro) run with the model from their own configuration.
PO_SDD_MODES = {"jira_attachment", "github_comment"}


AGENTS_WITH_MODEL_SELECTION = {
    "claude", "codex", "copilot", "cursor", "antigravity", "grok", "muse",
    "omp", "opencode", "opencode2", "pi", "dsh",
}


def agent_supports_model(agent):
    mode = os.environ.get("FACTORY_AGENT_MODEL_SELECTION", "auto").strip().lower()
    if mode == "always":
        return True
    if mode == "never":
        return False
    return (agent or "").strip().lower() in AGENTS_WITH_MODEL_SELECTION


def effective_model_for_role(factory_root, role):
    """Resolve (agent, model, passes_flag) for a role.

    When the agent does not accept --model the recorded model is
    "<agent>/default" and passes_flag is False so worker-start launches with
    the agent's own configured model.
    """
    _, default_agent = parse_models(factory_root)
    agent = os.environ.get("FACTORY_AGENT_CLI", "").strip() or default_agent
    if not agent_supports_model(agent):
        return agent, f"{agent}/default", False
    model = model_for_role(factory_root, role)
    return agent, model, bool(model)


def provider_for_model(model):
    if "/" in model:
        return model.split("/", 1)[0]
    return "unknown"


def orca_cli():
    """Resolve the Orca CLI executable (mirrors factory_resolve_orca_cli)."""
    for candidate in (os.environ.get("FACTORY_ORCA_CLI", "").strip(),
                      os.environ.get("ORCA_CLI_COMMAND", "").strip()):
        if not candidate:
            continue
        if shutil.which(candidate):
            return candidate
        raise CoordinatorError(
            f"Orca CLI candidate {candidate!r} is set but not executable or not on PATH"
        )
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
    raise CoordinatorError(
        "Orca CLI not found. Tried: FACTORY_ORCA_CLI, ORCA_CLI_COMMAND, "
        "'orca-ide' (Linux), 'orca' (macOS/other).\n"
        "Fix: install Orca and its CLI (on macOS the command is 'orca'), run from an "
        "Orca terminal, or set FACTORY_ORCA_CLI=/path/to/orca in config/factory.env."
    )


def validate_test_command(command, allowlist=None):
    allowlist = allowlist or split_allowlist()
    if not isinstance(command, str) or not command.strip():
        raise AttemptValidationError("Test command must be a non-empty string")
    if any(ch in SHELL_META_CHARS for ch in command):
        raise AttemptValidationError(
            f"Test command contains disallowed shell metacharacters: {command}"
        )
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        raise AttemptValidationError(f"Invalid test command {command!r}: {exc}") from exc
    if not argv:
        raise AttemptValidationError("Test command is empty")
    program = argv[0]
    if program.startswith("./") or program.startswith("../"):
        if program.startswith("../"):
            raise AttemptValidationError(f"Test executable must stay inside worktree: {program}")
        allowed = program[2:]
    elif "/" in program:
        if program.startswith("/"):
            raise AttemptValidationError(f"Absolute test executable is not allowed: {program}")
        allowed = os.path.basename(program)
    else:
        allowed = program
    if allowed not in allowlist and program not in allowlist:
        raise AttemptValidationError(
            f"Test executable {program!r} is not allowlisted. Allowed: {', '.join(allowlist)}"
        )
    option_tokens = []
    saw_module = has_script = False
    for token in argv[1:]:
        if token == "-m":
            saw_module = True
            break
        if not token.startswith("-"):
            has_script = True
            break
        option_tokens.append(token)

    def cluster_has(letter):
        return any(
            re.fullmatch(r"-[A-Za-z]+", tok) and letter in tok[1:]
            for tok in option_tokens
        )

    def reject_inline():
        raise AttemptValidationError(
            f"Test command must run a test suite or script, not inline code: {command}"
        )

    if allowed in ("python", "python3"):
        if cluster_has("c") or any(tok.startswith("-c") for tok in option_tokens):
            reject_inline()
        if not saw_module and not has_script:
            reject_inline()
    elif allowed == "node":
        if any(
            tok in ("-e", "--eval", "-p", "--print")
            or tok.startswith("--eval=") or tok.startswith("--print=")
            for tok in option_tokens
        ):
            reject_inline()
        if not saw_module and not has_script:
            reject_inline()
    elif allowed in ("bash", "sh"):
        if cluster_has("c") or any(tok == "-s" for tok in option_tokens):
            reject_inline()
        if not has_script:
            reject_inline()
    elif allowed == "php":
        if any(tok == "-r" or tok.startswith("-r") for tok in option_tokens):
            reject_inline()
        if not has_script:
            reject_inline()
    return argv


def detect_test_count(output):
    """Best-effort parse of combined test output for the number of tests run.

    Returns the total detected, 0 when a runner clearly ran none, or None when
    the output matches no known test-runner format.
    """
    if not output:
        return None
    total = 0
    matched = False

    surefire = [int(n) for n in re.findall(r"Tests run: (\d+)", output)]
    if surefire:
        matched = True
        total += max(surefire)

    dotnet = re.findall(r"Failed: (\d+), Passed: (\d+)", output)
    if dotnet:
        matched = True
        total += max(int(a) + int(b) for a, b in dotnet)
    dotnet_total = [] if dotnet else re.findall(r"Total tests: (\d+)", output)
    if dotnet_total:
        matched = True
        total += max(int(n) for n in dotnet_total)

    jest = re.findall(r"Tests:\s+[^\n]*?(\d+)\s+total", output)
    if jest:
        matched = True
        total += max(int(n) for n in jest)

    vitest = re.findall(r"Tests\s+(\d+) passed", output)
    if vitest:
        matched = True
        total += max(int(n) for n in vitest)

    mocha = re.findall(r"(\d+) passing", output)
    if mocha:
        matched = True
        total += max(int(n) for n in mocha)

    rspec = re.findall(r"(\d+) examples?,", output)
    if rspec:
        matched = True
        total += max(int(n) for n in rspec)

    phpunit = re.findall(r"OK \((\d+) tests", output) or \
        re.findall(r"Tests: (\d+), Assertions:", output)
    if phpunit:
        matched = True
        total += max(int(n) for n in phpunit)

    cargo = re.findall(r"test result: \w+\.\s*(\d+) passed(?:;\s*(\d+) failed)?", output)
    if cargo:
        matched = True
        total += sum(int(p) + int(f or 0) for p, f in cargo)

    unittest_runs = [int(n) for n in re.findall(r"Ran (\d+) tests?", output)]
    if unittest_runs:
        matched = True
        total += max(unittest_runs)

    go_pass = len(re.findall(r"(?m)^--- PASS:", output))
    go_run = len(re.findall(r"(?m)^=== RUN", output))
    go_ok = len(re.findall(r"(?m)^ok\s", output))
    go_fail = len(re.findall(r"(?m)^FAIL\s+\S", output))
    go_no_files = len(re.findall(r"(?m)^\?\s+\S+.*\[no test files\]", output))
    if go_pass or go_run:
        matched = True
        total += max(go_pass, go_run)
    elif go_ok or go_fail:
        matched = True
        total += go_ok + go_fail
    elif go_no_files:
        matched = True

    if re.search(r"no tests ran", output):
        matched = True
    else:
        summary_lines = [
            line for line in re.findall(r"(?m)^=+\s*(.*?)\s*=+\s*$", output)
            if re.search(
                r"\d+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed|deselected)\b", line
            )
        ]
        summary_lines += re.findall(
            r"(?m)^\s*((?:\d+\s+"
            r"(?:passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?)"
            r"\s*(?:,\s*)?)+?)\s*in\s+[\d.]+s\s*$",
            output,
        )
        if summary_lines:
            line = summary_lines[-1]
            pytest_counts = re.findall(r"(\d+)\s+(?:passed|failed|errors?)\b", line)
            matched = True
            total += sum(int(n) for n in pytest_counts)

    if not matched:
        return None
    return total


class Factory:
    def __init__(self, run_dir, factory_root=None):
        self.run_dir = Path(run_dir).resolve()
        self.run = read_json(self.run_dir / "run.json")
        self.factory_root = Path(factory_root or self.run.get("factory_root") or
                                 Path(__file__).resolve().parent.parent).resolve()
        env_file = os.environ.get("FACTORY_ENV_FILE") or str(self.factory_root / "config" / "factory.env")
        load_env_file(env_file)
        self.state_path = self.run_dir / "state.json"
        self.state = self._load_state()
        self.max_attempts = env_int("FACTORY_MAX_PHASE_ATTEMPTS", 3)
        self.max_review_cycles = env_int("FACTORY_MAX_REVIEW_CYCLES", 2)
        self.poll_interval = env_float("FACTORY_POLL_INTERVAL_SECONDS", 2.0)
        self.backoff = parse_backoff()
        self.events_path = self.run_dir / "events.jsonl"
        self.lock_path = self.run_dir / ".coordinator.lock"

    # ---------- persistence ----------
    def _load_state(self):
        if self.state_path.is_file():
            return read_json(self.state_path)
        attachment_mode = self.run.get("sdd_mode") in PO_SDD_MODES
        phases = {
            phase: {
                "status": "pending",
                "attempts": [],
                "active_attempt": None,
                "failures": 0,
                "human_answers": [],
            }
            for phase in PHASE_ORDER
        }
        if not attachment_mode:
            phases["sdd_drafting"]["status"] = "SKIPPED"
        return {
            "version": 1,
            "status": "IN_PROGRESS",
            "current_phase": "sdd_drafting" if attachment_mode else "spec_validation",
            "phase_order": list(PHASE_ORDER),
            "phases": phases,
            "review_cycles": 0,
            "implementation": {},
            "pending_gate": None,
            "human_decisions": [],
            "last_error": None,
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }

    def save_state(self):
        self.state["updated_at"] = now_iso()
        atomic_write_json(self.state_path, self.state)
        # Keep run.json state field synchronized for backward compatibility.
        try:
            run = read_json(self.run_dir / "run.json")
            run["state"] = self._run_state_label()
            atomic_write_json(self.run_dir / "run.json", run)
            self.run = run
        except Exception:
            pass

    def _run_state_label(self):
        if self.state.get("pending_gate"):
            return "WAITING_FOR_HUMAN"
        if self.state.get("status") == "COMPLETED":
            return "COMPLETED"
        if self.state.get("status") in ("BLOCKED", "FAILED"):
            return self.state["status"]
        phase = self.state.get("current_phase") or ""
        return phase.upper() if phase else self.state.get("status", "IN_PROGRESS")

    def event(self, event_type, **fields):
        record = {"ts": now_iso(), "event": event_type}
        record.update(fields)
        try:
            with open(self.events_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def emit(self, message):
        print(f"[factory] {message}", flush=True)

    # ---------- step notifications ----------
    def _notification_channel_configured(self):
        if os.environ.get("NOTIFICATION_PROVIDER", "").strip():
            return True
        return any(os.environ.get(name, "").strip() for name in (
            "TEAMS_WEBHOOK_URL", "GOOGLE_CHAT_WEBHOOK_URL",
            "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
        ))

    def _notify_steps_allowed(self, kind):
        raw = os.environ.get("FACTORY_NOTIFY_STEPS", "all").strip().lower()
        if not raw or raw == "all":
            return True
        if raw == "none":
            return False
        allowed = {part.strip() for part in raw.split(",") if part.strip()}
        return kind in allowed

    def dashboard_url(self):
        base = os.environ.get("FACTORY_DASHBOARD_URL", "http://127.0.0.1:8765").rstrip("/")
        run_rel = f"{self.run_dir.parent.name}/{self.run_dir.name}"
        return f"{base}/?run={urllib.parse.quote(run_rel)}"

    def resume_base_command(self):
        return (
            "./adapters/orca/bin/factory-resume "
            f"--workdir {shlex.quote(str(self.run.get('repository')))} "
            f"--issue {shlex.quote(str(self.run.get('issue_ref')))}"
        )

    def notify_status(self, kind, phase, summary, extra=None):
        """Best-effort step notification via scripts/notify.py.

        Never raises and never changes run state on failure: errors are recorded
        as notify_failed events. Sent notifications are deduplicated per run via
        state["notifications"]["sent"][<kind>:<phase>:<key>].
        """
        try:
            if not self._notify_steps_allowed(kind):
                return
            extra = extra or {}
            notif = self.state.setdefault("notifications", {})
            sent = notif.setdefault("sent", {})
            key = f"{kind}:{phase}:{extra.get('key', '')}"
            if key in sent:
                return
            if not self._notification_channel_configured():
                if not notif.get("skipped_no_channel"):
                    notif["skipped_no_channel"] = True
                    self.save_state()
                    self.event("notify_skipped", kind=kind, phase=phase,
                               reason="no notification channel configured")
                return
            repo_short = Path(str(self.run.get("repository") or "")).name \
                or self.run.get("scm_repository") or "run"
            issue_ref = self.run.get("issue_ref") or ""
            phase_label = phase.replace("_", " ").title()
            status_word = extra.get("status") or kind.replace("_", " ")
            title = f"[{repo_short} {issue_ref}] {phase_label} — {status_word}"
            body = f"{summary}\nDashboard: {self.dashboard_url()}"
            notify_script = self.factory_root / "scripts" / "notify.py"
            timeout = env_int("FACTORY_NOTIFY_TIMEOUT_SECONDS", 60)
            try:
                proc = subprocess.run(
                    [sys.executable, str(notify_script),
                     "--title", title, "--text", body],
                    capture_output=True, text=True, timeout=timeout,
                )
                if proc.returncode != 0:
                    raise CoordinatorError(
                        (proc.stderr or proc.stdout or "notify.py failed").strip()[:300]
                    )
            except (subprocess.TimeoutExpired, OSError, CoordinatorError) as exc:
                self.event("notify_failed", kind=kind, phase=phase, error=str(exc)[:300])
                self.emit(f"Warning: step notification failed ({kind} {phase}): {str(exc)[:200]}")
                return
            sent[key] = now_iso()
            self.save_state()
        except Exception as exc:  # notifications must never break the run
            try:
                self.event("notify_failed", kind=kind, phase=phase, error=str(exc)[:300])
            except Exception:
                pass

    # ---------- Orca CLI ----------
    def orca(self, args, timeout=120, check=True):
        cli = orca_cli()
        cmd = [cli, "orchestration"] + args
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError as exc:
            raise CoordinatorError(f"Orca CLI {cli!r} not found in PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise CoordinatorError(f"{cli} command timed out: {' '.join(args[:2])}") from exc
        raw = proc.stdout.strip()
        data = None
        if raw:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                start = raw.find("{")
                end = raw.rfind("}")
                if start != -1 and end > start:
                    try:
                        data = json.loads(raw[start:end + 1])
                    except json.JSONDecodeError:
                        data = None
        if proc.returncode != 0 and check:
            detail = raw or proc.stderr.strip()
            if isinstance(data, dict):
                err = data.get("error") or {}
                detail = err.get("message") or detail
                code = err.get("code")
            else:
                code = None
            suffix = f" [{code}]" if code else ""
            raise CoordinatorError(
                f"{cli} {' '.join(args[:2])} failed{suffix}: {detail[:600]}"
            )
        return proc.returncode, data, raw, proc.stderr.strip()

    @staticmethod
    def result_obj(data):
        if isinstance(data, dict):
            if isinstance(data.get("result"), dict):
                return data["result"]
            return data
        return {}

    def orca_json(self, args, timeout=120, check=True):
        rc, data, raw, err = self.orca(args, timeout=timeout, check=check)
        return rc, data, self.result_obj(data), raw, err

    def write_receipt(self, name, data_or_raw):
        path = self.run_dir / "receipts" / name
        if isinstance(data_or_raw, (dict, list)):
            atomic_write_json(path, data_or_raw)
        else:
            atomic_write(path, str(data_or_raw) + "\n")
        return path

    # ---------- git helpers ----------
    def git(self, worktree, args, check=True, env=None, timeout=120):
        proc = subprocess.run(
            ["git", "-C", str(worktree)] + args,
            capture_output=True, text=True, timeout=timeout, env=env,
        )
        if proc.returncode != 0 and check:
            raise CoordinatorError(
                f"git {' '.join(args[:3])} failed: {(proc.stderr or proc.stdout).strip()[:600]}"
            )
        return proc

    def ensure_sdd_unchanged(self):
        run = self.run
        if run.get("sdd_mode") == "github_comment" and run.get("po_sdd_sha256"):
            latest = github_sdd.latest_business_sdd_sha256(
                self.run_dir / "inputs" / "issue.json",
                self.run.get("issue_key") or self.run.get("issue_ref"),
            )
            if latest and latest != run.get("po_sdd_sha256"):
                raise CoordinatorError(
                    "The PO's business-SDD comment changed since the run started; "
                    "start a new run after reconciling the SDD."
                )
        if run.get("sdd_sha256") is None:
            return
        source = run.get("sdd_source")
        if not source or not os.path.isfile(source):
            return
        current = sha256_file(source)
        if current != run.get("sdd_sha256"):
            reopen_hint = ""
            if run.get("sdd_mode") in PO_SDD_MODES:
                reopen_hint = " Use factory-resume --reopen-sdd to amend and re-approve the SDD."
            raise CoordinatorError(
                "The SDD source changed since the run started; frozen snapshot is no longer valid. "
                f"Start a new run after reconciling the SDD.{reopen_hint}"
            )

    # ---------- Orca workspaces / worktrees ----------
    def orca_top(self, args, timeout=120, check=True):
        cli = orca_cli()
        try:
            proc = subprocess.run([cli] + args, capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError as exc:
            raise CoordinatorError(f"Orca CLI {cli!r} not found in PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise CoordinatorError(f"{cli} {' '.join(args[:2])} timed out") from exc
        data = None
        raw = proc.stdout.strip()
        if raw:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                start, end = raw.find("{"), raw.rfind("}")
                if start != -1 and end > start:
                    try:
                        data = json.loads(raw[start:end + 1])
                    except json.JSONDecodeError:
                        data = None
        if proc.returncode != 0 and check:
            detail = raw or proc.stderr.strip()
            if isinstance(data, dict):
                err = data.get("error") or {}
                detail = err.get("message") or detail
            raise CoordinatorError(f"{cli} {' '.join(args[:2])} failed: {detail[:600]}")
        return proc.returncode, data, raw, proc.stderr.strip()

    def ensure_orca_workspace(self, path):
        path = str(Path(path).resolve())
        rc, data, raw, _ = self.orca_top(["worktree", "ps", "--json"], check=False)
        worktrees = []
        if rc == 0 and isinstance(data, dict):
            worktrees = self.result_obj(data).get("worktrees") or []
        if any(str(Path(w.get("path", "")).resolve()) == path for w in worktrees if w.get("path")):
            return
        self.event("orca_repo_add", path=path)
        rc, add_data, add_raw, add_err = self.orca_top(
            ["repo", "add", "--path", path, "--kind", "git", "--json"], check=False
        )
        if rc != 0:
            # Maybe it became registered concurrently; check once more before failing.
            rc2, data2, _, _ = self.orca_top(["worktree", "ps", "--json"], check=False)
            wts = self.result_obj(data2).get("worktrees") if rc2 == 0 and isinstance(data2, dict) else []
            if any(str(Path(w.get("path", ""))).resolve() == path for w in (wts or []) if w.get("path")):
                return
            detail = add_raw or add_err
            raise CoordinatorError(
                f"Target repository is not an Orca workspace and could not be added: {detail[:500]}"
            )

    def _implementation_identifiers(self):
        issue_key = self.run.get("issue_key", "issue")
        run_id = self.run.get("run_id", "run")
        safe_issue = re.sub(r"[^a-z0-9]+", "-", issue_key.lower()).strip("-") or "issue"
        safe_run = re.sub(r"[^a-z0-9]+", "", run_id.lower())[-8:] or "run"
        name = f"factory-{safe_issue}-{safe_run}"[:80]
        branch = f"factory/{safe_issue}-{safe_run}"
        return name, branch

    def ensure_implementation_worktree(self):
        impl = self.state.setdefault("implementation", {})
        if impl.get("worktree") and Path(impl["worktree"]).is_dir():
            return impl
        name, branch = self._implementation_identifiers()
        rc, data, raw, _ = self.orca_top(["worktree", "ps", "--json"], check=False)
        worktrees = []
        if rc == 0 and isinstance(data, dict):
            worktrees = self.result_obj(data).get("worktrees") or []
        for wt in worktrees:
            wt_path = wt.get("path") or (wt.get("git") or {}).get("path")
            wt_branch = str(wt.get("branch") or (wt.get("git") or {}).get("branch") or "").replace("refs/heads/", "")
            if not wt_path or not Path(wt_path).is_dir():
                continue
            if wt.get("displayName") == name or Path(wt_path).name == name or (
                wt_branch in (branch, impl.get("branch")) and wt_path != self.run.get("repository")
            ):
                impl.update({
                    "worktree": wt_path,
                    "branch": wt_branch or impl.get("branch") or branch,
                    "worktree_name": name,
                    "worktree_id": wt.get("worktreeId") or wt.get("id"),
                })
                if not impl.get("base_commit"):
                    impl["base_commit"] = self.git(wt_path, ["rev-parse", "HEAD"]).stdout.strip()
                self.save_state()
                return impl
        self.ensure_orca_workspace(self.run["repository"])
        self.event("worktree_create", name=name, branch=branch)
        rc, create_data, create_raw, _ = self.orca_top([
            "worktree", "create",
            "--repo", f"path:{self.run['repository']}",
            "--name", name,
            "--branch", branch,
            "--base-branch", self.run.get("base_branch") or "main",
            "--setup", "skip",
            "--no-parent",
            "--json",
        ], check=False)
        if rc != 0:
            raise CoordinatorError(
                f"Could not create implementation worktree: {(create_raw or '')[:600]}"
            )
        wt = self.result_obj(create_data).get("worktree") or {}
        wt_path = wt.get("path") or (wt.get("git") or {}).get("path")
        if not wt_path or not Path(wt_path).is_dir():
            raise CoordinatorError("Orca worktree create did not return an existing worktree path")
        actual_branch = str(wt.get("branch") or (wt.get("git") or {}).get("branch") or branch)
        actual_branch = actual_branch.replace("refs/heads/", "")
        base_commit = self.git(wt_path, ["rev-parse", "HEAD"]).stdout.strip()
        impl.update({
            "worktree": wt_path,
            "branch": actual_branch or branch,
            "worktree_name": name,
            "worktree_id": wt.get("id") or wt.get("worktreeId"),
            "base_commit": base_commit,
            "created_at": now_iso(),
        })
        self.save_state()
        self.emit(f"implementation worktree ready: {wt_path} (branch {impl['branch']})")
        return impl

    # ---------- gates / human interaction ----------
    def create_human_gate(self, phase, task_id, kind, question, options=None, extra=None):
        args = ["gate-create", "--task", task_id or "", "--question", question]
        if options is not None:
            args += ["--options", json.dumps(options)]
        args += ["--json"]
        gate_id = None
        receipt = None
        error = None
        try:
            rc, data, result, raw, err = self.orca_json(args)
            receipt = data if data is not None else raw
            gate_id = (
                result.get("gateId") or result.get("id")
                or (result.get("gate") or {}).get("id")
                or (result.get("gate") or {}).get("gateId")
            )
        except CoordinatorError as exc:
            # Persist a local gate so the operator can still resume with CLI flags.
            error = str(exc)
            self.event("gate_create_failed", phase=phase, error=error[:300])
        gate = {
            "id": gate_id,
            "phase": phase,
            "kind": kind,
            "question": question,
            "options": options or [],
            "created_at": now_iso(),
            "resolved_at": None,
            "resolution": None,
            "task_id": task_id,
            "gate_create_error": error,
        }
        if extra:
            gate.update(extra)
        self.state["pending_gate"] = gate
        self.state["phases"][phase]["status"] = "WAITING_FOR_HUMAN"
        self.state["status"] = "WAITING_FOR_HUMAN"
        self.save_state()
        self.write_receipt(f"gate-create-{phase}-{kind}.json", receipt or {"error": error})
        self.event("human_gate", phase=phase, kind=kind, gate_id=gate_id)
        base_cmd = self.resume_base_command()
        if kind == "approval":
            resume_hint = (
                f"Approve:  {base_cmd} --approve\n"
                f"Reject:   {base_cmd} --reject --answer \"reason\""
            )
        else:
            resume_hint = (
                f"Answer:   {base_cmd} --answer \"...\"   (or --answer-file PATH)"
            )
        question_text = (question or "The run is waiting for a human decision.").strip()
        if len(question_text) > 600:
            question_text = question_text[:600] + "…"
        self.notify_status(
            "waiting_for_human", phase,
            f"{question_text}\n{resume_hint}",
            extra={"key": str(gate_id or gate.get("created_at") or "gate"),
                   "status": "waiting for human"},
        )
        return gate

    def query_orca_gate(self, gate_id):
        if not gate_id:
            return None
        run_id = self.run.get("run_id")
        rc, data, result, raw, _ = self.orca_json(
            ["gate-list", "--run", run_id, "--json"], check=False
        )
        if rc != 0 or not isinstance(data, dict):
            return None
        gates = result.get("gates") or []
        for gate in gates:
            gid = gate.get("id") or gate.get("gateId")
            if gid == gate_id:
                return gate
        return None

    def sdd_drafting_gate_question(self):
        source = self.run.get("sdd_source")
        assets = Path(source).parent / "assets"
        return (
            f"Review and amend {source} (screenshots in {assets}). Confirm or edit every "
            "[AI proposal: confirm] marker and remove it, then approve; or reject with a "
            "reason to request an AI redraft."
        )

    def _validate_sdd_source_for_approval(self):
        source = Path(str(self.run.get("sdd_source") or ""))
        if not source.is_file():
            raise CoordinatorError(f"Cannot approve the SDD: file {source} does not exist.")
        content = source.read_bytes()
        if not content.strip():
            raise CoordinatorError(f"Cannot approve the SDD: file {source} is empty.")
        marker_count = content.count(b"[AI proposal: confirm]")
        if marker_count:
            raise CoordinatorError(
                f"Cannot approve {source}: {marker_count} [AI proposal: confirm] marker(s) remain. "
                "Confirm or remove every marker before approving."
            )
        return content

    def _writeback_approved_sdd(self, digest):
        sdd_mode = self.run.get("sdd_mode")
        if sdd_mode == "jira_attachment" and self.run.get("issue_tracker") == "jira":
            flag = "JIRA_SDD_WRITEBACK"
        elif sdd_mode == "github_comment" and self.run.get("issue_tracker") == "github":
            flag = "GITHUB_SDD_WRITEBACK"
        else:
            return
        if os.environ.get(flag, "true").strip().lower() in ("false", "0", "no"):
            return
        previous = self.state.get("sdd_writeback") or {}
        if previous.get("status") == "succeeded" and previous.get("sha256") == digest:
            return
        try:
            if sdd_mode == "jira_attachment":
                result = jira_sdd.publish_approved_sdd(
                    self.run.get("issue_key") or self.run.get("issue_ref"),
                    self.run_dir / "inputs" / "sdd.md",
                )
            else:
                result = github_sdd.publish_approved_sdd(
                    self.run.get("issue_key") or self.run.get("issue_ref"),
                    self.run.get("scm_repository"),
                    self.run_dir / "inputs" / "sdd.md",
                )
        except Exception as exc:
            record = {"status": "failed", "error": str(exc)[:600], "at": now_iso()}
            self.state["sdd_writeback"] = record
            self.save_state()
            self.event("sdd_writeback_failed", error=record["error"])
            self.emit(f"Warning: {self.run.get('issue_tracker')} SDD writeback failed: {record['error']}")
            return
        record = {
            "status": "succeeded",
            "sha256": digest,
            "attachment_id": result.get("attachment_id"),
            "filename": result.get("filename"),
            "comment_id": result.get("comment_id"),
            "comment_url": result.get("html_url"),
            "at": now_iso(),
        }
        self.state["sdd_writeback"] = record
        self.save_state()
        self.event("sdd_writeback_succeeded", sha256=digest,
                   attachment_id=record["attachment_id"], comment_id=record["comment_id"])
        if sdd_mode == "jira_attachment":
            self.emit(f"Approved SDD attached to Jira as {record['filename']}")
        else:
            self.emit(f"Approved SDD posted to the GitHub issue (comment {record['comment_id']})")

    def resolve_human_gate(self, decision=None, resolution=None, retry_after_block=False):
        pending = self.state.get("pending_gate")
        if not pending:
            return False
        gate_id = pending.get("id")
        orca_gate = self.query_orca_gate(gate_id) if gate_id else None
        orca_status = str((orca_gate or {}).get("status", "")).lower()
        orca_resolution = (orca_gate or {}).get("resolution") or (orca_gate or {}).get("resolvedWith")
        if resolution is None and orca_status in ("resolved", "completed", "approved", "answered") and orca_resolution:
            resolution = str(orca_resolution)
        if resolution is None:
            if decision == "approve":
                resolution = "approve"
            elif decision == "reject":
                resolution = "reject"
        if resolution is None:
            raise CoordinatorError(
                "A human gate is pending. Provide --approve, --reject, or --answer/--answer-file, "
                "or resolve the gate in Orca and run factory-resume again."
            )

        kind = pending.get("kind")
        phase = pending.get("phase")
        approved_sdd_content = None
        if kind == "approval" and phase == "sdd_drafting":
            effective_decision = decision
            if effective_decision is None:
                text_lower = resolution.strip().lower()
                if text_lower in ("approve", "approved", "yes", "ok", "lgtm", "accept", "accepted") or \
                        text_lower.startswith(("approve", "yes")):
                    effective_decision = "approve"
                elif text_lower in ("reject", "rejected", "no", "deny", "denied") or \
                        text_lower.startswith(("reject", "no", "deny")):
                    effective_decision = "reject"
            if effective_decision == "approve":
                approved_sdd_content = self._validate_sdd_source_for_approval()

        if gate_id and not (orca_status in ("resolved", "completed", "approved", "answered") and orca_resolution):
            try:
                rc, data, result, raw, err = self.orca_json([
                    "gate-resolve", "--id", gate_id, "--resolution", resolution, "--json"
                ])
                self.write_receipt("gate-resolve.json", data if data is not None else raw)
            except CoordinatorError as exc:
                # Re-check whether the gate was resolved in the meantime.
                again = self.query_orca_gate(gate_id)
                status2 = str((again or {}).get("status", "")).lower()
                if status2 not in ("resolved", "completed", "approved", "answered"):
                    raise CoordinatorError(f"Could not resolve Orca gate {gate_id}: {exc}") from exc

        kind = pending.get("kind")
        phase = pending.get("phase")
        resolved_at = now_iso()
        resolved_text = resolution
        if kind == "approval":
            text_lower = resolution.strip().lower()
            if decision is None:
                if text_lower in ("approve", "approved", "yes", "ok", "lgtm", "accept", "accepted") or \
                        text_lower.startswith(("approve", "yes")):
                    decision = "approve"
                elif text_lower in ("reject", "rejected", "no", "deny", "denied") or \
                        text_lower.startswith(("reject", "no", "deny")):
                    decision = "reject"
                else:
                    raise CoordinatorError(
                        "Approval gate needs a clear resolution: use --approve or --reject."
                    )
            pending["resolution"] = decision
            pending["resolved_at"] = resolved_at
            pending["resolution_text"] = resolved_text
            self.notify_status(
                "gate_resolved", phase,
                f"Gate resolved: {decision}.",
                extra={"key": str(gate_id or resolved_at), "status": f"gate {decision}d"},
            )
            decision_record = {
                "phase": phase,
                "kind": kind,
                "gate_id": gate_id,
                "decision": decision,
                "resolution": resolved_text,
                "decided_at": resolved_at,
            }
            self.state["human_decisions"].append(decision_record)
            if phase == "sdd_drafting":
                phase_state = self.state["phases"].setdefault(
                    phase, {"attempts": [], "human_answers": [], "failures": 0}
                )
                if decision != "approve":
                    phase_state["status"] = "pending"
                    phase_state["failures"] = 0
                    phase_state["active_attempt"] = None
                    phase_state["pending_feedback"] = resolved_text
                    self.state["pending_gate"] = None
                    self.state["current_phase"] = "sdd_drafting"
                    self.state["status"] = "IN_PROGRESS"
                    self.save_state()
                    self.event("sdd_draft_rejected", feedback=resolved_text[:500])
                    self.emit("SDD draft rejected; requesting an AI redraft")
                    return True

                content = approved_sdd_content
                if content is None:
                    content = self._validate_sdd_source_for_approval()
                snapshot = self.run_dir / "inputs" / "sdd.md"
                atomic_write_bytes(snapshot, content)
                source_assets = Path(self.run["sdd_source"]).parent / "assets"
                input_assets = self.run_dir / "inputs" / "assets"
                if input_assets.exists():
                    shutil.rmtree(input_assets)
                if source_assets.is_dir():
                    shutil.copytree(source_assets, input_assets)
                digest = sha256_bytes(content)
                run = read_json(self.run_dir / "run.json")
                run["sdd_sha256"] = digest
                run["sdd_approved_at"] = resolved_at
                atomic_write_json(self.run_dir / "run.json", run)
                self.run = run
                phase_state["status"] = "APPROVED"
                phase_state["pending_feedback"] = None
                self.state["pending_gate"] = None
                self.state["status"] = "IN_PROGRESS"
                self.state["current_phase"] = "spec_validation"
                self.save_state()
                self.event("sdd_approved", sha256=digest)
                self.emit(f"SDD approved (sha256 {digest[:12]}); moving to spec_validation")
                self._writeback_approved_sdd(digest)
                return True
            if phase == "planning":
                if decision != "approve":
                    pending["resolved_at"] = resolved_at
                    self.state["pending_gate"] = None
                    self.state["status"] = "BLOCKED"
                    self.state["last_error"] = { "phase": phase, "reason": "Planning was rejected by human" }
                    self.state["phases"][phase]["status"] = "BLOCKED"
                    self.save_state()
                    return True
                candidate = self.state.get("plan_candidate") or pending.get("plan_candidate") or {}
                src_plan = Path(candidate.get("plan_json_path", ""))
                src_md = Path(candidate.get("technical_plan_path", ""))
                if not src_plan.is_file() or not src_md.is_file():
                    raise CoordinatorError("Approved plan candidate files are missing")
                combined = src_plan.read_bytes() + b"\n---\n" + src_md.read_bytes()
                plan_hash = sha256_bytes(combined)
                if candidate.get("plan_hash") and plan_hash != candidate["plan_hash"]:
                    raise CoordinatorError("Plan changed between planning and human approval")
                approved_dir = self.run_dir / "approved"
                approved_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_plan, approved_dir / "plan.json")
                shutil.copy2(src_md, approved_dir / "technical-plan.md")
                atomic_write_json(approved_dir / "approval.json", {
                    "plan_hash": plan_hash,
                    "approved_at": resolved_at,
                    "gate_id": gate_id,
                    "resolution": resolved_text,
                    "human_decision": decision_record,
                })
                self.state["approved_plan"] = {
                    "plan_json": str(approved_dir / "plan.json"),
                    "technical_plan": str(approved_dir / "technical-plan.md"),
                    "plan_hash": plan_hash,
                    "approved_at": resolved_at,
                }
                self.state["phases"]["planning"]["status"] = "APPROVED"
                self.state["phases"]["planning"]["plan_hash"] = plan_hash
                self.state["pending_gate"] = None
                self.state["status"] = "IN_PROGRESS"
                self.state["current_phase"] = "implementation"
                self.save_state()
                self.emit(f"plan approved (sha256 {plan_hash[:12]}); moving to implementation")
                return True
            if phase == "mr_creation":
                if decision != "approve":
                    pending["resolved_at"] = resolved_at
                    self.state["pending_gate"] = None
                    self.state["status"] = "BLOCKED"
                    self.state["last_error"] = {"phase": phase, "reason": "MR/PR publication rejected by human"}
                    self.state["phases"][phase]["status"] = "BLOCKED"
                    self.save_state()
                    return True
                self.state["phases"][phase]["approval"] = {
                    "approved_at": resolved_at,
                    "gate_id": gate_id,
                    "resolution": resolved_text,
                    "decision": decision_record,
                }
                self.state["phases"][phase]["status"] = "approved"
                self.state["pending_gate"] = None
                self.state["status"] = "IN_PROGRESS"
                self.save_state()
                self.emit("MR/PR publication approved; publishing")
                return True
            # Unknown approval phase: just clear gate and requeue phase.
            self.state["phases"][phase]["status"] = "pending"
            self.state["pending_gate"] = None
            self.state["status"] = "IN_PROGRESS"
            self.save_state()
            return True

        # questions gate
        pending["resolution"] = resolved_text
        pending["resolved_at"] = resolved_at
        self.notify_status(
            "gate_resolved", phase,
            f"Gate answered: {resolved_text[:200]}",
            extra={"key": str(gate_id or resolved_at), "status": "gate answered"},
        )
        ps = self.state["phases"][phase]
        ps.setdefault("human_answers", []).append({
            "gate_id": gate_id,
            "question": pending.get("question"),
            "answer": resolved_text,
            "answered_at": resolved_at,
        })
        ps["status"] = "pending"
        ps["failures"] = 0
        self.state["human_decisions"].append({
            "phase": phase,
            "kind": "questions",
            "gate_id": gate_id,
            "resolution": resolved_text,
            "decided_at": resolved_at,
        })
        self.state["pending_gate"] = None
        self.state["status"] = "IN_PROGRESS"
        self.save_state()
        self.emit(f"human answer recorded for {phase}; re-running phase")
        return True

    # ---------- phase output helpers ----------
    def reopen_sdd(self):
        current_phase = self.state.get("current_phase")
        if self.run.get("sdd_mode") not in PO_SDD_MODES:
            raise CoordinatorError("--reopen-sdd is only available for PO-SDD runs (Jira attachment or GitHub comment).")
        if current_phase not in {"spec_validation", "feasibility", "planning"}:
            raise CoordinatorError(
                f"--reopen-sdd is not allowed while the current phase is {current_phase!r}."
            )
        phases = self.state.get("phases") or {}
        implementation = phases.get("implementation") or {}
        if implementation.get("attempts"):
            raise CoordinatorError("--reopen-sdd is not allowed after implementation has started.")

        pending = self.state.get("pending_gate") or {}
        gate_id = pending.get("id")
        if gate_id:
            try:
                rc, data, result, raw, err = self.orca_json([
                    "gate-resolve", "--id", gate_id,
                    "--resolution", "reopened for SDD amendment", "--json",
                ], check=False)
                if rc == 0:
                    self.write_receipt("gate-resolve-reopen-sdd.json", data if data is not None else raw)
            except Exception:
                pass

        reopened_at = now_iso()
        self.state.setdefault("human_decisions", []).append({
            "phase": current_phase,
            "kind": "reopen_sdd",
            "gate_id": gate_id,
            "decision": "reopen",
            "resolution": "reopened for SDD amendment",
            "decided_at": reopened_at,
        })
        self.state["pending_gate"] = None
        for phase in ("spec_validation", "feasibility", "planning"):
            phase_state = self.state.setdefault("phases", {}).setdefault(phase, {})
            phase_state["status"] = "pending"
            phase_state["failures"] = 0
            phase_state["active_attempt"] = None
            phase_state["human_answers"] = []
            phase_state["last_feedback"] = None
            phase_state["pending_feedback"] = None
        self.state.pop("plan_candidate", None)

        run = read_json(self.run_dir / "run.json")
        run["sdd_sha256"] = None
        run["sdd_approved_at"] = None
        atomic_write_json(self.run_dir / "run.json", run)
        self.run = run
        self.state["current_phase"] = "sdd_drafting"
        self.state["status"] = "IN_PROGRESS"
        draft_state = self.state.setdefault("phases", {}).setdefault(
            "sdd_drafting",
            {"attempts": [], "failures": 0, "human_answers": [], "active_attempt": None},
        )
        draft_state["status"] = "pending"
        draft_state["failures"] = 0
        draft_state["active_attempt"] = None
        draft_state["pending_feedback"] = None
        self.save_state()

        latest_attempts = draft_state.get("attempts") or []
        task_id = next(
            (item.get("task_id") for item in reversed(latest_attempts) if item.get("task_id")),
            None,
        )
        self.create_human_gate(
            phase="sdd_drafting",
            task_id=task_id,
            kind="approval",
            question=self.sdd_drafting_gate_question(),
            options=["approve", "reject"],
        )
        draft_state["status"] = "WAITING_APPROVAL"
        self.save_state()
        self.emit("SDD reopened for amendment")
        self.print_waiting_instructions()

    def phase_out_dir(self, phase):
        path = self.run_dir / "outputs" / phase
        path.mkdir(parents=True, exist_ok=True)
        return path

    def clean_phase_out_dir(self, phase):
        out = self.run_dir / "outputs" / phase
        if out.exists():
            shutil.rmtree(out)
        out.mkdir(parents=True, exist_ok=True)
        return out

    def archive_phase_outputs(self, phase, attempt_no):
        src = self.run_dir / "outputs" / phase
        if not src.is_dir():
            return None
        dst = self.run_dir / "outputs" / "history" / phase / f"attempt-{attempt_no}"
        if dst.exists():
            shutil.rmtree(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dst)
        return str(dst)

    def finish_attempt(self, phase, attempt, status, extra=None):
        attempt["status"] = status
        attempt["finished_at"] = now_iso()
        if extra:
            attempt.update(extra)
        ps = self.state["phases"][phase]
        ps["active_attempt"] = None
        ps["latest_output_dir"] = str(self.run_dir / "outputs" / phase)
        ps["latest_archived_output_dir"] = self.archive_phase_outputs(phase, attempt["attempt"])
        return attempt

    def record_attempt_failure(self, phase, attempt, error, stop_if_codes=None):
        ps = self.state["phases"][phase]
        self.finish_attempt(phase, attempt, attempt.get("status") if attempt.get("status", "").startswith("failed") else "failed", {
            "validation_error": error,
        })
        ps["failures"] = int(ps.get("failures") or 0) + 1
        ps["last_feedback"] = error
        ps["status"] = "RETRYING" if ps["failures"] < self.max_attempts else "FAILED"
        self.state["last_error"] = {"phase": phase, "reason": error, "at": now_iso()}
        self.save_state()
        self.event("attempt_failed", phase=phase, attempt=attempt["attempt"],
                   failures=ps["failures"], error=error[:500])
        self.emit(f"{phase} attempt {attempt['attempt']} failed: {error[:300]}")
        self.notify_status(
            "attempt_failed", phase,
            f"Attempt {attempt['attempt']} of {self.max_attempts} failed: {error[:200]}",
            extra={"key": f"attempt-{attempt['attempt']}", "status": "attempt failed"},
        )

    def sleep_before_retry(self, failures):
        if failures <= 0:
            return
        idx = min(failures - 1, len(self.backoff) - 1)
        delay = self.backoff[idx] if idx >= 0 else 0
        if delay > 0:
            self.emit(f"retrying after {delay:g}s backoff")
            time.sleep(delay)

    def get_task(self, task_id):
        run_id = self.run.get("run_id")
        try:
            rc, data, result, raw, _ = self.orca_json(
                ["task-list", "--run", run_id, "--full", "--json"], check=False
            )
        except CoordinatorError:
            return None
        if rc != 0 or not isinstance(data, dict):
            return None
        for task in result.get("tasks") or []:
            if task.get("id") == task_id:
                return task
        return None

    def find_task_by_title(self, title):
        run_id = self.run.get("run_id")
        try:
            rc, data, result, raw, _ = self.orca_json(
                ["task-list", "--run", run_id, "--full", "--json"], check=False
            )
        except CoordinatorError:
            return None
        if rc != 0 or not isinstance(data, dict):
            return None
        matches = [
            t for t in (result.get("tasks") or [])
            if (t.get("task_title") or t.get("display_name") or t.get("title")) == title
        ]
        if not matches:
            return None
        matches.sort(key=lambda t: str(t.get("created_at") or ""))
        return matches[-1]

    def find_dispatch_for_task(self, task_id):
        try:
            rc, data, result, raw, _ = self.orca_json(
                ["dispatch-show", "--task", task_id, "--json"], check=False
            )
            if rc == 0 and isinstance(data, dict):
                dispatch = result.get("dispatch") if isinstance(result.get("dispatch"), dict) else result
                did = (
                    dispatch.get("dispatchId") or dispatch.get("id")
                    or result.get("dispatchId")
                )
                if did:
                    return did
        except CoordinatorError:
            pass
        run_id = self.run.get("run_id")
        try:
            rc, data, result, raw, _ = self.orca_json(
                ["worker-list", "--run", run_id, "--json"], check=False
            )
        except CoordinatorError:
            return None
        if rc != 0 or not isinstance(data, dict):
            return None
        workers = result.get("workers") or result.get("dispatches") or []
        matches = [w for w in workers if w.get("taskId") == task_id or w.get("task_id") == task_id]
        if matches:
            matches.sort(key=lambda w: str(w.get("startedAt") or w.get("createdAt") or ""))
            w = matches[-1]
            return w.get("dispatchId") or w.get("id")
        return None

    def launch_worker(self, task_id, model, worktree_path):
        start_timeout = env_int("FACTORY_WORKER_START_TIMEOUT_SECONDS", 120)
        run_id = self.run.get("run_id")
        agent = os.environ.get("FACTORY_AGENT_CLI", "").strip() or parse_models(self.factory_root)[1]
        args = [
            "worker-start", "--task", task_id, "--run", run_id,
            "--agent", agent,
        ]
        if model and agent_supports_model(agent):
            args += ["--model", model]
        if worktree_path:
            args += ["--worktree", f"path:{worktree_path}"]
        args += ["--timeout-ms", str(start_timeout * 1000), "--json"]
        rc, data, result, raw, err = self.orca_json(
            args, timeout=start_timeout + 30, check=False
        )
        dispatch_id = (
            result.get("dispatchId")
            or (result.get("dispatch") or {}).get("dispatchId")
            or (result.get("worker") or {}).get("id")
            or result.get("id")
        )
        error_code = None
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            error_code = data["error"].get("code")
        return {
            "rc": rc, "data": data, "raw": raw, "stderr": err,
            "dispatch_id": dispatch_id, "error_code": error_code,
        }

    @staticmethod
    def worker_turn_ended(show):
        """True when the worker's turn ended (Orca reports the agent done/idle)
        even though it never settled its task — e.g. a terminal worker whose
        shell commands are denied and cannot send worker_done. The activity
        field lives at result.projection.stage.activity in `worker-show --full`
        (seen values: "done", "unknown"; "idle" accepted too)."""
        if not isinstance(show, dict):
            return False
        activity = (show.get("projection") or {}).get("stage", {}).get("activity")
        if activity is None:
            activity = (show.get("stage") or {}).get("activity", show.get("activity"))
        if activity is None:
            stack = [show]
            while stack and activity is None:
                obj = stack.pop()
                if isinstance(obj, dict):
                    for key, value in obj.items():
                        if key == "activity" and isinstance(value, str):
                            activity = value
                        elif isinstance(value, (dict, list)):
                            stack.append(value)
                elif isinstance(obj, list):
                    stack.extend(obj)
        return str(activity or "").strip().lower() in ("done", "idle")

    def primary_output_ready(self, phase, out_dir):
        """(ready, filename): the phase's primary output JSON exists, parses,
        and carries a status field. Full validation stays with the validator."""
        name = PHASE_PRIMARY_OUTPUT.get(phase)
        if not name:
            return False, None
        path = Path(out_dir) / name
        if not path.is_file():
            return False, name
        try:
            data = read_json(path)
        except (OSError, json.JSONDecodeError):
            return False, name
        if not isinstance(data, dict) or "status" not in data:
            return False, name
        return True, name

    def stop_worker_best_effort(self, dispatch_id, phase, attempt_no):
        try:
            rc, data, _res, raw, _err = self.orca_json(
                ["worker-stop", "--dispatch", dispatch_id, "--json"], check=False
            )
            receipt = data if data is not None else raw
            stopped = rc == 0
        except CoordinatorError as exc:
            receipt = {"error": str(exc)}
            stopped = False
        self.write_receipt(f"worker-stop-{phase}-{attempt_no}.json", receipt)
        return stopped

    def poll_worker(self, dispatch_id, task_id, phase, attempt):
        timeout_seconds = env_int("FACTORY_PHASE_TIMEOUT_SECONDS", 0)
        if not timeout_seconds:
            timeout_seconds = PHASE_TIMEOUT_MINUTES.get(phase, 45) * 60
        accept_outputs = env_int("FACTORY_ACCEPT_OUTPUTS_WITHOUT_DONE", 1) != 0
        idle_grace = env_float("FACTORY_WORKER_IDLE_GRACE_SECONDS", 30.0)
        idle_fail = env_float("FACTORY_WORKER_IDLE_FAIL_SECONDS", 600.0)
        deadline = time.monotonic() + timeout_seconds
        last_show = {}
        last_task = None
        idle_since = None
        while True:
            rc, data, show, raw, err = self.orca_json(
                ["worker-show", "--dispatch", dispatch_id, "--json"], check=False
            )
            if rc == 0 and isinstance(data, dict):
                last_show = show
            worker_state = str(last_show.get("state", "")).lower()
            task = self.get_task(task_id)
            if task:
                last_task = task
            task_status = str((last_task or {}).get("status", "")).lower()
            if accept_outputs and \
                    worker_state not in TERMINAL_WORKER_STATES and \
                    task_status not in ("completed", "failed"):
                rcf, dataf, show_full, _, _ = self.orca_json(
                    ["worker-show", "--dispatch", dispatch_id, "--json", "--full"],
                    check=False,
                )
                if not (rcf == 0 and isinstance(dataf, dict)) or \
                        not self.worker_turn_ended(show_full):
                    idle_since = None  # worker active again: reset the timer
                else:
                    if idle_since is None:
                        idle_since = time.monotonic()
                    idle = time.monotonic() - idle_since
                    out_dir = attempt.get("output_dir") or \
                        str(self.run_dir / "outputs" / phase)
                    if idle >= idle_grace:
                        ready, name = self.primary_output_ready(phase, out_dir)
                        if ready:
                            stopped = self.stop_worker_best_effort(
                                dispatch_id, phase, attempt["attempt"])
                            self.event(
                                "worker_completed_by_outputs",
                                phase=phase, attempt=attempt["attempt"],
                                dispatch=dispatch_id,
                                idle_seconds=round(idle, 1),
                                worker_stop="ok" if stopped else "failed",
                            )
                            self.emit(
                                f"{phase} attempt {attempt['attempt']}: worker's turn ended "
                                f"without worker_done but {name} is valid — "
                                "proceeding to output validation"
                            )
                            return {
                                "outcome": "succeeded",
                                "worker_state": worker_state or "unknown",
                                "task_status": task_status or "unknown",
                                "task": last_task or {},
                                "show": last_show,
                                "result": None,
                                "message": "",
                            }
                        if idle >= idle_fail:
                            self.stop_worker_best_effort(
                                dispatch_id, phase, attempt["attempt"])
                            return {
                                "outcome": "failed",
                                "worker_state": worker_state or "unknown",
                                "task_status": task_status or "unknown",
                                "task": last_task or {},
                                "show": last_show,
                                "message": "Worker finished its turn without "
                                           f"writing valid outputs ({name})",
                            }
            if worker_state in TERMINAL_WORKER_STATES or task_status in ("completed", "failed"):
                # Give Orca a brief moment to settle both records consistently.
                if worker_state not in TERMINAL_WORKER_STATES or task_status not in ("completed", "failed"):
                    for _ in range(3):
                        time.sleep(min(max(self.poll_interval, 0.05), 0.5))
                        rc2, data2, show2, _, _ = self.orca_json(
                            ["worker-show", "--dispatch", dispatch_id, "--json"], check=False
                        )
                        if rc2 == 0 and isinstance(data2, dict):
                            last_show = show2
                            worker_state = str(last_show.get("state", "")).lower()
                        task2 = self.get_task(task_id)
                        if task2:
                            last_task = task2
                            task_status = str(last_task.get("status", "")).lower()
                        if worker_state in TERMINAL_WORKER_STATES and task_status in ("completed", "failed"):
                            break
                break
            if time.monotonic() >= deadline:
                stop_receipt = None
                stop_unknown = False
                try:
                    rc_s, data_s, result_s, raw_s, err_s = self.orca_json(
                        ["worker-stop", "--dispatch", dispatch_id, "--json"], check=False
                    )
                    stop_receipt = data_s if data_s is not None else raw_s
                    blob = json.dumps(data_s or {}) + " " + (err_s or "")
                    if rc_s != 0 or "stop_unknown" in blob:
                        stop_unknown = True
                except CoordinatorError as exc:
                    stop_unknown = True
                    stop_receipt = {"error": str(exc)}
                self.write_receipt(f"worker-stop-{phase}-{attempt['attempt']}.json", stop_receipt)
                return {
                    "outcome": "timeout_unknown" if stop_unknown else "timeout",
                    "worker_state": worker_state,
                    "task": last_task,
                    "show": last_show,
                    "message": f"Worker timed out after {timeout_seconds}s"
                               + (" and stop outcome is uncertain; inspect worker-show" if stop_unknown else " and was stopped"),
                }
            time.sleep(self.poll_interval)

        task = last_task or {}
        task_result = task.get("result")
        parsed_result = None
        if isinstance(task_result, str) and task_result.strip():
            try:
                parsed_result = json.loads(task_result)
            except json.JSONDecodeError:
                parsed_result = {"raw": task_result}
        worker_state = str(last_show.get("state", "")).lower()
        task_status = str(task.get("status", "")).lower()
        failure_states = {"failed", "cancelled", "canceled", "stopped", "abandoned", "timed_out", "timeout", "lost"}
        succeeded = (worker_state == "succeeded" or task_status == "completed") and \
            worker_state not in failure_states and task_status != "failed"
        latest = self.orca_json(["worker-show", "--dispatch", dispatch_id, "--json"], check=False)
        if latest[0] == 0 and isinstance(latest[1], dict):
            last_show = latest[2]
            worker_state = str(last_show.get("state", "")).lower()
        return {
            "outcome": "succeeded" if succeeded else "failed",
            "worker_state": worker_state or "unknown",
            "task_status": task_status or "unknown",
            "task": task,
            "show": last_show,
            "result": parsed_result,
            "message": str((parsed_result or {}).get("body") or (parsed_result or {}).get("message") or "")[:1500],
        }

    # ---------- contract validation ----------
    @staticmethod
    def require_file(out_dir, name):
        path = Path(out_dir) / name
        if not path.is_file() or path.stat().st_size == 0:
            raise AttemptValidationError(
                f"Required output file {name} is missing or empty in {out_dir}"
            )
        return path

    @staticmethod
    def load_required_json(out_dir, name):
        path = Path(out_dir) / name
        if not path.is_file():
            raise AttemptValidationError(f"Required JSON output {name} is missing in {out_dir}")
        try:
            data = read_json(path)
        except (OSError, json.JSONDecodeError) as exc:
            raise AttemptValidationError(f"Output {name} is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise AttemptValidationError(f"Output {name} must contain a JSON object")
        return data

    @staticmethod
    def require_common(obj, allowed_statuses, phase, require_evidence=True):
        for key in ("status", "summary", "artifacts", "evidence", "questions"):
            if key not in obj:
                raise AttemptValidationError(f"{phase} output JSON is missing required field '{key}'")
        status = obj.get("status")
        if status not in allowed_statuses:
            raise AttemptValidationError(
                f"{phase} status {status!r} is not one of {sorted(allowed_statuses)}"
            )
        if not isinstance(obj.get("summary"), str) or not obj["summary"].strip():
            raise AttemptValidationError(f"{phase} output requires a non-empty summary")
        for key in ("artifacts", "evidence", "questions"):
            if not isinstance(obj.get(key), list):
                raise AttemptValidationError(f"{phase} field '{key}' must be a list")
        if require_evidence and status not in ("QUESTIONS", "BLOCKED", "FAIL") and not obj["evidence"]:
            raise AttemptValidationError(f"{phase} success output requires non-empty evidence")
        return status

    @staticmethod
    def question_texts(obj, out_dir):
        texts = []
        for item in obj.get("questions") or []:
            if isinstance(item, str) and item.strip():
                texts.append(item.strip())
            elif isinstance(item, dict):
                q = str(item.get("question") or item.get("text") or "").strip()
                if q:
                    texts.append(q)
        qfile = Path(out_dir) / "questions.md"
        extra = ""
        if qfile.is_file():
            extra = qfile.read_text(encoding="utf-8", errors="replace").strip()
            if extra.lower() in ("# questions\n\nnone.", "none", "none.", "") or \
                    re.fullmatch(r"(?is)#*\s*questions\s*none\.?", extra):
                extra = ""
        if extra and not any(extra in t or t in extra for t in texts):
            texts.append(extra)
        return texts

    def build_gate_question(self, phase, parsed, out_dir):
        questions = self.question_texts(parsed, out_dir)
        if not questions:
            raise AttemptValidationError(
                f"{phase} returned QUESTIONS but no questions were found in JSON or questions.md"
            )
        lines = [
            f"The {phase} phase for {self.run.get('issue_ref')} needs a human answer before continuing.",
            "",
        ]
        for idx, text in enumerate(questions, start=1):
            lines.append(f"{idx}. {text}")
        return "\n".join(lines)

    def print_waiting_instructions(self):
        gate = self.state.get("pending_gate") or {}
        issue = self.run.get("issue_ref")
        workdir = self.run.get("repository")
        print("", flush=True)
        print(f"Status: WAITING_FOR_HUMAN ({gate.get('phase')} / {gate.get('kind')})", flush=True)
        if gate.get("id"):
            print(f"Orca gate: {gate['id']}", flush=True)
        if gate.get("gate_create_error"):
            print(f"Note: Orca gate could not be created: {gate['gate_create_error'][:200]}", flush=True)
        print("", flush=True)
        print(gate.get("question") or "", flush=True)
        print("", flush=True)
        base = f"./adapters/orca/bin/factory-resume --workdir {shlex.quote(str(workdir))} --issue {shlex.quote(str(issue))}"
        if self.run.get("issue_tracker") == "github" and str(issue or "").isdigit():
            pass
        if gate.get("kind") == "approval":
            print("Resume with one of:", flush=True)
            print(f"  {base} --approve", flush=True)
            print(f"  {base} --reject --answer \"reason\"", flush=True)
        else:
            print("Resume with your answer:", flush=True)
            print(f"  {base} --answer \"...\"   (or --answer-file PATH)", flush=True)
        print("", flush=True)

    # ---------- generic worker phase ----------
    def run_worker_phase(self, phase, build_prompt, validate_completed, worktree_path,
                         max_total_attempts=None):
        self.ensure_orca_workspace(worktree_path)
        while True:
            ps = self.state["phases"][phase]
            active_no = ps.get("active_attempt")
            attempt = None
            if active_no:
                for item in ps.get("attempts", []):
                    if item.get("attempt") == active_no:
                        attempt = item
                        break
                if attempt and attempt.get("status") not in ("starting", "running"):
                    ps["active_attempt"] = None
                    self.save_state()
                    attempt = None
                elif attempt is None:
                    ps["active_attempt"] = None
                    self.save_state()
            if attempt is None:
                if max_total_attempts is not None and len(ps.get("attempts") or []) >= max_total_attempts:
                    return self.stop_phase(
                        phase, "BLOCKED",
                        f"Maximum attempts ({max_total_attempts}) reached for {phase}"
                    )
                if int(ps.get("failures") or 0) >= self.max_attempts:
                    return self.stop_phase(
                        phase, "FAILED",
                        f"{phase} failed after {self.max_attempts} attempts: {ps.get('last_feedback', '')}"
                    )
                attempt_no = len(ps.get("attempts") or []) + 1
                out_dir = self.clean_phase_out_dir(phase)
                role = PHASE_MODEL_ROLE.get(phase, "coordinator")
                agent, model, model_flag = effective_model_for_role(self.factory_root, role)
                attempt = {
                    "attempt": attempt_no,
                    "kind": "worker",
                    "status": "starting",
                    "phase": phase,
                    "role": role,
                    "agent": agent,
                    "model": model,
                    "model_flag": model_flag,
                    "worktree": worktree_path,
                    "output_dir": str(out_dir),
                    "started_at": now_iso(),
                }
                ps["attempts"].append(attempt)
                ps["active_attempt"] = attempt_no
                ps["status"] = "RUNNING"
                self.state["status"] = "IN_PROGRESS"
                self.save_state()
                if attempt_no > 1:
                    self.notify_status(
                        "phase_started", phase,
                        f"Retrying — attempt {attempt_no} of {self.max_attempts}.",
                        extra={"key": f"attempt-{attempt_no}", "status": "retrying"},
                    )

            attempt_no = attempt["attempt"]
            out_dir = self.run_dir / "outputs" / phase
            out_dir.mkdir(parents=True, exist_ok=True)
            if not attempt.get("task_spec_path") or not Path(attempt["task_spec_path"]).is_file():
                title, spec_text = build_prompt(phase, attempt_no, out_dir, attempt)
                spec_path = self.run_dir / "tasks" / f"{phase}-attempt-{attempt_no}.md"
                atomic_write(spec_path, spec_text)
                attempt["task_title"] = title
                attempt["task_spec_path"] = str(spec_path)
                self.save_state()

            # Ensure Task exists (idempotent discovery by deterministic title).
            if not attempt.get("task_id"):
                existing = self.find_task_by_title(attempt["task_title"])
                if existing:
                    attempt["task_id"] = existing["id"]
                    self.save_state()
                else:
                    self.emit(f"{phase} attempt {attempt_no}: creating Orca task")
                    rc, data, result, raw, err = self.orca_json(
                        [
                            "task-create", "--spec-file", attempt["task_spec_path"],
                            "--task-title", attempt["task_title"],
                            "--run", self.run["run_id"], "--json",
                        ], check=False
                    )
                    self.write_receipt(f"task-create-{phase}-{attempt_no}.json",
                                       data if data is not None else raw)
                    task_id = (
                        result.get("taskId") or (result.get("task") or {}).get("id")
                        or result.get("id")
                    )
                    if rc != 0 or not task_id:
                        # Inspect before considering a fresh create; unknown outcomes must not duplicate.
                        existing = self.find_task_by_title(attempt["task_title"])
                        if existing:
                            task_id = existing["id"]
                        else:
                            error = f"task-create failed: {(raw or err)[:600]}"
                            self.record_attempt_failure(phase, attempt, error)
                            if int(ps.get("failures") or 0) >= self.max_attempts:
                                return self.stop_phase(phase, "FAILED", error)
                            self.sleep_before_retry(ps["failures"])
                            continue
                    attempt["task_id"] = task_id
                    self.save_state()
            task_id = attempt["task_id"]

            # Ensure Dispatch exists (adopt an existing one after restart; never duplicate blindly).
            if not attempt.get("dispatch_id"):
                existing_dispatch = self.find_dispatch_for_task(task_id)
                if existing_dispatch:
                    attempt["dispatch_id"] = existing_dispatch
                    attempt["status"] = "running"
                    self.save_state()
                else:
                    if attempt.get("model_flag", True):
                        worker_label = attempt.get("model")
                    else:
                        worker_label = f"{attempt.get('agent')}, agent's own configured model"
                    self.emit(f"{phase} attempt {attempt_no}: launching worker ({worker_label})")
                    launch = self.launch_worker(task_id, attempt.get("model"), worktree_path)
                    self.write_receipt(
                        f"worker-start-{phase}-{attempt_no}.json",
                        launch["data"] if launch["data"] is not None else (launch["raw"] or launch["stderr"])
                    )
                    dispatch_id = launch["dispatch_id"]
                    if not dispatch_id:
                        dispatch_id = self.find_dispatch_for_task(task_id)
                    if not dispatch_id:
                        error = f"worker-start failed: {(launch['raw'] or launch['stderr'])[:600]}"
                        self.record_attempt_failure(phase, attempt, error)
                        fatal_codes = {"selector_not_found", "invalid_argument", "circuit_broken"}
                        if launch.get("error_code") in fatal_codes or int(ps.get("failures") or 0) >= self.max_attempts:
                            return self.stop_phase(phase, "FAILED", error)
                        self.sleep_before_retry(ps["failures"])
                        continue
                    attempt["dispatch_id"] = dispatch_id
                    attempt["status"] = "running"
                    attempt["launched_at"] = now_iso()
                    self.save_state()
            dispatch_id = attempt["dispatch_id"]

            # Attach to a dispatch that already settled before a restart.
            poll = self.poll_worker(dispatch_id, task_id, phase, attempt)
            attempt["worker_state"] = poll.get("worker_state")
            attempt["task_status"] = poll.get("task_status")
            attempt["worker_message"] = poll.get("message")
            if poll.get("outcome") == "succeeded":
                try:
                    directive = validate_completed(attempt, out_dir)
                except AttemptValidationError as exc:
                    self.finish_attempt(phase, attempt, "failed_validation", {
                        "validation_error": str(exc),
                    })
                    ps["failures"] = int(ps.get("failures") or 0) + 1
                    ps["last_feedback"] = str(exc)
                    ps["status"] = "RETRYING" if ps["failures"] < self.max_attempts else "FAILED"
                    self.state["last_error"] = {"phase": phase, "reason": str(exc), "at": now_iso()}
                    self.save_state()
                    self.event("attempt_validation_failed", phase=phase, attempt=attempt_no,
                               failures=ps["failures"], error=str(exc)[:500])
                    self.emit(f"{phase} attempt {attempt_no} invalid outputs: {str(exc)[:300]}")
                    if ps["failures"] >= self.max_attempts:
                        return self.stop_phase(
                            phase, "FAILED",
                            f"{phase} failed contract validation after {self.max_attempts} attempts: {exc}"
                        )
                    self.sleep_before_retry(ps["failures"])
                    continue
                self.finish_attempt(phase, attempt, "succeeded")
                self.save_state()
                return self.handle_directive(phase, attempt, directive)
            # worker failure or timeout
            if poll.get("outcome") == "timeout_unknown":
                self.finish_attempt(phase, attempt, "failed_timeout_unknown", {
                    "validation_error": poll.get("message"),
                })
                self.state["status"] = "BLOCKED"
                self.state["last_error"] = {"phase": phase, "reason": poll.get("message"), "at": now_iso()}
                self.state["phases"][phase]["status"] = "BLOCKED"
                self.save_state()
                self.emit(f"{phase} timed out; Orca could not confirm worker stop. Inspect worker-show --dispatch {dispatch_id}")
                return {"action": "exit", "code": 1}
            error = poll.get("message") or f"Worker failed (state={poll.get('worker_state')}, task={poll.get('task_status')})"
            self.record_attempt_failure(phase, attempt, f"Worker failed: {error}")
            if int(ps.get("failures") or 0) >= self.max_attempts:
                return self.stop_phase(
                    phase, "FAILED",
                    f"{phase} worker failed after {self.max_attempts} attempts: {error}"
                )
            self.sleep_before_retry(ps["failures"])

    def stop_phase(self, phase, status, reason):
        self.state["status"] = status
        self.state["last_error"] = {"phase": phase, "reason": reason, "at": now_iso()}
        self.state["phases"][phase]["status"] = status
        self.state["phases"][phase]["active_attempt"] = None
        self.save_state()
        self.event("stopped", phase=phase, status=status, reason=reason[:500])
        self.emit(f"{status}: {reason}")
        if status in ("BLOCKED", "FAILED"):
            failures = (self.state.get("phases", {}).get(phase) or {}).get("failures") or 0
            self.notify_status(
                "stopped", phase,
                f"{reason[:300]}\nRetry:   {self.resume_base_command()} --retry",
                extra={"key": f"{status}-{failures}", "status": status.lower()},
            )
        return {"action": "exit", "code": 1}

    def handle_directive(self, phase, attempt, directive):
        action = directive.get("action")
        if action == "advance":
            next_phase = directive.get("next")
            self.state["phases"][phase]["status"] = directive.get("phase_status", "COMPLETED")
            if directive.get("phase_result") is not None:
                self.state["phases"][phase]["result"] = directive["phase_result"]
            if next_phase == "completed":
                self.state["current_phase"] = "completed"
                self.state["status"] = "COMPLETED"
            else:
                self.state["current_phase"] = next_phase
                self.state["status"] = "IN_PROGRESS"
            self.save_state()
            self.event("phase_advanced", phase=phase, next=next_phase)
            self.emit(f"{phase} completed -> {next_phase}")
            self.notify_status(
                "phase_completed", phase,
                f"Phase completed; next: {next_phase}.",
                extra={"status": "completed"},
            )
            return {"action": "continue"}
        if action == "loop":
            next_phase = directive.get("next")
            self.state["phases"][phase]["status"] = directive.get("phase_status", "COMPLETED")
            if directive.get("phase_result") is not None:
                self.state["phases"][phase]["result"] = directive["phase_result"]
            target = self.state["phases"][next_phase]
            target["status"] = "pending"
            target["failures"] = 0
            if directive.get("feedback"):
                target["pending_feedback"] = directive["feedback"]
            self.state["current_phase"] = next_phase
            self.state["status"] = "IN_PROGRESS"
            self.save_state()
            self.event("phase_loop", phase=phase, next=next_phase)
            self.emit(f"{phase} -> re-running {next_phase}")
            feedback = str(directive.get("feedback") or "")[:200]
            detail = f" Looping back to {next_phase}." + (f" {feedback}" if feedback else "")
            loops = len((self.state["phases"].get(next_phase) or {}).get("attempts") or [])
            self.notify_status(
                "loop", phase,
                f"Phase {phase} requires another pass.{detail}",
                extra={"key": f"{next_phase}-{loops}", "status": "looping back"},
            )
            return {"action": "continue"}
        if action == "wait_gate":
            gate = self.create_human_gate(
                phase=phase,
                task_id=attempt.get("task_id"),
                kind=directive.get("kind", "questions"),
                question=directive["question"],
                options=directive.get("options"),
                extra=directive.get("extra"),
            )
            if directive.get("phase_status"):
                self.state["phases"][phase]["status"] = directive["phase_status"]
                self.save_state()
            self.print_waiting_instructions()
            return {"action": "exit", "code": 0}
        if action == "stop":
            return self.stop_phase(phase, directive.get("status", "BLOCKED"), directive.get("reason", "Phase stopped"))
        if action == "exit":
            return {"action": "exit", "code": int(directive.get("code", 0))}
        raise CoordinatorError(f"Unknown directive action: {action}")

    # ---------- prompt construction ----------
    def _role_instructions_path(self, phase):
        names = {
            "sdd_drafting": "sdd-author.md",
            "spec_validation": "spec-validator.md",
            "feasibility": "feasibility-architect.md",
            "planning": "technical-planner.md",
            "implementation": "developer.md",
            "independent_review": "independent-reviewer.md",
        }
        return self.factory_root / "factory-spec" / "agents" / names[phase]

    def _human_answers_text(self, phase):
        answers = self.state["phases"][phase].get("human_answers") or []
        if not answers:
            return "None."
        lines = []
        for idx, item in enumerate(answers, start=1):
            lines.append(f"### Human answer {idx} ({item.get('answered_at')})")
            lines.append(f"Question/context: {item.get('question')}")
            lines.append(f"Answer: {item.get('answer')}")
            lines.append("")
        return "\n".join(lines).strip()

    def _prompt_base(self, phase, attempt_no, out_dir, worktree_path):
        role_names = {
            "sdd_drafting": "sdd_author",
            "spec_validation": "spec_validator",
            "feasibility": "architect",
            "planning": "architect",
            "implementation": "developer",
            "independent_review": "independent_reviewer",
        }
        lines = [
            f"Role: {role_names[phase]}",
            f"Phase: {phase}",
            f"Attempt: {attempt_no}",
            f"Issue: {self.run.get('issue_ref')} ({self.run.get('issue_tracker')})",
            f"Issue URL: {self.run.get('issue_url')}",
            f"Objective: {self.run.get('objective')}",
            f"Factory repository: {self.factory_root}",
            f"Target repository: {self.run.get('repository')}",
            f"Working worktree for this phase: {worktree_path}",
            f"Role instructions (read first): {self._role_instructions_path(phase)}",
            f"Frozen issue snapshot: {self.run_dir / 'inputs' / 'issue.md'}",
            f"Frozen issue JSON: {self.run_dir / 'inputs' / 'issue.json'}",
            (
                "Frozen SDD snapshot: not created until developer approval"
                if phase == "sdd_drafting"
                else f"Frozen SDD snapshot: {self.run_dir / 'inputs' / 'sdd.md'}"
            ),
            f"Output directory: {out_dir}",
            "",
            "Write all required output files into the Output directory above (absolute paths).",
            "Do not modify the frozen issue/SDD snapshots and do not write outputs into the target repository.",
            "Do not call Orca `ask`; if you have blocking questions, write the required outputs with status QUESTIONS and questions.md, then finish.",
            "When finished, report completion exactly as your Orca worker preamble says: if it gives an "
            "`orca orchestration send ... --type worker_done` command, run it once with a short summary "
            "(the coordinator waits for it); if it gives none, end your turn normally.",
            "",
        ]
        assets_dir = self.run_dir / "inputs" / "assets"
        if assets_dir.is_dir():
            lines.append(f"SDD assets (screenshots): {assets_dir}")
            lines.append("")
        answers = self._human_answers_text(phase)
        if answers != "None.":
            lines += ["## Human answers to previous questions", answers, ""]
        last_feedback = self.state["phases"][phase].get("last_feedback")
        pending_feedback = self.state["phases"][phase].get("pending_feedback")
        if last_feedback:
            lines += ["## Fix required from previous invalid attempt", str(last_feedback), ""]
        if pending_feedback:
            lines += ["## Feedback that must be addressed in this attempt", str(pending_feedback), ""]
        return "\n".join(lines)

    def build_prompt(self, phase, attempt_no, out_dir, attempt):
        worktree = attempt.get("worktree") or self.run.get("repository")
        base = self._prompt_base(phase, attempt_no, out_dir, worktree)
        issue_ref = self.run.get("issue_ref")
        title = f"{issue_ref} {phase} attempt {attempt_no}"
        if phase == "sdd_drafting":
            po_sdd = self.run_dir / "inputs" / "po-sdd.md"
            assets_dir = self.run_dir / "inputs" / "assets"
            asset_names = sorted(path.name for path in assets_dir.iterdir() if path.is_file()) \
                if assets_dir.is_dir() else []
            current_sdd = Path(str(self.run.get("sdd_source") or ""))
            if current_sdd.is_file():
                current_sdd_input = (
                    f"Current repository SDD for redraft (preserve developer edits and build on it): "
                    f"{current_sdd}"
                )
            else:
                current_sdd_input = "No current repository SDD exists yet."
            spec = base + f"""
Task: Draft a complete SDD for developer review using the PO's SDD and the repository.

Inputs:
- PO's business SDD: {po_sdd}
- Screenshots directory: {assets_dir}
- Screenshot files: {", ".join(asset_names) if asset_names else "none"}
- SDD template: {self.factory_root / 'factory-spec' / 'sdd' / 'spec-template.md'}
- {current_sdd_input}
- Developer rejection feedback is provided above under "Feedback that must be addressed in this attempt", when present.

Preserve the PO's business content and meaning. Map it into the SDD template, including business context, stable-ID functional requirements, and Given/When/Then acceptance criteria derived from the success criteria. Inspect the repository to propose affected components, data/API changes, non-functional requirements, constraints, error handling and testing requirements. Never invent business rules; put unresolved points in "Open questions".

Every AI-proposed technical statement or section must carry the exact marker text `[AI proposal: confirm]`. Image references in the draft must be relative and use the form `assets/<file>`.

Required files in {out_dir}:
1. `sdd-draft.md` — complete SDD draft.
2. `drafting.json` — JSON object with:
   - `status`: exactly DRAFTED or BLOCKED
   - `summary`: concise result
   - `artifacts`: list of artifact file names
   - `evidence`: concrete repository/input evidence (non-empty when DRAFTED)
   - `questions`: list of question objects
   - `proposed_sections`: list of proposed technical sections
   - `open_questions`: list of unresolved points

Write only to the output directory. Do not edit the repository; the coordinator will place the draft for developer amendment.
"""
        elif phase == "spec_validation":
            spec = base + f"""
Task: Validate the frozen issue snapshot and SDD snapshot. Do not design or implement code.

Required files in {out_dir}:
1. `validation_report.json` — JSON object with:
   - `status`: exactly PASS, QUESTIONS, or FAIL
   - `summary`: concise rationale
   - `artifacts`: list of artifact file names
   - `evidence`: non-empty list of concrete evidence references when PASS
   - `questions`: list of objects {{"id":"Q1","question":"...","blocking":true}} (empty when none)
   - `requirements`: non-empty list of functional requirements (each with id and description) when PASS
   - `acceptance_criteria`: non-empty list of testable acceptance criteria when PASS
2. `questions.md` — human-readable questions, or "# Questions\\n\\nNone." when there are none.

Return QUESTIONS for answerable gaps and FAIL for contradictory or fundamentally incomplete definitions.
"""
        elif phase == "feasibility":
            spec = base + f"""
Task: Assess feasibility of implementing the frozen request in the target repository. Inspect the repository in the working worktree. Do not implement code.

Required files in {out_dir}:
1. `feasibility-report.md` — evidence-based feasibility report (file paths, symbols, commands, risks).
2. `feasibility.json` — JSON object with:
   - `status`: exactly PASS, QUESTIONS, or BLOCKED
   - `summary`: concise conclusion
   - `artifacts`: list of artifact file names
   - `evidence`: non-empty list of concrete evidence when PASS
   - `questions`: list of blocking/non-blocking question objects (empty when none)
   - `repository_scan`: concrete summary of repository scan/observations
   - `affected_components`: list of affected modules/components
   - `risks`: list of risks
   - `blockers`: list of technical blockers (empty if none)
"""
        elif phase == "planning":
            allowlist = ", ".join(split_allowlist())
            spec = base + f"""
Task: Produce a concrete implementation plan from the frozen issue/SDD, validation report and feasibility report. Do not implement code.
Inputs:
- Validation report: {self.run_dir / 'outputs' / 'spec_validation' / 'validation_report.json'}
- Feasibility report: {self.run_dir / 'outputs' / 'feasibility' / 'feasibility-report.md'}
- Feasibility JSON: {self.run_dir / 'outputs' / 'feasibility' / 'feasibility.json'}

Required files in {out_dir}:
1. `technical-plan.md` — ordered implementation plan, affected files/modules, API/data changes, compatibility/migration/rollback, test strategy, risks and requirement traceability.
2. `plan.json` — JSON object with:
   - `status`: exactly READY or QUESTIONS
   - `summary`: concise plan summary
   - `artifacts`: list of artifact file names
   - `evidence`: non-empty list of concrete evidence when READY
   - `questions`: list of question objects; must be empty or contain no blocking questions when READY
   - `implementation_steps`: non-empty ordered list of concrete implementation steps
   - `test_plan`: concrete test strategy (non-empty string or list)
   - `test_commands`: non-empty list of executable test command strings runnable from the repository root without shell operators (;, |, &, >, <, backticks, $(), etc.). Use only commands whose executable is in this allowlist: {allowlist}. Commands must execute the project's real test suite and print a test summary/count; inline code or no-script interpreter invocations (such as `python3 -c`, `node -e`, `php -r`, bare `python3`) are rejected. Examples: "python3 -m pytest -q", "npm test", "go test ./...".
   - `rollback_or_migration_plan`: concrete rollback/migration plan
   - `requirements_traceability`: mapping/list tying requirements and acceptance criteria to steps/tests
"""
        elif phase == "implementation":
            impl = self.state.get("implementation") or {}
            feedback_paths = ""
            for label, rel in [
                ("Previous test results", "outputs/testing/test-results.json"),
                ("Previous test report", "outputs/testing/test-report.md"),
                ("Previous review report", "outputs/independent_review/review-report.md"),
                ("Previous review JSON", "outputs/independent_review/review.json"),
            ]:
                p = self.run_dir / rel
                if p.is_file():
                    feedback_paths += f"- {label}: {p}\n"
            spec = base + f"""
Task: Implement the approved plan and required tests in the working worktree. Follow repository conventions. Do not expand scope or change the approved SDD. Do not commit, push, or create a PR/MR; leave your changes in the worktree for the coordinator to capture.

Inputs:
- Validation report: {self.run_dir / 'outputs' / 'spec_validation' / 'validation_report.json'}
- Feasibility report: {self.run_dir / 'outputs' / 'feasibility' / 'feasibility-report.md'}
- Approved plan JSON: {self.run_dir / 'approved' / 'plan.json'}
- Approved technical plan: {self.run_dir / 'approved' / 'technical-plan.md'}
{feedback_paths}
If feedback from a previous test/review is present above, fix all reported issues.

Required files in {out_dir}:
1. `implementation-report.md` — summary of changes, commands used, tests added/updated, known limitations.
2. `changed-files.json` — JSON object with:
   - `status`: exactly DONE, QUESTIONS, or BLOCKED
   - `summary`: concise implementation summary
   - `artifacts`: list of artifact file names
   - `evidence`: non-empty list of concrete evidence when DONE
   - `questions`: list of question objects (empty when none)
   - `changed_files`: list of changed file paths (objects or strings)

Make real code/test changes in the working worktree; an empty diff is rejected.
"""
        elif phase == "independent_review":
            impl = self.state.get("implementation") or {}
            developer_model = impl.get("model") or effective_model_for_role(self.factory_root, "developer")[1]
            reviewer_model = attempt.get("model") or effective_model_for_role(self.factory_root, "independent_reviewer")[1]
            provider = provider_for_model(reviewer_model)
            blocking = ", ".join(sorted(blocking_review_severities()))
            spec = base + f"""
Task: Perform an adversarial, independent review. Do NOT modify repository files and do NOT implement fixes.

Inputs:
- Feasibility report: {self.run_dir / 'outputs' / 'feasibility' / 'feasibility-report.md'}
- Approved plan JSON: {self.run_dir / 'approved' / 'plan.json'}
- Approved technical plan: {self.run_dir / 'approved' / 'technical-plan.md'}
- Git diff: {self.run_dir / 'outputs' / 'implementation' / 'diff.patch'}
- Changed files (authoritative): {self.run_dir / 'outputs' / 'implementation' / 'changed-files-authoritative.json'}
- Test report: {self.run_dir / 'outputs' / 'testing' / 'test-report.md'}
- Test results: {self.run_dir / 'outputs' / 'testing' / 'test-results.json'}
- Implementation report: {self.run_dir / 'outputs' / 'implementation' / 'implementation-report.md'}

Verify requirement coverage, scope, architecture, security, correctness, error handling, maintainability, and test adequacy.
Required files in {out_dir}:
1. `review-report.md` — findings and verification narrative.
2. `review.json` — JSON object with:
   - `status`: exactly APPROVED or CHANGES_REQUESTED
   - `summary`: concise review conclusion
   - `artifacts`: list of artifact file names
   - `evidence`: non-empty list of concrete evidence
   - `questions`: list of question objects (empty when none)
   - `reviewer`: {{"model":"{reviewer_model}","provider":"{provider}"}}
   - `requirement_traceability`: list/map showing how each MUST requirement and acceptance criterion is implemented/verified; it must list every FR/AC/NFR ID from the SDD
   - `findings`: list of objects {{"severity":"critical|high|medium|low|info","file":"...","line":0,"description":"...","required_change":"..."}} (empty only when APPROVED)

Rules: APPROVED is not allowed while unresolved findings of severity {blocking} exist. Evidence must cite the changed files with line numbers. Check test-results.json `test_evidence`/`tests_detected`: request changes if the tests did not really run or do not cover the MUST requirements.
The implementation model is {developer_model}; state model/provider identity exactly as provided above.
"""
        else:
            raise CoordinatorError(f"No worker prompt builder for phase {phase}")
        return title, spec

    # ---------- phase validators (worker phases) ----------
    def validate_sdd_drafting(self, attempt, out_dir):
        self.require_file(out_dir, "sdd-draft.md")
        report = self.load_required_json(out_dir, "drafting.json")
        status = self.require_common(report, {"DRAFTED", "BLOCKED"}, "sdd_drafting")
        if status == "BLOCKED":
            return {
                "action": "stop",
                "status": "BLOCKED",
                "reason": f"SDD drafting was blocked: {report.get('summary')}",
            }

        draft_path = out_dir / "sdd-draft.md"
        source = Path(self.run["sdd_source"])
        draft_content = draft_path.read_text(encoding="utf-8")
        if source.is_file() and source.read_bytes() != draft_path.read_bytes():
            backup = (
                self.run_dir / "outputs" / "history" / "sdd_drafting"
                / f"repo-version-before-attempt-{attempt['attempt']}.md"
            )
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, backup)
        source.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(source, draft_content)
        phase_state = self.state["phases"].setdefault("sdd_drafting", {})
        phase_state["draft_sha256"] = sha256_file(source)
        phase_state["pending_feedback"] = None
        self.state["sdd_drafting_result"] = report
        question = self.sdd_drafting_gate_question()
        return {
            "action": "wait_gate",
            "kind": "approval",
            "question": question,
            "options": ["approve", "reject"],
            "phase_status": "WAITING_APPROVAL",
            "extra": {"draft_sha256": phase_state["draft_sha256"]},
        }

    def validate_spec_validation(self, attempt, out_dir):
        report = self.load_required_json(out_dir, "validation_report.json")
        status = self.require_common(report, {"PASS", "QUESTIONS", "FAIL"}, "spec_validation")
        self.require_file(out_dir, "questions.md")
        if status == "QUESTIONS":
            qtext = self.build_gate_question("spec_validation", report, out_dir)
            return {"action": "wait_gate", "kind": "questions", "question": qtext,
                    "extra": {"phase_result": report}}
        if status == "FAIL":
            return {"action": "stop", "status": "FAILED",
                    "reason": f"Spec validation returned FAIL: {report.get('summary')}"}
        reqs = report.get("requirements") or report.get("requirements_traceability")
        if not isinstance(reqs, list) or not reqs:
            raise AttemptValidationError(
                "validation_report.json PASS requires non-empty 'requirements' list"
            )
        ac = report.get("acceptance_criteria")
        if not isinstance(ac, list) or not ac:
            raise AttemptValidationError(
                "validation_report.json PASS requires non-empty 'acceptance_criteria' list"
            )
        self.state["phases"]["spec_validation"]["result"] = report
        return {"action": "advance", "next": "feasibility", "phase_result": report}

    def validate_feasibility(self, attempt, out_dir):
        self.require_file(out_dir, "feasibility-report.md")
        report = self.load_required_json(out_dir, "feasibility.json")
        status = self.require_common(report, {"PASS", "QUESTIONS", "BLOCKED"}, "feasibility")
        for key in ("repository_scan", "affected_components", "risks", "blockers"):
            if key not in report:
                raise AttemptValidationError(f"feasibility.json is missing required field '{key}'")
        if not isinstance(report.get("affected_components"), list):
            raise AttemptValidationError("feasibility.json affected_components must be a list")
        if not isinstance(report.get("risks"), list) or not isinstance(report.get("blockers"), list):
            raise AttemptValidationError("feasibility.json risks and blockers must be lists")
        if status == "QUESTIONS":
            qtext = self.build_gate_question("feasibility", report, out_dir)
            return {"action": "wait_gate", "kind": "questions", "question": qtext,
                    "extra": {"phase_result": report}}
        if status == "BLOCKED":
            return {"action": "stop", "status": "BLOCKED",
                    "reason": f"Feasibility returned BLOCKED: {report.get('summary')}"}
        if not report.get("repository_scan"):
            raise AttemptValidationError("feasibility.json PASS requires repository_scan evidence")
        self.state["phases"]["feasibility"]["result"] = report
        return {"action": "advance", "next": "planning", "phase_result": report}

    def _sdd_requirement_ids(self):
        sdd = self.run_dir / "inputs" / "sdd.md"
        if not sdd.is_file():
            return set()
        return set(re.findall(
            r"\b(?:FR|AC|NFR)-\d+\b", sdd.read_text(encoding="utf-8", errors="replace")
        ))

    def _require_sdd_id_coverage(self, traceability, artifact_name):
        ids = self._sdd_requirement_ids()
        if not ids:
            return
        found = set(re.findall(r"\b(?:FR|AC|NFR)-\d+\b", json.dumps(traceability)))
        missing = sorted(ids - found)
        if missing:
            raise AttemptValidationError(
                f"{artifact_name} does not cover SDD requirement IDs: {', '.join(missing)}"
            )

    def _plan_hash(self, plan_json_path, technical_plan_path):
        return sha256_bytes(
            Path(plan_json_path).read_bytes() + b"\n---\n" + Path(technical_plan_path).read_bytes()
        )

    def validate_planning(self, attempt, out_dir):
        self.require_file(out_dir, "technical-plan.md")
        plan = self.load_required_json(out_dir, "plan.json")
        status = self.require_common(plan, {"READY", "QUESTIONS"}, "planning")
        if status == "QUESTIONS":
            qtext = self.build_gate_question("planning", plan, out_dir)
            return {"action": "wait_gate", "kind": "questions", "question": qtext,
                    "extra": {"phase_result": plan}}
        if not isinstance(plan.get("implementation_steps"), list) or not plan["implementation_steps"]:
            raise AttemptValidationError("plan.json READY requires non-empty implementation_steps list")
        if not plan.get("test_plan"):
            raise AttemptValidationError("plan.json READY requires test_plan")
        if not plan.get("rollback_or_migration_plan"):
            raise AttemptValidationError("plan.json READY requires rollback_or_migration_plan")
        if "requirements_traceability" not in plan or plan.get("requirements_traceability") in (None, [], {}):
            raise AttemptValidationError("plan.json READY requires requirements_traceability")
        self._require_sdd_id_coverage(
            plan["requirements_traceability"], "plan.json requirements_traceability"
        )
        if any(isinstance(q, dict) and q.get("blocking") for q in plan.get("questions") or []):
            raise AttemptValidationError("plan.json READY cannot contain blocking questions")
        commands = plan.get("test_commands")
        if not isinstance(commands, list) or not commands:
            raise AttemptValidationError(
                "plan.json READY requires non-empty test_commands list of allowlisted commands"
            )
        for command in commands:
            try:
                validate_test_command(command)
            except AttemptValidationError as exc:
                raise AttemptValidationError(f"Invalid test_commands entry: {exc}") from exc
        plan_json_path = out_dir / "plan.json"
        technical_path = out_dir / "technical-plan.md"
        plan_hash = self._plan_hash(plan_json_path, technical_path)
        candidate = {
            "plan_hash": plan_hash,
            "plan_json_path": str(plan_json_path),
            "technical_plan_path": str(technical_path),
            "attempt": attempt["attempt"],
            "task_id": attempt.get("task_id"),
        }
        self.state["plan_candidate"] = candidate
        self.state["phases"]["planning"]["result"] = plan
        question = (
            f"Approve the technical plan for {self.run.get('issue_ref')}?\n\n"
            f"Plan SHA-256: {plan_hash}\n"
            f"Plan summary: {plan.get('summary')}\n"
            f"Artifacts: {plan_json_path} and {technical_path}\n"
            f"Test commands: {', '.join(map(str, commands))}\n\n"
            "Approve to start implementation, or reject with a reason."
        )
        return {
            "action": "wait_gate",
            "kind": "approval",
            "question": question,
            "options": ["approve", "reject"],
            "phase_status": "WAITING_APPROVAL",
            "extra": {"plan_candidate": candidate, "plan_hash": plan_hash},
        }

    def capture_implementation_changes(self, attempt, out_dir):
        impl = self.ensure_implementation_worktree()
        worktree = impl["worktree"]
        if self.run.get("sdd_mode") in PO_SDD_MODES:
            sdd_snapshot = self.run_dir / "inputs" / "sdd.md"
            if not sdd_snapshot.is_file():
                raise AttemptValidationError(
                    f"Approved SDD snapshot is missing: {sdd_snapshot}"
                )
            issue_key = str(self.run.get("issue_key") or self.run.get("issue_ref"))
            spec_dir = Path(worktree) / "specs" / issue_key
            spec_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sdd_snapshot, spec_dir / "spec.md")
            input_assets = self.run_dir / "inputs" / "assets"
            if input_assets.is_dir():
                shutil.copytree(input_assets, spec_dir / "assets", dirs_exist_ok=True)
        git_env = os.environ.copy()
        author_name = os.environ.get("FACTORY_GIT_AUTHOR_NAME", "Orca Software Factory")
        author_email = os.environ.get("FACTORY_GIT_AUTHOR_EMAIL", "factory@localhost")
        status = self.git(worktree, ["status", "--porcelain"]).stdout.strip()
        if status:
            self.git(worktree, ["add", "-A"])
            message = f"Factory: implement {self.run.get('issue_ref')} (attempt {attempt['attempt']})"
            commit = self.git(
                worktree,
                ["-c", f"user.name={author_name}", "-c", f"user.email={author_email}",
                 "commit", "-m", message],
                check=False,
                env=git_env,
            )
            if commit.returncode != 0:
                raise AttemptValidationError(
                    f"Could not commit implementation changes: {(commit.stderr or commit.stdout).strip()[:500]}"
                )
        base = impl.get("base_commit")
        if not base:
            raise AttemptValidationError("Implementation worktree base commit is not recorded")
        head = self.git(worktree, ["rev-parse", "HEAD"]).stdout.strip()
        po_sdd_mode = self.run.get("sdd_mode") in PO_SDD_MODES
        if po_sdd_mode:
            issue_key = str(self.run.get("issue_key") or self.run.get("issue_ref"))
            sdd_prefix = f"specs/{issue_key}/"
            changed_paths = self.git(worktree, ["diff", "--name-only", base, "HEAD"]).stdout.splitlines()
            code_paths = [path for path in changed_paths if not path.startswith(sdd_prefix)]
            if not code_paths:
                raise AttemptValidationError(
                    "Implementation produced no git changes in the assigned worktree; modify the required code/tests."
                )
        elif head == base:
            raise AttemptValidationError(
                "Implementation produced no git changes in the assigned worktree; modify the required code/tests."
            )
        diff_proc = subprocess.run(
            ["git", "-C", str(worktree), "diff", "--binary", base, "HEAD"],
            capture_output=True,
            timeout=120,
        )
        if diff_proc.returncode != 0:
            detail = diff_proc.stderr.decode("utf-8", errors="replace").strip()
            raise CoordinatorError(f"git diff --binary failed: {detail[:500]}")
        diff_bytes = diff_proc.stdout
        if not diff_bytes.strip():
            raise AttemptValidationError(
                "Implementation produced an empty diff; modify the required code/tests."
            )
        diff_stat = self.git(worktree, ["diff", "--stat", base, "HEAD"]).stdout.strip()
        name_status = self.git(worktree, ["diff", "--name-status", base, "HEAD"]).stdout
        files = []
        for line in name_status.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            files.append({"status": parts[0], "path": parts[-1]})
        commits = [
            line.strip()
            for line in self.git(worktree, ["log", "--format=%H", f"{base}..HEAD"]).stdout.splitlines()
            if line.strip()
        ]
        diff_path = out_dir / "diff.patch"
        atomic_write_bytes(diff_path, diff_bytes)
        atomic_write(out_dir / "diff-stat.txt", diff_stat + "\n")
        atomic_write_json(out_dir / "changed-files-authoritative.json", {
            "base_commit": base,
            "head_commit": head,
            "commits": commits,
            "files": files,
            "diff_stat": diff_stat,
            "diff_path": str(diff_path),
        })
        impl.update({
            "base_commit": base,
            "head_commit": head,
            "commits": commits,
            "diff_path": str(diff_path),
            "diff_stat": diff_stat,
            "changed_files": files,
            "latest_attempt": attempt["attempt"],
            "model": attempt.get("model"),
        })
        self.save_state()
        return {"head_commit": head, "commits": commits, "files": files, "diff_stat": diff_stat}

    def validate_implementation(self, attempt, out_dir):
        self.require_file(out_dir, "implementation-report.md")
        report = self.load_required_json(out_dir, "changed-files.json")
        status = self.require_common(report, {"DONE", "QUESTIONS", "BLOCKED"}, "implementation")
        if status == "QUESTIONS":
            qtext = self.build_gate_question("implementation", report, out_dir)
            return {"action": "wait_gate", "kind": "questions", "question": qtext,
                    "extra": {"phase_result": report}}
        if status == "BLOCKED":
            return {"action": "stop", "status": "BLOCKED",
                    "reason": f"Implementation returned BLOCKED: {report.get('summary')}"}
        if "changed_files" not in report:
            raise AttemptValidationError("changed-files.json DONE requires 'changed_files' list")
        captured = self.capture_implementation_changes(attempt, out_dir)
        report["orchestrator_git_capture"] = captured
        atomic_write_json(out_dir / "changed-files.json", report)
        if self.state["phases"]["implementation"].get("pending_feedback"):
            self.state["phases"]["implementation"]["pending_feedback"] = None
        self.state["phases"]["implementation"]["result"] = report
        return {"action": "advance", "next": "testing", "phase_result": report}

    def validate_review(self, attempt, out_dir):
        self.require_file(out_dir, "review-report.md")
        review = self.load_required_json(out_dir, "review.json")
        status = self.require_common(review, {"APPROVED", "CHANGES_REQUESTED"}, "independent_review")
        if "requirement_traceability" not in review or review.get("requirement_traceability") in (None, [], {}):
            raise AttemptValidationError("review.json requires requirement_traceability")
        self._require_sdd_id_coverage(
            review["requirement_traceability"], "review.json requirement_traceability"
        )
        findings = review.get("findings")
        if not isinstance(findings, list):
            raise AttemptValidationError("review.json requires 'findings' list")
        for finding in findings:
            if not isinstance(finding, dict) or \
                    str(finding.get("severity", "")).lower() not in REVIEW_SEVERITIES:
                raise AttemptValidationError(
                    "review.json findings must be objects with severity in "
                    "critical|high|medium|low|info"
                )
        changed_path = (
            self.run_dir / "outputs" / "implementation" / "changed-files-authoritative.json"
        )
        changed = read_json(changed_path, default={}) if changed_path.is_file() else {}
        changed_files = [
            item["path"]
            for item in changed.get("files") or []
            if isinstance(item, dict) and item.get("path")
        ]
        if changed_files:
            evidence_blob = json.dumps(review.get("evidence") or [])
            if not any(path in evidence_blob for path in changed_files):
                raise AttemptValidationError(
                    "review.json evidence must reference at least one changed file from "
                    "the implementation"
                )
        reviewer_model = attempt.get("model") or effective_model_for_role(self.factory_root, "independent_reviewer")[1]
        reviewer_provider = provider_for_model(reviewer_model)
        reviewer_meta = review.get("reviewer")
        if not isinstance(reviewer_meta, dict) or not reviewer_meta.get("model"):
            reviewer_meta = {"model": reviewer_model, "provider": reviewer_provider,
                             "source": "coordinator_config"}
            review["reviewer"] = reviewer_meta
            atomic_write_json(out_dir / "review.json", review)
        developer_model = (self.state.get("implementation") or {}).get("model") or \
            effective_model_for_role(self.factory_root, "developer")[1]
        developer_provider = provider_for_model(developer_model)
        model_independent = reviewer_model != developer_model
        provider_independent = reviewer_provider != developer_provider
        independence = {
            "implementation_model": developer_model,
            "implementation_provider": developer_provider,
            "reviewer_model": reviewer_model,
            "reviewer_provider": reviewer_provider,
            "model_independent": model_independent,
            "provider_independent": provider_independent,
            "degraded": not (model_independent and provider_independent),
            "recorded_at": now_iso(),
        }
        atomic_write_json(out_dir / "independence.json", independence)
        self.state["independence"] = independence
        if status == "APPROVED":
            blocking = blocking_review_severities()
            unresolved = sorted({
                str(f.get("severity", "")).lower()
                for f in findings
                if str(f.get("severity", "")).lower() in blocking
            })
            if unresolved:
                raise AttemptValidationError(
                    f"review.json cannot be APPROVED with unresolved "
                    f"{'/'.join(unresolved)} findings"
                )
            self.state["phases"]["independent_review"]["result"] = {
                "status": status,
                "summary": review.get("summary"),
                "findings_count": len(findings),
                "reviewer": reviewer_meta,
                "independence": independence,
            }
            return {"action": "advance", "next": "mr_creation",
                    "phase_result": self.state["phases"]["independent_review"]["result"]}
        if not findings:
            raise AttemptValidationError(
                "review.json CHANGES_REQUESTED requires at least one concrete finding"
            )
        self.state["review_cycles"] = int(self.state.get("review_cycles") or 0) + 1
        self.state["phases"]["independent_review"]["result"] = {
            "status": status,
            "summary": review.get("summary"),
            "findings": findings,
            "reviewer": reviewer_meta,
            "independence": independence,
        }
        if self.state["review_cycles"] >= self.max_review_cycles:
            return {
                "action": "stop",
                "status": "BLOCKED",
                "reason": (
                    f"Review requested changes in cycle {self.state['review_cycles']} and "
                    f"max review cycles ({self.max_review_cycles}) is reached: {review.get('summary')}"
                ),
            }
        feedback_lines = [
            f"Independent review cycle {self.state['review_cycles']} returned CHANGES_REQUESTED.",
            f"Review summary: {review.get('summary')}",
            "Resolve every finding below and keep the approved plan scope:",
        ]
        for idx, finding in enumerate(findings, start=1):
            if isinstance(finding, dict):
                feedback_lines.append(
                    f"{idx}. [{finding.get('severity')}] {finding.get('file')}:{finding.get('line', '')} "
                    f"{finding.get('description')} Required change: {finding.get('required_change')}"
                )
            else:
                feedback_lines.append(f"{idx}. {finding}")
        return {
            "action": "loop",
            "next": "implementation",
            "phase_status": "CHANGES_REQUESTED",
            "feedback": "\n".join(feedback_lines),
        }

    # ---------- deterministic testing phase ----------
    def _load_approved_plan(self):
        approved = self.state.get("approved_plan") or {}
        path = approved.get("plan_json") or str(self.run_dir / "approved" / "plan.json")
        if not Path(path).is_file():
            raise CoordinatorError(f"Approved plan not found: {path}")
        return read_json(path)

    def _run_test_commands(self, commands, worktree, out_dir, attempt_no):
        logs_dir = out_dir / "test-logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        timeout = env_int("FACTORY_TEST_COMMAND_TIMEOUT_SECONDS", 1800)
        require_evidence = os.environ.get("FACTORY_REQUIRE_TEST_EVIDENCE", "").strip().lower() in (
            "1", "true", "yes",
        )
        results = []
        failures = []
        env = os.environ.copy()
        env["FACTORY_WORKTREE"] = str(worktree)
        for index, command in enumerate(commands, start=1):
            try:
                argv = validate_test_command(command)
            except AttemptValidationError as exc:
                raise CoordinatorError(f"Invalid test command in approved plan: {exc}") from exc
            started = time.monotonic()
            stdout = ""
            stderr = ""
            exit_code = None
            timed_out = False
            try:
                proc = subprocess.run(
                    argv, cwd=str(worktree), capture_output=True, text=True,
                    timeout=timeout, env=env, stdin=subprocess.DEVNULL,
                )
                stdout, stderr, exit_code = proc.stdout, proc.stderr, proc.returncode
            except FileNotFoundError as exc:
                stderr = f"Executable not found: {exc}"
                exit_code = 127
            except subprocess.TimeoutExpired as exc:
                stdout = exc.stdout or "" if isinstance(exc.stdout, str) else ""
                stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
                stderr += f"\nCommand timed out after {timeout}s"
                exit_code = 124
                timed_out = True
            duration = round(time.monotonic() - started, 3)
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", errors="replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
            stdout_log = logs_dir / f"command-{index}.stdout.log"
            stderr_log = logs_dir / f"command-{index}.stderr.log"
            atomic_write(stdout_log, stdout or "")
            atomic_write(stderr_log, stderr or "")
            tests_detected = detect_test_count((stdout or "") + "\n" + (stderr or ""))
            fail_reason = None
            if exit_code == 0 and tests_detected == 0:
                fail_reason = "command exited 0 but ran no tests"
            elif exit_code == 0 and tests_detected is None and require_evidence:
                fail_reason = (
                    "command exited 0 but could not confirm that any tests ran "
                    "(FACTORY_REQUIRE_TEST_EVIDENCE is enabled)"
                )
            cmd_status = "PASS" if exit_code == 0 and fail_reason is None else "FAIL"
            entry = {
                "command": command,
                "argv": argv,
                "exit_code": exit_code,
                "status": cmd_status,
                "tests_detected": tests_detected,
                "timed_out": timed_out,
                "duration_seconds": duration,
                "stdout_log": str(stdout_log),
                "stderr_log": str(stderr_log),
            }
            results.append(entry)
            if cmd_status != "PASS":
                tail = (stderr or stdout or "").strip()[-1000:]
                failures.append({
                    "command": command,
                    "exit_code": exit_code,
                    "timed_out": timed_out,
                    "reason": fail_reason,
                    "output_tail": (f"{fail_reason}\n{tail}" if fail_reason else tail),
                })
        return results, failures

    def phase_testing(self):
        phase = "testing"
        ps = self.state["phases"][phase]
        while True:
            active_no = ps.get("active_attempt")
            attempt = None
            if active_no:
                for item in ps.get("attempts", []):
                    if item.get("attempt") == active_no:
                        attempt = item
                        break
            if attempt is None:
                if len(ps.get("attempts") or []) >= self.max_attempts:
                    return self.stop_phase(phase, "BLOCKED",
                                           f"Maximum testing attempts ({self.max_attempts}) reached")
                if int(ps.get("failures") or 0) >= self.max_attempts:
                    return self.stop_phase(phase, "FAILED",
                                           f"Testing failed after {self.max_attempts} attempts")
                attempt_no = len(ps.get("attempts") or []) + 1
                attempt = {
                    "attempt": attempt_no,
                    "kind": "deterministic",
                    "status": "running",
                    "started_at": now_iso(),
                }
                ps["attempts"].append(attempt)
                ps["active_attempt"] = attempt_no
                ps["status"] = "RUNNING"
                self.state["status"] = "IN_PROGRESS"
                out_dir = self.clean_phase_out_dir(phase)
                self.save_state()
                if attempt_no > 1:
                    self.notify_status(
                        "phase_started", phase,
                        f"Retrying — attempt {attempt_no} of {self.max_attempts}.",
                        extra={"key": f"attempt-{attempt_no}", "status": "retrying"},
                    )
            else:
                out_dir = self.clean_phase_out_dir(phase)
                attempt["started_at"] = attempt.get("started_at") or now_iso()
                attempt["status"] = "running"
                self.save_state()

            attempt_no = attempt["attempt"]
            impl = self.state.get("implementation") or {}
            worktree = impl.get("worktree")
            if not worktree or not Path(worktree).is_dir():
                return self.stop_phase(phase, "BLOCKED", "Implementation worktree is missing for testing")
            try:
                plan = self._load_approved_plan()
            except CoordinatorError as exc:
                return self.stop_phase(phase, "BLOCKED", str(exc))
            commands = plan.get("test_commands")
            if not isinstance(commands, list) or not commands:
                return self.stop_phase(phase, "BLOCKED", "Approved plan has no test_commands")
            self.emit(f"testing attempt {attempt_no}: running {len(commands)} test command(s)")
            try:
                results, failures = self._run_test_commands(commands, worktree, out_dir, attempt_no)
            except CoordinatorError as exc:
                return self.stop_phase(phase, "BLOCKED", str(exc))
            status = "PASS" if not failures else "FAIL"
            head = self.git(worktree, ["rev-parse", "HEAD"]).stdout.strip()
            tests_detected_total = sum(
                r["tests_detected"] for r in results if isinstance(r["tests_detected"], int)
            )
            test_evidence = (
                "verified"
                if results and all(
                    (r["tests_detected"] or 0) > 0
                    for r in results
                    if r["status"] == "PASS"
                )
                else "unverified"
            )
            test_results = {
                "status": status,
                "summary": (
                    f"All {len(results)} test command(s) passed."
                    if status == "PASS"
                    else f"{len(failures)} of {len(results)} test command(s) failed."
                ),
                "artifacts": ["test-results.json", "test-report.md"],
                "evidence": [
                    f"Command `{r['command']}` exited {r['exit_code']} ({r['status']}, "
                    f"tests_detected={r['tests_detected']})"
                    for r in results
                ],
                "questions": [],
                "commands": results,
                "failures": failures,
                "test_evidence": test_evidence,
                "tests_detected_total": tests_detected_total,
                "executed_at": now_iso(),
                "commit": head,
                "attempt": attempt_no,
            }
            atomic_write_json(out_dir / "test-results.json", test_results)
            report_lines = [
                f"# Test report — attempt {attempt_no}",
                "",
                f"- Status: **{status}**",
                f"- Test evidence: **{test_evidence}** ({tests_detected_total} test(s) detected)",
                f"- Commit: `{head}`",
                f"- Executed at: {test_results['executed_at']}",
                "",
                "## Commands",
                "",
            ]
            for item in results:
                report_lines.append(
                    f"- `{item['command']}` -> exit {item['exit_code']} ({item['status']}, "
                    f"{item['duration_seconds']}s, tests_detected={item['tests_detected']})"
                )
                report_lines.append(f"  - stdout: `{item['stdout_log']}`")
                report_lines.append(f"  - stderr: `{item['stderr_log']}`")
            if failures:
                report_lines += ["", "## Failures", ""]
                for failure in failures:
                    report_lines.append(
                        f"### `{failure['command']}` (exit {failure['exit_code']})"
                    )
                    report_lines.append("")
                    report_lines.append("```")
                    report_lines.append(failure.get("output_tail") or "(no output captured)")
                    report_lines.append("```")
            atomic_write(out_dir / "test-report.md", "\n".join(report_lines) + "\n")
            attempt.update({
                "status": "completed",
                "phase_status": status,
                "finished_at": now_iso(),
                "commit": head,
                "commands": len(commands),
                "failures": len(failures),
                "output_dir": str(out_dir),
            })
            ps["active_attempt"] = None
            ps["latest_output_dir"] = str(out_dir)
            ps["latest_archived_output_dir"] = self.archive_phase_outputs(phase, attempt_no)
            ps["result"] = test_results
            if status == "PASS":
                ps["status"] = "COMPLETED"
                self.state["current_phase"] = "independent_review"
                self.state["status"] = "IN_PROGRESS"
                self.save_state()
                self.emit("testing PASS -> independent_review")
                return {"action": "continue"}
            ps["status"] = "FAIL"
            feedback = [
                f"Previous test run failed in attempt {attempt_no}: {test_results['summary']}",
                f"Test report: {out_dir / 'test-report.md'}",
                f"Test results: {out_dir / 'test-results.json'}",
            ]
            for failure in failures:
                feedback.append(
                    f"- `{failure['command']}` exited {failure['exit_code']}: "
                    f"{(failure.get('output_tail') or '')[:500]}"
                )
            target = self.state["phases"]["implementation"]
            target["status"] = "pending"
            target["failures"] = 0
            target["pending_feedback"] = "\n".join(feedback)
            self.state["current_phase"] = "implementation"
            self.state["status"] = "IN_PROGRESS"
            self.save_state()
            self.event("tests_failed", attempt=attempt_no, failures=len(failures))
            self.emit(f"testing FAIL -> implementation ({len(failures)} failing command(s))")
            return {"action": "continue"}

    # ---------- MR/PR creation phase ----------
    def _latest_task_id(self):
        for phase in ("independent_review", "planning", "implementation", "spec_validation", "sdd_drafting"):
            ps = self.state["phases"].get(phase) or {}
            for attempt in reversed(ps.get("attempts") or []):
                if attempt.get("task_id"):
                    return attempt["task_id"]
        return None

    def _build_mr_description(self, out_dir):
        issue = read_json(self.run_dir / "inputs" / "issue.json", default={})
        existing_mr = None
        try:
            existing_mr = read_json(out_dir / "merge-request.json")
        except Exception:
            pass
        validation = read_json(self.run_dir / "outputs" / "spec_validation" / "validation_report.json", default={})
        feasibility = read_json(self.run_dir / "outputs" / "feasibility" / "feasibility.json", default={})
        plan = self._load_approved_plan()
        implementation = read_json(self.run_dir / "outputs" / "implementation" / "changed-files.json", default={})
        review = read_json(self.run_dir / "outputs" / "independent_review" / "review.json", default={})
        tests = read_json(self.run_dir / "outputs" / "testing" / "test-results.json", default={})
        impl = self.state.get("implementation") or {}
        independence = self.state.get("independence") or {}

        diff_path = self.run_dir / "outputs" / "implementation" / "diff.patch"
        added = deleted = 0
        if diff_path.is_file():
            for line in diff_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("+++") or line.startswith("---"):
                    continue
                if line.startswith("+"):
                    added += 1
                elif line.startswith("-"):
                    deleted += 1
        changed_count = len(impl.get("changed_files") or [])
        estimate_low = max(10, int(10 + changed_count * 2 + (added + deleted) / 40))
        estimate_high = max(estimate_low + 5, int(estimate_low * 1.6 + 5))

        issue_label = self.run.get("issue_ref")
        issue_url = self.run.get("issue_url") or ""
        lines = [
            f"# {issue_label}: {issue.get('title') or self.run.get('objective')}",
            "",
            "## Traceability",
            "",
            f"- Issue: [{issue_label}]({issue_url})" if issue_url else f"- Issue: {issue_label}",
            f"- Issue tracker: {self.run.get('issue_tracker')}",
            f"- SDD source: `{self.run.get('sdd_source')}`",
            f"- SDD snapshot SHA-256: `{self.run.get('sdd_sha256')}`",
            f"- Approved plan SHA-256: `{(self.state.get('approved_plan') or {}).get('plan_hash')}`",
            f"- Implementation branch: `{impl.get('branch')}`",
            f"- Commits: {', '.join(f'`{c}`' for c in (impl.get('commits') or [])) or '(none)'}",
            "",
            "## Summary",
            "",
            str(plan.get("summary") or implementation.get("summary") or review.get("summary") or ""),
            "",
            "## Requirements and acceptance criteria",
            "",
        ]
        requirements = validation.get("requirements") or validation.get("requirements_traceability") or []
        acceptance = validation.get("acceptance_criteria") or []
        if requirements:
            for req in requirements:
                if isinstance(req, dict):
                    lines.append(f"- {req.get('id', 'REQ')}: {req.get('description') or req.get('requirement') or req}")
                else:
                    lines.append(f"- {req}")
        else:
            lines.append("- See validated issue/SDD snapshot.")
        lines += ["", "### Acceptance criteria", ""]
        if acceptance:
            for ac in acceptance:
                if isinstance(ac, dict):
                    lines.append(f"- {ac.get('id', 'AC')}: {ac.get('criterion') or ac.get('description') or ac}")
                else:
                    lines.append(f"- {ac}")
        else:
            lines.append("- See validated issue/SDD snapshot.")
        lines += ["", "## Implementation", ""]
        lines.append(str(implementation.get("summary") or "See implementation report and diff."))
        affected = feasibility.get("affected_components") or []
        if affected:
            lines.append("")
            lines.append("Affected components: " + ", ".join(str(x) for x in affected))
        if impl.get("changed_files"):
            lines += ["", "### Changed files", ""]
            for item in impl["changed_files"]:
                if isinstance(item, dict):
                    lines.append(f"- `{item.get('status')} {item.get('path')}`")
                else:
                    lines.append(f"- `{item}`")
        lines += [
            "",
            f"Diff: +{added} / -{deleted} lines (`{impl.get('diff_path')}`)",
            "",
            "## Test evidence",
            "",
            f"- Status: **{tests.get('status', 'UNKNOWN')}** — {tests.get('summary', '')}",
            f"- Evidence: **{tests.get('test_evidence', 'unverified')}** — "
            f"{tests.get('tests_detected_total')} test(s) detected",
        ]
        for item in tests.get("commands") or []:
            lines.append(
                f"- `{item.get('command')}` -> exit {item.get('exit_code')} ({item.get('status')}, "
                f"tests_detected={item.get('tests_detected')})"
            )
        if tests.get("test_evidence") != "verified":
            lines.append(
                "- Warning: test evidence is unverified — the test commands did not all "
                "report a positive detected test count. Human review should confirm tests ran."
            )
        review_result = review.get("status") or "UNKNOWN"
        lines += [
            "",
            "## Independent review",
            "",
            f"- Result: **{review_result}** — {review.get('summary', '')}",
            f"- Reviewer model: `{(review.get('reviewer') or {}).get('model')}` "
            f"(provider `{(review.get('reviewer') or {}).get('provider')}`)",
            f"- Independence: model_independent={independence.get('model_independent')}, "
            f"provider_independent={independence.get('provider_independent')}, "
            f"degraded={independence.get('degraded')}",
        ]
        if review.get("findings"):
            lines += ["", "Findings:", ""]
            for finding in review["findings"]:
                if isinstance(finding, dict):
                    lines.append(
                        f"- [{finding.get('severity')}] {finding.get('file')}:{finding.get('line', '')} "
                        f"{finding.get('description')}"
                    )
        risks = feasibility.get("risks") or []
        lines += ["", "## Known limitations, risks and rollback", ""]
        if risks:
            lines.append("Risks:")
            for risk in risks:
                lines.append(f"- {risk}")
        else:
            lines.append("- No feasibility risks recorded.")
        rollback = plan.get("rollback_or_migration_plan")
        lines += ["", "Rollback / migration notes:", ""]
        if isinstance(rollback, (dict, list)):
            lines.append(json.dumps(rollback, indent=2, ensure_ascii=False))
        else:
            lines.append(str(rollback or "None recorded."))
        if independence.get("degraded"):
            lines += [
                "",
                "> Review independence note: reviewer and implementation use the same provider "
                "or model; this change requires explicit human approval before publication.",
            ]
        lines += [
            "",
            "## Human review estimate",
            "",
            f"Estimated human review time: **~{estimate_low}–{estimate_high} minutes** "
            f"(estimate based on {changed_count} changed file(s), +{added}/-{deleted} diff lines, "
            "plan complexity and risk; not a measured fact).",
            "",
        ]
        return "\n".join(lines).rstrip() + "\n"

    def phase_mr_creation(self):
        phase = "mr_creation"
        ps = self.state["phases"][phase]
        if not ps.get("approval"):
            review_result = self.state["phases"]["independent_review"].get("result") or {}
            independence = self.state.get("independence") or {}
            warning = ""
            if independence.get("degraded"):
                warning = (
                    "\n\nNote: review independence is degraded (same provider or model between "
                    "implementation and reviewer). Human approval is required before publishing."
                )
            tests = read_json(
                self.run_dir / "outputs" / "testing" / "test-results.json", default={}
            )
            if tests.get("test_evidence") == "unverified":
                warning += (
                    "\n\nNote: test evidence is unverified — the test commands did not all "
                    "report a detected test count. Confirm tests really ran before approving."
                )
            question = (
                f"Approve creating the merge/pull request for {self.run.get('issue_ref')}?\n\n"
                f"Independent review result: {review_result.get('status', 'APPROVED')} — "
                f"{review_result.get('summary', '')}\n"
                f"Branch: {self.state.get('implementation', {}).get('branch')}\n"
                f"Target base branch: {self.run.get('base_branch')}"
                + warning +
                "\n\nApprove to push the branch and create the MR/PR, or reject with a reason."
            )
            self.create_human_gate(
                phase=phase,
                task_id=self._latest_task_id(),
                kind="approval",
                question=question,
                options=["approve", "reject"],
                extra={"review_result": review_result},
            )
            self.print_waiting_instructions()
            return {"action": "exit", "code": 0}

        provider = self.run.get("scm_provider")
        repository = self.run.get("scm_repository")
        base_branch = self.run.get("base_branch") or "main"
        issue = read_json(self.run_dir / "inputs" / "issue.json", default={})
        token_env = "GITHUB_TOKEN" if provider == "github" else "GITLAB_TOKEN"
        token = os.environ.get(token_env, "")
        while True:
            if int(ps.get("failures") or 0) >= self.max_attempts:
                return self.stop_phase(
                    phase, "FAILED",
                    f"Publication failed after {self.max_attempts} attempts: {ps.get('last_feedback', '')}"
                )
            attempt_no = len(ps.get("attempts") or []) + 1
            out_dir = self.clean_phase_out_dir(phase)
            attempt = {
                "attempt": attempt_no,
                "kind": "deterministic",
                "status": "running",
                "started_at": now_iso(),
                "output_dir": str(out_dir),
            }
            ps["attempts"].append(attempt)
            ps["active_attempt"] = attempt_no
            ps["status"] = "RUNNING"
            self.save_state()
            if attempt_no > 1:
                self.notify_status(
                    "phase_started", phase,
                    f"Retrying — attempt {attempt_no} of {self.max_attempts}.",
                    extra={"key": f"attempt-{attempt_no}", "status": "retrying"},
                )
            try:
                self.ensure_sdd_unchanged()
                impl = self.state.get("implementation") or {}
                worktree = impl.get("worktree")
                branch = impl.get("branch")
                if not worktree or not Path(worktree).is_dir() or not branch:
                    raise CoordinatorError("Implementation worktree or branch is missing for publication")
                if not token:
                    raise CoordinatorError(f"{token_env} is not configured for publication")
                description = self._build_mr_description(out_dir)
                desc_path = out_dir / "merge-request-description.md"
                atomic_write(desc_path, description)
                title = f"{self.run.get('issue_ref')}: {issue.get('title') or self.run.get('objective')}"
                self.emit(f"mr_creation attempt {attempt_no}: pushing {branch} to {repository}")
                publish_scm.git_push(worktree, branch, provider, token,
                                 self.run.get("scm_remote") or "origin")
                if provider == "github":
                    result = publish_scm.create_github_pr(
                        repository, branch, base_branch, title, description, token
                    )
                elif provider == "gitlab":
                    result = publish_scm.create_gitlab_mr(
                        repository, branch, base_branch, title, description, token
                    )
                else:
                    raise CoordinatorError(f"Unsupported SCM provider: {provider}")
                result.update({
                    "issue_ref": self.run.get("issue_ref"),
                    "issue_url": self.run.get("issue_url"),
                    "sdd_sha256": self.run.get("sdd_sha256"),
                    "plan_hash": (self.state.get("approved_plan") or {}).get("plan_hash"),
                    "head_commit": (self.state.get("implementation") or {}).get("head_commit"),
                    "description_path": str(desc_path),
                    "created_at": now_iso(),
                    "attempt": attempt_no,
                })
                atomic_write_json(out_dir / "merge-request.json", result)
                attempt.update({
                    "status": "succeeded",
                    "finished_at": now_iso(),
                    "url": result.get("url"),
                    "id": result.get("id"),
                    "existing": result.get("existing"),
                })
                ps["active_attempt"] = None
                ps["latest_output_dir"] = str(out_dir)
                ps["latest_archived_output_dir"] = self.archive_phase_outputs(phase, attempt_no)
                ps["result"] = result
                ps["status"] = "COMPLETED"
                self.state["current_phase"] = "notification"
                self.state["status"] = "IN_PROGRESS"
                self.save_state()
                self.event("mr_created", url=result.get("url"), existing=result.get("existing"))
                self.emit(f"MR/PR ready: {result.get('url')}")
                self.notify_status(
                    "phase_completed", phase,
                    f"MR/PR published: {result.get('url')}",
                    extra={"status": "completed"},
                )
                return {"action": "continue"}
            except (CoordinatorError, publish_scm.PublishError, AttemptValidationError, OSError) as exc:
                error = str(exc)
                attempt.update({"status": "failed", "finished_at": now_iso(),
                                "validation_error": error, "output_dir": str(out_dir)})
                ps["active_attempt"] = None
                ps["failures"] = int(ps.get("failures") or 0) + 1
                ps["last_feedback"] = error
                ps["status"] = "RETRYING" if ps["failures"] < self.max_attempts else "FAILED"
                self.state["last_error"] = {"phase": phase, "reason": error, "at": now_iso()}
                self.save_state()
                self.event("mr_creation_failed", attempt=attempt_no, error=error[:500])
                self.emit(f"mr_creation attempt {attempt_no} failed: {error[:300]}")
                self.notify_status(
                    "attempt_failed", phase,
                    f"Attempt {attempt_no} of {self.max_attempts} failed: {error[:200]}",
                    extra={"key": f"attempt-{attempt_no}", "status": "attempt failed"},
                )
                if "changed since the run started" in error:
                    return self.stop_phase(phase, "BLOCKED", error)
                if ps["failures"] >= self.max_attempts:
                    return self.stop_phase(phase, "FAILED", error)
                self.sleep_before_retry(ps["failures"])

    # ---------- notification phase ----------
    def _resolve_notification_provider(self):
        provider = os.environ.get("NOTIFICATION_PROVIDER", "").strip()
        teams = os.environ.get("TEAMS_WEBHOOK_URL", "").strip()
        chat = os.environ.get("GOOGLE_CHAT_WEBHOOK_URL", "").strip()
        telegram_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        telegram_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        configured = []
        if teams:
            configured.append("teams")
        if chat:
            configured.append("google_chat")
        if telegram_token or telegram_chat:
            configured.append("telegram")
        if not provider:
            if len(configured) > 1:
                raise CoordinatorError(
                    "Multiple notification channels configured (" + ", ".join(configured) +
                    "); set NOTIFICATION_PROVIDER."
                )
            if configured:
                provider = configured[0]
        if not provider:
            raise CoordinatorError(
                "No notification channel configured. Set NOTIFICATION_PROVIDER and its settings in config/factory.env."
            )
        if provider == "teams" and not teams:
            raise CoordinatorError("NOTIFICATION_PROVIDER=teams requires TEAMS_WEBHOOK_URL")
        if provider == "google_chat" and not chat:
            raise CoordinatorError("NOTIFICATION_PROVIDER=google_chat requires GOOGLE_CHAT_WEBHOOK_URL")
        if provider == "telegram" and not (telegram_token and telegram_chat):
            raise CoordinatorError(
                "NOTIFICATION_PROVIDER=telegram requires TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID"
            )
        if provider not in ("teams", "google_chat", "telegram"):
            raise CoordinatorError(f"Unsupported NOTIFICATION_PROVIDER: {provider}")
        return provider

    def phase_notification(self):
        phase = "notification"
        ps = self.state["phases"][phase]
        out_dir = self.phase_out_dir(phase)
        receipt_path = out_dir / "notification.json"
        mr = read_json(self.run_dir / "outputs" / "mr_creation" / "merge-request.json")
        existing = None
        if receipt_path.is_file():
            try:
                existing = read_json(receipt_path)
            except Exception:
                existing = None
        if existing and int(existing.get("http_status", 0) or 0) in range(200, 300):
            ps["result"] = existing
            ps["status"] = "COMPLETED"
            self.state["current_phase"] = "completed"
            self.state["status"] = "COMPLETED"
            self.save_state()
            self.emit("notification receipt already exists; skipping duplicate send")
            return {"action": "continue"}
        try:
            provider = self._resolve_notification_provider()
        except CoordinatorError as exc:
            return self.stop_phase(phase, "FAILED", str(exc))
        review = self.state["phases"]["independent_review"].get("result") or {}
        tests = self.state["phases"]["testing"].get("result") or {}
        issue = read_json(self.run_dir / "inputs" / "issue.json", default={})
        title = f"{self.run.get('issue_ref')} ready for review: {mr.get('title') or issue.get('title')}"
        message_lines = [
            f"*Issue:* {self.run.get('issue_ref')} — {self.run.get('issue_url')}",
            f"*{mr.get('kind', 'MR/PR').replace('_', ' ').title()}:* [{mr.get('title')}]({mr.get('url')})",
            f"*URL:* {mr.get('url')}",
            f"*Summary:* {issue.get('title') or self.run.get('objective')}",
            f"*Tests:* {tests.get('status', 'UNKNOWN')} — {tests.get('summary', '')}",
            f"*Independent review:* {review.get('status', 'APPROVED')} — {review.get('summary', '')}",
            f"*Branch:* {self.state.get('implementation', {}).get('branch')} -> {self.run.get('base_branch')}",
        ]
        message_text = "\n".join(message_lines)
        msg_path = out_dir / "notification-message.md"
        atomic_write(msg_path, message_text + "\n")
        notify_script = self.factory_root / "scripts" / "notify.py"
        timeout = env_int("FACTORY_NOTIFY_TIMEOUT_SECONDS", 60)
        proc = None
        try:
            proc = subprocess.run(
                [sys.executable, str(notify_script), "--title", title,
                 "--text-file", str(msg_path), "--output", str(receipt_path)],
                capture_output=True, text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            proc = None
        receipt = None
        if receipt_path.is_file():
            try:
                receipt = read_json(receipt_path)
            except Exception:
                receipt = None
        ok = proc is not None and proc.returncode == 0 and receipt is not None and \
            int(receipt.get("http_status", 0) or 0) in range(200, 300)
        if ok:
            receipt.update({
                "issue_ref": self.run.get("issue_ref"),
                "mr_url": mr.get("url"),
                "provider_configured": provider,
                "attempt": 1,
            })
            atomic_write_json(receipt_path, receipt)
            ps["attempts"].append({
                "attempt": 1, "kind": "deterministic", "status": "succeeded",
                "started_at": now_iso(), "finished_at": now_iso(), "output_dir": str(out_dir),
            })
            ps["result"] = receipt
            ps["status"] = "COMPLETED"
            self.state["current_phase"] = "completed"
            self.state["status"] = "COMPLETED"
            self.save_state()
            self.event("notified", provider=receipt.get("provider"), status=receipt.get("http_status"))
            self.emit(f"notification sent via {receipt.get('provider')} (HTTP {receipt.get('http_status')})")
            return {"action": "continue"}
        error = ""
        if proc is not None:
            error = (proc.stderr or proc.stdout or "").strip()[:600]
        elif not receipt:
            error = "notify.py timed out"
        return self.stop_phase(
            phase, "FAILED",
            f"Notification failed via {provider}: {error or 'unknown error'}"
        )

    # ---------- phase handlers / main loop ----------
    def phase_sdd_drafting(self):
        return self.run_worker_phase(
            "sdd_drafting", self.build_prompt, self.validate_sdd_drafting,
            self.run.get("repository"),
        )

    def phase_spec_validation(self):
        return self.run_worker_phase(
            "spec_validation", self.build_prompt, self.validate_spec_validation,
            self.run.get("repository"),
        )

    def phase_feasibility(self):
        return self.run_worker_phase(
            "feasibility", self.build_prompt, self.validate_feasibility,
            self.run.get("repository"),
        )

    def phase_planning(self):
        return self.run_worker_phase(
            "planning", self.build_prompt, self.validate_planning,
            self.run.get("repository"),
        )

    def phase_implementation(self):
        try:
            self.ensure_sdd_unchanged()
        except CoordinatorError as exc:
            return self.stop_phase("implementation", "BLOCKED", str(exc))
        impl = self.ensure_implementation_worktree()
        return self.run_worker_phase(
            "implementation", self.build_prompt, self.validate_implementation,
            impl["worktree"], max_total_attempts=self.max_attempts,
        )

    def phase_independent_review(self):
        impl = self.state.get("implementation") or {}
        worktree = impl.get("worktree")
        if not worktree or not Path(worktree).is_dir():
            return self.stop_phase("independent_review", "BLOCKED", "Implementation worktree is missing")
        return self.run_worker_phase(
            "independent_review", self.build_prompt, self.validate_review, worktree,
        )

    def drive(self):
        handlers = {
            "sdd_drafting": self.phase_sdd_drafting,
            "spec_validation": self.phase_spec_validation,
            "feasibility": self.phase_feasibility,
            "planning": self.phase_planning,
            "implementation": self.phase_implementation,
            "testing": self.phase_testing,
            "independent_review": self.phase_independent_review,
            "mr_creation": self.phase_mr_creation,
            "notification": self.phase_notification,
        }
        while True:
            state = self.state
            if state.get("pending_gate"):
                state["status"] = "WAITING_FOR_HUMAN"
                self.save_state()
                self.print_waiting_instructions()
                return 0
            if state.get("status") == "COMPLETED" or state.get("current_phase") == "completed":
                self.emit("workflow COMPLETED")
                self._print_completion_summary()
                return 0
            phase = state.get("current_phase") or "spec_validation"
            if phase not in handlers:
                self.stop_phase(phase, "FAILED", f"Unknown phase: {phase}")
                return 1
            self.emit(f"phase: {phase}")
            if not ((self.state.get("phases") or {}).get(phase) or {}).get("attempts"):
                self.notify_status(
                    "phase_started", phase,
                    f"Phase {phase} started.",
                    extra={"key": "first", "status": "started"},
                )
            try:
                result = handlers[phase]()
            except CoordinatorError as exc:
                self.state["status"] = "FAILED"
                self.state["last_error"] = {"phase": phase, "reason": str(exc), "at": now_iso()}
                self.state["phases"][phase]["status"] = "FAILED"
                self.save_state()
                self.emit(f"FAILED in {phase}: {exc}")
                return 1
            action = result.get("action") if isinstance(result, dict) else None
            if action == "exit":
                return int(result.get("code", 0))
            if action == "continue":
                continue
            self.stop_phase(phase, "FAILED", "Phase handler returned no action")
            return 1

    def _print_completion_summary(self):
        mr = {}
        mr_path = self.run_dir / "outputs" / "mr_creation" / "merge-request.json"
        if mr_path.is_file():
            try:
                mr = read_json(mr_path)
            except Exception:
                mr = {}
        receipt = {}
        rcpt_path = self.run_dir / "outputs" / "notification" / "notification.json"
        if rcpt_path.is_file():
            try:
                receipt = read_json(rcpt_path)
            except Exception:
                receipt = {}
        print("", flush=True)
        print(f"Status: COMPLETED ({self.run.get('issue_ref')})", flush=True)
        if mr.get("url"):
            print(f"{mr.get('kind', 'MR/PR')}: {mr.get('url')}", flush=True)
        if receipt:
            print(f"Notification: {receipt.get('provider')} HTTP {receipt.get('http_status')}", flush=True)
        print(f"Artifacts: {self.run_dir}", flush=True)

    def init_state(self):
        self.save_state()
        self.event("state_initialized")


def acquire_lock(factory):
    import fcntl
    lock_file = open(factory.lock_path, "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        lock_file.close()
        raise CoordinatorError(
            f"Another coordinator is already running for {factory.run_dir}"
        ) from exc
    return lock_file


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "run", "resume", "status"):
        sp = sub.add_parser(name)
        sp.add_argument("--run-dir", required=True)
    resume = sub.choices["resume"]
    resume.add_argument("--decision", choices=["approve", "reject"], default=None)
    resume.add_argument("--answer", default=None)
    resume.add_argument("--answer-file", default=None)
    resume.add_argument("--retry", action="store_true")
    resume.add_argument("--reopen-sdd", action="store_true")
    args = parser.parse_args()

    try:
        factory = Factory(args.run_dir)
    except Exception as exc:
        print(f"Error: could not load run state: {exc}", file=sys.stderr)
        return 2

    if args.command == "status":
        print(json.dumps({
            "status": factory.state.get("status"),
            "current_phase": factory.state.get("current_phase"),
            "pending_gate": factory.state.get("pending_gate"),
            "last_error": factory.state.get("last_error"),
            "phases": {
                name: {
                    "status": data.get("status"),
                    "attempts": len(data.get("attempts") or []),
                    "failures": data.get("failures", 0),
                }
                for name, data in (factory.state.get("phases") or {}).items()
            },
        }, indent=2))
        return 0

    try:
        lock = acquire_lock(factory)
    except CoordinatorError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    try:
        if args.command == "init":
            factory.init_state()
            return 0
        if args.command == "resume":
            if args.reopen_sdd:
                try:
                    factory.reopen_sdd()
                except CoordinatorError as exc:
                    print(f"Error: {exc}", file=sys.stderr)
                    return 2
                return 0
            if factory.state.get("status") == "COMPLETED":
                factory.emit("workflow already COMPLETED")
                factory._print_completion_summary()
                return 0
            answer = args.answer
            if args.answer_file:
                with open(args.answer_file, encoding="utf-8") as handle:
                    answer = handle.read().strip()
            if factory.state.get("pending_gate"):
                resolution = None
                if answer:
                    resolution = answer
                elif args.decision == "approve":
                    resolution = "approve"
                elif args.decision == "reject":
                    resolution = "reject"
                try:
                    factory.resolve_human_gate(
                        decision=args.decision, resolution=resolution,
                        retry_after_block=args.retry,
                    )
                except CoordinatorError as exc:
                    print(f"Error: {exc}", file=sys.stderr)
                    return 2
                if factory.state.get("status") == "BLOCKED":
                    err = factory.state.get("last_error") or {}
                    print(f"Status: BLOCKED ({err.get('reason', '')})", file=sys.stderr)
                    return 1
            elif args.retry or factory.state.get("status") in ("BLOCKED", "FAILED"):
                if not args.retry:
                    err = factory.state.get("last_error") or {}
                    print(
                        f"Run is {factory.state.get('status')}: {err.get('reason', '')}\n"
                        "Use --retry to retry the current phase.",
                        file=sys.stderr,
                    )
                    return 1
                factory.state["status"] = "IN_PROGRESS"
                phase = factory.state.get("current_phase") or "spec_validation"
                ps = factory.state["phases"][phase]
                ps["status"] = "pending"
                ps["failures"] = 0
                ps["last_feedback"] = None
                if phase in ("implementation", "testing", "mr_creation", "notification"):
                    ps["active_attempt"] = None
                factory.save_state()
                factory.emit(f"retrying phase {phase}")
        elif args.command == "run":
            if factory.state.get("status") in ("BLOCKED", "FAILED"):
                err = factory.state.get("last_error") or {}
                print(
                    f"Status: {factory.state.get('status')} ({err.get('phase')}: {err.get('reason')})",
                    file=sys.stderr,
                )
                return 1
            if factory.state.get("pending_gate"):
                factory.print_waiting_instructions()
                return 0
            factory.save_state()
        return factory.drive()
    finally:
        try:
            lock.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
