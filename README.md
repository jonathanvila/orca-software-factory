# AI Software Factory — Orca POC

> **Purpose:** turn an issue (from Jira or GitHub Issues) and its SDD specification into a GitLab Merge Request or GitHub Pull Request, implemented, tested and reviewed by AI agents, with human intervention when needed and a final notification in Microsoft Teams or Google Chat.

This document explains the problem the project solves, its architecture, workflow, design decisions, agent responsibilities, current configuration and the planned path for evolving the POC into a more complete solution.

---

## 1. Executive summary

The AI Software Factory automates, in a controlled way, the cycle from a software change request to a code proposal ready for human review.

The input is a **Jira or GitHub Issues** issue and an **SDD (Software Design Description)** in Markdown. A local SDD can be supplied by the developer, or a Product Owner without repository access can attach the business SDD and screenshots to Jira. In attachment mode, an AI agent drafts the technical sections for developer amendment and approval before the factory validates the specification, assesses feasibility, prepares a technical plan, implements the change in an isolated environment, runs tests and submits the result for independent review. If all quality gates are passed, it prepares a Merge Request/Pull Request in GitLab or GitHub and sends a notification through Microsoft Teams or Google Chat.

The solution is initially built on **Orca IDE as the orchestration engine** and **OpenCode as the agent CLI**. This choice makes it possible to produce a POC quickly by using Orca's existing capabilities: Runs, Tasks, supervised workers, dependencies, worktrees, messaging and decision gates.

**Orca must not become a dependency of the functional core.** The process definition, agent instructions, contracts, SDD, policies and quality criteria remain independent of the runtime. Orca-specific integration lives in `adapters/orca/`. Orca can be replaced by another engine in the future without redesigning the whole factory.

The factory is implemented end to end: `factory-start` creates the Run and freezes the issue snapshot; it freezes a local SDD immediately or waits for developer approval of the Jira-attachment draft before freezing that SDD. The coordinator runs and resumes the workflow (SDD drafting when needed, validation, feasibility, planning with human approval, implementation in a dedicated worktree, deterministic testing, independent review, MR/PR publication with human approval and notification). The complete flow is covered by integration tests using simulated Orca, real git and simulated HTTP endpoints; before using it with real services, credentials, permissions and provider behaviour must be validated in the target environment (see current limitations).

Configuration is **global to the entire factory**: the factory has its own credentials for all resources, and there is no per-project configuration. To run it, pass the target repository's working folder and issue ID; the repository's `origin` determines the SCM, and the issue ID determines which global tracker is used.

## 2. Objectives

### 2.1 Primary objective

Given a well-defined issue (Jira or GitHub Issues) and its SDD:

1. Validate that the request is correct, complete, coherent and verifiable.
2. Assess whether the change is feasible against the existing code.
3. Design a technical plan and resolve questions with the developer.
4. Implement the change using agents, skills, subagents and worktrees where they add value.
5. Run the relevant tests.
6. Independently review the architecture, quality and compliance with the original request.
7. Create a clear, traceable Merge Request/Pull Request in GitLab or GitHub.
8. Notify the configured channel (Microsoft Teams or Google Chat) that the MR/PR is ready for review.

### 2.2 Design objectives

- **Human-in-the-loop:** the developer can answer questions, clarify requirements and approve plans or sensitive actions. The flow must resume from where it was suspended.
- **Quality over speed:** an agent's result is never accepted solely because the agent declared that it had finished.
- **Traceability:** every decision and artefact must be traceable to the issue, the SDD version and the approved plan.
- **Resumption:** a run must be recoverable after an interruption without repeating operations or losing context.
- **Operational limits:** configure retries and timeouts for each phase, as well as global limits and review-cycle limits.
- **Isolation:** implement in separate worktrees and apply least-privilege permissions.
- **Controlled costs:** start with free models available in OpenCode and allow models to be changed through configuration.
- **Portability:** keep prompts, agents, contracts and functional logic independent of Orca.

### 2.3 Out of scope initially

The first POC does not aim to:
- deploy to production automatically;
- approve or merge MRs without human intervention;
- replace the product prioritisation process;
- accept ambiguous requirements and silently decide what the requester meant;
- guarantee that a free model will always maintain its availability, quota or quality;
- provide its own workflow engine from day one;
- support every provider, repository or Jira/GitLab configuration without adaptation.

## 3. End-to-end workflow

```mermaid
flowchart TD
    A["Issue (Jira/GitHub) + SDD Markdown"] -->|Jira attachment; no local SDD| A1["0. SDD drafting and developer approval"]
    A -->|Local SDD; skip drafting| B["1. Specification validation"]
    A1 -->|APPROVED| B
    B -->|PASS| C["2. Feasibility analysis"]
    B -->|QUESTIONS| H["Wait for human response"]
    B -->|FAIL| X["Blocked / rejected"]
    H --> B
    C -->|PASS| D["3. Technical plan"]
    C -->|QUESTIONS| H
    C -->|BLOCKED| X
    D -->|READY| E["Human approval of the plan"]
    D -->|QUESTIONS| H
    E --> F["4. Implementation in worktree"]
    F --> G["5. Tests"]
    G -->|PASS| I["6. Independent review"]
    G -->|FAIL| F
    I -->|CHANGES_REQUESTED| F
    I -->|APPROVED| J["7. MR/PR approval and creation"]
    J --> K["8. Notification (Teams/Google Chat)"]
    K --> L["COMPLETED"]
```

### Phase 0 — Product Owner SDD intake and drafting (Jira attachment mode)

The Product Owner can create the Jira issue and attach a business SDD in Markdown with screenshots, without access to the repository.

**Writing the business SDD with Devin (`jira-sdd` skill).** Product Owners do not need the factory installed. They use Devin with the Jira MCP server and the `jira-sdd` skill (`.devin/skills/jira-sdd/SKILL.md`):

1. Install the skill once by copying the `jira-sdd` folder to `~/.config/devin/skills/jira-sdd/`.
2. Run `/jira-sdd PROJ-123`.

