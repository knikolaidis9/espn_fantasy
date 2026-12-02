"""Refit the projection blend weights from this season's ESPN game logs.

For many past dates it asks: knowing only the games played up to that day, which mix of
season / last 30 / last 15 / last 7 day averages best predicts the following week?
The best mix is written to model.json, which the bot reads on its next run. A saved model is
only replaced when the new fit predicts clearly better, so weekly noise doesn't churn it.

Usage: python calibrate.py            (needs the same config / env vars as the bot)
"""
import json
import sys
from datetime import date

import valuation as val
from insights import MODEL_FILE, load_model

WINDOW_DAYS = {"season": None, "last30": 30, "last15": 15, "last7": 7}
SPLITS = tuple(WINDOW_DAYS)
FIRST_CUTOFF = 14
CUTOFF_STEP = 7
HORIZON_DAYS = 7
MIN_PAST_GAMES = 4
MIN_FUTURE_GAMES = 2
MIN_SAMPLES = 200
MIN_GAIN = 0.005
GRID_STEP = 0.1
SHRINK_OPTIONS = (0, 2, 4, 8)
PLAYER_LIMIT = 330
MAX_LOG_PERIODS = 90
GAME_LOG_SPLIT = 5
N_STATS = len(val.RAW_IDS)


def game_logs(entries, season):
    """ESPN player entries -> {player_id: [(scoring_period, 11 raw stats), ...]}."""
    out = {}
    for entry in entries:
        games = []
        for s in (entry.get("player") or {}).get("stats") or []:
            stats = s.get("stats") or {}
            is_game = s.get("statSplitTypeId") == GAME_LOG_SPLIT and s.get("statSourceId") == 0
            if is_game and s.get("seasonId") == season and stats.get(val.MIN_ID, 0) > 0:
                games.append((s.get("scoringPeriodId"), [stats.get(str(i), 0.0) for i in val.RAW_IDS]))
        if games:
            out[entry.get("id")] = sorted(games, key=lambda g: g[0])
    return out


def average(games):
    if not games:
        return None
    n = len(games)
    return {"gp": n, "v": [sum(g[1][i] for g in games) / n for i in range(N_STATS)]}


def build_samples(logs, last_period):
    """One sample per player and cutoff day: what was known then, and what happened next."""
    samples = []
    for cutoff in range(FIRST_CUTOFF, last_period - HORIZON_DAYS + 1, CUTOFF_STEP):
        for games in logs.values():
            past = [g for g in games if g[0] <= cutoff]
            future = [g for g in games if cutoff < g[0] <= cutoff + HORIZON_DAYS]
            if len(past) < MIN_PAST_GAMES or len(future) < MIN_FUTURE_GAMES:
                continue
            features = [average(past if days is None else [g for g in past if g[0] > cutoff - days])
                        for days in WINDOW_DAYS.values()]
            samples.append({"f": features, "y": average(future)["v"]})
    return samples


def target_scale(samples):
    """Standard deviation of each stat across samples, so all stats count equally."""
    n = len(samples)
    mu = [sum(s["y"][i] for s in samples) / n for i in range(N_STATS)]
    return [max((sum((s["y"][i] - mu[i]) ** 2 for s in samples) / n) ** 0.5, val.MIN_SD) for i in range(N_STATS)]


def predict(features, weights, shrink):
    total_w, v = 0.0, [0.0] * N_STATS
    for f, weight in zip(features, weights):
        if not f or weight <= 0:
            continue
        w = weight * (f["gp"] / (f["gp"] + shrink) if shrink else 1.0)
        total_w += w
        v = [a + w * b for a, b in zip(v, f["v"])]
    return [x / total_w for x in v] if total_w else features[0]["v"]


def loss(samples, scale, weights, shrink):
    """Mean squared error in units of each stat's spread (1.0 = no better than the mean)."""
    total = 0.0
    for s in samples:
        pred = predict(s["f"], weights, shrink)
        total += sum(((p - y) / sd) ** 2 for p, y, sd in zip(pred, s["y"], scale))
    return total / (len(samples) * N_STATS)


def weight_grid(step=GRID_STEP):
    """Every non-negative weight combination over the four splits that sums to 1."""
    n = round(1 / step)
    return [(a * step, b * step, c * step, (n - a - b - c) * step)
            for a in range(n + 1) for b in range(n + 1 - a) for c in range(n + 1 - a - b)]


def fit(samples, step=GRID_STEP, shrinks=SHRINK_OPTIONS):
    """Grid search for the weights and shrink constant with the lowest error."""
    scale = target_scale(samples)
    best = min(((loss(samples, scale, w, k), w, k) for k in shrinks for w in weight_grid(step)),
               key=lambda t: t[0])
    error, weights, shrink = best
    return {
        "weights": {name: round(w, 2) for name, w in zip(SPLITS, weights)},
        "shrink_games": shrink,
        "error": round(error, 4),
        "error_season_only": round(loss(samples, scale, (1, 0, 0, 0), 0), 4),
        "samples": len(samples),
    }


def model_error(samples, model):
    """Error of an already saved model on these samples, on the same scale as fit()."""
    weights = [model["weights"].get(name, 0.0) for name in SPLITS]
    return loss(samples, target_scale(samples), weights, model["shrink_games"])


def save_model(result, path=MODEL_FILE, today=None):
    model = load_model(path)
    out = {"weights": result["weights"], "shrink_games": result["shrink_games"],
           "bbm_weight": model["bbm_weight"], "pool_size": model["pool_size"],
           "trained": (today or date.today()).isoformat(), "samples": result["samples"],
           "error": result["error"], "error_season_only": result["error_season_only"]}
    path.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
    return out


def main():
    from fantasy_bot import Espn, load_config, log

    sys.stdout.reconfigure(encoding="utf-8")
    cfg = load_config()
    missing = [k for k in ("espn_s2", "swid") if not cfg.get(k)]
    if missing:
        sys.exit(f"Missing in config.json / environment: {', '.join(missing)}")
    espn = Espn(cfg)
    current = espn.league().get("scoringPeriodId") or 1
    entries = espn.game_logs(current, PLAYER_LIMIT, min(current, MAX_LOG_PERIODS))
    samples = build_samples(game_logs(entries, cfg["season"]), current - 1)
    if len(samples) < MIN_SAMPLES:
        log(f"Only {len(samples)} samples (need {MIN_SAMPLES}); keeping the current model.")
        return
    result = fit(samples, GRID_STEP, SHRINK_OPTIONS)
    saved_error = model_error(samples, load_model(MODEL_FILE))
    if MODEL_FILE.exists() and result["error"] >= saved_error * (1 - MIN_GAIN):
        log(f"New fit (error {result['error']}) is not at least {MIN_GAIN:.1%} better than the saved model "
            f"({saved_error:.4f}); keeping the saved model.")
        return
    saved = save_model(result, MODEL_FILE)
    log(f"Model retrained on {saved['samples']} samples: weights {saved['weights']}, "
        f"shrink {saved['shrink_games']}, error {saved['error']} (season only: {saved['error_season_only']})")


if __name__ == "__main__":
    main()
