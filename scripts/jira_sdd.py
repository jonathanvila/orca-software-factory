#!/usr/bin/env python3
"""Import Jira SDD attachments and publish developer-approved SDDs."""

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fetch_issue import FetchError, jira_auth  # noqa: E402

DEFAULT_MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024


class JiraSddError(Exception):
    pass


class AttachmentChoiceError(JiraSddError):
    pass


class NoSddAttachmentError(JiraSddError):
    pass


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def atomic_write_bytes(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def atomic_write_json(path, obj):
    atomic_write_bytes(path, (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def _origin(url):
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise JiraSddError("Jira attachment URL must use HTTP(S) and contain a valid host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise JiraSddError("Jira attachment URL has an invalid port") from exc
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, parsed.hostname.lower(), port


def _ensure_same_origin(content_url, base_url):
    if _origin(content_url) != _origin(base_url):
        raise JiraSddError(
            "Jira attachment URL does not match the configured Jira scheme and host"
        )


class SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, origin):
        super().__init__()
        self.origin = origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected:
            try:
                same_origin = _origin(newurl) == self.origin
            except JiraSddError:
                same_origin = False
            if not same_origin:
                redirected.remove_header("Authorization")
                redirected.unredirected_hdrs.pop("Authorization", None)
        return redirected


def _http_request(url, headers, data=None, method=None, max_bytes=None):
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(SameOriginRedirectHandler(_origin(url)))
    try:
        with opener.open(request, timeout=60) as response:
            body = response.read(max_bytes + 1) if max_bytes is not None else response.read()
            if max_bytes is not None and len(body) > max_bytes:
                raise JiraSddError(
                    f"Jira attachment exceeds FACTORY_MAX_ATTACHMENT_BYTES ({max_bytes} bytes)"
                )
            return body
    except urllib.error.HTTPError as exc:
        raise JiraSddError(f"Jira request failed (HTTP {exc.code})") from exc
    except urllib.error.URLError as exc:
        raise JiraSddError(f"Could not reach Jira: {exc.reason}") from exc


def _max_attachment_bytes():
    raw = os.environ.get("FACTORY_MAX_ATTACHMENT_BYTES", "")
    if not raw:
        return DEFAULT_MAX_ATTACHMENT_BYTES
    try:
        value = int(raw)
    except ValueError as exc:
        raise JiraSddError("FACTORY_MAX_ATTACHMENT_BYTES must be a positive integer") from exc
    if value <= 0:
        raise JiraSddError("FACTORY_MAX_ATTACHMENT_BYTES must be a positive integer")
    return value


def _pick_sdd(attachments, issue_key, attachment_name=None):
    candidates = [
        item for item in attachments
        if str(item.get("filename") or "").lower().endswith((".md", ".markdown"))
    ]
    if not candidates:
        raise NoSddAttachmentError(
            f"No Markdown SDD attached to {issue_key}; attach one in Jira or pass --sdd PATH."
        )

    if attachment_name:
        candidates = [
            item for item in candidates
            if str(item.get("filename") or "").casefold() == attachment_name.casefold()
        ]
        if not candidates:
            names = sorted({str(item.get("filename") or "") for item in attachments
                            if str(item.get("filename") or "").lower().endswith((".md", ".markdown"))})
            raise AttachmentChoiceError(
                f"No Markdown attachment named {attachment_name!r} was found. "
                f"Available names: {', '.join(names)}."
            )
    else:
        names = sorted({str(item.get("filename") or "") for item in candidates}, key=str.casefold)
        if len(names) > 1:
            raise AttachmentChoiceError(
                "Several Markdown SDD attachments are available: "
                f"{', '.join(names)}. Rerun with --sdd-attachment NAME."
            )

    def created_key(item):
        created = str(item.get("created") or "")
        try:
            parsed = datetime.datetime.fromisoformat(created.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=datetime.timezone.utc)
            return 1, parsed.timestamp(), str(item.get("id") or "")
        except ValueError:
            return 0, created, str(item.get("id") or "")

    return max(candidates, key=created_key)


def _safe_name(filename):
    basename = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", basename)
    if safe in ("", ".", ".."):
        return "attachment"
    return safe


def _unique_asset_name(filename, attachment_id, used):
    safe = _safe_name(filename)
    if safe not in used:
        used[safe] = str(attachment_id)
        return safe
    if used[safe] == str(attachment_id):
        return safe
    prefix = re.sub(r"[^A-Za-z0-9._-]", "_", str(attachment_id or "attachment"))
    candidate = f"{prefix}-{safe}"
    counter = 1
    while candidate in used and used[candidate] != str(attachment_id):
        candidate = f"{prefix}-{counter}-{safe}"
        counter += 1
    used[candidate] = str(attachment_id)
    return candidate


def _download(detail, base_url, headers, max_bytes):
    content_url = str(detail.get("content_url") or "")
    if not content_url:
        raise JiraSddError(f"Attachment {detail.get('filename')!r} has no content URL")
    _ensure_same_origin(content_url, base_url)
    return _http_request(content_url, headers, max_bytes=max_bytes)


def import_attachments(issue_json, issue_key, workdir, run_dir, attachment_name=None):
    try:
        base_url, headers = jira_auth()
    except FetchError as exc:
        raise JiraSddError(str(exc)) from exc
    issue = json.loads(Path(issue_json).read_text(encoding="utf-8"))
    attachments = issue.get("attachment_details") or []
    selected = _pick_sdd(attachments, issue_key, attachment_name)
    limit = _max_attachment_bytes()

    selected_data = _download(selected, base_url, headers, limit)
    image_details = [
        item for item in attachments
        if str(item.get("mime_type") or "").lower().startswith("image/")
        and str(item.get("id") or "") != str(selected.get("id") or "")
    ]
    downloaded_images = [
        (detail, _download(detail, base_url, headers, limit))
        for detail in image_details
    ]

    run_dir = Path(run_dir)
    input_dir = run_dir / "inputs"
    input_assets = input_dir / "assets"
    target_assets = Path(workdir) / "specs" / issue_key / "assets"
    if input_assets.exists():
        shutil.rmtree(input_assets)
    input_assets.mkdir(parents=True, exist_ok=True)
    target_assets.mkdir(parents=True, exist_ok=True)

    po_sdd_path = input_dir / "po-sdd.md"
    atomic_write_bytes(po_sdd_path, selected_data)
    assets = []
    used_names = {}
    for detail, content in downloaded_images:
        attachment_id = str(detail.get("id") or "")
        filename = str(detail.get("filename") or "attachment")
        safe_name = _unique_asset_name(filename, attachment_id, used_names)
        relative_path = Path("specs") / issue_key / "assets" / safe_name
        atomic_write_bytes(input_assets / safe_name, content)
        atomic_write_bytes(Path(workdir) / relative_path, content)
        assets.append({
            "id": attachment_id,
            "filename": filename,
            "path": relative_path.as_posix(),
            "sha256": sha256_bytes(content),
        })

    result = {
        "attachment": {
            "id": str(selected.get("id") or ""),
            "filename": selected.get("filename") or "",
            "created": selected.get("created"),
            "author": selected.get("author"),
            "sha256": sha256_bytes(selected_data),
        },
        "assets": assets,
        "imported_at": now_iso(),
    }
    atomic_write_json(input_dir / "sdd-import.json", result)
    return result


def publish_approved_sdd(issue_key, sdd_path):
    try:
        base_url, headers = jira_auth()
    except FetchError as exc:
        raise JiraSddError(str(exc)) from exc
    content = Path(sdd_path).read_bytes()
    digest = sha256_bytes(content)
    filename = f"{issue_key}-SDD-approved-{digest[:12]}.md"
    boundary = f"----orca-factory-{uuid.uuid4().hex}"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: text/markdown; charset=utf-8\r\n\r\n"
    ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("ascii")
    issue_url = urllib.parse.quote(str(issue_key), safe="")
    attachment_headers = dict(headers)
    attachment_headers.update({
        "Accept": "application/json",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "X-Atlassian-Token": "no-check",
    })
    response = _http_request(
        f"{base_url}/rest/api/2/issue/{issue_url}/attachments",
        attachment_headers,
        data=body,
        method="POST",
    )
    try:
        attachment_result = json.loads(response.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise JiraSddError("Jira returned an invalid attachment response") from exc
    if not isinstance(attachment_result, list) or not attachment_result:
        raise JiraSddError("Jira did not return the uploaded attachment")
    attachment_id = str(attachment_result[0].get("id") or "")
    if not attachment_id:
        raise JiraSddError("Jira attachment response did not include an ID")

    comment = (
        f"The developer-approved SDD is attached as {filename} "
        f"(SHA-256: {digest}). The factory has started validation and implementation."
    )
    comment_body = json.dumps({"body": comment}).encode("utf-8")
    comment_headers = dict(headers)
    comment_headers["Content-Type"] = "application/json"
    comment_response = _http_request(
        f"{base_url}/rest/api/2/issue/{issue_url}/comment",
        comment_headers,
        data=comment_body,
        method="POST",
    )
    try:
        comment_result = json.loads(comment_response.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise JiraSddError("Jira returned an invalid comment response") from exc
    comment_id = str(comment_result.get("id") or "")
    if not comment_id:
        raise JiraSddError("Jira comment response did not include an ID")
    return {
        "attachment_id": attachment_id,
        "filename": filename,
        "comment_id": comment_id,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    importer = subparsers.add_parser("import")
    importer.add_argument("--issue-json", required=True)
    importer.add_argument("--issue", required=True)
    importer.add_argument("--workdir", required=True)
    importer.add_argument("--run-dir", required=True)
    importer.add_argument("--attachment", default=None)
    args = parser.parse_args()

    try:
        if args.command == "import":
            import_attachments(
                args.issue_json, args.issue, args.workdir, args.run_dir, args.attachment,
            )
    except NoSddAttachmentError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except AttachmentChoiceError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (JiraSddError, FetchError, OSError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