The skill reads the ticket, any earlier `PROJ-123-SDD.md` and the screenshots. It then interviews the PO section by section: problem, goal, users, current and expected behaviour, scope, business rules (`FR-nnn`) and success criteria as Given/When/Then (`AC-nnn`). It writes the business SDD following the factory template, with technical sections left for development. After the PO's explicit confirmation, it attaches the SDD to the ticket as `PROJ-123-SDD.md`. Always using that exact name means later uploads become newer versions, which the factory picks up automatically. The PO's Jira account needs permission to add attachments.

A developer clones the application repository and runs `factory-start --workdir <clone> --issue PROJ-123`. When there is no explicit or discoverable local SDD, the factory imports the latest Jira Markdown attachment (or the filename selected with `--sdd-attachment NAME`) and all image attachments.

The `sdd_author` agent uses the Product Owner's content, screenshots, repository and SDD template to draft a complete SDD. Technical proposals are marked `[AI proposal: confirm]`; the agent must not invent business rules. The coordinator writes the draft into `specs/<ISSUE>/spec.md`, where the developer can amend it and review the screenshots under `specs/<ISSUE>/assets/`. The developer must confirm or edit every proposal and remove every marker before approving. A draft can instead be rejected with a reason to request a redraft.

On approval, the factory freezes the amended SDD and screenshots, attaches the approved SDD to Jira and continues with Phase 1. The approved SDD and screenshots are copied into the implementation worktree and committed in the factory's MR/PR. Local mode is unchanged: an explicit `--sdd PATH` or discovered local SDD skips this phase and starts at `spec_validation`.

The Jira service account needs permission to add issue attachments and comments. Set `JIRA_SDD_WRITEBACK=false` to disable the best-effort Jira write-back.

### Phase 1 — Issue and SDD validation

When the Run is created, the factory retrieves the issue from the configured global tracker (Jira or GitHub Issues) and saves an immutable issue snapshot. Local mode freezes the SDD at the same time; Jira attachment mode freezes the developer-approved SDD after the drafting gate. The validator checks that the request contains enough information for an engineering team to implement it without having to invent requirements.

Where applicable, it checks:
- problem, objective, and current/expected behaviour;
- scope and exclusions;
- identified functional requirements;
- verifiable acceptance criteria;
- non-functional requirements;
- data, API, event and compatibility changes;
- constraints, dependencies and error handling;
- testing needs;
- contradictions, assumptions and open questions.

Possible outcomes:

- `PASS`: the definition allows work to continue.
- `QUESTIONS`: a person must resolve some questions. The run is suspended.
- `FAIL`: there are fundamental contradictions or omissions. No implementation takes place.

Not every SDD section is required for every change. A section can be marked `N/A`, with an explanation.

### Phase 2 — Feasibility analysis

The architect analyses the existing repository and looks for, among other things:
- affected components and modules;
- project architecture and conventions;
- dependencies and coupling;
- impact on APIs, data and compatibility;
- security and privacy risks;
- impact on deployment, observability and operations;
- existing tests and tools;
- technical blockers or red flags.

The architect does not implement code. Conclusions must be justified with evidence: files, symbols, commands, test results or repository documentation.

### Phase 3 — Technical planning and approval

The architect prepares an ordered plan that includes:
- implementation steps;
- affected files, modules and contracts;
- API or data changes;
- compatibility and migrations;
- testing strategy;
- risks, dependencies and rollback;
- traceability between requirements and tasks.

All blocking questions must be raised before approval is requested. Implementation does not begin until a person approves the plan. The version and hash of the approved plan are saved.

### Phase 4 — Implementation

The developer agent works in a dedicated worktree, not directly in the user's working checkout.

It can use subagents and skills where useful. It must:
- follow the approved plan;
- respect repository conventions;
- implement the changes and their tests;
- avoid expanding the scope;
- stop and ask if it discovers an ambiguity or scope change;
- record modified files, commands run and limitations.

It does not create or publish the MR itself.

### Phase 5 — Testing

The tests appropriate to the project are run:
- unit tests;
- integration tests;
- Testcontainers when the project uses them or the change requires them;
- regression tests;
- E2E and security/performance tests where relevant.

The report must record commands, results and failures. A test that could not be run must not be presented as passed.

### Phase 6 — Independent review

An independent reviewer checks the result against:
- the original issue snapshot (Jira or GitHub Issues);
- the exact SDD snapshot;
- the feasibility report;
- the approved plan;
- the complete diff;
- testing evidence;
- decisions made during the run.

The reviewer must check functional accuracy, architecture, security, errors, maintainability, compatibility and the adequacy of the tests.

Outcomes:
- `APPROVED`: the flow can continue.
- `CHANGES_REQUESTED`: the work returns to implementation with specific findings.
- Findings are classified as `critical`, `high`, `medium`, `low` or `info`.

The number of review cycles is limited. The reviewer does not implement its own corrections or approve automatically just because the tests pass.

**Independence:** the POC uses different model IDs, but initially all selected models belong to the OpenCode provider. This provides model separation, not provider independence. Human review should be required for high-risk changes. A reviewer from another provider should be added at a later stage.

### Phase 7 — Merge Request / Pull Request creation

After passing the quality gates and receiving the required approval, the publisher creates the MR (GitLab) or PR (GitHub) in the repository derived from the working folder's `origin`.

The description must include:
- the issue (Jira or GitHub Issues) and a link;
- SDD revision/commit;
- requirements and acceptance criteria covered;
- a summary of the changes and affected components;
- tests run and their results;
- the independent review outcome;
- risks, limitations and migration/rollback notes;
- an indicative estimate of the time needed for human review.

The review estimate is not an objective measurement. It should be a reasoned range based on diff size, complexity, risk and the number of affected components.

Before creating the MR/PR, the publisher checks whether one already exists for that issue/branch to avoid duplicates.

### Phase 8 — Notification (Microsoft Teams, Google Chat or Telegram)

