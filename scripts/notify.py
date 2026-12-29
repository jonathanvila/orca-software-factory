#!/usr/bin/env python3
"""Send a notification to the globally configured chat provider.

Supported providers:
  - teams:        POST to TEAMS_WEBHOOK_URL
  - google_chat:  POST to GOOGLE_CHAT_WEBHOOK_URL
  - telegram:     POST to the Telegram Bot API using TELEGRAM_BOT_TOKEN and
                  TELEGRAM_CHAT_ID (TELEGRAM_API_BASE_URL overrides the API root)

Provider resolution:
  - NOTIFICATION_PROVIDER=teams|google_chat|telegram
  - or inferred when exactly one channel is configured.

The JSON receipt is written to stdout (or --output). Webhook URLs, bot tokens
and chat IDs are never written to the receipt.
"""

import argparse
import datetime
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_TELEGRAM_API_BASE_URL = "https://api.telegram.org"
TELEGRAM_MAX_MESSAGE_LENGTH = 4096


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
    telegram_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    telegram_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    telegram_base = (
        os.environ.get("TELEGRAM_API_BASE_URL", "").strip() or DEFAULT_TELEGRAM_API_BASE_URL
    )

    configured = []
    if teams_url:
        configured.append("teams")
    if chat_url:
        configured.append("google_chat")
    if telegram_token or telegram_chat_id:
        configured.append("telegram")

    if not provider:
        if len(configured) > 1:
            raise NotifyError(
                "Multiple notification channels configured (" + ", ".join(configured) +
                "); set NOTIFICATION_PROVIDER."
            )
        if configured:
            provider = configured[0]
        else:
            raise NotifyError(
                "No notification channel configured (set NOTIFICATION_PROVIDER and its settings)."
            )

    if provider == "teams":
        if not teams_url:
            raise NotifyError("NOTIFICATION_PROVIDER=teams requires TEAMS_WEBHOOK_URL")
        return provider, {"url": teams_url}
    if provider == "google_chat":
        if not chat_url:
            raise NotifyError("NOTIFICATION_PROVIDER=google_chat requires GOOGLE_CHAT_WEBHOOK_URL")
        return provider, {"url": chat_url}
    if provider == "telegram":
        if not telegram_token or not telegram_chat_id:
            raise NotifyError(
                "NOTIFICATION_PROVIDER=telegram requires TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID"
            )
        return provider, {
            "bot_token": telegram_token,
            "chat_id": telegram_chat_id,
            "api_base_url": telegram_base.rstrip("/"),
        }
    raise NotifyError(
        f"Unsupported NOTIFICATION_PROVIDER: {provider} (use teams, google_chat or telegram)"
    )


def build_payload(provider, target, title, text):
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
    if provider == "telegram":
        message = f"{title}\n\n{text}" if title else text
        if len(message) > TELEGRAM_MAX_MESSAGE_LENGTH:
            message = message[:TELEGRAM_MAX_MESSAGE_LENGTH - 3] + "..."
        return {"chat_id": target["chat_id"], "text": message}
    return {"text": f"*{title}*\n{text}" if title else text}


def _redact(value, secret):
    if not secret:
        return value
    return value.replace(secret, "<redacted>")


def send(provider, target, payload, timeout=30):
    secret = target.get("bot_token", "") if provider == "telegram" else ""
    if provider == "telegram":
        url = f"{target['api_base_url']}/bot{target['bot_token']}/sendMessage"
    else:
        url = target["url"]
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
            status = response.status
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:500].strip()
        except Exception:
            pass
        message = f"{provider} webhook returned HTTP {exc.code}"
        if detail:
            message += f": {_redact(detail, secret)}"
        raise NotifyError(message) from exc
    except urllib.error.URLError as exc:
        raise NotifyError(
            f"Could not reach {provider} webhook: {_redact(str(exc.reason), secret)}"
        ) from exc

    if provider == "telegram":
        try:
            parsed = json.loads(body)
        except Exception as exc:
            raise NotifyError("Telegram API returned a non-JSON response") from exc
        if not parsed.get("ok"):
            description = _redact(str(parsed.get("description") or "unknown error"), secret)
            raise NotifyError(f"Telegram API rejected the message: {description[:400]}")
        # Do not persist Telegram's raw result object; keep a small safe summary.
        body = json.dumps({
            "ok": True,
            "message_id": (parsed.get("result") or {}).get("message_id"),
        })
    return status, _redact(body, secret)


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
        provider, target = resolve_provider()
        payload = build_payload(provider, target, args.title, text)
        status, response_body = send(provider, target, payload)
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
    if provider == "telegram":
        # Avoid recording the chat id in artifacts that may be shared.
        receipt["chat_id_sha256"] = hashlib.sha256(
            str(target["chat_id"]).encode("utf-8")
        ).hexdigest()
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
