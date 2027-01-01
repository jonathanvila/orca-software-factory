#!/usr/bin/env python3
"""Import the PO's business SDD from a GitHub issue and publish the approved SDD.

The business SDD lives in issue comments: either a comment whose body starts
with the `<!-- orca-factory:business-sdd -->` marker (the SDD is the rest of
the body), or a `<ISSUE>-SDD.md` file uploaded to a comment or the issue body
(GitHub renders it as a /user-attachments/files/ link). Images referenced from
the SDD or the issue body are downloaded into specs/<ISSUE>/assets and the
links rewritten to `assets/<file>`. Approval is written back as a
`<!-- orca-factory:approved-sdd sha256=... -->` issue comment.
"""

import argparse
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from jira_sdd import (  # noqa: E402
    SameOriginRedirectHandler,
    _max_attachment_bytes,
    _origin,
    _safe_name,
    _unique_asset_name,
    atomic_write_bytes,
    atomic_write_json,
    now_iso,
    sha256_bytes,
)

BUSINESS_SDD_MARKER = re.compile(
    r"^<!--\s*orca-factory:business-sdd(?:\s+v=\d+)?\s*-->(?=\r?\n|$)")
APPROVED_SDD_MARKER = "<!-- orca-factory:approved-sdd sha256={digest} -->"
APPROVED_COMMENT_LIMIT = 65000

URL_RE = re.compile(r"https?://[^\s<>\)\]\"']+")
IMAGE_RE = re.compile(r"!\[[^\]]*\]\((https?://[^)\s]+)\)")
IMAGE_CONTENT_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "image/bmp": ".bmp",
}


class GithubSddError(Exception):
    pass


class NoBusinessSddError(GithubSddError):
    pass


def _parse_ts(value):
    text = str(value or "")
    try:
        import datetime
        parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return 0.0


def _github_context():
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise GithubSddError("GITHUB_TOKEN is not configured")
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    origins = set()
    for raw in ("github.com", os.environ.get("GITHUB_HOST", ""), api):
        raw = str(raw or "").strip()
        if not raw:
            continue
        if "://" not in raw:
            raw = "https://" + raw
        try:
            origins.add(_origin(raw))
        except Exception:
            continue
    return token, api, origins


def _api_headers(token):
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "orca-software-factory",
    }


def _api_get(url, token):
    request = urllib.request.Request(url, headers=_api_headers(token), method="GET")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raise GithubSddError(f"GitHub API GET {url} failed with HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise GithubSddError(f"Could not reach GitHub API: {exc.reason}") from exc


def _api_post(url, token, payload):
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=dict(_api_headers(token), **{"Content-Type": "application/json"}),
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raise GithubSddError(f"GitHub API POST {url} failed with HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise GithubSddError(f"Could not reach GitHub API: {exc.reason}") from exc


def _fetch_comments(api, repo, number, token):
    comments = []
    page = 1
    while True:
        url = f"{api}/repos/{repo}/issues/{number}/comments?per_page=100&page={page}"
        batch = _api_get(url, token)
        if not isinstance(batch, list):
            raise GithubSddError(f"Unexpected comments response for {repo}#{number}")
        comments.extend(batch)
        if len(batch) < 100:
            return comments
        page += 1


def _marked_body(body):
    text = str(body or "").lstrip()
    match = BUSINESS_SDD_MARKER.match(text)
    if not match:
        return None
    return text[match.end():].lstrip("\r\n")


def _clean_url(url):
    return url.rstrip(".,)]>'\"")


def _urls(text):
    return [_clean_url(u) for u in URL_RE.findall(text or "")]


def _file_sdd_links(text, issue_key, accepted):
    links = []
    for url in _urls(text):
        parsed = urllib.parse.urlsplit(url)
        try:
            origin = _origin(url)
        except Exception:
            continue
        if origin not in accepted:
            continue
        if not parsed.path.startswith("/user-attachments/files/"):
            continue
        filename = urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1])
        if filename.casefold() == f"{issue_key}-sdd.md".casefold():
            links.append(url)
    return links


def _image_urls(text, accepted):
    urls = []
    for url in IMAGE_RE.findall(text or ""):
        url = _clean_url(url)
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        try:
            origin = _origin(url)
        except Exception:
            continue
        if (origin in accepted and parsed.path.startswith("/user-attachments/")) or \
                host.endswith("githubusercontent.com"):
            urls.append(url)
    return urls


def _comment_sort_id(comment):
    try:
        return int(str((comment or {}).get("id") or 0))
    except ValueError:
        return 0


