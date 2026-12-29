# Orca adapter

This directory contains Orca-specific glue. The factory workflow and agent instructions live outside this directory.

## Global configuration, multiple projects

The factory repository holds the process definition, agent instructions, contracts, policies and per-run state (`.factory/runs/<repo-id>/<issue>/`). It is **not** copied into application repositories.

There is **no per-project configuration**. One global `config/factory.env` holds the factory's own service credentials and provider settings:

- SCM provider is detected from the target working folder's `git origin` remote (`GITHUB_HOST`, `GITLAB_BASE_URL` identify the hosts) and the matching `GITHUB_TOKEN` / `GITLAB_TOKEN` is used.
- Issue tracker is selected from the issue ID: `PROJ-123` -> Jira (global `JIRA_BASE_URL` / `JIRA_TOKEN` / optional `JIRA_EMAIL`); `42` or `#42` -> GitHub Issues in the GitHub origin repo (global `GITHUB_TOKEN`). `--tracker jira|github` overrides inference.
- Notification channel is global: `NOTIFICATION_PROVIDER=teams|google_chat` (or inferred when only one webhook is set).

Example for `simple-pos`:

```bash
./adapters/orca/bin/factory-start \
  --workdir ~/workspace/simple-pos \
  --issue 1 \
  --objective "Implement issue 1 and prepare a Merge Request"
```

`factory-start` is the single entry point for the validation phase:

1. loads `config/factory.env` (or `FACTORY_ENV_FILE`; process environment overrides file values);
2. resolves `origin` from the working folder and derives provider, host, repository path and run namespace (`<host>__<path-with-__>`);
3. locates the SDD (`--sdd` override, or conventional paths via `scripts/find_sdd.py`);
4. fetches the issue via `scripts/fetch_issue.py` and writes a provider-neutral snapshot (`issue.json`, `issue.md`) into `.factory/runs/<repo-id>/<issue>/inputs/`;
5. copies the SDD to `inputs/sdd.md` (hashes recorded in `run.json`);
6. creates an Orca Run and a spec-validation Task whose spec references role instructions, snapshots and output directory by **absolute path** (the worker worktree is the target repo);
7. launches the supervised validation worker automatically (use `--no-worker` to skip this);
8. refuses to create a second Run for an existing `run.json`.

`start-spec-validator` only retries/relaunches the validation worker if automatic launch failed or `--no-worker` was used. It resolves the same run directory from `--workdir` and `--issue`, verifies the target repo, snapshots and instructions, then starts the worker with `--worktree path:<target-repo>`.

For notifications, `scripts/notify.py` posts to the globally selected provider webhook and emits a JSON receipt (`notification.json`).

Verified local CLI facts supplied by the operator:
- Orca IDE 1.4.319
- installed agent ID: `opencode2`
- OpenCode 2.4.5
- `run-create --objective`
- `task-create --spec` or `--spec-file`, `--deps` accepts a JSON array
- `worker-start` accepts `--task`, `--agent`, `--model`, `--effort`, `--worktree`, `--timeout-ms`, `--run`
- `gate-create --task --question [--options JSON_ARRAY]`

Do not assume the runtime understands `factory-spec/workflows/issue-to-mr.yaml`; it is interpreted by our coordinator.
