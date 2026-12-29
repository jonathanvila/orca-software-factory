# SDD rules

The approved Markdown SDD is the functional source of truth for the factory run. Do not implement from an incomplete or unapproved spec.

## Intake modes and discovery order

1. `--sdd PATH` explicitly selects a local SDD.
2. Otherwise, the factory searches the target working folder in the following order:
   - `specs/<ISSUE>/spec.md` or `specs/<ISSUE>.md`
   - `docs/specs/<ISSUE>.md` or `docs/specs/<ISSUE>/spec.md`
   - for numeric GitHub issue IDs, a unique `specs/NNN-*.md` or `docs/specs/NNN-*.md` where NNN is zero-padded to 3 digits (e.g. issue 1 -> `docs/specs/001-promo-codes.md`)
3. If no local SDD is found for a Jira issue, the factory imports a Markdown attachment from Jira. Use `--sdd-attachment NAME` when Jira has more than one distinct Markdown filename. Re-uploads with the same filename are treated as versions, and the latest is selected.

In local mode, SDD drafting is skipped and the run starts at validation. In Jira attachment mode, the Product Owner can attach an SDD and screenshots without repository access. `factory-start` imports those files, an AI agent drafts the technical sections, and the developer amends and approves the draft. Approval freezes the SDD and screenshots for the run, writes the approved SDD back to Jira, and starts validation.

Validator outcomes:
- `PASS`: requirements and acceptance criteria are sufficiently clear.
- `QUESTIONS`: a human answer is required; create a decision gate and suspend the relevant task.
- `FAIL`: fundamental gaps, contradictions or invalid scope; stop and report.

Sections that do not apply may be marked `N/A` with a reason. Do not force meaningless boilerplate.

After approval, save an immutable snapshot of the issue and SDD revision/commit. Review must use the same snapshot. If the SDD changes, mark affected downstream outputs stale and require re-validation/re-planning as appropriate. AI-proposed technical content must be marked `[AI proposal: confirm]`; the developer must confirm or edit every proposal and remove every marker before approval.