When the MR/PR has been created, a notification is sent to the configured global channel (`NOTIFICATION_PROVIDER=teams|google_chat|telegram`) with:
- the issue reference;
- the MR/PR title and URL;
- a brief summary;
- the test and review status.

The notification ID is recorded to make idempotent retries easier.

## 4. Human-in-the-loop

Human interaction must not be treated as an exceptional case or cause context to be lost.

Examples:
- the specification does not clarify behaviour for an edge case;
- the architect identifies two technical alternatives with different consequences;
- the plan requires a product decision;
- an unexpected dependency appears during implementation;
- the reviewer identifies a risk that requires explicit acceptance;
- approval is required before publishing the MR.

When a phase needs an answer:
1. the coordinator records the question, its context and any available options;
2. it creates a decision gate associated with the Task;
3. it sets the run to `WAITING_FOR_HUMAN`;
4. when an answer is received, it records it as a decision;
5. it resumes the phase or invalidates and repeats phases that depend on that decision.

Time spent waiting for a person **does not consume execution retries**. A configurable wait timeout can be used to notify or escalate, without confusing it with an agent failure.

## 5. Architecture

### 5.1 Separation between Factory Core and runtime

```text
Issue (Jira / GitHub Issues) ──┐
                                v
  Factory Core (contracts, states, policies, SDD, agents)
       |
       v
  Runtime Adapter (Orca in the POC)
       |
       +── Runs / Tasks / Workers / Gates / Messages
       +── OpenCode CLI
       +── Worktrees
       |
       +── Working folder origin ──> GitLab / GitHub (MR/PR)
       +── Global config (factory.env: credentials and providers)
       |
       v
 GitLab MR / GitHub PR ──> Teams / Google Chat
```

**Factory Core** contains the portable definition:
- logical workflow;
- states and transitions;
- input/output contracts;
- agent instructions;
- SDD template and rules;
- retry and timeout policies;
- quality gates;
- reusable scripts and validations.

**Orca Adapter** translates that definition into Orca primitives:
- Runs;
- Tasks and dependencies;
- supervised workers;
- worktrees;
- messages between agents;
- decision gates;
- reading and inspecting results;
- operation recovery.

The YAML file `factory-spec/workflows/issue-to-mr.yaml` is a declarative contract specific to this project. **It is not a native workflow file that Orca imports or runs automatically.** The deterministic coordinator, `scripts/factory_coordinator.py`, implements that contract: it creates Tasks/workers in Orca, validates artefacts and evidence, runs tests and the publisher/notifier, persists state and resumes the flow.

### 5.2 Why use Orca for the POC

Orca was chosen to accelerate the first version and make use of its existing execution and supervision mechanisms. An orchestration engine of our own will not be built at this stage.

According to the local CLI supplied for Orca 1.4.319, commands are available to:
- create and link Runs;
- create and list Tasks;
- declare dependencies;
- start supervised workers;
- select an agent, model and reasoning level;
- assign worktrees;
- inspect and read workers;
- send and reply to messages;
- create and resolve decision gates;
- resume coordination of a Run.

A Run is a namespace and coordination inbox; **it does not schedule the workflow by itself**. The coordinator is responsible for creating Tasks, launching workers, verifying results and deciding the next step.

### 5.3 Reference environment

The POC is being prepared for this local environment:

| Component | Version / value |
|---|---|
| Operating system | openSUSE Linux |
| Orca IDE | 1.4.319 |
| Orca CLI | `orca-ide` |
| Agent installed in Orca | `opencode2` |
| OpenCode | 2.4.5 |
| OpenCode CLI | `opencode` |

The adapter's commands and options are based on this installation's help output. Compatibility must be checked before using another version.

## 6. Agents and responsibilities

The initial separation of responsibilities is:

| Role | Responsibility |
|---|---|
| `factory-coordinator` | Maintain state, coordinate phases, validate evidence and manage questions/resumption |
| `spec-validator` | Validate the issue (Jira/GitHub) and the SDD |
| `architect` | Feasibility and technical planning |
| `developer` | Implement changes and fix findings |
| `independent-reviewer` | Review the diff and compliance without implementing changes |

The publisher and notifier are implemented as deterministic coordinator adapters (`scripts/publish_scm.py` and `scripts/notify.py`), not as LLM workers; likewise, the testing phase is a deterministic runner that executes the plan's approved commands. Validation, feasibility, planning, implementation and review roles do run as supervised Orca workers.

Separation of responsibilities is more important than the number of bots. The agent that implements the change must not certify the quality of its own work.

## 7. Models: initial free configuration

The current requirement is not to depend on a paid account. For this reason, the repository uses free OpenCode IDs that appeared in the local output of `opencode models`.

Provisional allocation:

| Role | Configured model |
|---|---|
| Coordinator | `opencode/mimo-v2.6-flash-free` |
| SDD validator | `opencode/hy4-flash-free` |
| Architect | `opencode/deepseek-v4.1-flash-free` |
| Developer | `opencode/big-pickle` |
| Reviewer | `opencode/nemotron-3.5-super-vl-free` |

The models are defined in `factory-spec/models.yaml`. This allocation is a starting point that must be evaluated with real tasks; it is not a benchmark or a claim of superiority.

Considerations:
- free catalogues, quotas and availability can change;
- a model listed locally is not guaranteed to be available on every execution host;
- Orca has specific requirements for selecting an OpenCode model: an existing worktree, a CLI verified on the host and an available model;
- `opencode models` must be checked on the host where the worker will run;
- if a model becomes unavailable, change the configuration, not the prompts or contracts;
- current independent review is at model level, not provider level.

Other free models observed in the environment that can be evaluated:
`opencode/flint-v1.1-free`, `opencode/iceman-free`, `opencode/muse-ember-1.1-free`, `opencode/nemotron-3.5-lightning-free` and `opencode/subq-savant-1.4-free`.

Local Ollama models are also installed, but have not been selected because the requested configuration for this POC is to use free OpenCode models.

## 8. SDD — functional source of truth

