"""Tests for the serverless web entrypoint: Telegram webhook, cron trigger and setup."""
import importlib.util
import io
import json
import threading
from pathlib import Path
from wsgiref.util import setup_testing_defaults
from wsgiref.validate import validator

import pytest
import requests

import fantasy_bot as fb
import webapp
from conftest import CHAT_ID, SWID, FakeTelegram

ROOT = Path(__file__).resolve().parent.parent
SECRET_HEADER = "HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN"
ENV = {"ESPN_S2": "cookie-value", "ESPN_SWID": SWID, "TG_TOKEN": "test-token", "TG_CHAT_ID": CHAT_ID,
       "CRON_SECRET": "cron-secret-0123456789", "VERCEL_PROJECT_PRODUCTION_URL": "my-bot.vercel.app"}
SECRET = webapp.webhook_secret(ENV["TG_TOKEN"])
UPDATE = {"update_id": 1, "message": {"chat": {"id": int(CHAT_ID)}, "text": "/team"}}
CRON_AUTH = {"HTTP_AUTHORIZATION": "Bearer " + ENV["CRON_SECRET"]}


class FakeBot:
    def __init__(self):
        self.tg, self.updates, self.reports = FakeTelegram(), [], []

    def handle(self, update):
        self.updates.append(update)

    def run_schedules(self, any_time=False):
        self.reports.append(any_time)


@pytest.fixture
def site():
    bot, made = FakeBot(), []

    def factory():
        made.append(1)
        return bot

    return webapp.make_app(factory, dict(ENV)), bot, made


def call(app, method="GET", query="", headers=None, body=None, length=None, validate=True):
    """Send one request through the WSGI app; returns (status line, response text)."""
    raw = body if isinstance(body, bytes) else b"" if body is None else json.dumps(body).encode("utf-8")
    environ = {}
    setup_testing_defaults(environ)
    environ.update({"REQUEST_METHOD": method, "PATH_INFO": "/api", "QUERY_STRING": query,
                    "wsgi.input": io.BytesIO(raw), "CONTENT_LENGTH": str(len(raw) if length is None else length)})
    environ.update(headers or {})
    seen = {}

    def start_response(status, response_headers, exc_info=None):
        seen.update(status=status, headers=dict(response_headers))
        return lambda data: None

    result = (validator(app) if validate else app)(environ, start_response)
    try:
        text = b"".join(result).decode("utf-8")
    finally:
        if hasattr(result, "close"):
            result.close()
    return seen["status"], text


# ---- status and configuration -------------------------------------------------------------------

def test_plain_visit_shows_a_status_line_without_waking_the_bot(site):
    app, bot, made = site
    status, text = call(app)
    assert status == "200 OK" and "is up" in text and made == []


def test_missing_settings_are_named_but_their_values_are_never_shown():
    app = webapp.make_app(FakeBot, {"ESPN_S2": "cookie-value", "TG_CHAT_ID": CHAT_ID})
    for method in ("GET", "POST"):
        status, text = call(app, method)
        assert status.startswith("503") and "ESPN_SWID, TG_TOKEN, CRON_SECRET" in text
        assert "cookie-value" not in text and CHAT_ID not in text


def test_a_short_cron_secret_disables_the_endpoint():
    made = []
    app = webapp.make_app(lambda: made.append(1), {**ENV, "CRON_SECRET": "short"})
    requests_to_try = (("GET", {"HTTP_AUTHORIZATION": "Bearer short"}, None), ("POST", {SECRET_HEADER: SECRET}, UPDATE))
    for method, headers, body in requests_to_try:
        status, text = call(app, method, headers=headers, body=body)
        assert status.startswith("503") and f"at least {webapp.MIN_SECRET_LENGTH}" in text and "short" not in text
    assert made == []


