# Orca adapter

This directory contains Orca-specific glue. The factory workflow and agent instructions live outside this directory.

## Factory repository vs. target repository

This repository is the **factory**: it holds the process definition, agent instructions, contracts, policies and per-run state (`.factory/runs/<ISSUE>/`). It is **not** copied into the application repositories it works on.

When `factory-start` is called with `--repo /path/to/target-repo`:

- the target repository path and the factory root are recorded in `.factory/runs/<ISSUE>/run.json`;
- the Jira snapshot and SDD are copied into `.factory/runs/<ISSUE>/inputs/` (with SHA-256 hashes recorded);
- outputs are expected in `.factory/runs/<ISSUE>/outputs/`;
- the validation Task spec references the role instructions, snapshots and output directory by **absolute path**, because the worker worktree is the target repository.

`start-spec-validator` starts the supervised worker with `--worktree path:<target-repo>`. The worker therefore reads/works in the target repository while factory definitions and run artifacts remain in the factory repository.

One factory checkout can serve multiple target repositories. Each target repository provides its own `specs/<ISSUE>/spec.md` and `specs/<ISSUE>/jira-issue.md` (or custom paths via `--sdd` / `--jira`). Integration settings in `config/factory.env` are still global placeholders for pending connectors; per-target-repository mapping is not implemented yet.

Verified local CLI facts supplied by the operator:
- Orca IDE 1.4.319
- installed agent ID: `opencode2`
- OpenCode 2.4.5
- `run-create --objective`
- `task-create --spec` or `--spec-file`, `--deps` accepts a JSON array
- `worker-start` accepts `--task`, `--agent`, `--model`, `--effort`, `--worktree`, `--timeout-ms`, `--run`
- `gate-create --task --question [--options JSON_ARRAY]`

Do not assume the runtime understands `factory-spec/workflows/jira-to-mr.yaml`; it is interpreted by our coordinator.