In local mode, each issue has its own Markdown SDD **in the target repository** (the application repository that the factory will modify), or the developer supplies it with `--sdd PATH`. In Jira attachment mode, the Product Owner's source SDD and screenshots are imported from the issue, then the AI draft is amended and approved by the developer before it becomes the frozen SDD. The issue snapshot is **not** prepared by hand: when the Run is created, the factory retrieves it from the configured global tracker (Jira or GitHub Issues). In local mode it freezes the SDD immediately; in attachment mode it freezes the approved version later:

```text
.factory/runs/<repo-id>/<issue>/inputs/
  issue.json     # normalised, provider-neutral issue snapshot
  issue.md       # readable issue snapshot (description, comments, links)
  sdd.md         # immutable, approved copy of the SDD
  po-sdd.md      # Jira attachment supplied by the Product Owner (attachment mode)
  assets/        # imported screenshots
```

SDD selection order:

1. An explicit `--sdd PATH` selects local mode.
2. Otherwise, the factory searches the working folder in this order:

   - `specs/<ISSUE>/spec.md` or `specs/<ISSUE>.md`
   - `docs/specs/<ISSUE>.md` or `docs/specs/<ISSUE>/spec.md`
   - for numeric GitHub issues, a unique match for `specs/NNN-*.md` or `docs/specs/NNN-*.md` (NNN is 3 digits, e.g. issue 1 -> `docs/specs/001-promo-codes.md`)
3. If there is no local SDD and the tracker is Jira, the factory imports an attached `.md` or `.markdown` file. If several distinct Markdown filenames exist, pass `--sdd-attachment NAME`; repeated uploads with the same filename are treated as versions and the latest is selected. With GitHub Issues, a missing local SDD remains an error.

The SDD defines the problem, expected behaviour, requirements, acceptance criteria, constraints and tests. In attachment mode the approved copy is also attached back to Jira with a comment recording its filename and SHA-256.

The template is in `factory-spec/sdd/spec-template.md`. Every AI-proposed technical statement must carry `[AI proposal: confirm]`; the developer must confirm or edit each proposal and remove all markers before approving.

Principles:
- the approved SDD is the functional source of truth;
- the technical plan derives from the SDD; it does not replace it;
- requirements and acceptance criteria have stable IDs;
- justified `N/A` entries are allowed for irrelevant sections;
- implementation does not proceed with open blocking questions;
- the issue snapshot is retained from Run start, and the SDD snapshot is frozen at Run start in local mode or after developer approval in Jira attachment mode;
- the review uses exactly that snapshot;
- if the SDD changes during a run, the change must be detected and the phases to invalidate must be decided.

OpenSpec has not been selected: a simple, Markdown-based SDD format of our own will be used.

## 9. State, evidence and recovery

Planned functional states:

- `SDD_DRAFTING`
- `SPEC_VALIDATION`
- `FEASIBILITY`
- `PLANNING`
- `WAITING_FOR_HUMAN`
- `IMPLEMENTATION`
- `TESTING`
- `INDEPENDENT_REVIEW`
- `MR_CREATION`
- `NOTIFICATION`
- `COMPLETED`
- `BLOCKED`
- `FAILED`

Each phase has a shared contract:
- instructions;
- inputs;
- expected outputs;
- permitted pre/post scripts;
- required validation and evidence;
- model and effort;
- timeout;
- retry policy;
- human interaction options.

At a minimum, a run's artefacts must be persisted:
- issue (Jira/GitHub) and SDD snapshots;
- specification hash/revision;
- human questions and answers;
- feasibility report;
- plan and approval;
- commits and diff;
- test logs and results;
- findings and review decision;
- MR/PR URL/ID;
- notification receipt (Teams or Google Chat);
- state, attempts, timestamps and errors for each phase.

Recovery must be idempotent:
- do not create two Runs for the same logical attempt;
- do not create duplicate Tasks or workers because a response was lost;
- do not publish duplicate MRs;
- do not repeat a mutation with an unknown result without inspecting it;
- use Orca's recovery mechanisms and operation IDs where appropriate.

State and artefacts must survive coordinator restarts. The location `.factory/runs/<repo-id>/<issue>/` (in the factory repository) is the POC's starting point; the `<repo-id>` prefix avoids collisions between repositories with matching issue numbers (e.g. `#1` in two GitHub repositories). Retention, backups and access control must be decided before production.

## 10. Retries, timeouts and circuit breaker

The initial values are in `factory-spec/policies/` and are configurable.

Starting point:
- a maximum of 3 attempts per phase;
- a maximum of 2 review cycles;
- a general phase timeout of 45 minutes, with phase-specific exceptions;
- configurable human wait (initially 72 hours);
- an initial global run timeout of 24 hours.

These values are defaults for experimentation, not universal limits. They should be adjusted according to repository size and the models' actual behaviour.

Orca has its own protection/circuit-breaker mechanisms. Do not circumvent them by repeatedly launching workers. If an operation returns an unknown result, inspect it or recover it using the corresponding retry ID; never blindly repeat it as a new operation.

## 11. Security and controls

The factory runs code and accesses repositories, so it must be treated as privileged automation.

Minimum controls:
- secrets in environment variables or a secret manager, never in prompts, the SDD or Git;
- the factory's own credentials (service accounts) with least privilege for SCM (GitHub/GitLab), the issue tracker (Jira/GitHub Issues) and notifications (Teams/Google Chat), stored in `config/factory.env` (gitignored) or a secret manager;
- isolated worktrees for changes;
- scripts allowed via an allowlist and reviewed;
- review repository setup hooks before allowing them to run;
- do not give agents write or publishing access they do not need;
- human approval before publishing an MR in the POC;
- record relevant actions without exposing tokens or sensitive data;
- treat Jira/GitHub Issues, documentation, repository files and agent responses as untrusted input;
- do not allow the implementing agent to approve its own work.

Workers must run with permissions and network access appropriate to the work. Worktree isolation alone is not a complete security sandbox.

## 12. Repository structure

