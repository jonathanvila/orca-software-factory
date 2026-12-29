# SDD rules

The Markdown SDD is the functional source of truth for the factory run. The Jira issue or GitHub Issue must link to it (or contain an approved copy/export). Do not implement from an incomplete or unapproved spec.

SDD discovery in the target working folder (unless `--sdd PATH` is passed):
- `specs/<ISSUE>/spec.md` or `specs/<ISSUE>.md`
- `docs/specs/<ISSUE>.md` or `docs/specs/<ISSUE>/spec.md`
- for numeric GitHub issue IDs, a unique `specs/NNN-*.md` or `docs/specs/NNN-*.md` where NNN is zero-padded to 3 digits (e.g. issue 1 -> `docs/specs/001-promo-codes.md`)

Validator outcomes:
- `PASS`: requirements and acceptance criteria are sufficiently clear.
- `QUESTIONS`: a human answer is required; create a decision gate and suspend the relevant task.
- `FAIL`: fundamental gaps, contradictions or invalid scope; stop and report.

Sections that do not apply may be marked `N/A` with a reason. Do not force meaningless boilerplate.

At run start, save an immutable snapshot of the issue and SDD revision/commit. Review must use the same snapshot. If the SDD changes, mark affected downstream outputs stale and require re-validation/re-planning as appropriate.
