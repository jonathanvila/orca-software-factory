#!/usr/bin/env python3
"""Send a notification to the globally configured chat provider.

Supported providers:
  - teams:        POST to TEAMS_WEBHOOK_URL
  - google_chat:  POST to GOOGLE_CHAT_WEBHOOK_URL

Provider resolution:
  - NOTIFICATION_PROVIDER=teams|google_chat
  - or inferred when exactly one of the two webhook URLs is configured.

The JSON receipt is written to stdout (or --output). Webhook URLs and tokens
are never written to the receipt.
"""

import argparse
import datetime
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request


class NotifyError(Exception):
    pass


def load_env_file(path):
    if not path or not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export "):].strip()
            if not key or not key.replace("_", "").isalnum():
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if key not in os.environ:
                os.environ[key] = value


def resolve_provider():
    provider = os.environ.get("NOTIFICATION_PROVIDER", "").strip()
    teams_url = os.environ.get("TEAMS_WEBHOOK_URL", "").strip()
    chat_url = os.environ.get("GOOGLE_CHAT_WEBHOOK_URL", "").strip()
    if not provider:
        if teams_url and chat_url:
            raise NotifyError("Both TEAMS_WEBHOOK_URL and GOOGLE_CHAT_WEBHOOK_URL are set; set NOTIFICATION_PROVIDER.")
        if teams_url:
            provider = "teams"
        elif chat_url:
            provider = "google_chat"
        else:
            raise NotifyError("No notification channel configured (set NOTIFICATION_PROVIDER and its webhook URL).")
    if provider == "teams":
        if not teams_url:
            raise NotifyError("NOTIFICATION_PROVIDER=teams requires TEAMS_WEBHOOK_URL")
        return provider, teams_url
    if provider == "google_chat":
        if not chat_url:
            raise NotifyError("NOTIFICATION_PROVIDER=google_chat requires GOOGLE_CHAT_WEBHOOK_URL")
        return provider, chat_url
    raise NotifyError(f"Unsupported NOTIFICATION_PROVIDER: {provider} (use teams or google_chat)")


def build_payload(provider, title, text):
    if provider == "teams":
        payload = {
            "@type": "MessageCard",
            "@context": "https://schema.org/extensions",
            "summary": title or text[:100],
            "title": title,
            "text": text,
        }
        if not title:
            payload.pop("title")
        return payload
    return {"text": f"*{title}*\n{text}" if title else text}


def send(provider, url, payload, timeout=30):
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=UTF-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            return response.status, body
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:500].strip()
        except Exception:
            pass
        message = f"{provider} webhook returned HTTP {exc.code}"
        if detail:
            message += f": {detail}"
        raise NotifyError(message) from exc
    except urllib.error.URLError as exc:
        raise NotifyError(f"Could not reach {provider} webhook: {exc.reason}") from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--title", default="")
    parser.add_argument("--text", default="")
    parser.add_argument("--text-file", default="", help="read notification text from a file")
    parser.add_argument("--env-file", default="", help="optional KEY=VALUE file to load before resolving config")
    parser.add_argument("--output", default="", help="write the JSON receipt to this file instead of stdout")
    args = parser.parse_args()

    load_env_file(args.env_file)

    text = args.text
    if args.text_file:
        with open(args.text_file, encoding="utf-8") as handle:
            text = handle.read()
    if not text:
        print("Error: provide --text or --text-file", file=sys.stderr)
        return 2

    try:
        provider, url = resolve_provider()
        payload = build_payload(provider, args.title, text)
        status, response_body = send(provider, url, payload)
    except NotifyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    receipt = {
        "provider": provider,
        "sent_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "http_status": status,
        "response": response_body[:500],
        "payload_sha256": hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest(),
    }
    output = json.dumps(receipt, indent=2) + "\n"
    if args.output:
        os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(output)
    else:
        sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
