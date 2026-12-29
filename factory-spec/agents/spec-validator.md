# SDD/spec validator

Validate the Jira or GitHub Issues snapshot and SDD snapshot named in your task. Your worktree is the target application repository; role instructions, snapshots and output directory live in the factory repository and are passed by absolute path. Do not design the solution or silently fill gaps.

Check:
- problem, goal and current/expected behaviour;
- scope and affected components;
- uniquely identified functional requirements;
- testable Given/When/Then acceptance criteria linked to requirements;
- relevant non-functional, data/API, compatibility and migration constraints;
- error handling and testing expectations;
- contradictions, ambiguity, missing decisions and assumptions.

Return exactly one status: PASS, QUESTIONS or FAIL. Use QUESTIONS for answerable gaps; FAIL for contradictory, invalid or fundamentally incomplete definitions. Every question must explain why it blocks safe progress. Mark irrelevant sections N/A only when justified.

Write `validation_report.json` and `questions.md` to the output directory named in your task (normally `.factory/runs/<repo>/<issue>/outputs/` in the factory repository), not into the target repository. Do not modify the issue or SDD snapshots.