```text
orca-software-factory/
├── README.md
├── factory-spec/
│   ├── sdd/
│   │   ├── README.md
│   │   └── spec-template.md
│   ├── agents/
│   │   ├── factory-coordinator.md
│   │   ├── spec-validator.md
│   │   ├── feasibility-architect.md
│   │   ├── technical-planner.md
│   │   ├── developer.md
│   │   ├── independent-reviewer.md
│   │   ├── publisher.md
│   │   └── notifier.md
│   ├── workflows/
│   │   └── issue-to-mr.yaml
│   ├── contracts/
│   │   ├── workflow-step.schema.json
│   │   └── agent-output.schema.json
│   ├── policies/
│   │   ├── retries.yaml
│   │   ├── timeouts.yaml
│   │   └── quality-gates.yaml
│   └── models.yaml
├── adapters/
│   └── orca/
│       ├── README.md
│       └── bin/
│           ├── factory-start
│           ├── factory-resume
│           ├── factory-dashboard
│           └── start-spec-validator
├── config/
│   └── factory.env.example
├── scripts/
│   ├── preflight.sh
│   ├── factory-common.sh
│   ├── factory_coordinator.py
│   ├── factory_dashboard.py
│   ├── publish_scm.py
│   ├── fetch_issue.py
│   ├── find_sdd.py
│   └── notify.py
├── tests/
│   ├── test_factory_e2e.py
│   └── test_factory_dashboard.py
├── examples/
│   └── sample-jira-123/
│       └── spec.md
└── .factory/
    └── runs/
        └── <repo-id>/
            └── <issue>/
```

## 13. Current POC status

### Implemented and covered by tests

- Definition of the issue (Jira/GitHub) → SDD → plan → implementation → tests → review → MR/PR → notification flow.
- SDD template and rules, agent instructions, JSON Schema contracts, retry/timeout/quality-gate policies and configurable models.
- Single global configuration (`config/factory.env`) with the factory's own credentials and no per-project configuration.
- `factory-start`: the **only command needed to start** with `--workdir` + `--issue` (`--objective`, `--tracker` and `--sdd` are optional). Loads the global configuration, derives the SCM from `origin`, retrieves the issue snapshot (Jira REST API v2 or GitHub Issues API), locates and freezes the SDD, creates the Orca Run, initialises the state and launches the coordinator. With `--no-worker`, it only prepares snapshots, the Run and the state.
- `factory-resume`: resumes an existing Run after a human gate, interruption/restart or retryable failure. Accepts `--approve`, `--reject`, `--answer`, `--answer-file` and `--retry`; it also picks up a decision gate resolved directly in Orca.
- `start-spec-validator`: compatibility alias that delegates to `factory-resume` (it no longer creates Tasks or workers itself).
- `scripts/factory_coordinator.py`: deterministic workflow engine. Manages atomic state (`state.json`, `events.jsonl`), discovers and reuses Tasks/dispatches after restarts, validates each phase's contracts and evidence, applies retries/backoff/timeouts, creates implementation worktrees via Orca, captures commits/diff, runs tests with an allowlist, applies bounded review cycles, detects SDD changes during the run, publishes with human approval and sends a notification with an idempotent receipt.
- `scripts/publish_scm.py`: authenticated push without exposing tokens in arguments/logs and idempotent creation of a GitHub PR or GitLab MR (reuses an existing one for the same branch).
- `scripts/notify.py`: sends notifications to Microsoft Teams or Google Chat with a JSON receipt (`notification.json`).
- `scripts/fetch_issue.py`, `scripts/find_sdd.py` and `scripts/factory-common.sh`: issue/SDD retrieval and global source/tracker/notification resolution.
- `tests/test_factory_e2e.py`: end-to-end tests with simulated `orca-ide`, real git (repository + bare remote) and a simulated HTTP server. They cover: GitHub/Google Chat happy path, questions + review cycle, review-cycle exhaustion, test failure returning to implementation, plan rejection, publication rejection, notification retry without duplicating the PR, Teams payload, GitLab MR, Jira issue, SDD change detection, `--no-worker` + resume, coordinator interruption without duplicate Tasks/dispatches, worker failure with retries and command-allowlist validation.

### Awaiting validation in a real environment / improvements

1. **Real providers:** validate credentials and permissions against real GitHub, GitLab, Jira, Teams and Google Chat services, including rate limits, pagination, SSO/2FA, corporate proxies and API limits.
2. **Real Orca/OpenCode:** run representative tasks with the configured free models and check quotas, availability and possible changes to the Orca CLI format.
3. **Jira/GitHub Issues:** the clients cover descriptions, comments, labels and basic links; Jira attachments are not downloaded and may require additional validation. A GitLab `origin` does not support GitHub Issues: a Jira issue must be used.
4. **Human wait:** the `WAITING_FOR_HUMAN` state does not expire or escalate automatically; the 72-hour policy is indicative and requires an external notification/closure mechanism if desired.
5. **Observability:** `events.jsonl` and receipts make it possible to audit a run, but aggregated metrics, costs and a tracking dashboard are not yet available.
6. **Security:** worktree isolation is not a complete sandbox; worker permissions must be restricted, setup hooks reviewed and approved tests run in a controlled environment. The command allowlist and rejection of shell metacharacters reduce risk, but repository code runs with the host's permissions.
7. **Retention and cleanup:** `.factory/runs/` and implementation worktrees/branches are not cleaned automatically; retention, backups and access control must be defined before production.
8. **Alternative adapters:** the core is separated from Orca, but only the Orca adapter exists.

## 14. Getting started in the local environment

### 14.1 Prerequisites

- openSUSE Linux;
- Orca IDE 1.4.319 and the `orca-ide` CLI;
- OpenCode 2.4.5;
- installed Orca agent `opencode2`;
- `git`, `jq`, `python3` and `sha256sum`;
- an application repository (working folder) with an `origin` remote pointing to GitHub or GitLab;
- the factory's own credentials for the SCM, issue tracker and notification channel;
- an SDD for the issue (in a conventional path or supplied with `--sdd`).

