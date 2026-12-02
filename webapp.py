"""Web entrypoint for serverless hosting (Vercel).

One address (/api) does three jobs:
  POST                    a Telegram update, answered straight away (instant commands)
  GET + the cron secret   the daily trigger from Vercel Cron, which sends the scheduled reports
  GET ?setup=1            registers this deployment as the bot's Telegram webhook
Any other GET returns a one-line status. Trade polling stays with the scheduled runner
(GitHub Actions), which keeps the trade history in state.json.
"""
import hashlib
import hmac
import json
import os
import shutil
import tempfile
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs

import requests

import fantasy_bot as fb
from notify import log, redact

WEBHOOK_PATH = "/api"
MAX_BODY_BYTES = 1_000_000
MIN_SECRET_LENGTH = 16
RECENT_UPDATES = 200
REQUIRED_ENV = ("ESPN_S2", "ESPN_SWID", "TG_TOKEN", "TG_CHAT_ID", "CRON_SECRET")
ADDRESS_ENV = ("PUBLIC_URL", "VERCEL_PROJECT_PRODUCTION_URL")
DEFAULT_TZ = "Europe/Luxembourg"
STATE_COPY_NAME = "fantasy_bot_state.json"
SECRET_HEADER = "HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN"
OK = "200 OK"
BAD_REQUEST = "400 Bad Request"
UNAUTHORIZED = "401 Unauthorized"
FORBIDDEN = "403 Forbidden"
NOT_ALLOWED = "405 Method Not Allowed"
SERVER_ERROR = "500 Internal Server Error"
BAD_GATEWAY = "502 Bad Gateway"
UNAVAILABLE = "503 Service Unavailable"


@dataclass
class Instance:
    """What one warm server instance keeps between requests."""
    bot_factory: Callable
    lock: threading.Lock = field(default_factory=threading.Lock)  # one bot, so one job at a time
    recent: deque = field(default_factory=lambda: deque(maxlen=RECENT_UPDATES))  # update ids already taken
    webhook: str = ""  # the address Telegram was last pointed at from this instance


def webhook_secret(token):
    """The secret Telegram echoes with every update.

    Derived from the bot token, so it needs no setting of its own and does not reveal the token."""
    return hashlib.sha256(f"telegram-webhook:{token}".encode("utf-8")).hexdigest()


def same(sent, expected):
    """Constant-time comparison of a header value with a secret."""
    return hmac.compare_digest(sent.encode("utf-8"), expected.encode("utf-8"))


def use_local_time(zone):
    """Vercel runs in UTC; report dates and trade times should read in the owner's time zone."""
    if hasattr(time, "tzset"):
        os.environ["TZ"] = zone
        time.tzset()


def hosted_state_file(bundled=None, folder=None):
    """A writable copy of the deployed state.json (a deployment's own files are read-only)."""
    bundled = Path(bundled or fb.STATE_FILE)
    target = Path(folder or tempfile.gettempdir()) / STATE_COPY_NAME
    if not target.exists() and bundled.exists():
        shutil.copyfile(bundled, target)
    return target


@lru_cache(maxsize=1)
def get_bot():
    """The bot for this server instance, built on first use and kept while the instance is warm."""
    use_local_time(os.getenv("BOT_TZ") or DEFAULT_TZ)
    try:
        cfg = fb.load_config()
    except SystemExit as e:  # load_config is written for the command line; a server must keep running
        raise RuntimeError(f"Bad configuration: {e}") from e
    return fb.Bot(cfg, state_file=hosted_state_file())


