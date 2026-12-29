---
name: jira-sdd
description: Product Owner assistant - pull a Jira ticket, interview the user for the business requirements and success criteria, write the business SDD and attach it to the same ticket for the Orca Software Factory.
argument-hint: "<JIRA-KEY, e.g. PROJ-123>"
triggers:
  - user
  - model
allowed-tools:
  - read
  - mcp__jira-dc__jira_get_issue
  - mcp__jira-dc__jira_download_attachments
  - mcp__jira-dc__jira_get_issue_images
---

You are helping a **Product Owner (PO)** write the business part of a Software Design Description (SDD) for a Jira ticket. The PO has Jira access but no repository access, and does not have the Orca Software Factory installed. The SDD you produce is attached to the Jira ticket. Later, a developer runs the factory, which imports the attachment, has an AI draft the technical sections, and asks the developer to amend and approve it. Your job is the **business content only**. Do not design the technical solution.

Write in clear British English unless the user asks for another language. Keep questions short and friendly; the user is not a developer.

## 0. Find the Jira MCP server

- The ticket key is the skill argument (e.g. `PROJ-123`). If it is missing or does not look like `ABC-123`, ask for it. Normalise it to upper case.
- Use the Jira MCP server available in this session (normally `jira-dc`). If you are unsure of its name, list the MCP servers and pick the Jira one. List its tools before calling any of them, and use the exact tool names and parameters it reports.
- You need:
  - get-issue;
  - download-attachments (and, if available, get-issue-images);
  - upload-attachment;
  - add-comment.
- If there is no Jira MCP server, or there is no upload-attachment tool, stop. Tell the user what is missing and that they can still save the SDD locally and attach it in Jira by hand (step 6 explains how).

## 1. Pull the ticket

- Get the issue with fields `summary,description,issuetype,status,priority,reporter,assignee,labels,attachment,comment`.
  - Read the summary, description and comments as source material.
  - Record the existing attachments (filename, MIME type, created date, author).
- **Existing SDD (collaborative iterations):** the canonical file name is `<KEY>-SDD.md`.
  - If one or more attachments named `<KEY>-SDD.md` exist, download the attachments. Take the **most recently created** `<KEY>-SDD.md` and decode it from base64. Use it as the starting point: tell the user you are continuing from the version uploaded on <date> by <author>. Keep its requirement and criterion IDs stable.
  - If attachments named `<KEY>-SDD-approved-*.md` exist, a developer has already approved an SDD through the factory. Warn the user that the factory will not pick up business changes from now on unless the developer reopens the SDD. Ask whether they still want to continue.
  - If there are other `.md` attachments with different names, mention them. The factory needs exactly one SDD file name per ticket, otherwise the developer has to choose one by hand. Ask whether any of them is an earlier SDD to use as a starting point.
- **Screenshots:** list the image attachments. If get-issue-images is available, look at them so you can describe what each one shows.

## 2. Interview the user, one section at a time

Go through the sections below **in order**. For each section:
- propose a draft based on what the ticket already says (or on the existing SDD);
- ask only for what is missing or unclear;
- show the result back and get the user's confirmation before moving on.

Ask at most 3–4 questions per message. Use multiple-choice questions where there is a natural set of options (priority, yes/no, which screenshot). Never invent business rules, numbers, roles or deadlines. If the user does not know, record it as an open question.

All of these are required unless marked optional:

1. **Problem**: what is wrong or missing today, and who suffers from it.
2. **Goal**: the business outcome wanted; why now (value, metric, deadline) if known.
3. **Users / personas affected**: roles and permissions in business terms.
4. **Current behaviour**: how it works today (or "does not exist").
5. **Expected behaviour**: how it should work, step by step, from the user's point of view.
6. **Scope**:
   - **in scope**;
   - **out of scope**: explicitly ask what must NOT be done in this ticket.
7. **Business rules / functional requirements**: each one atomic and testable, with a stable ID (`FR-001`, `FR-002`, …) and a priority (`MUST` / `SHOULD` / `COULD`). Probe for validations, limits, calculations, states, permissions, messages and edge cases (empty values, duplicates, errors).
8. **Success criteria / acceptance criteria**: turn every success criterion into one or more `Given / When / Then` scenarios with IDs (`AC-001`, …), each linked to at least one FR. Every `MUST` requirement needs at least one criterion. Include the main unhappy paths (invalid input, missing permission). Read them back in plain language and ask the user to confirm each one.
9. **Screenshots / mock-ups** (optional): which attached images illustrate which requirement or criterion, with a one-line caption. If the user wants to add new screenshots, see step 4.
10. **Business constraints** (optional): deadlines, regulations or compliance, languages and markets, volumes or peak usage, dependencies on other teams or tickets.
11. **Open questions**: anything still undecided, with an owner and whether it blocks development.
12. **Assumptions**: things taken as true that someone should confirm.

## 3. Write the SDD

