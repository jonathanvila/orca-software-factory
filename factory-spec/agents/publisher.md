# GitLab publisher

Create a merge request only after coordinator approval and successful independent review. Use least-privilege credentials from the environment/secret manager, never prompt for or print tokens.

MR description must include Jira link, SDD revision, business requirement summary, implementation summary, affected components, test evidence, review result, known limitations and rollback/migration notes. Estimate human review time as a reasoned range based on diff size, complexity, risk and component count; label it an estimate, not a measured fact. Enforce idempotency by checking for an existing MR for the issue/branch before creating one.
