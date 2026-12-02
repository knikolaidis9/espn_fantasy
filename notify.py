"""Telegram delivery and logging for the fantasy bot."""
import json
import re
import time
from datetime import datetime

import requests

MESSAGE_LIMIT = 3900
TAG_RE = re.compile(r"<[^>]+>")
BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
# Who answers Telegram commands for the bot (see Telegram.web_status).
POLLED, HOSTED, BROKEN, UNKNOWN = "polled", "hosted", "broken", "unknown"
HEALTH_TIMEOUT = 30
HEALTH_RETRY_SECONDS = 5


def redact(text):
    """Hide the Telegram bot token, which requests puts in the URL of its error messages."""
    return BOT_TOKEN_RE.sub("bot<hidden>", str(text))


def log(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {redact(msg)}", flush=True)


def chunks(text, limit=MESSAGE_LIMIT):
    out, cur = [], ""
    for block in text.split("\n\n"):
        candidate = f"{cur}\n\n{block}" if cur else block
        if len(candidate) <= limit:
            cur = candidate
            continue
        if cur:
            out.append(cur)
        while len(block) > limit:
            cut = block.rfind("\n", 0, limit)
            cut = cut if cut > 0 else limit
            out.append(block[:cut])
            block = block[cut:].lstrip("\n")
        cur = block
    if cur:
        out.append(cur)
    return out


class Telegram:
    def __init__(self, token, chat_id):
        self.base = f"https://api.telegram.org/bot{token}"
        self.chat_id = str(chat_id) if chat_id else ""
        self.offset = None

    def send(self, text):
        for part in chunks(text):
            r = requests.post(
                f"{self.base}/sendMessage",
                json={"chat_id": self.chat_id, "text": part, "parse_mode": "HTML", "disable_web_page_preview": True},
                timeout=20,
            )
            if r.status_code == 400 and "parse entities" in r.text:
                r = requests.post(f"{self.base}/sendMessage", timeout=20,
                                  json={"chat_id": self.chat_id, "text": TAG_RE.sub("", part), "disable_web_page_preview": True})
            if not r.ok:
                log(f"Telegram send failed: {r.status_code} {r.text[:200]}")

    def set_commands(self, commands):
        try:
            r = requests.post(
                f"{self.base}/setMyCommands",
                json={"commands": [{"command": c, "description": d} for c, d in commands]},
                timeout=20,
            )
            if not r.ok:
                log(f"Could not register commands: {r.status_code} {r.text[:200]}")
        except requests.RequestException as e:
            log(f"Could not register commands: {e}")

    def updates(self, timeout=25):
        params = {"timeout": timeout, "allowed_updates": json.dumps(["message"])}
        if self.offset is not None:
            params["offset"] = self.offset
        r = requests.get(f"{self.base}/getUpdates", params=params, timeout=timeout + 15)
        r.raise_for_status()
        result = r.json().get("result", [])
        if result:
            self.offset = result[-1]["update_id"] + 1
        return result

    def webhook_url(self):
        """Address of the web deployment Telegram sends updates to; '' when the bot is polled."""
        r = requests.get(f"{self.base}/getWebhookInfo", timeout=20)
        r.raise_for_status()
        return (r.json().get("result") or {}).get("url") or ""

    def web_status(self):
        """Who answers commands for this bot, as (status, detail).

        POLLED: nobody, so the scheduled runner polls. HOSTED: a web deployment that is up.
        BROKEN: a web deployment that answered with an error twice in a row. UNKNOWN: the check
        itself failed. The detail never holds the address, because the runner's log is public."""
        try:
            url = self.webhook_url()
            if not url:
                return POLLED, ""
            reply = requests.get(url, timeout=HEALTH_TIMEOUT)
            if not reply.ok:  # a passing hiccup must not be taken for a dead deployment
                time.sleep(HEALTH_RETRY_SECONDS)
                reply = requests.get(url, timeout=HEALTH_TIMEOUT)
        except requests.RequestException as e:
            return UNKNOWN, type(e).__name__
        return (HOSTED, "") if reply.ok else (BROKEN, f"HTTP {reply.status_code}")

    def set_webhook(self, url, secret):
        """Point Telegram at a web deployment. Returns '' on success, otherwise Telegram's answer."""
        r = requests.post(f"{self.base}/setWebhook", timeout=20,
                          json={"url": url, "secret_token": secret, "allowed_updates": ["message"]})
        return "" if r.ok else f"{r.status_code} {r.text[:200]}"