def _select_candidate(issue, comments, issue_key, accepted, comment_id=None):
    """Return {kind, sdd_text|file_url, comment} for the best SDD container."""
    if comment_id is not None:
        selected = None
        for comment in comments:
            if str(comment.get("id") or "") == str(comment_id):
                selected = comment
                break
        if selected is None:
            raise NoBusinessSddError(
                f"--sdd-comment {comment_id}: no such comment on #{issue_key}."
            )
        body = _marked_body(selected.get("body"))
        if body is not None:
            return {"kind": "comment_body", "sdd_text": body, "comment": selected}
        links = _file_sdd_links(selected.get("body"), issue_key, accepted)
        if links:
            return {"kind": "attached_file", "file_url": links[0], "comment": selected}
        raise NoBusinessSddError(
            f"Comment {comment_id} on #{issue_key} is not a business-SDD comment: "
            f"it has no orca-factory:business-sdd marker and no {issue_key}-SDD.md link."
        )

    containers = []
    issue_links = _file_sdd_links(issue.get("body"), issue_key, accepted)
    if issue_links:
        issue_ts = max(_parse_ts(issue.get("created_at")), _parse_ts(issue.get("updated_at")))
        containers.append((issue_ts, 0, {
            "kind": "attached_file", "file_url": issue_links[0], "comment": None,
        }))
    for comment in comments:
        ts = _parse_ts(comment.get("created_at"))
        cid = _comment_sort_id(comment)
        body = _marked_body(comment.get("body"))
        if body is not None:
            containers.append((ts, cid, {
                "kind": "comment_body", "sdd_text": body, "comment": comment,
            }))
            continue
        links = _file_sdd_links(comment.get("body"), issue_key, accepted)
        if links:
            containers.append((ts, cid, {
                "kind": "attached_file", "file_url": links[0], "comment": comment,
            }))
    if not containers:
        raise NoBusinessSddError(
            f"No local SDD and no business-SDD comment on #{issue_key}; add "
            "docs/specs/... referencing the issue, pass --sdd, or post the "
            f"business SDD with the issue-sdd skill, or attach {issue_key}-SDD.md "
            "to an issue comment."
        )
    containers.sort(key=lambda item: (item[0], item[1]))
    return containers[-1][2]


def _download(url, token, accepted, max_bytes):
    headers = {}
    try:
        origin = _origin(url)
    except Exception as exc:
        raise GithubSddError(f"Invalid download URL {url}: {exc}") from exc
    if origin in accepted:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(SameOriginRedirectHandler(origin))
    try:
        with opener.open(request, timeout=60) as response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise GithubSddError(
                    f"GitHub attachment exceeds FACTORY_MAX_ATTACHMENT_BYTES ({max_bytes} bytes)"
                )
            content_type = str(response.headers.get("Content-Type") or "")
            return body, content_type.split(";")[0].strip().lower()
    except urllib.error.HTTPError as exc:
        raise GithubSddError(f"Download of {url} failed with HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise GithubSddError(f"Could not download {url}: {exc.reason}") from exc


def import_sdd(issue_json, issue_key, workdir, run_dir, comment_id=None):
    token, api, accepted = _github_context()
    issue = json.loads(Path(issue_json).read_text(encoding="utf-8"))
    repo = issue.get("repository")
    if not repo:
        raise GithubSddError("issue.json has no repository")
    comments = _fetch_comments(api, repo, issue_key, token)
    candidate = _select_candidate(issue, comments, issue_key, accepted, comment_id)
    limit = _max_attachment_bytes()

    if candidate["kind"] == "attached_file":
        file_data, _ = _download(candidate["file_url"], token, accepted, limit)
        try:
            sdd_text = file_data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GithubSddError(
                f"Attached SDD file {candidate['file_url']} is not valid UTF-8"
            ) from exc
    else:
        sdd_text = candidate["sdd_text"]

    comment = candidate.get("comment") or {}
    container_id = str(comment.get("id") or "issue")

    # Collect referenced images from the SDD text and the issue body.
    image_map = {}
    for url in _image_urls(issue.get("body"), accepted):
        image_map.setdefault(url, None)
    for url in _image_urls(sdd_text, accepted):
        image_map.setdefault(url, None)

    run_dir = Path(run_dir)
    input_dir = run_dir / "inputs"
    input_assets = input_dir / "assets"
    target_assets = Path(workdir) / "specs" / str(issue_key) / "assets"
    if input_assets.exists():
        shutil.rmtree(input_assets)
    input_assets.mkdir(parents=True, exist_ok=True)
    target_assets.mkdir(parents=True, exist_ok=True)

    assets = []
    used_names = {}
    for index, url in enumerate(sorted(image_map)):
        data, content_type = _download(url, token, accepted, limit)
        if not content_type.startswith("image/"):
            print(
                f"Warning: skipping {url}: content type {content_type or 'unknown'} is not an image",
                file=sys.stderr,
            )
            continue
        filename = urllib.parse.unquote(
            urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1])
        safe = _safe_name(filename)
        if "." not in safe.lstrip("."):
            safe += IMAGE_CONTENT_EXTENSIONS.get(content_type, ".img")
        asset_id = sha256_bytes(url.encode("utf-8"))[:10]
        safe = _unique_asset_name(safe, f"{container_id}-{index}-{asset_id}", used_names)
        relative_path = Path("specs") / str(issue_key) / "assets" / safe
        atomic_write_bytes(input_assets / safe, data)
        atomic_write_bytes(Path(workdir) / relative_path, data)
        image_map[url] = safe
        assets.append({
            "id": asset_id,
            "filename": filename,
            "url": url,
            "path": relative_path.as_posix(),
            "sha256": sha256_bytes(data),
        })

    raw_sha256 = sha256_bytes(sdd_text.encode("utf-8"))
    for url, safe in image_map.items():
        if safe:
            sdd_text = sdd_text.replace(url, f"assets/{safe}")

    sdd_bytes = sdd_text.encode("utf-8")
    atomic_write_bytes(input_dir / "po-sdd.md", sdd_bytes)

    result = {
        "source": "github_comment",
        "kind": candidate["kind"],
        "comment": {
            "id": str(comment.get("id") or ""),
            "html_url": comment.get("html_url") or "",
            "author": (comment.get("user") or {}).get("login"),
            "created_at": comment.get("created_at"),
            "sha256": raw_sha256,
        },
        "assets": assets,
        "imported_at": now_iso(),
    }
    if candidate["kind"] == "attached_file":
        result["file_url"] = candidate["file_url"]
    atomic_write_json(input_dir / "sdd-import.json", result)
    return result