def test_a_broken_config_file_fails_the_request_instead_of_stopping_the_server(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.json"
    config.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(fb, "CONFIG_FILE", config)
    monkeypatch.setattr(webapp, "use_local_time", lambda zone: None)
    webapp.get_bot.cache_clear()
    try:
        status, text = call(webapp.make_app(env=dict(ENV)), headers=CRON_AUTH)
    finally:
        webapp.get_bot.cache_clear()
    assert status.startswith("500") and "config.json" not in text
    assert "not valid JSON" in capsys.readouterr().out


def test_an_unexpected_failure_is_logged_and_hidden_from_the_caller(capsys):
    def broken_factory():
        raise RuntimeError("internal detail")

    status, text = call(webapp.make_app(broken_factory, dict(ENV)), headers=CRON_AUTH)
    assert status.startswith("500") and "internal detail" not in text
    assert "internal detail" in capsys.readouterr().out


def test_other_methods_are_refused(site):
    app, _, made = site
    assert call(app, "PUT")[0].startswith("405") and made == []


# ---- telegram webhook ---------------------------------------------------------------------------

@pytest.mark.parametrize("headers", [{}, {SECRET_HEADER: "wrong"}, {SECRET_HEADER: "se\xf1or"},
                                     {SECRET_HEADER: SECRET[:-1]}, {SECRET_HEADER: ENV["TG_TOKEN"]}])
def test_updates_without_the_right_secret_are_refused(site, headers):
    app, bot, made = site
    assert call(app, "POST", headers=headers, body=UPDATE)[0].startswith("403")
    assert bot.updates == [] and made == []


def test_a_telegram_update_with_the_secret_reaches_the_bot(site):
    app, bot, _ = site
    assert call(app, "POST", headers={SECRET_HEADER: SECRET}, body=UPDATE) == ("200 OK", "ok")
    assert bot.updates == [UPDATE]


def test_the_webhook_secret_is_derived_from_the_token_without_revealing_it():
    assert SECRET == webapp.webhook_secret("test-token") != webapp.webhook_secret("other-token")
    assert "test-token" not in SECRET and len(SECRET) == 64 and SECRET.isalnum()


@pytest.mark.parametrize("body, length", [(b"{not json", None), (b"[1, 2]", None), (b'"text"', None), (b"", None),
                                          (b"\xff{}", None), (b"{}", webapp.MAX_BODY_BYTES + 1)])
def test_malformed_or_oversized_updates_are_rejected(site, body, length):
    app, bot, _ = site
    assert call(app, "POST", headers={SECRET_HEADER: SECRET}, body=body, length=length)[0].startswith("400")
    assert bot.updates == []


@pytest.mark.parametrize("length", ["abc", "-5"])
def test_an_unreadable_content_length_is_rejected(site, length):
    app, bot, _ = site
    status, _ = call(app, "POST", headers={SECRET_HEADER: SECRET}, body=UPDATE, length=length, validate=False)
    assert status.startswith("400") and bot.updates == []


def test_a_failing_command_still_answers_telegram_so_the_update_is_not_resent(site, capsys):
    app, bot, _ = site

    def broken(update):
        raise RuntimeError("boom")

    bot.handle = broken
    assert call(app, "POST", headers={SECRET_HEADER: SECRET}, body=UPDATE) == ("200 OK", "ok")
    assert "boom" in capsys.readouterr().out


def test_an_update_telegram_sends_twice_is_handled_once(site):
    app, bot, _ = site
    for _ in range(2):
        assert call(app, "POST", headers={SECRET_HEADER: SECRET}, body=UPDATE) == ("200 OK", "ok")
    assert bot.updates == [UPDATE]
    call(app, "POST", headers={SECRET_HEADER: SECRET}, body={**UPDATE, "update_id": 2})
    assert len(bot.updates) == 2


def test_updates_without_an_id_are_never_mistaken_for_repeats(site):
    app, bot, _ = site
    for _ in range(2):
        call(app, "POST", headers={SECRET_HEADER: SECRET}, body={"message": UPDATE["message"]})
    assert len(bot.updates) == 2


def test_the_bot_does_one_job_at_a_time(site):
    app, bot, _ = site
    started, release, order = threading.Event(), threading.Event(), []

    def slow_command(update):
        order.append("command starts")
        started.set()
        release.wait(5)
        order.append("command ends")

    bot.handle = slow_command
    bot.run_schedules = lambda any_time=False: order.append("reports")
    command = threading.Thread(target=call, args=(app, "POST"), kwargs={"headers": {SECRET_HEADER: SECRET}, "body": UPDATE})
    reports = threading.Thread(target=call, args=(app,), kwargs={"headers": CRON_AUTH})
    command.start()
    assert started.wait(5)
    reports.start()
    reports.join(0.3)
    assert reports.is_alive() and order == ["command starts"]
    release.set()
    command.join(5)
    reports.join(5)
    assert order == ["command starts", "command ends", "reports"]


# ---- cron trigger -------------------------------------------------------------------------------

def test_cron_sends_the_reports_whatever_the_time(site):
    app, bot, _ = site
    assert call(app, headers=CRON_AUTH) == ("200 OK", "ok")
    assert bot.reports == [True]


@pytest.mark.parametrize("auth", ["Bearer nope", ENV["CRON_SECRET"], "Bearer " + ENV["CRON_SECRET"] + "x", "Bearer \xf1"])
def test_a_wrong_cron_secret_is_refused(site, auth):
    app, bot, made = site
    assert call(app, headers={"HTTP_AUTHORIZATION": auth})[0].startswith("401")
    assert bot.reports == [] and made == []


# ---- setup --------------------------------------------------------------------------------------

def test_setup_points_telegram_at_the_production_address(site):
    app, bot, _ = site
    status, text = call(app, query="setup=1")
    assert status == "200 OK" and "https://my-bot.vercel.app/api" in text
    assert (bot.tg.webhook, bot.tg.secret) == ("https://my-bot.vercel.app/api", SECRET)
    assert SECRET not in text and ENV["TG_TOKEN"] not in text


def test_setup_ignores_the_host_headers_of_the_request(site):
    app, bot, _ = site
    call(app, query="setup=1", headers={"HTTP_HOST": "evil.example", "HTTP_X_FORWARDED_HOST": "evil.example"})
    assert bot.tg.webhook == "https://my-bot.vercel.app/api"


@pytest.mark.parametrize("public, expected", [("https://fantasy.example.com/", "https://fantasy.example.com/api"),
                                              ("fantasy.example.com", "https://fantasy.example.com/api"),
                                              ("http://fantasy.example.com", "https://fantasy.example.com/api")])
def test_setup_prefers_an_explicit_public_address(public, expected):
    bot = FakeBot()
    call(webapp.make_app(lambda: bot, {**ENV, "PUBLIC_URL": public}), query="setup=1")
    assert bot.tg.webhook == expected


def test_setup_needs_to_know_the_deployment_address():
    env = {k: v for k, v in ENV.items() if k != "VERCEL_PROJECT_PRODUCTION_URL"}
    bot = FakeBot()
    status, text = call(webapp.make_app(lambda: bot, env), query="setup=1")
    assert status.startswith("503") and "PUBLIC_URL" in text and bot.tg.webhook == ""


def test_setup_reports_a_telegram_refusal_or_outage(site):
    app, bot, _ = site
    bot.tg.set_webhook = lambda url, secret: "400 bad webhook: HTTPS url must be provided"
    status, text = call(app, query="setup=1")
    assert status.startswith("502") and "bad webhook" in text

    def offline(url, secret):
        raise requests.ConnectionError("down")

    bot.tg.set_webhook = offline
    assert call(app, query="setup=1")[0].startswith("502")


def test_setup_asks_telegram_once_per_server_instance_and_retries_after_a_failure(site):
    app, bot, _ = site
    asked, answers = [], iter(["429 Too Many Requests", "", "never asked"])

    def set_webhook(url, secret):
        asked.append(url)
        return next(answers)

    bot.tg.set_webhook = set_webhook
    assert call(app, query="setup=1")[0].startswith("502")
    assert call(app, query="setup=1")[0] == "200 OK"
    assert call(app, query="setup=1")[0] == "200 OK" and len(asked) == 2


# ---- hosting helpers ----------------------------------------------------------------------------

def test_hosted_state_file_copies_the_bundled_state_once(tmp_path):
    bundled, folder = tmp_path / "state.json", tmp_path / "scratch"
    bundled.write_text('{"seen": {"t1": ""}}', encoding="utf-8")
    folder.mkdir()
    target = webapp.hosted_state_file(bundled, folder)
    assert target.parent == folder and json.loads(target.read_text(encoding="utf-8")) == {"seen": {"t1": ""}}
    target.write_text('{"seen": {"t1": "", "t2": ""}}', encoding="utf-8")
    assert webapp.hosted_state_file(bundled, folder) == target and "t2" in target.read_text(encoding="utf-8")


def test_hosted_state_file_works_without_a_bundled_state(tmp_path):
    target = webapp.hosted_state_file(tmp_path / "missing.json", tmp_path)
    assert target.parent == tmp_path and not target.exists()


def test_use_local_time_switches_the_process_time_zone(monkeypatch):
    calls = []
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(webapp.time, "tzset", lambda: calls.append(webapp.os.environ["TZ"]), raising=False)
    webapp.use_local_time("Europe/Luxembourg")
    assert calls == ["Europe/Luxembourg"]


def test_use_local_time_does_nothing_where_the_zone_cannot_be_switched(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.delattr(webapp.time, "tzset", raising=False)
    webapp.use_local_time("Europe/Luxembourg")
    assert webapp.os.environ["TZ"] == "UTC"


def test_get_bot_builds_one_bot_with_a_writable_copy_of_the_state(tmp_path, monkeypatch):
    bundled, scratch, zones = tmp_path / "state.json", tmp_path / "scratch", []
    bundled.write_text('{"seen": {"t1": ""}, "last_daily": "2026-12-01"}', encoding="utf-8")
    scratch.mkdir()
    monkeypatch.setattr(fb, "STATE_FILE", bundled)
    monkeypatch.setattr(fb, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(webapp.tempfile, "gettempdir", lambda: str(scratch))
    monkeypatch.setattr(webapp, "use_local_time", zones.append)
    for name, value in {"ESPN_S2": "cookie", "ESPN_SWID": SWID, "TG_TOKEN": "test-token", "TG_CHAT_ID": CHAT_ID}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("BOT_TZ", raising=False)
    webapp.get_bot.cache_clear()
    try:
        bot = webapp.get_bot()
        assert webapp.get_bot() is bot and zones == [webapp.DEFAULT_TZ]
        assert bot.state["seen"] == {"t1": ""} and bot.state_file.parent == scratch
        bot.state["last_daily"] = "2026-12-02"
        bot.save()
        assert json.loads(bundled.read_text(encoding="utf-8"))["last_daily"] == "2026-12-01"
    finally:
        webapp.get_bot.cache_clear()


# ---- deployment files ---------------------------------------------------------------------------

def test_vercel_entrypoint_exposes_a_wsgi_app(monkeypatch):
    for name in webapp.REQUIRED_ENV:
        monkeypatch.delenv(name, raising=False)
    spec = importlib.util.spec_from_file_location("vercel_entrypoint", ROOT / "api" / "index.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    status, text = call(module.app)
    assert status.startswith("503") and "Missing environment variables" in text


def test_vercel_config_runs_one_daily_cron_against_the_entrypoint():
    config = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
    assert config["crons"] == [{"path": webapp.WEBHOOK_PATH, "schedule": "0 11 * * *"}]


def test_runtime_requirements_leave_out_the_test_tools():
    runtime = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "requests" in runtime and "pytest" not in runtime
