#!/usr/bin/env python3
"""Idempotent Git push and GitHub PR / GitLab MR publisher.

Used by scripts/factory_coordinator.py and runnable as a small CLI helper.
Tokens are read from the environment and are never printed or written to
artifacts. All HTTP error messages include only status and a truncated body.
"""

import argparse
import base64
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request


class PublishError(Exception):
    pass


def _truncate(text, limit=600):
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _request_json(method, url, headers, payload=None, timeout=30):
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers = dict(headers)
        headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(body) if body else {}
            except json.JSONDecodeError:
                parsed = {"raw": body}
            return response.status, parsed
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = _truncate(exc.read().decode("utf-8", errors="replace"))
        except Exception:
            pass
        message = f"SCM API {method} {url} failed with HTTP {exc.code}"
        if detail:
            message += f": {detail}"
        raise PublishError(message) from exc
    except urllib.error.URLError as exc:
        raise PublishError(f"Could not reach SCM API {url}: {exc.reason}") from exc


def git_push(worktree, branch, provider, token, remote="origin"):
    """Push HEAD to the remote branch without putting tokens in argv/logs."""
    if not branch:
        raise PublishError("Cannot push without a branch name")
    full_ref = branch if branch.startswith("refs/heads/") else f"refs/heads/{branch}"
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        # Use the configured URL so url.<mirror>.insteadOf rewrites used for
        # offline/mirrored pushes do not hide HTTPS credentials requirements.
        remote_url = subprocess.run(
            ["git", "-C", worktree, "config", "--get", f"remote.{remote}.url"],
            capture_output=True, text=True, check=True, timeout=30,
        ).stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise PublishError(f"Could not read git remote '{remote}' from {worktree}: {exc}") from exc

    if remote_url.startswith("http://") or remote_url.startswith("https://"):
        if not token:
            raise PublishError("Missing factory SCM token for HTTPS push")
        username = "x-access-token" if provider == "github" else "oauth2"
        basic = base64.b64encode(f"{username}:{token}".encode("utf-8")).decode("ascii")
        try:
            count = int(env.get("GIT_CONFIG_COUNT", "0"))
        except ValueError:
            count = 0
        env[f"GIT_CONFIG_KEY_{count}"] = "http.extraHeader"
        env[f"GIT_CONFIG_VALUE_{count}"] = f"Authorization: Basic {basic}"
        env["GIT_CONFIG_COUNT"] = str(count + 1)

    refspec = f"HEAD:{full_ref}"
    try:
        result = subprocess.run(
            ["git", "-C", worktree, "push", remote, refspec],
            capture_output=True, text=True, env=env, timeout=180,
        )
    except subprocess.TimeoutExpired as exc:
        raise PublishError("git push timed out") from exc
    if result.returncode != 0:
        detail = _truncate(result.stderr or result.stdout)
        raise PublishError(f"git push failed: {detail}")
    return branch


def create_github_pr(repository, branch, base_branch, title, body, token):
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    if not token:
        raise PublishError("GITHUB_TOKEN is required to create a GitHub PR")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "orca-software-factory",
    }
    owner = repository.split("/", 1)[0]
    query = urllib.parse.urlencode(
        {"state": "all", "head": f"{owner}:{branch}"}
    )
    _, existing = _request_json("GET", f"{api}/repos/{repository}/pulls?{query}", headers)
    if isinstance(existing, list) and existing:
        pr = existing[0]
        return {
            "provider": "github",
            "kind": "pull_request",
            "id": pr.get("number"),
            "number": pr.get("number"),
            "url": pr.get("html_url"),
            "title": pr.get("title"),
            "state": pr.get("state"),
            "branch": branch,
            "base_branch": base_branch,
            "repository": repository,
            "existing": True,
        }
    payload = {"title": title, "head": branch, "base": base_branch, "body": body}
    try:
        _, created = _request_json("POST", f"{api}/repos/{repository}/pulls", headers, payload)
    except PublishError:
        # A concurrent/retried create may have succeeded; inspect before failing.
        _, existing = _request_json("GET", f"{api}/repos/{repository}/pulls?{query}", headers)
        if isinstance(existing, list) and existing:
            pr = existing[0]
            return {
                "provider": "github",
                "kind": "pull_request",
                "id": pr.get("number"),
                "number": pr.get("number"),
                "url": pr.get("html_url"),
                "title": pr.get("title"),
                "state": pr.get("state"),
                "branch": branch,
                "base_branch": base_branch,
                "repository": repository,
                "existing": True,
            }
        raise
    return {
        "provider": "github",
        "kind": "pull_request",
        "id": created.get("number"),
        "number": created.get("number"),
        "url": created.get("html_url"),
        "title": created.get("title") or title,
        "state": created.get("state") or "open",
        "branch": branch,
        "base_branch": base_branch,
        "repository": repository,
        "existing": False,
    }


