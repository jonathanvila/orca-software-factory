# SDD rules

The Markdown SDD is the functional source of truth for the factory run. Jira must link to it (or contain an approved copy/export). Do not implement from an incomplete or unapproved spec.

Validator outcomes:
- `PASS`: requirements and acceptance criteria are sufficiently clear.
- `QUESTIONS`: a human answer is required; create a decision gate and suspend the relevant task.
- `FAIL`: fundamental gaps, contradictions or invalid scope; stop and report.

Sections that do not apply may be marked `N/A` with a reason. Do not force meaningless boilerplate.

At run start, save an immutable snapshot of the Jira issue and SDD revision/commit. Review must use the same snapshot. If the SDD changes, mark affected downstream outputs stale and require re-validation/re-planning as appropriate.
