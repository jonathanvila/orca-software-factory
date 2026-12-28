# Orca adapter

This directory contains Orca-specific glue. The factory workflow and agent instructions live outside this directory.

Verified local CLI facts supplied by the operator:
- Orca IDE 1.4.319
- installed agent ID: `opencode2`
- OpenCode 2.4.5
- `run-create --objective`
- `task-create --spec` or `--spec-file`, `--deps` accepts a JSON array
- `worker-start` accepts `--task`, `--agent`, `--model`, `--effort`, `--worktree`, `--timeout-ms`, `--run`
- `gate-create --task --question [--options JSON_ARRAY]`

Do not assume the runtime understands `factory-spec/workflows/jira-to-mr.yaml`; it is interpreted by our coordinator.