Check:

```bash
orca-ide --version
orca-ide agent installed
orca-ide orchestration --help
opencode --version
opencode models
git --version
jq --version
python3 --version
```

Orca orchestration may require the relevant experimental feature to be enabled in the Orca configuration.

### 14.2 Single global configuration (no per-project configuration)

This repository (`orca-software-factory`) is the **factory**: it contains the process definition, agent instructions, contracts, policies, models, Orca adapter and run state in `.factory/runs/<repo-id>/<issue>/`. It is not copied into application repositories.

All projects use the same resources, and the factory uses its own service credentials. Therefore, **there is no per-project configuration**: there is only one `config/factory.env`. For each run, pass only the working folder and issue ID:

- **SCM repository:** derived from the working folder's `origin` (HTTPS, SSH and scp-like URLs are supported). The host must match `GITHUB_HOST` (default `github.com`) or the host in `GITLAB_BASE_URL`; the project path is taken from the remote, and the provider's global token (`GITHUB_TOKEN` or `GITLAB_TOKEN`) is used. This also determines the `<repo-id>` for the run directory (`<host>__<path-with-__>`), which prevents collisions between repositories with the same issue number.
- **Issue tracker:** inferred from the issue ID. A Jira key (`PROJ-123`) uses the global Jira configuration (`JIRA_BASE_URL`, `JIRA_TOKEN`, optional `JIRA_EMAIL`); a project key is not required. A number (`42` or `#42`) uses GitHub Issues in the `origin` GitHub repository with `GITHUB_TOKEN`. This can be forced with `--tracker jira|github`.
- **Notification:** global provider `NOTIFICATION_PROVIDER=teams|google_chat|telegram`; if omitted, it is inferred when only one channel is configured. Telegram works with a personal account using a BotFather bot (`TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`).
- **Run scope:** validation, feasibility, planning and review use the target working folder; implementation runs in a dedicated worktree created by Orca (`factory/<issue>-<run>`), where the coordinator captures commits/diff and runs the approved tests. Role instructions, snapshots and the output directory are passed by absolute path because the worktree does not contain `factory-spec/`.

Do not copy `factory-spec/` or `adapters/` into the target repository.

### 14.3 Prepare `config/factory.env`

```bash
cp config/factory.env.example config/factory.env
```

Edit the required values. The actual `config/factory.env` file is in `.gitignore` and must not be committed. The `factory-start`, `factory-resume` and coordinator scripts load it (the path can be changed with `FACTORY_ENV_FILE`); variables already present in the environment take precedence over the file. The loader does not execute the file; it only reads `KEY=VALUE` pairs.

Main global variables:

| Variable | Purpose |
|---|---|
| `GITHUB_TOKEN` | Factory service credential for GitHub (SCM and GitHub Issues) |
| `GITHUB_HOST`, `GITHUB_API_URL` | GitHub host (default `github.com`) and API endpoint (default `https://api.github.com`; change for GitHub Enterprise) |
| `GITLAB_TOKEN`, `GITLAB_BASE_URL` | GitLab service credential and base URL of the GitLab instance |
| `JIRA_BASE_URL`, `JIRA_TOKEN` | Global Jira instance and service credential |
| `JIRA_EMAIL` | Optional: if set, Basic auth is used (`email:token`, typical for Jira Cloud); otherwise, Bearer (PAT on Jira Server/Data Center) |
| `JIRA_SDD_WRITEBACK` | Enable approved SDD attachment and comment write-back to Jira (`true` by default; set `false`, `0` or `no` to disable) |
| `NOTIFICATION_PROVIDER` | `teams`, `google_chat` or `telegram` |
| `TEAMS_WEBHOOK_URL`, `GOOGLE_CHAT_WEBHOOK_URL` | Notification webhooks (for the selected provider) |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Telegram bot credentials and destination chat |
| `TELEGRAM_API_BASE_URL` | Optional override for the Bot API endpoint (`https://api.telegram.org`) |
| `DEFAULT_BASE_BRANCH` | Default base branch (`main`) |
| `FACTORY_MAX_PHASE_ATTEMPTS`, `FACTORY_MAX_REVIEW_CYCLES` | Retry and review-cycle limits |
| `FACTORY_BACKOFF_SECONDS` | Backoff between retries, e.g. `10,30,90` |
| `FACTORY_POLL_INTERVAL_SECONDS`, `FACTORY_PHASE_TIMEOUT_SECONDS`, `FACTORY_WORKER_START_TIMEOUT_SECONDS` | Worker polling and timeouts |
| `FACTORY_TEST_ALLOWLIST`, `FACTORY_TEST_COMMAND_TIMEOUT_SECONDS` | Executable allowlist for the plan's `test_commands` and timeout per command |
| `FACTORY_NOTIFY_TIMEOUT_SECONDS` | Notification webhook timeout |
| `FACTORY_MAX_ATTACHMENT_BYTES` | Maximum size of each imported Jira attachment (default `20971520`, 20 MiB) |
| `FACTORY_GIT_AUTHOR_NAME`, `FACTORY_GIT_AUTHOR_EMAIL` | Identity for commits created by the coordinator |
| `FACTORY_AGENT_CLI` | Optional override for the Orca agent (default `opencode2`) |

Role models can be overridden with `FACTORY_SPEC_VALIDATOR_MODEL`, `FACTORY_ARCHITECT_MODEL`, `FACTORY_DEVELOPER_MODEL` and `FACTORY_INDEPENDENT_REVIEWER_MODEL`; otherwise, the values in `factory-spec/models.yaml` are used. Check that the free IDs still appear in `opencode models` on the host where the workers will run.

### 14.4 Run checks

```bash
./scripts/preflight.sh
```

### 14.5 Start the complete flow with a single command

From the factory repository directory, for example, for `simple-pos`:

```bash
./adapters/orca/bin/factory-start \
  --workdir ~/workspace/simple-pos \
  --issue 1
```