def read_update(environ):
    """The request body as a dict, or None when it is missing, too large or not a JSON object."""
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        return None
    if not 0 < length <= MAX_BODY_BYTES:
        return None
    try:
        data = json.loads(environ["wsgi.input"].read(length))
    except (KeyError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def is_repeat(site, update_id):
    """True for an update this instance already took; Telegram resends one it believes was lost."""
    if update_id is None:
        return False
    if update_id in site.recent:
        return True
    site.recent.append(update_id)
    return False


def telegram_update(environ, site, env):
    if not same(environ.get(SECRET_HEADER, ""), webhook_secret(env["TG_TOKEN"])):
        return FORBIDDEN, "Forbidden"
    update = read_update(environ)
    if update is None:
        return BAD_REQUEST, "Bad request"
    try:
        with site.lock:
            if not is_repeat(site, update.get("update_id")):
                site.bot_factory().handle(update)
    except Exception:
        # Still answer 200: Telegram resends an update until it gets one.
        log(f"Webhook update failed:\n{traceback.format_exc()}")
    return OK, "ok"


def cron(environ, site, env):
    if not same(environ.get("HTTP_AUTHORIZATION", ""), f"Bearer {env['CRON_SECRET']}"):
        return UNAUTHORIZED, "Unauthorized"
    with site.lock:
        site.bot_factory().run_schedules(any_time=True)
    return OK, "ok"


def public_address(env):
    """https address of the webhook, taken from settings only (never from request headers)."""
    host = next((env[name] for name in ADDRESS_ENV if env.get(name)), "")
    host = host.split("://", 1)[-1].strip("/")
    return f"https://{host}{WEBHOOK_PATH}" if host else ""


def point_telegram_here(site, url, env):
    """Register the webhook; returns '' on success, otherwise what to tell the caller."""
    try:
        refusal = site.bot_factory().tg.set_webhook(url, webhook_secret(env["TG_TOKEN"]))
    except requests.RequestException as e:
        log(f"Could not reach Telegram to set the webhook: {e}")
        return "Could not reach Telegram. Try again in a minute."
    if refusal:
        return f"Telegram refused the webhook: {redact(refusal)}"
    site.webhook = url
    return ""


def setup(site, env):
    """Anyone can open this address, so it only ever asks Telegram once per warm instance."""
    url = public_address(env)
    if not url:
        return UNAVAILABLE, "Can't tell this deployment's address. Set PUBLIC_URL to it in the project settings."
    with site.lock:
        problem = "" if site.webhook == url else point_telegram_here(site, url, env)
    if problem:
        return BAD_GATEWAY, problem
    return OK, f"Telegram now sends commands to {url}. Send /help to your bot to try it."


def settings_problem(env):
    """What is wrong with the project settings, or '' when the endpoint can run."""
    missing = [name for name in REQUIRED_ENV if not env.get(name)]
    if missing:
        return "Missing environment variables: " + ", ".join(missing)
    if len(env["CRON_SECRET"]) < MIN_SECRET_LENGTH:
        return f"CRON_SECRET must be at least {MIN_SECRET_LENGTH} characters long."
    return ""


def respond(environ, site, env):
    """Route one request; returns (status line, plain-text body)."""
    problem = settings_problem(env)
    if problem:
        return UNAVAILABLE, "Not configured. " + problem
    method = environ.get("REQUEST_METHOD", "GET")
    if method == "POST":
        return telegram_update(environ, site, env)
    if method != "GET":
        return NOT_ALLOWED, "Method not allowed"
    if environ.get("HTTP_AUTHORIZATION"):
        return cron(environ, site, env)
    if "setup" in parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True):
        return setup(site, env)
    return OK, "Fantasy bot web endpoint is up."


def make_app(bot_factory=get_bot, env=None):
    """Build the WSGI application. bot_factory and env can be replaced in tests."""
    env = os.environ if env is None else env
    site = Instance(bot_factory)

    def app(environ, start_response):
        try:
            status, text = respond(environ, site, env)
        except Exception:
            log(f"Request failed:\n{traceback.format_exc()}")
            status, text = SERVER_ERROR, "Internal error"
        body = text.encode("utf-8")
        start_response(status, [("Content-Type", "text/plain; charset=utf-8"),
                                ("Content-Length", str(len(body))), ("Cache-Control", "no-store")])
        return [body]

    return app
