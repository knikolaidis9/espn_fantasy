"""Player valuation and matchup projection for 9-category head-to-head leagues.

Pure functions only: no network and no file access, so everything here is unit-testable.

A "player" is a dict with at least:
    v     per-game projection, 11 floats in RAW order (fgm fga ftm fta 3pm reb ast stl blk to pts)
    min   projected minutes per game
    pro   NBA team id
    inj   ESPN injury status ("", "DAY_TO_DAY", "OUT", ...)
    ir    True when the player sits in an IR slot
Scoring adds:
    z     9 floats in CATS order (TO already inverted: positive means few turnovers)
    total sum of z
"""
from math import erf, exp, sqrt

CATS = ("FG%", "FT%", "3PM", "REB", "AST", "STL", "BLK", "TO", "PTS")
RAW_IDS = (13, 14, 15, 16, 17, 6, 3, 2, 1, 11, 0)
FGM, FGA, FTM, FTA, TPM, REB, AST, STL, BLK, TOV, PTS = range(11)
MIN_ID, GP_ID = "40", "42"
SPLIT_PREFIX = {"season": "00", "last7": "01", "last15": "02", "last30": "03"}

DEFAULT_MODEL = {
    "weights": {"season": 0.75, "last30": 0.0, "last15": 0.15, "last7": 0.10},
    "shrink_games": 8,
    "bbm_weight": 0.3,
    "pool_size": 156,
}

POOL_MIN_MINUTES = 20
POOL_ROUNDS = 4
ACTIVE_SLOTS = 10
MIN_SD = 1e-9
# Typical week-to-week noise of one team's weekly result. Percent cats: absolute points of
# percentage. Counting cats: fraction of the weekly total. Heuristics, not fitted values.
WEEKLY_NOISE = {"FG%": 0.016, "FT%": 0.028, "3PM": 0.13, "REB": 0.08, "AST": 0.10,
                "STL": 0.16, "BLK": 0.20, "TO": 0.10, "PTS": 0.07}
TEAM_Z_SPREAD = 3.0
MIN_NEED_WEIGHT = 0.05


def split_averages(stats, season):
    """ESPN stat entries -> {"season"|"last7"|"last15"|"last30": {"gp", "min", "v"}}."""
    out = {}
    for name, prefix in SPLIT_PREFIX.items():
        entry = next((s for s in stats or [] if s.get("id") == f"{prefix}{season}"), None) or {}
        avg = entry.get("averageStats")
        gp = (entry.get("stats") or {}).get(GP_ID, 0)
        if not avg or not gp:
            continue
        out[name] = {"gp": gp, "min": avg.get(MIN_ID, 0.0), "v": [avg.get(str(i), 0.0) for i in RAW_IDS]}
    return out


def blend(splits, model=DEFAULT_MODEL):
    """Weighted mix of the splits. Small samples are shrunk by gp / (gp + shrink_games)."""
    shrink = model.get("shrink_games", 0)
    total_w, minutes, v = 0.0, 0.0, [0.0] * len(RAW_IDS)
    for name, weight in model["weights"].items():
        s = splits.get(name)
        if not s or weight <= 0:
            continue
        w = weight * (s["gp"] / (s["gp"] + shrink) if shrink else 1.0)
        total_w += w
        minutes += w * s["min"]
        v = [a + w * b for a, b in zip(v, s["v"])]
    if not total_w:
        fallback = splits.get("season") or next(iter(splits.values()), None)
        return {"min": fallback["min"], "v": list(fallback["v"])} if fallback else None
    return {"min": minutes / total_w, "v": [x / total_w for x in v]}


def cat_values(v, lg_fg, lg_ft):
    """Per-game line -> 9 category values. Percent cats become volume-weighted impact."""
    return [v[FGM] - lg_fg * v[FGA], v[FTM] - lg_ft * v[FTA], v[TPM], v[REB], v[AST],
            v[STL], v[BLK], -v[TOV], v[PTS]]


def fit_pool(lines):
    """League baselines (percentages, mean and sd per category) from a pool of per-game lines."""
    made, att = sum(l[FGM] for l in lines), sum(l[FGA] for l in lines)
    ft_made, ft_att = sum(l[FTM] for l in lines), sum(l[FTA] for l in lines)
    lg_fg = made / att if att else 0.0
    lg_ft = ft_made / ft_att if ft_att else 0.0
    rows = [cat_values(l, lg_fg, lg_ft) for l in lines]
    n = max(len(rows), 1)
    mu = [sum(r[i] for r in rows) / n for i in range(len(CATS))]
    sd = [max(sqrt(sum((r[i] - mu[i]) ** 2 for r in rows) / n), MIN_SD) for i in range(len(CATS))]
    return {"lg_fg": lg_fg, "lg_ft": lg_ft, "mu": mu, "sd": sd}


def zscores(v, fit):
    return [(x - m) / s for x, m, s in zip(cat_values(v, fit["lg_fg"], fit["lg_ft"]), fit["mu"], fit["sd"])]


def score_players(players, pool_size=DEFAULT_MODEL["pool_size"]):
    """Return (new player dicts with 'z' and 'total', fit). Baselines come from the top pool_size."""
    if not players:
        return [], fit_pool([])
    pool = [p for p in players if p["min"] >= POOL_MIN_MINUTES] or players
    scored, fit = players, None
    for _ in range(POOL_ROUNDS):
        fit = fit_pool([p["v"] for p in pool])
        scored = [_with_z(p, zscores(p["v"], fit)) for p in players]
        pool = sorted(scored, key=lambda p: -p["total"])[:pool_size]
    return scored, fit


