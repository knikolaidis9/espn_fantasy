import json

import pytest
import requests

import insights as ins
import valuation as val
from conftest import (GOOD, MY_TEAM, OPP_TEAM, SEASON, THIS_WEEK, TODAY, WEEK, FakeEspn, make_ctx, make_league,
                      make_matchups, make_pool, make_sched, pool_entry, tip)

MODEL = dict(val.DEFAULT_MODEL)


def snapshot(ctx=None, pool=None, external=None):
    return ins.build_snapshot(ctx or make_ctx(), pool or make_pool(), make_sched(), make_matchups(), MODEL,
                              external, SEASON)


def test_load_model_uses_defaults_when_file_is_missing_or_broken(tmp_path):
    assert ins.load_model(tmp_path / "nope.json") == val.DEFAULT_MODEL
    broken = tmp_path / "model.json"
    broken.write_text("{not json", encoding="utf-8")
    assert ins.load_model(broken) == val.DEFAULT_MODEL


@pytest.mark.parametrize("content", [
    "[1, 2, 3]", '"text"', "null",
    '{"weights": ["season"]}',
    '{"weights": {"season": "0.7", "last7": 0.3}}',
    '{"weights": {"season": -1, "last7": 2}}',
    '{"weights": {"season": 0, "last7": 0}}',
    '{"weights": {"season": NaN}}',
    '{"weights": {"season": true}}',
    '{"shrink_games": -5, "bbm_weight": 7, "pool_size": 0}',
    '{"shrink_games": Infinity, "pool_size": "156"}',
])
def test_load_model_ignores_malformed_or_out_of_range_values(tmp_path, content):
    path = tmp_path / "model.json"
    path.write_text(content, encoding="utf-8")
    assert ins.load_model(path) == val.DEFAULT_MODEL


def test_load_model_reads_trained_weights(tmp_path):
    path = tmp_path / "model.json"
    path.write_text(json.dumps({"weights": {"season": 0.6, "last7": 0.4}, "shrink_games": 4, "bbm_weight": "bad"}),
                    encoding="utf-8")
    model = ins.load_model(path)
    assert model["weights"] == {"season": 0.6, "last7": 0.4, "last15": 0.0, "last30": 0.0}
    assert model["shrink_games"] == 4 and model["bbm_weight"] == val.DEFAULT_MODEL["bbm_weight"]


def test_to_player_maps_espn_fields():
    entry = pool_entry(31, "Free Star", 0, GOOD, pro=3, status="WAIVERS", slots=(0, 1, 5, 11))
    p = ins.to_player(entry, SEASON, MODEL, {31: ins.IR_SLOT})
    assert (p["name"], p["pos"], p["pro"], p["team"]) == ("Free Star", "PG/SG", 3, 0)
    assert p["waivers"] and p["ir"] and p["gp"] == 20 and p["key"] == "free star"


def test_to_player_skips_players_without_stats():
    entry = {"id": 5, "player": {"fullName": "No Games", "stats": []}}
    assert ins.to_player(entry, SEASON, MODEL, {}) is None


def test_build_snapshot_groups_players_by_fantasy_team():
    snap = snapshot()
    assert {p["name"] for p in snap["by_team"][MY_TEAM]} == {"My One", "My Two", "My Three"}
    assert {p["name"] for p in snap["free"]} == {"Free Star", "Free Scrub", "Hurt Star"}
    assert set(snap["strengths"]) == {MY_TEAM, OPP_TEAM} and len(snap["weights"]) == len(val.CATS)
    assert snap["bbm"] is False


def test_build_snapshot_blends_basketball_monster_values():
    external = {"free star": {"z": [5.0] * 9, "rank": 7}}
    star = next(p for p in snapshot(external=external)["free"] if p["name"] == "Free Star")
    plain = next(p for p in snapshot()["free"] if p["name"] == "Free Star")
    assert star["ext_rank"] == 7 and star["total"] > plain["total"]


def test_find_matchup_returns_my_side_first_and_none_for_a_bye():
    mine, theirs = ins.find_matchup(make_matchups(), WEEK, OPP_TEAM)
    assert (mine["teamId"], theirs["teamId"]) == (OPP_TEAM, MY_TEAM)
    assert ins.find_matchup(make_matchups(), WEEK + 2, MY_TEAM) is None
    assert ins.find_matchup(make_matchups(), 99, MY_TEAM) is None


def test_banked_reads_scores_in_raw_order():
    mine, _ = ins.find_matchup(make_matchups(), WEEK, MY_TEAM)
    done = ins.banked(mine)
    assert done[val.PTS] == 110.0 and done[val.FGM] == 40.0 and done[val.FGA] == 90.0
    assert ins.banked({}) == [0.0] * 11


