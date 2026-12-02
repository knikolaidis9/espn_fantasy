import pytest

import valuation as val
from conftest import GOOD, SEASON, WEAK, line, player, stat_entry


def always(pro, day):
    return True


def scored(players):
    return val.score_players(players)[0]


def test_split_averages_reads_known_splits_and_skips_empty_ones():
    stats = [stat_entry("00", 20, line(pts=15.0)), stat_entry("02", 7, line(pts=20.0), minutes=33.0),
             {"id": f"01{SEASON}", "stats": {"42": 0}, "averageStats": {"0": 99}}]
    out = val.split_averages(stats, SEASON)
    assert set(out) == {"season", "last15"}
    assert out["season"]["gp"] == 20 and out["season"]["v"][val.PTS] == 15.0
    assert out["last15"]["min"] == 33.0


def test_split_averages_handles_missing_stats():
    assert val.split_averages(None, SEASON) == {}


def test_blend_averages_splits_by_weight():
    splits = {"season": {"gp": 20, "min": 30.0, "v": line(pts=10.0)},
              "last15": {"gp": 7, "min": 34.0, "v": line(pts=30.0)}}
    out = val.blend(splits, {"weights": {"season": 0.5, "last15": 0.5}, "shrink_games": 0})
    assert out["v"][val.PTS] == pytest.approx(20.0) and out["min"] == pytest.approx(32.0)


def test_blend_shrinks_small_samples():
    splits = {"season": {"gp": 20, "min": 30.0, "v": line(pts=10.0)},
              "last15": {"gp": 2, "min": 30.0, "v": line(pts=30.0)}}
    out = val.blend(splits, {"weights": {"season": 0.5, "last15": 0.5}, "shrink_games": 8})
    w_season, w_recent = 0.5 * 20 / 28, 0.5 * 2 / 10
    assert out["v"][val.PTS] == pytest.approx((w_season * 10 + w_recent * 30) / (w_season + w_recent))


def test_blend_falls_back_to_season_when_weighted_splits_are_missing():
    splits = {"season": {"gp": 5, "min": 20.0, "v": line(pts=7.0)}}
    out = val.blend(splits, {"weights": {"last7": 1.0}, "shrink_games": 0})
    assert out["v"][val.PTS] == 7.0


def test_blend_returns_none_without_any_split():
    assert val.blend({}) is None


def test_cat_values_inverts_turnovers_and_weights_percentages_by_volume():
    cats = val.cat_values(line(fgm=5.0, fga=10.0, tov=3.0), lg_fg=0.4, lg_ft=0.8)
    assert cats[0] == pytest.approx(1.0)          # one make above league average on 10 attempts
    assert cats[val.CATS.index("TO")] == -3.0


def test_zscores_average_to_zero_across_the_pool():
    lines = [GOOD, WEAK, line()]
    fit = val.fit_pool(lines)
    zs = [val.zscores(l, fit) for l in lines]
    for i in range(len(val.CATS)):
        assert sum(z[i] for z in zs) == pytest.approx(0.0, abs=1e-9)


def test_score_players_ranks_better_player_higher_without_mutating_input():
    players = [player(1, GOOD), player(2, WEAK), player(3)]
    out, fit = val.score_players(players)
    assert "z" not in players[0]
    assert out[0]["total"] > out[2]["total"] > out[1]["total"]
    assert 0 < fit["lg_fg"] < 1


def test_score_players_handles_empty_input():
    assert val.score_players([])[0] == []


def test_apply_external_blends_matching_names_only():
    players = scored([player(1, GOOD), player(2, WEAK), player(3)])
    external = {"p1": {"z": [1.0] * 9, "rank": 5}}
    out = val.apply_external(players, external, 0.5)
    assert out[0]["z"] == pytest.approx([(a + 1.0) / 2 for a in players[0]["z"]])
    assert out[0]["ext_rank"] == 5 and out[0]["total"] == pytest.approx(sum(out[0]["z"]))
    assert out[1] is players[1]
    assert val.apply_external(players, {}, 0.5) is players