def create_gitlab_mr(repository, branch, base_branch, title, description, token):
    base = os.environ.get("GITLAB_BASE_URL", "https://gitlab.com").rstrip("/")
    if not token:
        raise PublishError("GITLAB_TOKEN is required to create a GitLab MR")
    project = urllib.parse.quote(repository, safe="")
    api = f"{base}/api/v4/projects/{project}/merge_requests"
    headers = {"PRIVATE-TOKEN": token, "Accept": "application/json"}
    query = urllib.parse.urlencode(
        {"state": "all", "source_branch": branch, "target_branch": base_branch}
    )
    _, existing = _request_json("GET", f"{api}?{query}", headers)
    if isinstance(existing, list) and existing:
        mr = existing[0]
        return {
            "provider": "gitlab",
            "kind": "merge_request",
            "id": mr.get("iid") or mr.get("id"),
            "iid": mr.get("iid"),
            "url": mr.get("web_url"),
            "title": mr.get("title"),
            "state": mr.get("state"),
            "branch": branch,
            "base_branch": base_branch,
            "repository": repository,
            "existing": True,
        }
    payload = {
        "source_branch": branch,
        "target_branch": base_branch,
        "title": title,
        "description": description,
    }
    try:
        _, created = _request_json("POST", api, headers, payload)
    except PublishError:
        _, existing = _request_json("GET", f"{api}?{query}", headers)
        if isinstance(existing, list) and existing:
            mr = existing[0]
            return {
                "provider": "gitlab",
                "kind": "merge_request",
                "id": mr.get("iid") or mr.get("id"),
                "iid": mr.get("iid"),
                "url": mr.get("web_url"),
                "title": mr.get("title"),
                "state": mr.get("state"),
                "branch": branch,
                "base_branch": base_branch,
                "repository": repository,
                "existing": True,
            }
        raise
    return {
        "provider": "gitlab",
        "kind": "merge_request",
        "id": created.get("iid") or created.get("id"),
        "iid": created.get("iid"),
        "url": created.get("web_url"),
        "title": created.get("title") or title,
        "state": created.get("state") or "opened",
        "branch": branch,
        "base_branch": base_branch,
        "repository": repository,
        "existing": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", required=True, choices=["github", "gitlab"])
    parser.add_argument("--repository", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--base-branch", required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--body-file", required=True)
    parser.add_argument("--worktree", default="")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--output", default="")
    args = parser.parse_args()

    try:
        with open(args.body_file, encoding="utf-8") as handle:
            body = handle.read()
        if args.worktree:
            token = os.environ.get("GITHUB_TOKEN" if args.provider == "github" else "GITLAB_TOKEN", "")
            git_push(args.worktree, args.branch, args.provider, token, args.remote)
        token = os.environ.get("GITHUB_TOKEN" if args.provider == "github" else "GITLAB_TOKEN", "")
        if args.provider == "github":
            result = create_github_pr(
                args.repository, args.branch, args.base_branch, args.title, body, token
            )
        else:
            result = create_gitlab_mr(
                args.repository, args.branch, args.base_branch, args.title, body, token
            )
    except (OSError, PublishError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    output = json.dumps(result, indent=2) + "\n"
    if args.output:
        os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(output)
    else:
        sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