def test_week_contexts_cover_this_week_and_next():
    weeks = ins.week_contexts(make_ctx(), snapshot())
    assert [w["label"] for w in weeks] == ["this wk", "next wk"]
    assert weeks[0]["days"] == [44, 45, 46, 47, 48] and weeks[0]["opp"] == OPP_TEAM
    assert weeks[1]["my_done"] == [0.0] * 11


def test_week_contexts_skip_a_finished_week():
    ctx = dict(make_ctx(), current=49)
    assert [w["label"] for w in ins.week_contexts(ctx, snapshot(ctx))] == ["next wk"]


def test_acquisitions_convert_daily_rate_to_weekly_limit():
    assert ins.acquisitions(make_ctx(make_league(used=3))) == (3, 4)


def test_acquisitions_report_no_limit():
    assert ins.acquisitions(make_ctx(make_league(used=2, limit=-1))) == (2, None)


def test_free_ir_slots_counts_unused_slots():
    ctx = make_ctx()
    assert ins.free_ir_slots(ctx) == 3
    ins.my_team(ctx)["roster"]["entries"][2]["lineupSlotId"] = ins.IR_SLOT
    assert ins.free_ir_slots(ctx) == 2


def test_projection_block_lists_every_category_with_a_win_chance():
    block = ins.projection_block(make_ctx(), snapshot())
    assert "Projected finish" in block and "win chance" in block
    assert all(cat in block for cat in val.CATS)


def test_projection_block_is_empty_without_a_current_matchup():
    ctx = dict(make_ctx(), mp=99)
    assert ins.projection_block(ctx, snapshot(ctx)) == ""


def test_pickup_report_recommends_the_strong_free_agent_for_my_weakest_player():
    report = ins.pickup_report(make_ctx(), snapshot())
    assert "Adds used this week: 1/4" in report
    first = report.split("1. ")[1]
    assert first.index("Free Star") < first.index("drop My Three")
    assert "this wk +" in first and "next wk +" in first
    assert "Hurt Star" not in report.split("IR stash")[0]


def test_pickup_report_ignores_this_week_when_adds_are_used_up():
    ctx = make_ctx(make_league(used=4))
    report = ins.pickup_report(ctx, snapshot(ctx))
    assert "Adds used this week: 4/4" in report and "this wk" not in report and "next wk" in report


def test_pickup_report_says_hold_when_nothing_helps():
    # The only free agent left is injured, so there is nobody worth adding.
    pool = [e for e in make_pool() if e["onTeamId"] or e["player"]["fullName"] == "Hurt Star"]
    report = ins.pickup_report(make_ctx(), snapshot(pool=pool))
    assert "Hold" in report and "IR stash" in report


def test_pickup_report_values_extra_games_from_an_equal_player():
    # Free Scrub is no better than My Three per game, but his NBA team plays more often.
    pool = [e for e in make_pool() if e["onTeamId"] or e["player"]["fullName"] == "Free Scrub"]
    report = ins.pickup_report(make_ctx(), snapshot(pool=pool))
    assert "Free Scrub" in report and "drop My Three" in report and "waivers" in report


def test_pickup_report_without_upcoming_matchup():
    ctx = dict(make_ctx(), mp=99, next_periods=[])
    assert "No upcoming matchup" in ins.pickup_report(ctx, snapshot(ctx))


def test_pickup_report_shows_basketball_monster_rank():
    external = {"free star": {"z": [1.0] * 9, "rank": 42}}
    assert "BBM #42" in ins.pickup_report(make_ctx(), snapshot(external=external))


def test_stash_line_lists_injured_free_agents_when_ir_is_free():
    line = ins.stash_line(make_ctx(), snapshot())
    assert "Hurt Star" in line and "3 free IR slot" in line


def test_stash_line_is_empty_when_ir_is_full():
    ctx = make_ctx()
    ctx["league"]["settings"]["rosterSettings"]["lineupSlotCounts"]["13"] = 0
    assert ins.stash_line(ctx, snapshot(ctx)) == ""


def test_team_report_lists_roster_with_weakest_fit_last():
    report = ins.team_report(make_ctx(), snapshot())
    assert report.index("My One") < report.index("My Three")
    assert "FIT" in report


def test_team_report_without_roster():
    ctx = dict(make_ctx(), my=77)
    assert "No roster data" in ins.team_report(ctx, snapshot(ctx))


def test_power_report_marks_my_team():
    report = ins.power_report(make_ctx(), snapshot())
    assert "ME*" in report and "OPP" in report


def test_power_report_without_rosters():
    snap = dict(snapshot(), strengths={})
    assert "No roster data" in ins.power_report(make_ctx(), snap)


def test_lineup_alerts_are_empty_when_starters_play():
    assert ins.lineup_alerts(make_ctx(), snapshot()) == ""