- `--workdir` (alias `--repo`) is the target repository's working folder; its `origin` determines GitHub/GitLab and the repository.
- `--issue 1` (or `#1`) looks up issue 1 in GitHub Issues for the `origin` repository. For Jira, use `--issue PROJ-123`. `--tracker jira|github` forces the tracker; for a GitLab `origin`, a Jira issue must be used.
- By convention, the SDD is found in the working folder (`specs/PROJ-123/spec.md`, `docs/specs/001-*.md`, etc.); if it is elsewhere, pass `--sdd /ruta/al/spec.md`.
- `--sdd-attachment NAME` selects a Jira Markdown attachment when there is no local SDD and Jira has multiple distinct Markdown filenames.
- `--objective` is optional; by default, the issue reference and title are used.
- `--no-worker` only freezes snapshots, creates the Run and initialises the state without launching the coordinator.

For a Jira issue with no local SDD, omit `--sdd` to use Jira attachment intake:

```bash
./adapters/orca/bin/factory-start \
  --workdir ~/workspace/simple-pos \
  --issue PROJ-123 \
  --sdd-attachment "Product requirements.md"
```

`--sdd-attachment` is optional when Jira has only one distinct Markdown filename. The factory imports the Product Owner's SDD and screenshots into the run inputs; the coordinator drafts `specs/PROJ-123/spec.md` in the target repository and waits for developer approval. In local mode, `sdd_drafting` is marked `SKIPPED` and the run starts at `spec_validation`.

The command validates the global configuration and repository, resolves `origin`, retrieves the issue with `scripts/fetch_issue.py`, and saves issue snapshots in `.factory/runs/<repo-id>/<issue>/inputs/`. Local mode locates/copies the SDD and freezes its hash immediately. Jira attachment mode imports the Product Owner's Markdown SDD and screenshots with `scripts/jira_sdd.py`; it does not create `inputs/sdd.md` until the developer approves the draft. The command then creates the Orca Run, initialises `state.json` and runs the coordinator until human intervention is needed or it finishes. The coordinator:

1. drafts and requests approval of the SDD in Jira attachment mode (`sdd_drafting`); local mode skips this phase;
2. validates the specification (`spec_validation`);
3. assesses feasibility (`feasibility`);
4. prepares the plan (`planning`) and **pauses for human approval**;
5. after approval, creates a dedicated Orca worktree, implements the change and captures commits/diff (`implementation`);
6. runs the plan's approved `test_commands` (`testing`); if they fail, it returns to implementation;
7. carries out an independent review (`independent_review`); if there are `CHANGES_REQUESTED`, it returns to implementation within the cycle limit;
8. requests **human approval before publication** and creates/updates the remote branch + PR (GitHub) or MR (GitLab) (`mr_creation`);
9. sends the global notification (`notification`) and marks the run `COMPLETED`.

Run artefacts:

```text
.factory/runs/<repo-id>/<issue>/
  run.json            # run metadata and SCM/tracker
  state.json          # resumable state, attempts, gates, decisions
  events.jsonl        # event log
  inputs/             # issue snapshots and (after approval) the frozen SDD
  inputs/po-sdd.md    # Product Owner's Jira attachment (attachment mode)
  inputs/assets/      # imported Jira screenshots
  inputs/sdd-import.json
  outputs/<phase>/    # current artefacts and test logs
  outputs/history/    # artefacts archived by attempt
  tasks/              # specifications sent to each Task/worker
  receipts/           # Orca, gate and operation receipts
  approved/           # approved plan and approval.json with hash
```

If the run is interrupted or the process restarts, running `factory-resume` again reuses the state, existing Tasks/dispatches and receipts without duplicating workers or publications.

### 14.6 Human gates, answers and retries

When the coordinator pauses, it displays the state and exact commands. In general:

```bash
# Approve the plan or MR/PR publication
./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue 1 --approve

# Reject an approval with a reason
./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue 1 \
  --reject --answer "Case X still needs to be covered"

# Answer validation/feasibility/planning/implementation questions
./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue 1 \
  --answer "The expected behaviour is ..."
# or from a file:
./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue 1 \
  --answer-file /path/to/answer.md

# Retry the current phase after fixing configuration/credentials
./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue 1 --retry
```

- If the decision gate has already been resolved directly in Orca, `factory-resume` without flags picks up the resolution and continues.
- `factory-resume` without flags can also resume an interrupted run.
- Before implementation in Jira attachment mode, `factory-resume --reopen-sdd` reopens the SDD for amendment, clears downstream validation/planning results and requests approval again.
- `start-spec-validator` remains as a compatibility alias and delegates to `factory-resume`; it no longer creates duplicate Tasks/workers.
- To check the state without modifying it: `python3 scripts/factory_coordinator.py status --run-dir .factory/runs/<repo-id>/<issue>`.
- Inspect details in Orca with `worker-list`, `worker-show --dispatch <id>`, `task-list --run <id> --full`, etc.

To reopen an approved Jira-attachment SDD before implementation:

```bash
./adapters/orca/bin/factory-resume --workdir ~/workspace/simple-pos --issue PROJ-123 --reopen-sdd
```

### 14.7 Notifications

The notification phase runs automatically after the MR/PR is published. The `scripts/notify.py` adapter uses the configured global provider (`teams`, `google_chat` or `telegram`), writes the receipt to `outputs/notification/notification.json` and avoids resending if a 2xx receipt already exists.

For Telegram (works with a personal account):

1. In Telegram, message `@BotFather`, run `/newbot` and copy the token to `TELEGRAM_BOT_TOKEN`.
2. Send the bot a message (or add it to a group) and obtain your chat ID, for example by running `curl -s "https://api.telegram.org/bot<TOKEN>/getUpdates"` and looking for `chat.id`.
3. Set `TELEGRAM_CHAT_ID=<id>` and `NOTIFICATION_PROVIDER=telegram` in `config/factory.env`.

The token and chat ID are not written to receipts or run artefacts. `notify.py` can also be invoked manually:

