#!/usr/bin/env python3
"""Fetch an issue snapshot from the globally configured issue tracker.

Writes provider-neutral `issue.json` and `issue.md` into the output directory.
Credentials are read from the process environment (normally exported by
factory-start from the factory env file) and are never printed.
"""

import argparse
import base64
import json
import os
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request


class FetchError(Exception):
    pass


def request_json(url, headers, timeout=30):
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            try:
                return json.loads(body)
            except json.JSONDecodeError as exc:
                raise FetchError(f"Tracker returned non-JSON response from {url}") from exc
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:500].strip()
        except Exception:
            pass
        message = f"Tracker request failed ({exc.code}) for {url}"
        if detail:
            message += f": {detail}"
        raise FetchError(message) from exc
    except urllib.error.URLError as exc:
        raise FetchError(f"Could not reach tracker at {url}: {exc.reason}") from exc


def fetch_github(number, repo):
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise FetchError("GITHUB_TOKEN is not set")
    if not repo:
        raise FetchError("GitHub Issues require a GitHub origin repository")

    api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "orca-software-factory",
    }
    issue_url = f"{api}/repos/{repo}/issues/{number}"
    issue = request_json(issue_url, headers)
    if "pull_request" in issue:
        raise FetchError(f"{repo}#{number} is a pull request, not an issue")

    comments = []
    page = 1
    while True:
        comments_url = f"{api}/repos/{repo}/issues/{number}/comments?per_page=100&page={page}"
        batch = request_json(comments_url, headers)
        if not isinstance(batch, list):
            raise FetchError(f"Unexpected comments response for {repo}#{number}")
        comments.extend(batch)
        if len(batch) < 100:
            break
        page += 1

    return {
        "tracker": "github",
        "key": str(number),
        "ref": f"#{number}",
        "title": issue.get("title") or "",
        "state": issue.get("state") or "",
        "url": issue.get("html_url") or f"https://github.com/{repo}/issues/{number}",
        "author": (issue.get("user") or {}).get("login"),
        "assignees": [a.get("login") for a in issue.get("assignees") or [] if a.get("login")],
        "labels": [label.get("name") for label in issue.get("labels") or [] if label.get("name")],
        "created_at": issue.get("created_at"),
        "updated_at": issue.get("updated_at"),
        "body": issue.get("body") or "",
        "comments": [
            {
                "id": comment.get("id"),
                "html_url": comment.get("html_url"),
                "author": (comment.get("user") or {}).get("login"),
                "created_at": comment.get("created_at"),
                "updated_at": comment.get("updated_at"),
                "body": comment.get("body") or "",
            }
            for comment in comments
        ],
        "repository": repo,
    }


