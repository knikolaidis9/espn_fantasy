import json
import random
from datetime import date

import pytest

import calibrate as cal
import valuation as val
from conftest import SEASON, FakeEspn, line

STEP = 0.25


def game(period, pts, minutes=30, split=5, season=SEASON, source=0):
    stats = {"40": minutes, **{str(i): x for i, x in zip(val.RAW_IDS, line(pts=pts))}}
    return {"statSplitTypeId": split, "statSourceId": source, "seasonId": season, "scoringPeriodId": period, "stats": stats}


def entry(pid, games):
    return {"id": pid, "player": {"stats": games}}


def logs_from(points_by_player):
    """{player_id: [points on day 1, day 2, ...]} with a game every second day."""
    return {pid: [(day, line(pts=pts)) for day, pts in enumerate(series, start=1) if day % 2 == 0]
            for pid, series in points_by_player.items()}


def test_game_logs_keep_only_this_seasons_played_games():
    entries = [entry(1, [game(4, 20), game(2, 10), game(6, 30, minutes=0), game(8, 30, season=SEASON - 1),
                         game(0, 15, split=0), game(9, 12, source=1)]),
               entry(2, [])]
    logs = cal.game_logs(entries, SEASON)
    assert list(logs) == [1]
    assert [(period, v[val.PTS]) for period, v in logs[1]] == [(2, 10), (4, 20)]


def test_average_of_games():
    avg = cal.average([(1, line(pts=10)), (2, line(pts=20))])
    assert avg["gp"] == 2 and avg["v"][val.PTS] == 15
    assert cal.average([]) is None


def test_build_samples_needs_enough_past_and_future_games():
    logs = logs_from({1: [10] * 40, 2: [10] * 6})
    samples = cal.build_samples(logs, 40)
    assert len(samples) == 3                      # cutoffs 14, 21, 28 for player 1 only
    assert all(len(s["f"]) == 4 and s["f"][0]["gp"] >= cal.MIN_PAST_GAMES for s in samples)


def test_build_samples_leaves_empty_recent_windows_as_none():
    # Ten early games, a long absence, then games again: at cutoff day 28 nothing is recent.
    logs = {1: [(day, line(pts=10)) for day in range(1, 11)] + [(day, line(pts=10)) for day in range(30, 41)]}
    samples = cal.build_samples(logs, 40)
    assert len(samples) == 1
    season, last30, last15, last7 = samples[0]["f"]
    assert season["gp"] == 10 and last30["gp"] == 10 and last15 is None and last7 is None


def test_weight_grid_covers_the_simplex():
    grid = cal.weight_grid(0.5)
    assert len(grid) == 10 and all(sum(w) == pytest.approx(1.0) for w in grid)
    assert (1.0, 0.0, 0.0, 0.0) in grid and (0.0, 0.0, 0.0, 1.0) in grid


def test_predict_falls_back_to_season_when_no_weighted_split_exists():
    features = [{"gp": 10, "v": line(pts=12)}, None, None, None]
    assert cal.predict(features, (0, 0, 0, 1), 0)[val.PTS] == 12


def long_run_weight(result):
    return result["weights"]["season"] + result["weights"]["last30"]


def fit_series(series):
    return cal.fit(cal.build_samples(logs_from(series), 40), step=STEP, shrinks=(0,))


def test_fit_leans_on_recent_form_only_when_roles_really_change():
    rng = random.Random(1)
    # Scenario A: every player's scoring level jumps on a random day, so recent games predict best.
    changing = {}
    for pid in range(40):
        change = rng.randint(10, 30)
        changing[pid] = [10 + rng.random() if day < change else 25 + rng.random() for day in range(1, 41)]
    # Scenario B: stable players with noisy games, so the long-run average predicts best.
    stable = {pid: [10 + pid + rng.gauss(0, 6) for _ in range(40)] for pid in range(40)}
    recent, steady = fit_series(changing), fit_series(stable)
    assert long_run_weight(recent) < 0.5 < long_run_weight(steady)
    assert recent["error"] < recent["error_season_only"]
    assert steady["error"] <= steady["error_season_only"]
    assert sum(recent["weights"].values()) == pytest.approx(1.0)