def test_project_totals_uses_only_best_active_slots():
    roster = scored([player(i, GOOD) for i in range(12)])
    totals, games = val.project_totals(roster, [1, 2], always, active_slots=10)
    assert games == 20 and totals[val.PTS] == pytest.approx(20 * GOOD[val.PTS])


def test_project_totals_skips_out_ir_and_idle_players():
    roster = scored([player(1, GOOD), player(2, GOOD, inj="OUT"), player(3, GOOD, ir=True), player(4, GOOD, pro=9)])
    totals, games = val.project_totals(roster, [1], lambda pro, day: pro == 1)
    assert games == 1 and totals[val.REB] == pytest.approx(GOOD[val.REB])


def test_to_cats_computes_percentages_and_survives_zero_attempts():
    cats = val.to_cats(line(fgm=5.0, fga=10.0, ftm=3.0, fta=4.0))
    assert cats[0] == 0.5 and cats[1] == 0.75
    assert val.to_cats([0.0] * 11)[:2] == [0.0, 0.0]


def test_cat_win_probs_favour_the_bigger_projection_and_fewer_turnovers():
    zero = [0.0] * 11
    mine = line(reb=60.0, tov=10.0, fga=90.0, fta=25.0)
    theirs = line(reb=40.0, tov=20.0, fga=90.0, fta=25.0)
    probs = val.cat_win_probs(zero, mine, zero, theirs)
    assert probs[val.CATS.index("REB")] > 0.9
    assert probs[val.CATS.index("TO")] > 0.9
    assert probs[val.CATS.index("AST")] == pytest.approx(0.5)


def test_cat_win_probs_are_certain_when_nothing_is_left_to_play():
    zero = [0.0] * 11
    probs = val.cat_win_probs(line(pts=100.0, reb=10.0), zero, line(pts=90.0, reb=10.0), zero)
    assert probs[val.CATS.index("PTS")] == 1.0
    assert probs[val.CATS.index("REB")] == 0.5
    assert val.cat_win_probs(line(pts=80.0), zero, line(pts=90.0), zero)[val.CATS.index("PTS")] == 0.0


def test_win_probability_needs_a_majority():
    assert val.win_probability([1.0] * 5 + [0.0] * 4) == 1.0
    assert val.win_probability([1.0] * 4 + [0.0] * 5) == 0.0
    assert val.win_probability([0.5] * 9) == pytest.approx(0.5)


def test_team_strength_counts_only_best_available_players():
    roster = scored([player(1, GOOD), player(2, GOOD, inj="OUT"), player(3, WEAK)])
    top1 = val.team_strength(roster, top=1)
    assert top1 == pytest.approx(roster[0]["z"])


def test_need_weights_are_low_for_decided_categories_and_average_one():
    mine = [0.0] * 9
    mine[7] = -12.0                               # hopeless in turnovers
    others = [[0.5] * 9, [-0.5] * 9]
    weights = val.need_weights(mine, others)
    assert weights[7] < 0.2 < weights[0]
    assert sum(weights) / len(weights) == pytest.approx(1.0)
    assert val.need_weights(mine, []) == [1.0] * 9


def test_fit_value_weights_each_category():
    p = {"z": [1.0, 2.0] + [0.0] * 7}
    assert val.fit_value(p, [2.0, 0.5] + [1.0] * 7) == pytest.approx(3.0)


def test_best_swaps_picks_the_add_and_drop_with_the_biggest_gain():
    roster = [{"id": 1, "worth": 5}, {"id": 2, "worth": 1}, {"id": 3, "worth": 2}]
    candidates = [{"id": 10, "worth": 4}, {"id": 11, "worth": 9}, {"id": 12, "worth": 0}]
    swaps = val.best_swaps(roster, candidates, roster[1:], lambda r: sum(p["worth"] for p in r), limit=2)
    assert [(s["add"]["id"], s["drop"]["id"], s["gain"]) for s in swaps] == [(11, 2, 8), (10, 2, 3)]
