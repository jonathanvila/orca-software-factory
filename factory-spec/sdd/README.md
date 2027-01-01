# SDD rules

The approved Markdown SDD is the functional source of truth for the factory run. Do not implement from an incomplete or unapproved spec.

## Intake modes and discovery order

1. `--sdd PATH` explicitly selects a local SDD.
2. Otherwise, the factory searches the target working folder in the following order:
   - `specs/<ISSUE>/spec.md` or `specs/<ISSUE>.md`
   - `docs/specs/<ISSUE>.md` or `docs/specs/<ISSUE>/spec.md`
   - a Markdown file directly under `specs/` or `docs/specs/` whose content explicitly references the issue (issue URL, `issue #N`/`#N`, or the Jira key); a numbered `NNN-*.md` file that does not reference the issue is ignored
3. If no local SDD is found, the factory imports the PO's business SDD: for Jira, a Markdown attachment (`--sdd-attachment NAME` picks one when several exist; same-name re-uploads are versions and the latest is selected); for GitHub, the most recent issue comment starting with `<!-- orca-factory:business-sdd -->` or a `<ISSUE>-SDD.md` upload linked in the issue body or a comment (`--sdd-comment ID` overrides).

In local mode, SDD drafting is skipped and the run starts at validation. In PO-SDD mode, the Product Owner can supply the SDD and screenshots through the tracker (Jira attachment or GitHub issue comment/upload) without repository access. `factory-start` imports them, an AI agent drafts the technical sections, and the developer amends and approves the draft. Approval freezes the SDD and screenshots for the run, writes the approved SDD back to the tracker, and starts validation.

Validator outcomes:
- `PASS`: requirements and acceptance criteria are sufficiently clear.
- `QUESTIONS`: a human answer is required; create a decision gate and suspend the relevant task.
- `FAIL`: fundamental gaps, contradictions or invalid scope; stop and report.

Sections that do not apply may be marked `N/A` with a reason. Do not force meaningless boilerplate.

After approval, save an immutable snapshot of the issue and SDD revision/commit. Review must use the same snapshot. If the SDD changes, mark affected downstream outputs stale and require re-validation/re-planning as appropriate. AI-proposed technical content must be marked `[AI proposal: confirm]`; the developer must confirm or edit every proposal and remove every marker before approval.
