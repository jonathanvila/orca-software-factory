# Orca adapter

This directory contains Orca-specific glue. The factory workflow, contracts, agent instructions and deterministic coordinator live outside this directory (`factory-spec/`, `scripts/`).

## Global configuration, multiple projects

The factory repository holds the process definition, agent instructions, contracts, policies, coordinator and per-run state (`.factory/runs/<repo-id>/<issue>/`). It is **not** copied into application repositories.

There is **no per-project configuration**. One global `config/factory.env` holds the factory's own service credentials and provider settings; process environment variables override file values and `FACTORY_ENV_FILE` can point to another file:

- The SCM git remote of the target working folder is selected in this order: `--remote NAME` flag, per-repo `git config factory.remote NAME`, `FACTORY_GIT_REMOTE` (comma-separated preference list), the upstream remote of the checked-out branch, `origin`, or the only remote mapping to a provider. `GITHUB_HOST` / `GITLAB_BASE_URL` identify the hosts; the matching `GITHUB_TOKEN` / `GITLAB_TOKEN` is used.
- Issue tracker is selected from the issue ID: `PROJ-123` -> Jira (global `JIRA_BASE_URL` / `JIRA_TOKEN` / optional `JIRA_EMAIL`); `42` or `#42` -> GitHub Issues in the GitHub origin repo (global `GITHUB_TOKEN`). `--tracker jira|github` overrides inference. GitLab remotes have no GitHub Issues, so use a Jira issue.
- Notification channel is global: `NOTIFICATION_PROVIDER=teams|google_chat|telegram` (or inferred when only one channel is configured). Telegram uses `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` and works with a personal account; optional `TELEGRAM_API_BASE_URL` overrides the Bot API root.
- Runtime tuning (retries, backoff, timeouts, test allowlist, git author, model overrides) is documented in `config/factory.env.example`.

Example:

```bash
./adapters/orca/bin/factory-start \
  --workdir ~/workspace/simple-pos \
  --issue 1
```

`--objective` is optional (defaults to the issue reference/title), as are `--tracker` and `--sdd`.

## Product Owner SDD intake

A Product Owner can create a Jira issue and attach a Markdown SDD with screenshots without repository access. If the developer runs `factory-start --workdir <clone> --issue PROJ-123` and no local SDD is supplied or discovered, the factory imports the latest Jira `.md` or `.markdown` attachment and all image attachments. Use `--sdd-attachment NAME` to select a filename when there are several distinct Markdown attachments.

The `sdd_author` agent drafts the full SDD in `specs/PROJ-123/spec.md`, preserving the Product Owner's business content and marking every proposed technical statement with `[AI proposal: confirm]`. The developer must amend the draft, confirm or edit every marker and remove them all before approval. Approval freezes the SDD and screenshots, attaches the approved SDD back to Jira and continues validation. The approved SDD and screenshots are committed in the implementation branch for the factory's MR/PR.

An explicit `--sdd PATH` or a discovered local SDD keeps local mode: the `sdd_drafting` phase is `SKIPPED` and validation starts immediately. `JIRA_SDD_WRITEBACK` defaults to `true`; the Jira service account needs permission to add attachments and comments. Set `JIRA_SDD_WRITEBACK=false` to disable write-back. For GitHub issues the PO's business SDD is a comment starting with `<!-- orca-factory:business-sdd -->` or a `<ISSUE>-SDD.md` upload (`--sdd-comment ID` overrides); approval is written back as an `<!-- orca-factory:approved-sdd sha256=... -->` comment unless `GITHUB_SDD_WRITEBACK=false`.

## One-command end-to-end flow

`factory-start` is the single entry point for the complete workflow:

