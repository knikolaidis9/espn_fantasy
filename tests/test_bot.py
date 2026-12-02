import json

import pytest
import requests

import fantasy_bot as fb
import notify
from conftest import (CHAT_ID, MY_TEAM, NEXT_WEEK, OPP_TEAM, SEASON, SWID, THIS_WEEK, TODAY, WEEK, FakeEspn,
                      FakeTelegram, make_league)

CFG = {**fb.DEFAULTS, "espn_s2": "cookie", "swid": SWID, "telegram_token": "token", "telegram_chat_id": CHAT_ID,
       "season": SEASON, "use_bbm": False}
TRADE = {"id": "t1", "type": "TRADE_PROPOSAL", "status": "PENDING", "teamId": MY_TEAM, "proposedDate": 1796259600000,
         "items": [{"playerId": 11, "fromTeamId": MY_TEAM, "toTeamId": OPP_TEAM, "type": "TRADE"}]}


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setattr(fb, "STATE_FILE", tmp_path / "state.json")
    made = fb.Bot(dict(CFG))
    made.espn = made.insights.espn = FakeEspn(transactions=[TRADE])
    made.tg = FakeTelegram()
    return made


def message(text, chat=CHAT_ID):
    return {"update_id": 1, "message": {"chat": {"id": int(chat)}, "text": text}}


# ---- pure helpers -------------------------------------------------------------------------

def test_chunks_keep_blocks_whole_and_split_oversized_ones():
    text = "aaa\n\nbbb\n\n" + "\n".join(["c" * 10] * 5)
    parts = notify.chunks(text, limit=25)
    assert parts[0] == "aaa\n\nbbb"
    assert all(len(p) <= 25 for p in parts) and "".join(parts).count("c") == 50


def test_log_hides_the_telegram_token(capsys):
    error = "401 Client Error for url: https://api.telegram.org/bot123456:AAfake_Token-1/getUpdates?timeout=25"
    assert notify.redact(error).endswith("/bot<hidden>/getUpdates?timeout=25")
    notify.log(f"Telegram polling error: {error}")
    printed = capsys.readouterr().out
    assert "AAfake_Token-1" not in printed and "bot<hidden>" in printed


def test_fmt_stat_formats_percentages_and_counts():
    assert fb.fmt_stat("19", 0.4567) == ".457"
    assert fb.fmt_stat("0", 244.0) == "244"
    assert fb.fmt_stat("0", None) == "-"


def test_team_name_collapses_whitespace_and_falls_back():
    assert fb.team_name({"name": "Team  Alpha Beta "}) == "Team Alpha Beta"
    assert fb.team_name({"location": "North", "nickname": "Stars"}) == "North Stars"


@pytest.mark.parametrize("txs, expected", [
    ([{"type": "TRADE_PROPOSAL", "status": "PENDING"}], "proposed"),
    ([{"type": "TRADE_PROPOSAL", "status": "PENDING"}, {"type": "TRADE_ACCEPT"}], "in_review"),
    ([{"type": "TRADE_PROPOSAL", "status": "EXECUTED"}, {"type": "TRADE_ACCEPT"}], "completed"),
    ([{"type": "TRADE_PROPOSAL", "status": "VETOED"}], "vetoed"),
    ([{"type": "TRADE_PROPOSAL", "status": "CANCELED"}], "canceled"),
    ([{"type": "TRADE_PROPOSAL", "status": "PENDING"}, {"type": "TRADE_DECLINE"}], "declined"),
    ([{"type": "TRADE_VETO"}], "unknown"),
])
def test_trade_status(txs, expected):
    assert fb.trade_status(txs) == expected


def test_group_trades_joins_related_transactions_in_time_order():
    txs = [{"id": "b", "relatedTransactionId": "a", "proposedDate": 2}, {"id": "a", "proposedDate": 1}, {"id": "c"}]
    groups = fb.group_trades(txs)
    assert [t["id"] for t in groups["a"]] == ["a", "b"] and list(groups) == ["a", "c"]