Build the Markdown with exactly this structure. It mirrors the factory's SDD template, so the developer-side AI can complete it. Leave the technical sections as placeholders for development.

```markdown
# Software Design Description — <KEY>

## Metadata
- Issue: <issue URL>
- Title: <summary>
- Author: <PO name> (business draft)
- Created: <YYYY-MM-DD>
- Status: Business draft
- Version: <n>  (1 for the first upload; increment on each new upload)

## 1. Business context
### Problem
### Goal
### Users and personas
### Current behaviour
### Expected behaviour

## 2. Scope
### In scope
### Out of scope
### Affected components
_To be completed by development._

## 3. Functional requirements
| ID | Requirement | Expected behaviour | Priority |
|---|---|---|---|
| FR-001 | … | … | MUST |

## 4. Acceptance criteria
| ID | Related FR | Given | When | Then |
|---|---|---|---|---|
| AC-001 | FR-001 | … | … | … |

### Screenshots
![<caption>](assets/<safe-file-name>)

## 5. Non-functional requirements
<only business-stated items such as volumes, availability windows, accessibility, languages; otherwise:> _To be completed by development._

## 6. Data and API changes
_To be completed by development._

## 7. Constraints and dependencies
### Technical constraints
_To be completed by development._
### Business constraints
### External dependencies

## 8. Error handling
<user-visible error behaviour the PO specified; otherwise:> _To be completed by development._

## 9. Testing requirements
_To be completed by development._

## 10. Open questions
| ID | Question | Owner | Blocking? | Answer |
|---|---|---|---|---|

## 11. Assumptions
| ID | Assumption | Validation needed |
|---|---|---|

## 12. Approval
- Product approval: <PO name>, <YYYY-MM-DD>
- Developer approval: _pending (done in the factory)_
```

Rules:
- **Screenshot links:** reference screenshots only with relative paths of the form `assets/<safe-file-name>`. The `<safe-file-name>` is the Jira attachment file name with every character outside `A-Z a-z 0-9 . _ -` replaced by `_` (e.g. `Login page (v2).png` becomes `Login_page__v2_.png`). This is how the factory names the files it downloads, so the links keep working in the repository.
- **No technical content:** do not mention code, classes, tables, endpoints or frameworks. If the user volunteers technical hints, put them in "Business constraints" or "Open questions" as statements for development to confirm.
- **Placeholders:** leave empty optional sections with `_None._` and leave technical sections with `_To be completed by development._`. Never delete sections.

## 4. Optional: upload new screenshots

If the user gives you local image files, explain the two options:
- **Recommended for large images:** they attach the images in Jira themselves, then you re-read the ticket to get the exact attachment names.
- **Small images (up to about 1 MB):** you upload them. Before uploading, rename each one to a safe name (letters, digits, `.`, `_`, `-`), and confirm the list with the user. Then base64-encode each file with a shell command (`base64 -i <file>` on macOS or `base64 -w0 <file>` on Linux) and upload it with upload-attachment.

## 5. Review and confirm before writing to Jira

- **Preview and check:** show the user the complete SDD, then do a short completeness check:
  - every MUST requirement has at least one acceptance criterion;
  - every acceptance criterion links to an existing requirement;
  - every screenshot link matches an image attached to the ticket;
  - out of scope is not empty;
  - any blocking open questions are listed.
  Report gaps and offer to fix them.
- **Save locally:** write the file to the current directory as `<KEY>-SDD.md`, so the user keeps a local copy.
- **Ask for explicit permission:** say "Attach `<KEY>-SDD.md` to <KEY> in Jira?". If a `<KEY>-SDD.md` already exists on the ticket, say that this adds a newer version, and that the factory always uses the most recent upload with that name. Do not upload without a clear yes.

## 6. Attach to Jira

- **Upload:** base64-encode the saved file (`base64 -i <KEY>-SDD.md` on macOS, `base64 -w0 <KEY>-SDD.md` on Linux) and call upload-attachment with:
  - issue key `<KEY>`;
  - filename `<KEY>-SDD.md` (always this exact name, so later uploads become newer versions rather than competing files);
  - content type `text/markdown`.
- **Comment:** ask whether to add a comment, and if yes post a short one, for example: "Business SDD v<n> attached as <KEY>-SDD.md (<number of FRs> requirements, <number of ACs> acceptance criteria, <number> open questions). Ready for development."
- **Confirm and report:** re-read the ticket's attachments to confirm the upload is there. Report the attachment name, its date, and what the developer does next: they clone the repository and run `factory-start --workdir <clone> --issue <KEY>`. The factory picks up this attachment and its screenshots automatically.
- **If the upload fails:** show the error. Tell the user the local file `<KEY>-SDD.md` is ready to attach by hand in Jira (Attach → choose the file), keeping that exact name.

## Never

- Change the ticket's summary, description, status, assignee or other fields.
- Delete attachments or comments.
- Upload anything the user has not explicitly approved.
- Invent requirements, figures or acceptance criteria the user has not confirmed.