def adf_to_text(node):
    """Best-effort plain-text/Markdown rendering of Jira Atlassian Document Format."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(adf_to_text(item) for item in node)
    if not isinstance(node, dict):
        return ""

    node_type = node.get("type")
    if node_type == "text":
        return node.get("text", "")
    if node_type == "hardBreak":
        return "\n"
    if node_type == "codeBlock":
        inner = adf_to_text(node.get("content", [])).rstrip("\n")
        return f"```\n{inner}\n```\n"
    if node_type == "bulletList":
        return "".join(
            "- " + adf_to_text(item).strip().replace("\n", "\n  ") + "\n"
            for item in node.get("content", [])
        )
    if node_type == "orderedList":
        return "".join(
            f"{index}. " + adf_to_text(item).strip().replace("\n", "\n  ") + "\n"
            for index, item in enumerate(node.get("content", []), start=1)
        )
    if node_type == "listItem":
        return adf_to_text(node.get("content", [])).strip()
    if node_type == "heading":
        level = int((node.get("attrs") or {}).get("level", 1))
        return "\n" + "#" * max(1, min(level, 6)) + " " + adf_to_text(node.get("content", [])).strip() + "\n\n"
    if node_type == "rule":
        return "\n---\n"

    inner = adf_to_text(node.get("content", [])) if node.get("content") else ""
    if node_type == "paragraph":
        return inner + "\n\n"
    if node_type in ("tableRow", "tableCell", "tableHeader"):
        return inner + "\n"
    return inner


def jira_body(description):
    if description is None:
        return ""
    if isinstance(description, str):
        return description
    return adf_to_text(description).strip()


def jira_auth():
    base_url = os.environ.get("JIRA_BASE_URL", "").rstrip("/")
    token = os.environ.get("JIRA_TOKEN", "")
    if not base_url or not token:
        raise FetchError("JIRA_BASE_URL and JIRA_TOKEN must be set for Jira issues")

    email = os.environ.get("JIRA_EMAIL", "")
    if email:
        credentials = base64.b64encode(f"{email}:{token}".encode("utf-8")).decode("ascii")
        authorization = f"Basic {credentials}"
    else:
        authorization = f"Bearer {token}"
    headers = {"Authorization": authorization, "Accept": "application/json"}
    return base_url, headers


def fetch_jira(key):
    base_url, headers = jira_auth()

    issue_key = urllib.parse.quote(key, safe="")
    issue = request_json(f"{base_url}/rest/api/2/issue/{issue_key}", headers)
    fields = issue.get("fields") or {}

    comments = []
    start_at = 0
    while True:
        payload = request_json(
            f"{base_url}/rest/api/2/issue/{issue_key}/comment?startAt={start_at}",
            headers,
        )
        values = payload.get("values") or []
        for comment in values:
            comments.append(
                {
                    "author": (comment.get("author") or {}).get("displayName"),
                    "created_at": comment.get("created"),
                    "body": jira_body(comment.get("body")),
                }
            )
        total = payload.get("total")
        start_at += len(values)
        if not values or total is None or start_at >= total:
            break

    links = []
    for link in fields.get("issuelinks") or []:
        linked = link.get("outwardIssue") or link.get("inwardIssue") or {}
        if linked.get("key"):
            links.append(
                {
                    "key": linked.get("key"),
                    "summary": (linked.get("fields") or {}).get("summary"),
                    "relation": (link.get("type") or {}).get("name"),
                }
            )

    return {
        "tracker": "jira",
        "key": key,
        "ref": key,
        "title": fields.get("summary") or "",
        "state": (fields.get("status") or {}).get("name") or "",
        "type": (fields.get("issuetype") or {}).get("name") or "",
        "priority": (fields.get("priority") or {}).get("name") or "",
        "url": f"{base_url}/browse/{key}",
        "author": (fields.get("reporter") or {}).get("displayName"),
        "assignee": (fields.get("assignee") or {}).get("displayName"),
        "labels": fields.get("labels") or [],
        "created_at": fields.get("created"),
        "updated_at": fields.get("updated"),
        "body": jira_body(fields.get("description")),
        "comments": comments,
        "links": links,
        "attachments": [
            item.get("filename")
            for item in fields.get("attachment") or []
            if item.get("filename")
        ],
        "attachment_details": [
            {
                "id": str(item.get("id") or ""),
                "filename": item.get("filename") or "",
                "mime_type": item.get("mimeType") or "",
                "size": item.get("size"),
                "created": item.get("created"),
                "author": (item.get("author") or {}).get("displayName"),
                "content_url": item.get("content"),
            }
            for item in fields.get("attachment") or []
            if item.get("filename")
        ],
        "project_key": key.rsplit("-", 1)[0],
        "repository": None,
    }


def render_markdown(issue):
    lines = [f"# Issue {issue.get('ref') or issue.get('key')}: {issue.get('title') or ''}", ""]
    lines.append(f"- Tracker: {issue.get('tracker')}")
    if issue.get("url"):
        lines.append(f"- URL: {issue['url']}")
    if issue.get("repository"):
        lines.append(f"- Repository: {issue['repository']}")
    if issue.get("state"):
        lines.append(f"- State: {issue['state']}")
    if issue.get("type"):
        lines.append(f"- Type: {issue['type']}")
    if issue.get("priority"):
        lines.append(f"- Priority: {issue['priority']}")
    if issue.get("author"):
        lines.append(f"- Author: {issue['author']}")
    if issue.get("assignee"):
        lines.append(f"- Assignee: {issue['assignee']}")
    if issue.get("assignees"):
        lines.append(f"- Assignees: {', '.join(issue['assignees'])}")
    if issue.get("labels"):
        lines.append(f"- Labels: {', '.join(issue['labels'])}")
    if issue.get("created_at"):
        lines.append(f"- Created: {issue['created_at']}")
    if issue.get("updated_at"):
        lines.append(f"- Updated: {issue['updated_at']}")
    if issue.get("links"):
        lines.append(
            "- Links: "
            + "; ".join(f"{link.get('key')} ({link.get('relation')})" for link in issue["links"])
        )
    if issue.get("attachments"):
        lines.append(f"- Attachments: {', '.join(issue['attachments'])}")
    lines.extend(["", "## Description", "", issue.get("body") or "_(empty)_", ""])
    lines.extend(["## Comments", ""])
    comments = issue.get("comments") or []
    if not comments:
        lines.append("_(no comments)_")
    else:
        for comment in comments:
            lines.append(f"### {comment.get('author') or 'unknown'} — {comment.get('created_at') or ''}")
            lines.append("")
            lines.append(comment.get("body") or "_(empty)_")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_atomic(path, content):
    directory = os.path.dirname(path)
    fd, temp_path = tempfile.mkstemp(dir=directory, prefix=".tmp-", text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tracker", required=True, choices=["github", "jira"])
    parser.add_argument("--issue", required=True)
    parser.add_argument("--repo", default="", help="origin repository path (owner/repo) for GitHub Issues")
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()

    try:
        if args.tracker == "github":
            if not args.issue.isdigit():
                raise FetchError("GitHub issue ID must be numeric")
            issue = fetch_github(args.issue, args.repo)
        else:
            issue = fetch_jira(args.issue)
    except FetchError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    os.makedirs(args.output_dir, exist_ok=True)
    write_atomic(
        os.path.join(args.output_dir, "issue.json"),
        json.dumps(issue, indent=2, ensure_ascii=False) + "\n",
    )
    write_atomic(os.path.join(args.output_dir, "issue.md"), render_markdown(issue))
    return 0


if __name__ == "__main__":
    sys.exit(main())