1. loads `config/factory.env` (or `FACTORY_ENV_FILE`);
2. selects the git remote (order above) and derives provider, host, repository path and run namespace (`<host>__<path-with-__>`); the chosen remote is recorded as `scm_remote` in `run.json` and used for the MR/PR push;
3. locates the SDD (`--sdd` override, or conventional paths via `scripts/find_sdd.py` — numbered `NNN-*.md` files only count when their content references the issue); when none exists for a Jira issue, attachment mode is selected;
4. fetches the issue via `scripts/fetch_issue.py`; in PO-SDD mode, imports the Jira SDD and images with `scripts/jira_sdd.py` or the GitHub business-SDD comment/upload and images with `scripts/github_sdd.py`;
5. freezes the issue snapshots and, in local mode, the SDD snapshot/hash in `.factory/runs/<repo-id>/<issue>/inputs/`;
6. creates an Orca Run and `run.json`, initialises `state.json` and refuses to create a duplicate Run if `run.json` already exists;
7. launches `scripts/factory_coordinator.py` (exec'd so signals release its lock cleanly).

The coordinator drives every phase, pausing for human gates and resuming later:

- `sdd_drafting` in Jira attachment mode: drafts a full SDD in the target repository and waits for developer approval; skipped for local SDDs;
- `spec_validation`, `feasibility`, `planning` (human approval of the plan and hash before implementation);
- `implementation` in a dedicated Orca worktree/branch created with `orca-ide worktree create --repo path:<repo> --name ... --branch ... --setup skip --no-parent`, with coordinator-captured commits and diff;
- `testing` by a deterministic runner using the approved plan's allowlisted `test_commands` (shell metacharacters rejected; failures loop back to implementation);
- `independent_review` with bounded remediation cycles;
- `mr_creation` after explicit human approval, pushing the branch and creating an idempotent GitHub PR / GitLab MR via `scripts/publish_scm.py` with a full traceability description;
- `notification` via `scripts/notify.py` with an idempotent `notification.json` receipt.

For each worker phase the coordinator creates an Orca Task (`task-create --spec-file ...`), launches a worker (`worker-start --task ... --run ... --agent ... [--model ...] --worktree path:...`; `--model` is omitted for agents without model selection, e.g. `FACTORY_AGENT_CLI=devin`), polls `worker-show` / `task-list`, validates output contracts and evidence, and persists attempts/receipts. On restart it discovers existing Tasks/dispatches by deterministic title and adopts them instead of duplicating work.

`factory-start --no-worker` only freezes snapshots and initialises the Run/state without running the coordinator.

Use `factory-resume` (or the backward-compatible `start-spec-validator` alias) to continue:

```bash
# approve plan or MR/PR publication
./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue 1 --approve
# reject with reason
./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue 1 --reject --answer "reason"
# answer blocking questions
./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue 1 --answer "answer"
# or --answer-file PATH; retry failed phase after fixing config:
./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue 1 --retry
```

Without flags, `factory-resume` resumes an interrupted run or picks up a gate already resolved directly in Orca. A pending gate can be listed/viewed with Orca's orchestration commands.

Before implementation in Jira attachment mode, reopen the SDD for amendment and approval with `factory-resume --reopen-sdd`. This clears downstream validation/planning results. Jira write-back is best-effort and can be disabled with `JIRA_SDD_WRITEBACK=false`.

Run status: `python3 scripts/factory_coordinator.py status --run-dir .factory/runs/<repo-id>/<issue>`.

Run artefacts include `run.json`, `state.json`, `events.jsonl`, `inputs/`, `outputs/<phase>/`, `outputs/history/`, `tasks/`, `receipts/` and `approved/`. Tokens and webhook URLs are never written to artefacts or passed in command-line arguments (push auth uses git config environment variables).

## Dashboard

`adapters/orca/bin/factory-dashboard` (backed by `scripts/factory_dashboard.py`) serves a read-only local web UI with the live progress of factory runs. It reads run artefacts (`run.json`, `state.json`, `events.jsonl`, `inputs/`, `outputs/`, `tasks/`, `receipts/`, `approved/`) and, best-effort, queries `orca-ide orchestration task-list` / `worker-list` for the Orca Run id.

Usage:

```bash
./adapters/orca/bin/factory-dashboard                        # overview of all runs
./adapters/orca/bin/factory-dashboard --run-dir .factory/runs/<repo-id>/<issue>
./adapters/orca/bin/factory-dashboard --workdir ~/workspace/simple-pos --issue 1
./adapters/orca/bin/factory-dashboard --port 8765 --no-open
```

Options: `--run-dir`, `--workdir`/`--issue`, `--host`, `--port` (default 8765; `--port 0` picks a free port), `--open`, `--verbose`. When `orca-ide` is on PATH and the `ORCA_TERMINAL_HANDLE` environment variable is set, `--open` (the default in that case) opens the dashboard in a tab of Orca's embedded browser via `orca-ide browser tab create`. If a dashboard for this factory is already answering on the port, the command prints the existing URL (and opens it with `--open`) instead of starting a second instance.

The UI shows all runs live. The "All runs" overview (the default view) lists every run under `.factory/runs` — including runs started after the dashboard — with status, current phase, last update and a "Needs you" badge for pending human gates; the header counts total/active/attention runs. Selecting a run shows its global status and progress %, the phase pipeline with per-phase status/attempts/reports (summary, findings, questions, artefact links), the active attempt with its Orca task/dispatch, Orca workers and task states, artefacts, the events timeline, and the copyable `factory-resume` commands for pending human gates (approve/reject/answer/answer-file/retry).

The "Human action required" card can also act directly: Approve / Reject-with-reason / Send-answers on gates, and a Retry button on BLOCKED/FAILED runs. Actions POST to `/api/action` and spawn `factory-resume` detached (its log is recorded under `<run>/actions/` and tailed live in the card). This is only enabled when the dashboard is bound to a loopback host and started from an Orca terminal (`ORCA_TERMINAL_HANDLE` or `ORCA_CLI_COMMAND` set); requests must carry the per-process `X-Factory-Token` injected into the served page and a matching Host/Origin. Disabled controls explain why and the copy-paste commands stay as a fallback.

Endpoints: `/` (UI), `/api/runs`, `/api/state?run=<id>`, `/api/artifact?run=<id>&rel=<path>`, `/api/action` (POST), `/api/health`.

The coordinator posts a step notification to the configured channel on every step status change (phase started/retried, attempt failed, phase completed, gate created/resolved, blocked/failed, review/testing loops); `FACTORY_NOTIFY_STEPS` (`all` default, comma list, or `none`) filters them.

Focused tests: `python3 tests/test_factory_dashboard.py`.

## Orca CLI facts used

The Orca CLI is resolved in this order (`factory_resolve_orca_cli` in `scripts/factory-common.sh`, mirrored in the Python scripts): `FACTORY_ORCA_CLI`, `ORCA_CLI_COMMAND` (exported inside Orca sessions), `orca-dev` (Orca dev checkouts), then `orca-ide` on Linux — never bare `orca` outside an Orca terminal, since that is the GNOME screen reader — and `orca` on macOS/other platforms (with an `orca-ide` fallback, and an `orca` fallback on Linux when `ORCA_TERMINAL_HANDLE` is set).

Verified against Orca CLI 1.4.x (`orca-ide` on Linux, `orca` on macOS):

- `orchestration run-create --objective ... --json` -> `result.runId`
- `orchestration task-create --spec-file ... --task-title ... --run ... --json` -> `result.taskId`
- `orchestration task-list --run ... --full --json` -> `result.tasks` (worker result is a JSON string)
- `orchestration worker-start --task ... --agent ... --model ... --worktree path:... --timeout-ms ... --json` -> `result.dispatchId`
- `orchestration worker-show --dispatch ... --json` -> `result.state` (`succeeded` / `failed` etc.); Workers call `worker_done` automatically when finished.
- `orchestration worker-show --dispatch ... --json --full` -> `result.projection.stage.activity` (`done` / `working` / `idle` / `unknown`): when the turn ended but `worker_done` never arrived (e.g. a terminal worker whose shell commands are denied), the coordinator completes the attempt by its outputs — after `FACTORY_WORKER_IDLE_GRACE_SECONDS` idle it validates the phase's primary output JSON, then stops the worker with `worker-stop`; after `FACTORY_WORKER_IDLE_FAIL_SECONDS` without valid outputs the attempt fails. `FACTORY_ACCEPT_OUTPUTS_WITHOUT_DONE=0` disables this fallback.
- `orchestration gate-create --task ... --question ... [--options JSON] --json` -> `result.gateId`
- `orchestration gate-list --run ... --json`, `orchestration gate-resolve --id ... --resolution ... --json`
- Top-level `orca-ide worktree ps --json`, `orca-ide repo add --path ... --json`, `orca-ide worktree create ... --json`

Do not assume the runtime understands `factory-spec/workflows/issue-to-mr.yaml`; the coordinator interprets that contract and performs the corresponding operations.

## Tests

`python3 tests/test_factory_e2e.py` exercises the flow with a stateful fake `orca-ide`, a real temporary git repo/bare remote and mock HTTP endpoints for GitHub, GitLab, Jira, Google Chat, Teams and Telegram, including human gates, review cycles, test loops, notifications, restarts and idempotency.

`python3 tests/test_factory_dashboard.py` covers the dashboard payload (archived report discovery, phase/report assembly, resume command generation) and its HTTP endpoints.