```bash
python3 scripts/notify.py \
  --env-file config/factory.env \
  --title "Issue ready for review" \
  --text "The MR is ready: https://..." \
  --output .factory/runs/<repo-id>/<issue>/outputs/notification/notification.json
```

The JSON receipt includes the provider, HTTP status, timestamp and payload hash, without exposing the webhook or tokens.

### 14.8 Tests and current limitations

Run the simulated integration suite:

```bash
python3 -m py_compile scripts/factory_coordinator.py scripts/factory_dashboard.py scripts/publish_scm.py scripts/fetch_issue.py scripts/find_sdd.py scripts/jira_sdd.py scripts/notify.py
bash -n adapters/orca/bin/factory-start adapters/orca/bin/factory-resume adapters/orca/bin/factory-dashboard adapters/orca/bin/start-spec-validator scripts/factory-common.sh
python3 tests/test_factory_e2e.py
python3 tests/test_factory_dashboard.py
```

Limitations and warnings before production:

- The suite uses simulated Orca, local real git and simulated HTTP servers for GitHub/GitLab/Jira/Teams/Google Chat/Telegram. Validate credentials, permissions, rate limits, proxies and real responses from each provider.
- A GitLab `origin` does not support GitHub Issues; use a Jira issue.
- Human waits do not expire or escalate automatically (the 72-hour policy is indicative); an external mechanism is required if desired.
- Workers run code and tests on the host with the factory's permissions; the allowlist and rejection of metacharacters reduce risk but do not replace a real sandbox.
- `.factory/runs/` and worktrees/branches are not cleaned automatically; define retention and backups.
- Configuration is global by design: changing `config/factory.env` affects all repositories.

### 14.9 Visual progress dashboard

`adapters/orca/bin/factory-dashboard` serves a local, read-only web dashboard that summarises factory run progress from the artefacts (`.factory/runs/<repo-id>/<issue>/`) and, on a best-effort basis, queries the status of Orca Tasks/Workers using `orca-ide orchestration task-list` / `worker-list`.

From the factory directory:

```bash
# all runs; the latest is shown by default
./adapters/orca/bin/factory-dashboard
# a specific run
./adapters/orca/bin/factory-dashboard --run-dir .factory/runs/<repo-id>/<issue>
# combined with the usual factory-start/resume arguments
./adapters/orca/bin/factory-dashboard --workdir ~/workspace/simple-pos --issue 1
```

Options: `--port` (default 8765; `--port 0` selects a free port), `--host`, `--run-dir`, `--workdir`/`--issue`, `--open` (opens the URL in a tab in Orca's embedded browser when `orca-ide` is available; by default, it opens only when the Orca terminal is active).

The dashboard shows: global status and progress percentage; workflow phases with their status, attempts and reports (summary, findings, questions and report links); the active attempt with its Orca task/dispatch; workers and their statuses; artefacts with previews; the event timeline; Jira SDD write-back status; and, for human gates, ready-to-copy `factory-resume` commands (approve/reject/answer/retry, including `--reopen-sdd` when available).

Local server endpoints: `/` (UI), `/api/runs`, `/api/state?run=<id>`, `/api/artifact?run=<id>&rel=<path>`, `/api/health`.

```bash
python3 tests/test_factory_dashboard.py   # payload and API tests
```

## 15. Design decisions

-- **An SDD of our own in Markdown**, not OpenSpec.
-- **Orca as the initial runtime** to accelerate the POC.
-- **Runtime-agnostic architecture**: the core must not depend on Orca.
-- **OpenCode 2 (`opencode2`) as the first agent CLI**.
-- **Free OpenCode models** until a paid account is available.
-- **Five main responsibilities** to avoid multiplying permanent bots.
-- **A reviewer separate from the developer**, with the current limitation that they share a provider.
-- **Human approval of the plan** before implementation.
-- **Human approval before publishing the MR** at this stage.
-- **Mandatory evidence** before moving to the next phase.
-- **Configurable retries and timeouts**, without counting human waiting time as a failed attempt.
-- **No in-house workflow engine in the POC**.
-- **Single global configuration**, with no per-project configuration: one `factory.env` with the factory's own credentials; the SCM repository is derived from the working folder's `origin`, and the tracker is resolved from the issue ID.
-- **Interchangeable issue sources**: Jira or GitHub Issues.
-- **Interchangeable SCM destinations**: GitLab (MR) or GitHub (PR), derived from `origin`.
-- **Interchangeable notification channels**: Microsoft Teams or Google Chat.

## 16. Planned evolution

Milestones 1–6 are implemented in the POC and covered by the simulated integration suite; the remaining work is validation and hardening against real services:

### Milestone 1 — Local orchestration POC
Run, Tasks, OpenCode worker, SDD validation and reading results in Orca. **Implemented.**

### Milestone 2 — Human-in-the-loop
Questions, decision gates, answers and resumption without losing context. **Implemented.**

### Milestone 3 — Engineering workflow
Feasibility, planning, approval, worktrees, implementation and tests. **Implemented.**

### Milestone 4 — Quality review
Separate reviewer, requirements traceability, findings and limited correction cycles. **Implemented.**

### Milestone 5 — Integrations
Jira/GitHub Issues, GitLab/GitHub and Teams/Google Chat/Telegram with least-privilege credentials and idempotency. **Implemented with simulated tests; real validation pending.**

### Milestone 6 — Hardening
Recovery after restarts, event logs, security controls and failure tests. **Functionally implemented; aggregated observability, sandbox and retention are pending.**

### Milestone 7 — Portability
Implement a second runtime adapter to demonstrate that Factory Core can be reused without changing the SDD, agents, contracts or logical workflow. **Pending.**

---

## 17. Guiding principle

The factory must do more than chain prompts or trust an agent's claim that it has finished. It must behave like an engineering process: traceable requirements, explicit decisions, isolation, evidence, tests, independent review and human approval at the appropriate points.

**The goal is not for AI to produce code as quickly as possible; it is to deliver a verifiable, understandable and reviewable change, with a level of control compatible with professional software development.**