def test_lineup_alerts_flag_idle_starter_and_injured_player_outside_ir():
    snap = snapshot()
    roster = [dict(p, pro=2) if p["name"] == "My One" else p for p in snap["by_team"][MY_TEAM]]
    roster = [dict(p, inj="OUT") if p["name"] == "My Two" else p for p in roster]
    alerts = ins.lineup_alerts(make_ctx(), dict(snap, by_team={**snap["by_team"], MY_TEAM: roster}))
    assert "My Three" in alerts.split("while")[0] and "My One" in alerts.split("while")[1]
    assert "My Two is OUT" in alerts


def test_games_in_counts_days_with_a_game():
    snap = snapshot()
    star = next(p for p in snap["free"] if p["name"] == "Free Star")
    assert ins.games_in(snap, star, THIS_WEEK) == 5


def test_projections_skip_todays_games_that_already_tipped_off():
    ctx = make_ctx()
    remaining = [p for p in THIS_WEEK if p >= TODAY]

    def my_games(now_ms):
        snap = ins.build_snapshot(ctx, make_pool(), make_sched(), make_matchups(), MODEL, None, SEASON, now_ms=now_ms)
        mine = next(p for p in snap["by_team"][MY_TEAM] if p["name"] == "My One")
        outlook = ins.week_outlook(snap, ins.week_contexts(ctx, snap)[0], snap["by_team"][MY_TEAM])
        return ins.games_in(snap, mine, remaining), outlook["games"][0], ins.has_game(snap, mine["pro"], TODAY)

    before, after = my_games(tip(TODAY) - 1), my_games(tip(TODAY) + 1)
    assert before == my_games(None) == (3, 9, True)        # three players on days 44, 46, 48
    assert after == (2, 6, True)                           # today is already in the matchup score
    assert my_games(tip(TODAY + 1) + 1)[0] == 2            # later days are never dropped


def test_plays_on_keeps_a_game_without_a_tip_off_time():
    snap = dict(snapshot(), sched={1: {"games": {TODAY: [None]}}}, now_ms=tip(TODAY) + 1)
    assert ins.plays_on(snap)(1, TODAY) is True and ins.plays_on(snap)(1, TODAY + 1) is False


def test_team_report_names_rostered_players_without_stats():
    pool = [e for e in make_pool() if e["player"]["fullName"] != "My Three"]
    snap = snapshot(pool=pool)
    assert snap["unscored"] == ["My Three"] and snapshot()["unscored"] == []
    assert "Not counted (no stats yet): My Three" in ins.team_report(make_ctx(), snap)


def test_insights_caches_the_espn_pool_between_reports():
    espn = FakeEspn()
    tool = ins.Insights(espn, {"season": SEASON, "use_bbm": False}, log=lambda msg: None)
    first, second = tool.snapshot(make_ctx()), tool.snapshot(make_ctx())
    assert espn.calls["player_pool"] == 1 and espn.calls["matchups"] == 1
    assert len(first["free"]) == len(second["free"]) == 3


def test_insights_refetches_when_the_day_changes():
    espn = FakeEspn()
    tool = ins.Insights(espn, {"season": SEASON, "use_bbm": False}, log=lambda msg: None)
    tool.snapshot(make_ctx())
    tool.snapshot(dict(make_ctx(), current=45))
    assert espn.calls["player_pool"] == 2


@pytest.mark.parametrize("error", [requests.ConnectionError("down"), ValueError("layout changed")])
def test_insights_falls_back_to_espn_only_when_basketball_monster_fails(monkeypatch, error):
    def boom():
        raise error

    logged = []
    monkeypatch.setattr(ins.bbm, "fetch_rankings", boom)
    tool = ins.Insights(FakeEspn(), {"season": SEASON}, log=logged.append)
    assert tool.external() == {} and "Basketball Monster unavailable" in logged[0]
    assert tool.snapshot(make_ctx())["bbm"] is False


def test_insights_retries_basketball_monster_a_few_minutes_after_a_failure(monkeypatch):
    replies = [ValueError("layout changed"), {"free star": {"z": [1.0] * 9, "rank": 3}}]
    clock = [1000.0]

    def fetch():
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(ins.bbm, "fetch_rankings", fetch)
    monkeypatch.setattr(ins.time, "time", lambda: clock[0])
    tool = ins.Insights(FakeEspn(), {"season": SEASON}, log=lambda msg: None)
    assert tool.external() == {} and tool.external() == {} and len(replies) == 1
    clock[0] += ins.BBM_RETRY_SECONDS + 1
    assert "free star" in tool.external()
    clock[0] += ins.BBM_RETRY_SECONDS + 1
    assert "free star" in tool.external() and replies == []


def test_insights_fetches_basketball_monster_once(monkeypatch):
    calls = []
    monkeypatch.setattr(ins.bbm, "fetch_rankings", lambda: calls.append(1) or {"free star": {"z": [1.0] * 9, "rank": 3}})
    tool = ins.Insights(FakeEspn(), {"season": SEASON}, log=lambda msg: None)
    assert tool.external() is tool.external() and len(calls) == 1
    assert tool.snapshot(make_ctx())["bbm"] is True
