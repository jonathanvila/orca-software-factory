# Agent notes

## Verification

Run natively from the repository root (works on macOS with the system bash 3.2):

```bash
for f in adapters/orca/bin/* scripts/*.sh; do /bin/bash -n "$f"; done
python3 -m py_compile scripts/*.py
python3 tests/test_factory_dashboard.py
python3 tests/test_factory_e2e.py
./scripts/preflight.sh   # checks local tools and the Orca CLI
```

## Conventions

- SDD stands for **Spec Driven Development** (not "Software Design Description"); use this expansion in docs, skills, prompts and issue text.
- Shell scripts must stay bash 3.2 compatible (no `${x,,}`/`${x^^}`, associative arrays or `mapfile`); use `factory_lower`/`factory_upper` from `scripts/factory-common.sh`.
- Never hard-code `orca-ide`: resolve the Orca CLI with `factory_resolve_orca_cli` (shell) or `orca_cli()` (coordinator).
- Never hard-code the `origin` remote: use `factory_resolve_origin` / `SCM_REMOTE`, and `scm_remote` from `run.json`.
- Only pass `--model` to worker-start for agents in `AGENTS_WITH_MODEL_SELECTION` (`scripts/factory_coordinator.py`); other agents use their own configured model and record `<agent>/default`.
- The GitHub PO-SDD contract is HTML comments on the issue: `<!-- orca-factory:business-sdd v=N -->` marks the business SDD, `<!-- orca-factory:approved-sdd sha256=<hex> -->` marks the approved write-back; `PO_SDD_MODES = {"jira_attachment", "github_comment"}` covers both intake modes.
- Step notifications go through `Factory.notify_status` (deduped in `state["notifications"]["sent"]`, filtered by `FACTORY_NOTIFY_STEPS`, best-effort — never raise); call it from the central transition points, not per phase.
- Dashboard actions (`POST /api/action`) must keep the security checks: loopback bind only, `X-Factory-Token` meta token, Host/Origin match, 64 KB body limit, and spawn `factory-resume` detached under `<run>/actions/`.
- Never pick an SDD by number alone: `find_sdd.py` only accepts a spec file that references the issue.
- Never assume `worker_done` arrives: `poll_worker` completes a phase by its primary output (`PHASE_PRIMARY_OUTPUT`) once `worker-show --full` reports the turn ended (`Factory.worker_turn_ended`), gated by `FACTORY_ACCEPT_OUTPUTS_WITHOUT_DONE` and the idle timers.
- `config/factory.env` is gitignored and read literally (no `$HOME`/`~` expansion); document new settings in `config/factory.env.example` and the READMEs.