def _with_z(player, z):
    return dict(player, z=z, total=sum(z))


def apply_external(players, external, weight):
    """Mix in an outside source of category z-scores (Basketball Monster) where names match."""
    if not external or weight <= 0:
        return players
    out = []
    for p in players:
        ext = external.get(p.get("key"))
        if not ext:
            out.append(p)
            continue
        z = [(1 - weight) * a + weight * b for a, b in zip(p["z"], ext["z"])]
        out.append(dict(_with_z(p, z), ext_rank=ext.get("rank")))
    return out


def is_available(player):
    return player.get("inj") != "OUT" and not player.get("ir")


def project_totals(roster, days, plays_on, active_slots=ACTIVE_SLOTS):
    """Sum the per-game lines of the best `active_slots` available players on each day.

    plays_on(pro_team_id, day) -> bool. Position eligibility is ignored (3 UTIL slots make it
    rarely binding). Returns (11 raw totals, player-games used).
    """
    totals, games = [0.0] * len(RAW_IDS), 0
    for day in days:
        playing = [p for p in roster if is_available(p) and plays_on(p["pro"], day)]
        for p in sorted(playing, key=lambda p: -p["total"])[:active_slots]:
            totals = [a + b for a, b in zip(totals, p["v"])]
            games += 1
    return totals, games


def to_cats(raw):
    """11 raw totals -> the 9 scoring categories."""
    fg = raw[FGM] / raw[FGA] if raw[FGA] else 0.0
    ft = raw[FTM] / raw[FTA] if raw[FTA] else 0.0
    return [fg, ft, raw[TPM], raw[REB], raw[AST], raw[STL], raw[BLK], raw[TOV], raw[PTS]]


def add_raw(a, b):
    return [x + y for x, y in zip(a, b)]


def _cdf(x):
    return 0.5 * (1 + erf(x / sqrt(2)))


def _side_noise(cat_index, done, todo):
    """Remaining uncertainty of one side's final weekly number for a category."""
    cat = CATS[cat_index]
    if cat_index < 2:
        att_i = FGA if cat_index == 0 else FTA
        total = done[att_i] + todo[att_i]
        return WEEKLY_NOISE[cat] * sqrt(todo[att_i] / total) if total else 0.0
    raw_i = (TPM, REB, AST, STL, BLK, TOV, PTS)[cat_index - 2]
    return WEEKLY_NOISE[cat] * sqrt(todo[raw_i] * (done[raw_i] + todo[raw_i]))


def cat_win_probs(my_done, my_todo, opp_done, opp_todo):
    """Chance of winning each category given banked stats (done) and projected stats (todo)."""
    mine, theirs = to_cats(add_raw(my_done, my_todo)), to_cats(add_raw(opp_done, opp_todo))
    probs = []
    for i, cat in enumerate(CATS):
        diff = (theirs[i] - mine[i]) if cat == "TO" else (mine[i] - theirs[i])
        sd = sqrt(_side_noise(i, my_done, my_todo) ** 2 + _side_noise(i, opp_done, opp_todo) ** 2)
        probs.append(_cdf(diff / sd) if sd > 0 else (1.0 if diff > 0 else 0.0 if diff < 0 else 0.5))
    return probs


def win_probability(probs):
    """Chance of taking a majority of categories, treating them as independent."""
    dist = [1.0]
    for p in probs:
        nxt = [0.0] * (len(dist) + 1)
        for k, q in enumerate(dist):
            nxt[k] += q * (1 - p)
            nxt[k + 1] += q * p
        dist = nxt
    return sum(dist[len(probs) // 2 + 1:])


def team_strength(roster, top=ACTIVE_SLOTS):
    """Sum of category z-scores of a roster's best available players."""
    best = sorted((p for p in roster if is_available(p)), key=lambda p: -p["total"])[:top]
    return [sum(p["z"][i] for p in best) for i in range(len(CATS))]


def need_weights(mine, others):
    """Category weights for my team: high where matchups are close, low where a category is
    already decided either way (a natural punt, or a category I win anyway). Mean weight is 1."""
    if not others:
        return [1.0] * len(CATS)
    raw = []
    for i in range(len(CATS)):
        closeness = [exp(-0.5 * ((mine[i] - o[i]) / TEAM_Z_SPREAD) ** 2) for o in others]
        raw.append(max(sum(closeness) / len(closeness), MIN_NEED_WEIGHT))
    mean = sum(raw) / len(raw)
    return [w / mean for w in raw]


def fit_value(player, weights):
    """Player value for one specific team: z-scores weighted by that team's needs."""
    return sum(w * z for w, z in zip(weights, player["z"]))


def best_swaps(roster, candidates, droppable, evaluate, limit=5):
    """Try every add/drop pair and rank by the gain in evaluate(roster) (a win probability)."""
    base = evaluate(roster)
    best = {}
    for add in candidates:
        for drop in droppable:
            trial = [p for p in roster if p["id"] != drop["id"]] + [add]
            gain = evaluate(trial) - base
            if add["id"] not in best or gain > best[add["id"]]["gain"]:
                best[add["id"]] = {"add": add, "drop": drop, "gain": gain}
    return sorted(best.values(), key=lambda s: -s["gain"])[:limit]