def test_load_config_reads_env_and_wraps_swid(tmp_path, monkeypatch):
    monkeypatch.setattr(fb, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setenv("ESPN_SWID", "abcd-1234")
    monkeypatch.setenv("TG_TOKEN", "tok")
    cfg = fb.load_config()
    assert cfg["swid"] == "{ABCD-1234}" and cfg["telegram_token"] == "tok" and cfg["season"] == fb.DEFAULTS["season"]


def test_load_config_merges_the_config_file(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"league_id": 7, "swid": "{X}"}), encoding="utf-8")
    monkeypatch.setattr(fb, "CONFIG_FILE", path)
    for var in fb.ENV.values():
        monkeypatch.delenv(var, raising=False)
    cfg = fb.load_config()
    assert cfg["league_id"] == 7 and cfg["swid"] == "{X}"


@pytest.mark.parametrize("content", ["", "{broken"])
def test_load_config_explains_a_bad_config_file(tmp_path, monkeypatch, content):
    path = tmp_path / "config.json"
    path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(fb, "CONFIG_FILE", path)
    with pytest.raises(SystemExit):
        fb.load_config()


# ---- week handling (the bug this change fixes) ------------------------------------------------

def test_refresh_maps_the_matchup_week_to_its_days(bot):
    ctx = bot.refresh()
    assert ctx["my"] == MY_TEAM and ctx["mp"] == WEEK
    assert ctx["periods"] == THIS_WEEK and ctx["next_periods"] == NEXT_WEEK


def test_refresh_caches_the_season_start_in_state(bot):
    bot.refresh()
    bot.refresh()
    assert bot.espn.calls["schedule"] == 1
    assert bot.state["season_start"] == {"season": SEASON, "date": "2026-10-20"}
    assert json.loads(fb.STATE_FILE.read_text(encoding="utf-8"))["season_start"]["date"] == "2026-10-20"


@pytest.mark.parametrize("cached", [{"season": SEASON, "date": "not-a-date"}, {"season": SEASON}])
def test_refresh_repairs_an_unreadable_cached_season_start(bot, cached):
    bot.state["season_start"] = cached
    assert bot.refresh()["periods"] == THIS_WEEK
    assert bot.state["season_start"] == {"season": SEASON, "date": "2026-10-20"}


def test_refresh_handles_the_last_scheduled_week(bot):
    bot.espn._league["status"]["currentMatchupPeriod"] = WEEK + 1
    ctx = bot.refresh()
    assert ctx["periods"] == NEXT_WEEK and ctx["next_periods"] == []


@pytest.mark.parametrize("error", [fb.EspnError("ESPN returned HTTP 503"), requests.ConnectionError("down"),
                                   TypeError("unexpected schedule shape")])
def test_trade_polling_survives_a_schedule_failure(bot, error):
    def broken_schedule():
        raise error

    bot.espn.schedule = broken_schedule
    ctx = bot.refresh()
    assert ctx["periods"] == [TODAY] and ctx["next_periods"] == [] and ctx["mp"] == WEEK
    assert bot.check_trades() == 1 and "Trade update" in bot.tg.sent[0]
    assert "season_start" not in bot.state


def test_games_left_counts_remaining_days_only(bot):
    ctx = bot.refresh()
    remaining = [p for p in ctx["periods"] if p >= ctx["current"]]
    assert bot.games_left(1, remaining) == 3 and bot.games_left(2, remaining) == 2
    assert bot.games_left(1, ctx["next_periods"]) == 3


# ---- reports ------------------------------------------------------------------------------

def test_matchup_report_shows_score_games_left_and_projection(bot):
    report = bot.opponent_report()
    assert "Week 7: My Team vs Their Team" in report
    assert "you 9</b> · them 6" in report
    assert "Projected finish" in report


def test_matchup_report_survives_a_projection_failure(bot):
    bot.insights.snapshot = lambda ctx: (_ for _ in ()).throw(fb.EspnError("pool down"))
    report = bot.opponent_report()
    assert "Week 7" in report and "Projected finish" not in report


def test_matchup_report_without_my_team(bot):
    bot.cfg["swid"] = "{NOBODY}"
    assert bot.opponent_report() == fb.NO_TEAM and bot.insight(fb.team_report) == fb.NO_TEAM


def test_games_report_lists_this_week_and_next(bot):
    report = bot.games_report()
    assert "This week · week 7" in report and "Next week · week 8" in report
    assert "5 games:</b> CCC" in report


