# AI Software Factory — Orca POC

Turns an issue (Jira or GitHub Issues) plus its SDD (Software Design Description, Markdown) into a GitLab MR or GitHub PR. AI agents implement, test and review the change. Humans approve at key gates, and a notification goes to Teams, Google Chat or Telegram.

- **Runtime:** Orca IDE as the orchestration engine, OpenCode (`opencode2`) as the agent CLI. Orca-specific code is isolated in `adapters/orca/`. The core (workflow, agents, contracts, SDD, policies) stays runtime-agnostic.
- **Configuration:** one global `config/factory.env` with the factory's own credentials, and no per-project configuration. The SCM comes from the target repository's `origin`, and the tracker is inferred from the issue ID.
- **Status:** implemented end to end and covered by integration tests (simulated Orca and HTTP, real git). Real-service validation is still pending (see [Limitations](#9-limitations)).

## 1. Workflow

```mermaid
flowchart TD
    A["Issue + SDD"] -->|Jira attachment, no local SDD| A1["0. SDD drafting + approval"]
    A -->|Local SDD| B["1. Spec validation"]
    A1 --> B
    B -->|PASS| C["2. Feasibility"]
    B -->|QUESTIONS| H["Wait for human"]
    B -->|FAIL| X["Blocked"]
    H --> B
    C -->|PASS| D["3. Plan"]
    C -->|QUESTIONS| H
    C -->|BLOCKED| X
    D -->|READY| E["Human approves plan"]
    D -->|QUESTIONS| H
    E --> F["4. Implementation (worktree)"]
    F --> G["5. Tests"]
    G -->|FAIL| F
    G -->|PASS| I["6. Independent review"]
    I -->|CHANGES_REQUESTED| F
    I -->|APPROVED| J["7. Human approves, MR/PR created"]
    J --> K["8. Notification"]
    K --> L["COMPLETED"]
```

### 1.1 Who does what

🟦 **Human**: Product Owner, developer (operator), MR/PR reviewer · 🟩 **AI agent**: OpenCode worker in Orca, with instructions in `factory-spec/agents/` · 🟧 **Deterministic**: scripts with no LLM

The coordinator (`scripts/factory_coordinator.py`) drives every step. It launches agents, validates their outputs and evidence, persists state, and opens a human gate when a decision is needed. At a gate it exits, and the developer continues the run with `factory-resume`.

The command examples use issue `PROJ-123` and the clone `~/workspace/simple-pos`, and run from the factory directory.

| # | Step (phase id) | Who | Type | What happens | Output / next |
|---|---|---|---|---|---|
| P | Write business SDD (optional) | Product Owner, with Devin `jira-sdd` skill | 🟦 Human + 🟩 AI assistant | Interviews the PO and attaches `PROJ-123-SDD.md` plus screenshots to Jira. Only needed when there is no local SDD.<br>**Command (in Devin):** `/jira-sdd PROJ-123` | Jira attachment |
| S1 | Start the run | Developer | 🟦 Human | Starts the whole workflow for one issue.<br>**Command:** `./adapters/orca/bin/factory-start --workdir ~/workspace/simple-pos --issue PROJ-123` | — |
| S2 | Intake | `factory-start` | 🟧 Deterministic | Loads config, resolves SCM from `origin`, freezes the issue snapshot, freezes the local SDD (or imports the Jira attachment), creates the Orca Run, starts the coordinator. | `inputs/`, `run.json` |
| 0 | SDD drafting (`sdd_drafting`, Jira attachment mode only) | `sdd_author` (`sdd-author.md`) | 🟩 AI agent | Drafts a full SDD in `specs/<ISSUE>/spec.md` from the PO's SDD and screenshots. Technical proposals are marked `[AI proposal: confirm]`. | Draft SDD |
| 0-G | SDD approval gate | Developer | 🟦 Human | Edits `specs/PROJ-123/spec.md` and removes every `[AI proposal: confirm]` marker, then approves. Rejecting triggers an AI redraft. Approval freezes the SDD and attaches it to Jira.<br>**Approve:** `./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue PROJ-123 --approve`<br>**Reject:** `… --reject --answer "Discount rules are missing"` | `inputs/sdd.md` |
| 1 | Spec validation (`spec_validation`) | `spec_validator` (`spec-validator.md`) | 🟩 AI agent | Checks that the issue and SDD are complete, coherent and verifiable. | `PASS` → 2 · `QUESTIONS` → human · `FAIL` → blocked |
| 2 | Feasibility (`feasibility`) | `architect` (`feasibility-architect.md`) | 🟩 AI agent | Read-only repository analysis: impact, risks, blockers, backed by evidence. | `PASS` → 3 · `QUESTIONS` → human · `BLOCKED` |
| 3 | Planning (`planning`) | `architect` (`technical-planner.md`) | 🟩 AI agent | Ordered plan: steps, affected files, risks, requirement traceability and `test_commands`. | `READY` → 3-G · `QUESTIONS` → human |
| Q | Answer questions (after 1, 2 or 3 returns `QUESTIONS`) | Developer | 🟦 Human | Reads the printed questions (also shown in the dashboard) and answers them. The same phase then re-runs with the answers.<br>**Command:** `./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue PROJ-123 --answer "Refunds are out of scope"`<br>(or `--answer-file answers.md`) | Re-runs the phase |
| 3-G | Plan approval gate | Developer | 🟦 Human | Reviews `.factory/runs/<repo-id>/PROJ-123/outputs/planning/technical-plan.md`. Approving starts implementation, rejecting blocks the run. The plan hash is recorded.<br>**Approve:** `./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue PROJ-123 --approve`<br>**Reject:** `… --reject --answer "Use the existing PriceService"` | Approved plan |
| 4a | Branch + worktree | Coordinator, via Orca | 🟧 Deterministic | Creates a worktree on branch `factory/<issue>-<run>` from `DEFAULT_BASE_BRANCH` (`main`). The developer's checkout is untouched. | Worktree + branch |
| 4b | Implementation (`implementation`) | `developer` (`developer.md`) | 🟩 AI agent | Implements the approved plan with tests, without expanding scope. It never commits, pushes or publishes. | Code changes |
| 4c | Commit | Coordinator | 🟧 Deterministic | `git add -A` and commit as `FACTORY_GIT_AUTHOR_NAME/EMAIL` (`Factory: implement <ISSUE> (attempt N)`). Rejects an empty diff and captures the diff. | Commits, `diff.patch` |
| 5 | Testing (`testing`) | Coordinator test runner | 🟧 Deterministic | Runs the plan's `test_commands` in the worktree, limited by `FACTORY_TEST_ALLOWLIST`; inline-code interpreter calls are rejected and a detected test count of 0 fails. `FACTORY_REQUIRE_TEST_EVIDENCE=1` also fails exit-0 commands with unrecognised output. | `PASS` → 6 · `FAIL` → 4b |
| 6 | Independent review (`independent_review`) | `independent_reviewer` (`independent-reviewer.md`, different model) | 🟩 AI agent | Reviews the diff and test evidence against the issue, SDD, feasibility report and plan. Findings are `critical`…`info`; `APPROVED` is rejected with unresolved `FACTORY_REVIEW_BLOCKING_SEVERITIES` findings (default `critical,high`), missing SDD requirement IDs, or evidence not citing changed files. It never fixes code. | `APPROVED` → 7-G · `CHANGES_REQUESTED` → 4b (max 2 cycles) |
| 7-G | MR/PR approval gate | Developer | 🟦 Human | Checks the review result and branch. Approving publishes. Rejecting blocks the run and nothing is pushed.<br>**Approve:** `./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue PROJ-123 --approve`<br>**Reject:** `… --reject --answer "Not ready to publish"` | — |
| 7 | Push + MR/PR (`mr_creation`) | Publisher (`scripts/publish_scm.py`) | 🟧 Deterministic | Pushes the branch to `origin`. Creates the MR/PR, or reuses one that already exists for the branch. The description covers the issue link, SDD hash, requirements covered, tests, review outcome, risks and an estimate of review effort. | `merge-request.json` |
| 8 | Notification (`notification`) | Notifier (`scripts/notify.py`) | 🟧 Deterministic | Posts the MR/PR link and status to Teams, Google Chat or Telegram. Idempotent receipt. | `notification.json` → `COMPLETED` |
| R | Review and merge | Human reviewer | 🟦 Human | Reviews and merges the MR/PR from the notification link. The factory never merges.<br>**Command (or use the web UI):** `glab mr merge <id>` (GitLab) · `gh pr merge <number>` (GitHub) | Merged change |

**Push authentication:** with an HTTPS `origin`, the factory token is sent as an HTTP header, never in argv or logs. With an SSH `origin`, the host's SSH keys are used.

### 1.2 Human commands

All commands are run from the factory directory. `factory-resume` takes `--workdir <clone> --issue <ID>` plus:

| Situation | Flag |
|---|---|
| Approve a gate (SDD, plan, MR/PR) | `--approve` |
| Reject a gate | `--reject --answer "reason"` |
| Answer agent questions | `--answer "…"` or `--answer-file PATH` |
| Retry after fixing config or a transient failure | `--retry` |
| Reopen an approved Jira-attachment SDD (before implementation) | `--reopen-sdd` |
| Resume after an interruption, or pick up a gate resolved in Orca | *(no flag)* |

- Waiting for a human never consumes retries. Waits do not expire automatically.
- Read-only status: `python3 scripts/factory_coordinator.py status --run-dir .factory/runs/<repo-id>/<issue>`.
- `start-spec-validator` is a compatibility alias for `factory-resume`.

## 2. SDD — functional source of truth

**Selection order:**
1. `--sdd PATH`.
2. Otherwise a file in the working folder: `specs/<ISSUE>/spec.md`, `specs/<ISSUE>.md`, `docs/specs/<ISSUE>.md`, `docs/specs/<ISSUE>/spec.md`. For numeric GitHub issues, a unique `specs/NNN-*.md` or `docs/specs/NNN-*.md` also matches (e.g. issue 1 → `001-*.md`).
3. Otherwise (Jira only) the latest `.md` attachment, or the one named with `--sdd-attachment NAME`, plus its images. This is **attachment mode**. With GitHub Issues, a missing SDD is an error.

**Rules:**
- The template is `factory-spec/sdd/spec-template.md`. Requirements (`FR-nnn`) and acceptance criteria (`AC-nnn`) have stable IDs. Irrelevant sections may be marked `N/A` with a reason.
- The SDD is frozen at start (local mode) or on developer approval (attachment mode). Review uses exactly that snapshot, and changes to the SDD during a run are detected.
- In attachment mode the agent must not invent business rules. The approved SDD and screenshots are committed under `specs/<ISSUE>/` in the MR/PR and attached back to Jira, unless `JIRA_SDD_WRITEBACK=false`. The Jira account needs attachment and comment permissions.
- **PO workflow without the factory:** copy `.devin/skills/jira-sdd/` to `~/.config/devin/skills/` and run `/jira-sdd PROJ-123` in Devin with the Jira MCP. Always use the name `PROJ-123-SDD.md` so new uploads become versions.

## 3. Architecture

```text
Issue (Jira / GitHub) ─► Factory Core (workflow, contracts, agents, SDD, policies)
                              │
                              ▼
                     Orca adapter: Runs · Tasks · Workers · Gates · Worktrees · OpenCode
                              │
                              ▼
               GitLab MR / GitHub PR (from origin) ─► Teams / Google Chat / Telegram
```

- `factory-spec/workflows/issue-to-mr.yaml` is this project's own contract, not an Orca workflow. The coordinator implements it.
- An Orca Run is only a namespace and inbox. The coordinator creates Tasks, launches workers, verifies results and chooses the next step.
- Validation, feasibility and planning run against the target working folder. Implementation and review use the dedicated worktree. Role files and snapshots are passed by absolute path.

**Reference environment:** openSUSE Linux, Orca IDE 1.4.319 (`orca-ide`), Orca agent `opencode2`, OpenCode 2.4.5. Check compatibility before using other versions.

## 4. Models

These are free OpenCode models, defined in `factory-spec/models.yaml`. Override one with `FACTORY_<ROLE>_MODEL`, e.g. `FACTORY_DEVELOPER_MODEL`.

| Role | Model |
|---|---|
| `spec_validator` | `opencode/hy4-flash-free` |
| `architect` (also used for SDD drafting) | `opencode/deepseek-v4.1-flash-free` |
| `developer` | `opencode/big-pickle` |
| `independent_reviewer` | `opencode/nemotron-3.5-super-vl-free` |

- These are starting points, not benchmarks. Free catalogues and quotas change, so check `opencode models` on the worker host.
- The reviewer uses a different model from the same provider. That gives model separation, not provider independence, so use human review for high-risk changes.
- `models.yaml` also defines a `coordinator` model. It is only a fallback for unmapped phases, because the coordinator itself is deterministic.

## 5. State, recovery and limits

```text
.factory/runs/<repo-id>/<issue>/
  run.json  state.json  events.jsonl          # metadata, resumable state, event log
  inputs/   (issue.json, issue.md, sdd.md, po-sdd.md, assets/)
  outputs/<phase>/  outputs/history/          # current and per-attempt artefacts
  tasks/  receipts/  approved/                # worker specs, Orca receipts, approved plan + hash
```

- `<repo-id>` is `<host>__<path>`, which avoids collisions between repositories with the same issue number.
- Recovery is idempotent. Re-running reuses existing Tasks, dispatches and receipts and never duplicates workers, MRs or notifications. Operations with an unknown result are inspected, not blindly repeated.
- Defaults (`factory-spec/policies/`, overridable via env): 3 attempts per phase, 2 review cycles, 45 min phase timeout, 24 h run timeout, 72 h human wait (informational only).

## 6. Security

- Secrets stay in `config/factory.env` (gitignored) or a secret manager, never in prompts, SDDs or git. Service accounts use least privilege.
- Changes are made in isolated worktrees. Tests come from an allowlist with shell metacharacters rejected. Human approval is required before publishing.
- Issues, repository content and agent output are treated as untrusted. The implementing agent never approves its own work.
- A worktree is **not** a sandbox: repository code runs with the host's permissions.

## 7. Getting started

**Prerequisites:** the reference environment above, plus `git`, `jq`, `python3` and `sha256sum`. You also need a target repository whose `origin` is on GitHub or GitLab, and the factory credentials. Orca orchestration may need its experimental feature enabled.

```bash
cp config/factory.env.example config/factory.env   # then fill in values
./scripts/preflight.sh                              # environment checks

./adapters/orca/bin/factory-start --workdir ~/workspace/simple-pos --issue 1         # GitHub issue #1
./adapters/orca/bin/factory-start --workdir ~/workspace/simple-pos --issue PROJ-123  # Jira issue
```

`factory-start` options: `--sdd PATH`, `--sdd-attachment NAME`, `--tracker jira|github`, `--objective TEXT`, `--no-worker` (prepare the run without starting the coordinator). A GitLab `origin` requires a Jira issue. Do not copy `factory-spec/` or `adapters/` into the target repository.

### 7.1 Configuration (`config/factory.env`)

The file is read as `KEY=VALUE` and never executed. Values already set in the environment win, and `FACTORY_ENV_FILE` changes the path.

| Variable | Purpose |
|---|---|
| `GITHUB_TOKEN`, `GITHUB_HOST`, `GITHUB_API_URL` | GitHub SCM + Issues (defaults `github.com`, `https://api.github.com`) |
| `GITLAB_TOKEN`, `GITLAB_BASE_URL` | GitLab SCM |
| `JIRA_BASE_URL`, `JIRA_TOKEN`, `JIRA_EMAIL` | Jira (with `JIRA_EMAIL`: Basic auth, typical for Cloud; without: Bearer PAT) |
| `JIRA_SDD_WRITEBACK` | Attach approved SDD + comment to Jira (default `true`) |
| `NOTIFICATION_PROVIDER` | `teams`, `google_chat` or `telegram` (inferred if only one is configured) |
| `TEAMS_WEBHOOK_URL`, `GOOGLE_CHAT_WEBHOOK_URL` | Webhooks |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_API_BASE_URL` | Telegram bot |
| `DEFAULT_BASE_BRANCH` | Base branch (default `main`) |
| `FACTORY_MAX_PHASE_ATTEMPTS`, `FACTORY_MAX_REVIEW_CYCLES`, `FACTORY_BACKOFF_SECONDS` | Retry limits and backoff (e.g. `10,30,90`) |
| `FACTORY_POLL_INTERVAL_SECONDS`, `FACTORY_PHASE_TIMEOUT_SECONDS`, `FACTORY_WORKER_START_TIMEOUT_SECONDS` | Polling and timeouts |
| `FACTORY_TEST_ALLOWLIST`, `FACTORY_TEST_COMMAND_TIMEOUT_SECONDS` | Test executable allowlist and per-command timeout |
| `FACTORY_NOTIFY_TIMEOUT_SECONDS`, `FACTORY_MAX_ATTACHMENT_BYTES` | Notification timeout, Jira attachment size limit (default 20 MiB) |
| `FACTORY_GIT_AUTHOR_NAME`, `FACTORY_GIT_AUTHOR_EMAIL` | Identity for the coordinator's commits |
| `FACTORY_AGENT_CLI` | Orca agent (default `opencode2`) |

**Telegram setup:** create a bot with `@BotFather` (`/newbot`) and use its token. Message the bot, read `chat.id` from `https://api.telegram.org/bot<TOKEN>/getUpdates`, then set `TELEGRAM_CHAT_ID` and `NOTIFICATION_PROVIDER=telegram`. `scripts/notify.py --env-file … --title … --text … --output …` can also be run manually.

### 7.2 Dashboard

```bash
./adapters/orca/bin/factory-dashboard [--workdir <clone> --issue <ID> | --run-dir <dir>] [--port 8765] [--open]
```

A local, read-only web UI. One dashboard shows all factory runs live: an "All runs" overview lists every run under `.factory/runs` with status, phase and a "Needs you" badge when a gate or answer is pending; selecting a run opens the detail view with phases, attempts, reports, workers, artefacts, the event timeline and ready-to-copy `factory-resume` commands for pending gates. Runs are rediscovered on every request, so runs started after the dashboard appear automatically, and re-running `factory-dashboard` reuses the already-running instance instead of binding another port. API: `/api/runs`, `/api/state`, `/api/artifact`, `/api/health`.

### 7.3 Tests

```bash
python3 -m py_compile scripts/*.py
for f in adapters/orca/bin/* scripts/factory-common.sh; do bash -n "$f"; done
python3 tests/test_factory_e2e.py
python3 tests/test_factory_dashboard.py
```

The e2e suite uses simulated `orca-ide`, real git with a bare remote, and simulated HTTP providers. It covers happy paths for every provider combination, questions, review cycles and their exhaustion, test failure loops, rejections, SDD change detection, `--no-worker` with resume, restart without duplicates, worker retries and allowlist enforcement.

## 8. Repository layout

```text
factory-spec/   agents/ · workflows/issue-to-mr.yaml · contracts/ · policies/ · sdd/ · models.yaml
adapters/orca/  bin/factory-start · factory-resume · factory-dashboard · start-spec-validator
scripts/        factory_coordinator.py · publish_scm.py · notify.py · fetch_issue.py · find_sdd.py · jira_sdd.py · factory_dashboard.py · preflight.sh · factory-common.sh
config/         factory.env.example
tests/          test_factory_e2e.py · test_factory_dashboard.py
examples/       sample-jira-123/spec.md
.factory/runs/  run state (per repository and issue)
```

## 9. Limitations

- Not yet validated against real GitHub, GitLab, Jira, Teams, Google Chat or Telegram (permissions, rate limits, SSO, proxies), or against real Orca/OpenCode models and quotas.
- Human waits do not expire or escalate. That needs an external mechanism.
- `.factory/runs/` and worktrees/branches are never cleaned up. Retention and backups are still to be defined.
- No aggregated metrics or cost tracking. Only the Orca adapter exists.
- Out of scope: automatic deployment, merging without a human, and silently resolving ambiguous requirements.

## 10. Roadmap

| Milestone | Status |
|---|---|
| 1–4: Orchestration, human-in-the-loop, engineering workflow, independent review | Implemented |
| 5: Integrations (Jira/GitHub Issues, GitLab/GitHub, Teams/Google Chat/Telegram) | Implemented; real validation pending |
| 6: Hardening (recovery, events, security, failure tests) | Implemented; sandbox, observability and retention pending |
| 7: Second runtime adapter (portability) | Pending |

---

**Guiding principle:** the factory is an engineering process, not a prompt chain. Requirements are traceable, decisions explicit, work isolated, results backed by evidence and independently reviewed, and humans approve at the right points. The goal is a verifiable, reviewable change, not the fastest possible code.