def test_save_model_writes_weights_and_keeps_other_settings(tmp_path):
    path = tmp_path / "model.json"
    path.write_text(json.dumps({"weights": {"season": 1.0}, "bbm_weight": 0.5}), encoding="utf-8")
    result = {"weights": {"season": 0.5, "last30": 0.0, "last15": 0.25, "last7": 0.25}, "shrink_games": 4,
              "error": 0.4, "error_season_only": 0.5, "samples": 300}
    cal.save_model(result, path, today=date(2026, 12, 7))
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["weights"] == result["weights"] and saved["bbm_weight"] == 0.5
    assert saved["trained"] == "2026-12-07" and saved["samples"] == 300


class LogEspn(FakeEspn):
    def __init__(self, entries):
        super().__init__()
        self._entries = entries

    def game_logs(self, period, limit, top_periods):
        self.asked = (period, limit, top_periods)
        return self._entries


def run_main(monkeypatch, tmp_path, entries, cfg):
    import fantasy_bot as fb

    espn = LogEspn(entries)
    logged = []
    monkeypatch.setattr(fb, "load_config", lambda: cfg)
    monkeypatch.setattr(fb, "Espn", lambda c: espn)
    monkeypatch.setattr(fb, "log", logged.append)
    monkeypatch.setattr(cal, "MODEL_FILE", tmp_path / "model.json")
    monkeypatch.setattr(cal, "MIN_SAMPLES", 20)
    monkeypatch.setattr(cal, "GRID_STEP", STEP)
    monkeypatch.setattr(cal, "SHRINK_OPTIONS", (0,))
    cal.main()
    return espn, logged


def test_main_retrains_and_saves_the_model(monkeypatch, tmp_path):
    entries = [entry(pid, [game(day, 10 + pid) for day in range(2, 44, 2)]) for pid in range(12)]
    espn, logged = run_main(monkeypatch, tmp_path, entries, {"espn_s2": "x", "swid": "{A}", "season": SEASON})
    assert espn.asked == (44, cal.PLAYER_LIMIT, 44)
    assert "Model retrained" in logged[0]
    assert json.loads((tmp_path / "model.json").read_text(encoding="utf-8"))["samples"] >= 20


def noisy_entries(seed=3):
    rng = random.Random(seed)
    return [entry(pid, [game(day, 10 + pid + rng.gauss(0, 6)) for day in range(2, 44, 2)]) for pid in range(12)]


def test_main_keeps_a_saved_model_that_predicts_about_as_well(monkeypatch, tmp_path):
    cfg, path = {"espn_s2": "x", "swid": "{A}", "season": SEASON}, tmp_path / "model.json"
    run_main(monkeypatch, tmp_path, noisy_entries(), cfg)
    first = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**first, "trained": "2000-01-01"}), encoding="utf-8")
    _, logged = run_main(monkeypatch, tmp_path, noisy_entries(), cfg)
    assert "keeping the saved model" in logged[0]
    assert json.loads(path.read_text(encoding="utf-8"))["trained"] == "2000-01-01"


def test_main_replaces_a_saved_model_that_predicts_clearly_worse(monkeypatch, tmp_path):
    path = tmp_path / "model.json"
    path.write_text(json.dumps({"weights": {"last7": 1.0}, "shrink_games": 0}), encoding="utf-8")
    _, logged = run_main(monkeypatch, tmp_path, noisy_entries(), {"espn_s2": "x", "swid": "{A}", "season": SEASON})
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "Model retrained" in logged[0] and saved["weights"]["last7"] < 1.0
    assert saved["error"] < cal.model_error(cal.build_samples(cal.game_logs(noisy_entries(), SEASON), 43),
                                            {"weights": {"last7": 1.0}, "shrink_games": 0})


def test_main_keeps_the_model_when_there_is_too_little_data(monkeypatch, tmp_path):
    _, logged = run_main(monkeypatch, tmp_path, [], {"espn_s2": "x", "swid": "{A}", "season": SEASON})
    assert "keeping the current model" in logged[0]
    assert not (tmp_path / "model.json").exists()


def test_main_stops_without_credentials(monkeypatch, tmp_path):
    with pytest.raises(SystemExit):
        run_main(monkeypatch, tmp_path, [], {"season": SEASON})