def test_free_agent_report_counts_games_and_skips_injured(bot):
    report = bot.free_agent_report()
    assert "Free Star" in report and "Hurt Star" not in report
    assert " 5  4" in report


def test_daily_and_weekly_reports_include_the_new_sections(bot):
    daily, weekly = bot.daily(), bot.weekly()
    assert "Daily report" in daily and "Best pickups" in daily
    for section in ("Weekly report", "Best pickups", "Your roster by value", "Category ranks", "Free agents with the most games"):
        assert section in weekly


@pytest.mark.parametrize("error", [TypeError("None has no stats"), AttributeError("x"), IndexError("y"),
                                   fb.EspnError("pool down")])
def test_scheduled_reports_survive_any_failure_in_the_extra_sections(bot, error):
    def broken_snapshot(ctx):
        raise error

    bot.insights.snapshot = broken_snapshot
    daily, weekly = bot.daily(), bot.weekly()
    assert "Daily report" in daily and "Week 7: My Team vs Their Team" in daily and "Best pickups" not in daily
    assert "NBA games per team" in weekly and "Free agents with the most games" in weekly


def test_scheduled_reports_mention_a_missing_team_only_once(bot):
    bot.cfg["swid"] = "{NOBODY}"
    assert bot.daily().count(fb.NO_TEAM) == 1 and bot.weekly().count(fb.NO_TEAM) == 1


def test_help_lists_every_command(bot):
    text = bot.help_text()
    assert all(f"/{name}" in text for name, _ in fb.COMMANDS if name != "help")


# ---- telegram commands and trade tracking -------------------------------------------------------

@pytest.mark.parametrize("command, expected", [
    ("/help", "Fantasy bot commands"), ("/matchup", "Projected finish"), ("/opponent", "Week 7"),
    ("/pickups", "Best pickups"), ("/team", "Your roster by value"), ("/power", "Category ranks"),
    ("/games@my_bot", "NBA games per team"), ("/fa", "Free agents"), ("/trades", "Trades"),
    ("/today", "last 24h"), ("/season", "All trades this season"), ("/check", "Checked:"),
])
def test_handle_answers_commands(bot, command, expected):
    bot.handle(message(command))
    assert expected in bot.tg.sent[-1]


def test_handle_ignores_other_chats_and_unknown_text(bot):
    bot.handle(message("/team", chat="12345"))
    bot.handle(message("hello"))
    bot.handle({"update_id": 2})
    assert bot.tg.sent == []


def test_handle_replies_when_a_command_fails(bot):
    def broken_pool(period, limit=500):
        raise TypeError("unexpected payload")

    bot.espn.player_pool = broken_pool
    bot.handle(message("/team"))
    assert bot.tg.sent == ["⚠️ /team failed. Try again in a minute; the bot log has the details."]


def test_handle_explains_rejected_cookies_on_every_command(bot):
    def rejected():
        raise fb.EspnError("ESPN rejected the login cookies")

    bot.state["auth_alerted"] = True
    bot.espn.league = rejected
    bot.handle(message("/team"))
    assert len(bot.tg.sent) == 1 and "cookies" in bot.tg.sent[0]


def test_tell_never_raises(bot):
    def offline(text):
        raise requests.ConnectionError("down")

    bot.tg.send = offline
    bot.safe(lambda: 1 / 0, "⚠️ /team failed.")


def test_check_trades_notifies_once_per_change(bot):
    assert bot.check_trades() == 1
    assert "Trade update" in bot.tg.sent[0] and "My One" in bot.tg.sent[0]
    assert bot.check_trades() == 0
    bot.espn._transactions = [dict(TRADE, status="EXECUTED")]
    assert bot.check_trades() == 1


def test_run_once_first_run_sends_summary_and_saves_state(bot):
    bot.tg._incoming = [message("/team")]
    bot.run_once()
    assert "running on GitHub Actions" in bot.tg.sent[0]
    assert any("Your roster by value" in m for m in bot.tg.sent)
    assert "t1" in json.loads(fb.STATE_FILE.read_text(encoding="utf-8"))["seen"]


def test_run_once_leaves_commands_and_reports_to_an_active_web_deployment(bot):
    bot.state["seen"] = {"older-trade": ""}
    bot.cfg.update(daily_time="00:00")
    bot.tg.webhook = "https://bot.example/api"
    bot.tg._incoming = [message("/team")]
    bot.run_once()
    assert bot.tg.polled == 0 and not any("Daily report" in m for m in bot.tg.sent)
    assert any("Trade update" in m for m in bot.tg.sent)