def latest_business_sdd_sha256(issue_json, issue_key):
    """SHA-256 of the current business SDD, or None if none is present.

    Best-effort change detection for resume: API failures return None rather
    than blocking the run.
    """
    try:
        token, api, accepted = _github_context()
        issue = json.loads(Path(issue_json).read_text(encoding="utf-8"))
        repo = issue.get("repository")
        if not repo:
            return None
        comments = _fetch_comments(api, repo, issue_key, token)
        candidate = _select_candidate(issue, comments, issue_key, accepted)
        if candidate["kind"] == "attached_file":
            data, _ = _download(
                candidate["file_url"], token, accepted, _max_attachment_bytes())
            return sha256_bytes(data)
        return sha256_bytes(candidate["sdd_text"].encode("utf-8"))
    except Exception:
        return None


def publish_approved_sdd(issue_key, repository, sdd_path):
    token, api, _ = _github_context()
    content = Path(sdd_path).read_text(encoding="utf-8")
    digest = sha256_bytes(content.encode("utf-8"))
    marker = APPROVED_SDD_MARKER.format(digest=digest)
    header = (
        f"{marker}\n"
        f"Developer-approved SDD (SHA-256 {digest}). The factory has started "
        "validation and implementation."
    )
    details = (
        f"\n\n<details><summary>Approved SDD</summary>\n\n{content}\n</details>"
    )
    body = header + details
    if len(body) > APPROVED_COMMENT_LIMIT:
        body = (
            f"{header}\n\nThe approved SDD is committed in the MR branch at "
            f"specs/{issue_key}/spec.md."
        )
    result = _api_post(
        f"{api}/repos/{repository}/issues/{issue_key}/comments", token,
        {"body": body},
    )
    comment_id = str(result.get("id") or "")
    if not comment_id:
        raise GithubSddError("GitHub comment response did not include an ID")
    return {
        "comment_id": comment_id,
        "html_url": result.get("html_url") or "",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    importer = subparsers.add_parser("import")
    importer.add_argument("--issue-json", required=True)
    importer.add_argument("--issue", required=True)
    importer.add_argument("--workdir", required=True)
    importer.add_argument("--run-dir", required=True)
    importer.add_argument("--comment", default=None)
    args = parser.parse_args()

    try:
        if args.command == "import":
            import_sdd(
                args.issue_json, args.issue, args.workdir, args.run_dir, args.comment,
            )
    except NoBusinessSddError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (GithubSddError, OSError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