def test_run_once_polls_and_reports_itself_without_a_web_deployment(bot):
    bot.state["seen"] = {"older-trade": ""}
    bot.cfg.update(daily_time="00:00")
    bot.run_once()
    assert bot.tg.polled == 1 and any("Daily report" in m for m in bot.tg.sent)


def test_run_once_sends_no_reports_when_the_web_deployment_cannot_be_checked(bot):
    bot.state["seen"] = {"older-trade": ""}
    bot.cfg.update(daily_time="00:00")
    bot.tg.web = (notify.UNKNOWN, "timed out")
    bot.run_once()
    assert bot.tg.polled == 0 and not any("Daily report" in m for m in bot.tg.sent)


def test_run_once_takes_over_the_reports_and_warns_once_a_day_when_the_web_deployment_is_down(bot):
    bot.state["seen"] = {"older-trade": ""}
    bot.cfg.update(daily_time="00:00")
    bot.tg.web = (notify.BROKEN, "HTTP 404")
    bot.run_once()
    bot.run_once()
    warnings = [m for m in bot.tg.sent if "not answering" in m]
    assert len(warnings) == 1 and "HTTP 404" in warnings[0]
    assert bot.tg.polled == 0 and sum("Daily report" in m for m in bot.tg.sent) == 1


def test_the_public_run_log_never_shows_the_web_address(bot, capsys):
    bot.state["seen"] = {"older-trade": ""}
    bot.tg.webhook = "https://bot.example/api"
    bot.run_once()
    out = capsys.readouterr().out
    assert "hosted" in out and "bot.example" not in out


def test_a_scheduled_report_does_not_repeat_a_cookie_warning_already_given(bot):
    def rejected(*args, **kwargs):
        raise fb.EspnError("ESPN rejected the login cookies")

    bot.cfg.update(daily_time="00:00", weekly_day="never")
    bot.espn.league = rejected
    bot.state["auth_alerted"] = True
    bot.run_schedules()
    assert bot.tg.sent == []
    bot.state.update(auth_alerted=False, last_daily="")
    bot.run_schedules()
    assert len(bot.tg.sent) == 1 and "cookies" in bot.tg.sent[0]


def test_a_failed_scheduled_report_is_announced_instead_of_silently_skipped(bot):
    def offline(*args, **kwargs):
        raise requests.ConnectionError("down")

    bot.cfg.update(daily_time="00:00", weekly_day="never")
    bot.espn.transactions = offline
    bot.run_schedules()
    assert len(bot.tg.sent) == 1 and "daily report failed" in bot.tg.sent[0].lower()


def test_loop_mode_refuses_to_start_while_a_web_deployment_answers_the_bot(bot):
    bot.tg.webhook = "https://bot.example/api"
    with pytest.raises(SystemExit, match="webhook"):
        bot.run()
    assert bot.tg.sent == []


def test_run_schedules_any_time_ignores_the_clock_but_sends_once_a_day(bot):
    bot.cfg.update(daily_time="24:00", weekly_time="24:00", weekly_day=fb.DAYS[fb.datetime.now().weekday()])
    bot.run_schedules()
    assert bot.tg.sent == []
    bot.run_schedules(any_time=True)
    bot.run_schedules(any_time=True)
    assert sum("Daily report" in m for m in bot.tg.sent) == 1
    assert sum("Weekly report" in m for m in bot.tg.sent) == 1


def test_bot_keeps_its_state_in_the_file_it_was_given(tmp_path, monkeypatch):
    monkeypatch.setattr(fb, "STATE_FILE", tmp_path / "default.json")
    path = tmp_path / "elsewhere.json"
    path.write_text(json.dumps({"seen": {"t0": ""}, "last_daily": "2026-12-01"}), encoding="utf-8")
    made = fb.Bot(dict(CFG), state_file=path)
    assert made.state["seen"] == {"t0": ""}
    made.state["last_daily"] = "2026-12-02"
    made.save()
    assert json.loads(path.read_text(encoding="utf-8"))["last_daily"] == "2026-12-02"
    assert not (tmp_path / "default.json").exists()


def test_safe_reports_bad_cookies_once(bot):
    def bad():
        raise fb.EspnError("ESPN rejected the login cookies")

    bot.safe(bad)
    bot.safe(bad)
    assert len(bot.tg.sent) == 1 and "cookies" in bot.tg.sent[0]


def test_safe_swallows_network_and_unexpected_errors(bot):
    bot.safe(lambda: (_ for _ in ()).throw(requests.ConnectionError("down")))
    bot.safe(lambda: 1 / 0)
    assert bot.tg.sent == []


def test_schedules_send_each_report_once_per_day(bot):
    bot.cfg.update(daily_time="00:00", weekly_time="00:00", weekly_day=fb.DAYS[fb.datetime.now().weekday()])
    bot.run_schedules()
    bot.run_schedules()
    assert sum("Daily report" in m for m in bot.tg.sent) == 1
    assert sum("Weekly report" in m for m in bot.tg.sent) == 1


# ---- network wrappers ---------------------------------------------------------------------

class Reply:
    def __init__(self, status, text="", data=None):
        self.status_code, self.text, self._data = status, text, data or {}
        self.ok = status < 400

    def json(self):
        return self._data

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(str(self.status_code))


def scripted(replies, calls):
    def call(*args, **kwargs):
        calls.append((args, kwargs))
        return replies[min(len(calls), len(replies)) - 1]

    return call


def test_espn_cookies_are_sent_to_espn_hosts_only():
    espn = fb.Espn(dict(CFG))

    def cookie_header(url):
        return espn.session.prepare_request(requests.Request("GET", url)).headers.get("Cookie", "")

    for url in (espn.league_url, espn.game_url):
        assert "espn_s2=cookie" in cookie_header(url) and f"SWID={SWID}" in cookie_header(url)
    assert cookie_header("https://example.com/collect") == ""
    assert cookie_header("https://basketballmonster.com/playerrankings.aspx") == ""


def test_espn_get_retries_temporary_errors(monkeypatch):
    espn, calls = fb.Espn(dict(CFG)), []
    monkeypatch.setattr(fb.time, "sleep", lambda s: None)
    monkeypatch.setattr(espn.session, "get", scripted([Reply(503), Reply(200, data={"teams": [1]})], calls))
    assert espn.league() == {"teams": [1]} and len(calls) == 2


def test_espn_get_explains_rejected_cookies_and_other_failures(monkeypatch):
    espn = fb.Espn(dict(CFG))
    monkeypatch.setattr(fb.time, "sleep", lambda s: None)
    monkeypatch.setattr(espn.session, "get", scripted([Reply(401)], []))
    with pytest.raises(fb.EspnError, match="cookies"):
        espn.league()
    monkeypatch.setattr(espn.session, "get", scripted([Reply(500, "boom")], []))
    with pytest.raises(fb.EspnError, match="HTTP 500"):
        espn.league()
    monkeypatch.setattr(espn.session, "get", scripted([Reply(200, data={})], []))
    with pytest.raises(fb.EspnError, match="league data"):
        espn.league()


def test_espn_player_pool_asks_for_all_stat_splits(monkeypatch):
    espn, calls = fb.Espn(dict(CFG)), []
    monkeypatch.setattr(espn.session, "get", scripted([Reply(200, data={"players": [{"id": 1}]})], calls))
    assert espn.player_pool(44) == [{"id": 1}]
    flt = json.loads(calls[0][1]["headers"]["x-fantasy-filter"])["players"]
    assert flt["filterStatsForTopScoringPeriodIds"]["additionalValue"] == ["002027", "012027", "022027", "032027"]
    assert calls[0][1]["params"]["scoringPeriodId"] == 44
    assert espn.game_logs(44, 10, 44) == [{"id": 1}]


def test_espn_schedule_and_free_agents_parse_responses(monkeypatch):
    espn = fb.Espn(dict(CFG))
    pro = {"id": 3, "abbrev": "ccc", "location": "City", "name": "Cats",
           "proGamesByScoringPeriod": {"44": [{"date": 1}], "45": []}}
    monkeypatch.setattr(espn.session, "get", scripted([Reply(200, data={"settings": {"proTeams": [pro, {"id": 0}]}})], []))
    assert espn.schedule() == {3: {"abbrev": "CCC", "name": "City Cats", "games": {44: [1]}}}
    monkeypatch.setattr(espn.session, "get", scripted([Reply(200, data={"players": [{"id": 9}], "schedule": [{"id": 1}]})], []))
    assert espn.free_agents(44) == [{"id": 9}] and espn.matchups(44) == [{"id": 1}]


def test_telegram_send_retries_as_plain_text_when_html_is_rejected(monkeypatch):
    calls = []
    monkeypatch.setattr(fb.requests, "post", scripted([Reply(400, "can't parse entities"), Reply(200)], calls))
    fb.Telegram("token", CHAT_ID).send("<b>bold</b> text")
    assert len(calls) == 2 and calls[1][1]["json"]["text"] == "bold text"
    assert "parse_mode" not in calls[1][1]["json"]


def test_telegram_updates_advance_the_offset(monkeypatch):
    tg = fb.Telegram("token", CHAT_ID)
    monkeypatch.setattr(fb.requests, "get", scripted([Reply(200, data={"result": [{"update_id": 7}]})], []))
    assert tg.updates(timeout=0) == [{"update_id": 7}] and tg.offset == 8
    monkeypatch.setattr(fb.requests, "post", scripted([Reply(500, "nope")], []))
    tg.set_commands(fb.COMMANDS)


def test_telegram_webhook_calls(monkeypatch):
    tg, calls = notify.Telegram("token", CHAT_ID), []
    monkeypatch.setattr(notify.requests, "get", scripted([Reply(200, data={"result": {"url": "https://bot.example/api"}})], []))
    assert tg.webhook_url() == "https://bot.example/api"
    monkeypatch.setattr(notify.requests, "get", scripted([Reply(200, data={"result": {"url": ""}})], []))
    assert tg.webhook_url() == ""
    monkeypatch.setattr(notify.requests, "post", scripted([Reply(200), Reply(400, "bad webhook: HTTPS url must be provided")], calls))
    assert tg.set_webhook("https://bot.example/api", "s3cret") == ""
    assert calls[0][1]["json"] == {"url": "https://bot.example/api", "secret_token": "s3cret", "allowed_updates": ["message"]}
    assert "bad webhook" in tg.set_webhook("http://bot.example/api", "s3cret")


def test_telegram_web_status_tells_who_answers_commands(monkeypatch):
    tg, calls = notify.Telegram("token", CHAT_ID), []
    hook = Reply(200, data={"result": {"url": "https://bot.example/api"}})
    monkeypatch.setattr(notify.requests, "get", scripted([Reply(200, data={"result": {}})], []))
    assert tg.web_status() == (notify.POLLED, "")
    monkeypatch.setattr(notify.requests, "get", scripted([hook, Reply(200, "up")], calls))
    assert tg.web_status() == (notify.HOSTED, "")
    assert calls[1][0][0] == "https://bot.example/api"
    monkeypatch.setattr(notify.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(notify.requests, "get", scripted([hook, Reply(404, "gone")], []))
    assert tg.web_status() == (notify.BROKEN, "HTTP 404")


def test_telegram_web_status_gives_a_failing_deployment_a_second_chance(monkeypatch):
    waits, calls = [], []
    hook = Reply(200, data={"result": {"url": "https://bot.example/api"}})
    monkeypatch.setattr(notify.time, "sleep", waits.append)
    monkeypatch.setattr(notify.requests, "get", scripted([hook, Reply(503, "busy"), Reply(200, "up")], calls))
    assert notify.Telegram("token", CHAT_ID).web_status() == (notify.HOSTED, "")
    assert len(calls) == 3 and waits == [notify.HEALTH_RETRY_SECONDS]


def test_telegram_web_status_is_unknown_when_the_check_itself_fails(monkeypatch):
    def offline(*args, **kwargs):
        raise requests.ConnectionError("no route to https://api.telegram.org/bot123:abc/getWebhookInfo")

    monkeypatch.setattr(notify.requests, "get", offline)
    assert notify.Telegram("123:abc", CHAT_ID).web_status() == (notify.UNKNOWN, "ConnectionError")


def test_make_league_fixture_matches_bot_expectations():
    assert make_league()["teams"][0]["owners"] == [SWID]
