"""Team-specific analysis for the Telegram bot: roster value, pickups, matchup projection.

build_snapshot() turns raw ESPN data into scored players; the *_report functions format
Telegram HTML. The Insights class at the bottom does the fetching and caching.
"""
import html
import json
import time
from math import isfinite
from pathlib import Path

import requests

import bbm
import valuation as val

MODEL_FILE = Path(__file__).resolve().parent / "model.json"
ELIGIBLE = {0: "PG", 1: "SG", 2: "SF", 3: "PF", 4: "C"}
BENCH_SLOT, IR_SLOT = 12, 13
ZERO = [0.0] * len(val.RAW_IDS)
CANDIDATE_COUNT = 30
DROPPABLE_COUNT = 5
STASH_COUNT = 3
SAFE_PROB, LOST_PROB = 0.70, 0.30
HIGH_NEED, LOW_NEED = 1.2, 0.5
MIN_GAIN = 0.002
POOL_TTL_SECONDS = 600
BBM_TTL_SECONDS = 6 * 3600
BBM_RETRY_SECONDS = 300
DAYS_PER_WEEK = 7
MODEL_LIMITS = {"shrink_games": (0, 100), "bbm_weight": (0, 1), "pool_size": (1, 1000)}


def esc(s):
    return html.escape(str(s), quote=False)


def load_model(path=MODEL_FILE):
    """Model settings from model.json, falling back to the built-in defaults."""
    model = dict(val.DEFAULT_MODEL)
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return model
    if not isinstance(data, dict):
        return model
    weights = data.get("weights")
    if isinstance(weights, dict):
        clean = {k: weights.get(k, 0) for k in val.SPLIT_PREFIX}
        if all(_is_number(w) and w >= 0 for w in clean.values()) and sum(clean.values()) > 0:
            model["weights"] = {k: float(w) for k, w in clean.items()}
    for key, (low, high) in MODEL_LIMITS.items():
        if _is_number(data.get(key)) and low <= data[key] <= high:
            model[key] = data[key]
    return model


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def to_player(entry, season, model, slots):
    """One ESPN kona_player_info entry -> player dict, or None without usable stats."""
    info = entry.get("player") or {}
    splits = val.split_averages(info.get("stats"), season)
    line = val.blend(splits, model)
    if not line:
        return None
    pid = entry.get("id") or info.get("id")
    slot = slots.get(pid)
    ownership = info.get("ownership") or {}
    return {
        "id": pid,
        "key": bbm.name_key(info.get("fullName", "")),
        "name": info.get("fullName", str(pid)),
        "pos": "/".join(ELIGIBLE[s] for s in info.get("eligibleSlots", []) if s in ELIGIBLE),
        "pro": info.get("proTeamId"),
        "inj": info.get("injuryStatus") or "",
        "team": entry.get("onTeamId") or 0,
        "waivers": entry.get("status") == "WAIVERS",
        "own": ownership.get("percentOwned", 0.0),
        "slot": slot,
        "ir": slot == IR_SLOT,
        "gp": splits.get("season", {}).get("gp", 0),
        "min": line["min"],
        "v": line["v"],
    }


def unscored_players(league, team_id, scored_ids):
    """Names of a team's rostered players without usable stats; projections leave them out."""
    team = next((t for t in league["teams"] if t["id"] == team_id), {})
    out = []
    for e in team.get("roster", {}).get("entries", []):
        if e.get("playerId") not in scored_ids:
            info = (e.get("playerPoolEntry") or {}).get("player") or {}
            out.append(info.get("fullName", str(e.get("playerId"))))
    return out


def build_snapshot(ctx, pool_entries, sched, matchups, model, external=None, season=None, now_ms=None):
    """Score every player and group them by fantasy team (0 = free agents).

    now_ms (epoch milliseconds) lets projections skip today's games that have already tipped off."""
    league = ctx["league"]
    slots = {e.get("playerId"): e.get("lineupSlotId")
             for t in league["teams"] for e in t.get("roster", {}).get("entries", [])}
    season = season or league.get("seasonId")
    players = [p for p in (to_player(e, season, model, slots) for e in pool_entries) if p]
    scored, _ = val.score_players(players, model["pool_size"])
    scored = val.apply_external(scored, external or {}, model["bbm_weight"])
    by_team = {}
    for p in scored:
        by_team.setdefault(p["team"], []).append(p)
    strengths = {tid: val.team_strength(roster) for tid, roster in by_team.items() if tid}
    mine = strengths.get(ctx["my"], [0.0] * len(val.CATS))
    weights = val.need_weights(mine, [s for tid, s in strengths.items() if tid != ctx["my"]])
    return {"by_team": by_team, "free": by_team.get(0, []), "strengths": strengths, "weights": weights,
            "sched": sched, "matchups": matchups, "bbm": bool(external), "today": ctx["current"], "now_ms": now_ms,
            "unscored": unscored_players(league, ctx["my"], {p["id"] for p in scored})}


def has_game(snap, pro, day):
    return bool(snap["sched"].get(pro, {}).get("games", {}).get(day))


def plays_on(snap):
    """(pro team, scoring period) -> True when that team still has a game to play that day.

    Today's games that have tipped off are left out: ESPN already counts them in the matchup score."""
    today, now = snap.get("today"), snap.get("now_ms")

    def plays(pro, day):
        tips = snap["sched"].get(pro, {}).get("games", {}).get(day)
        if not tips:
            return False
        return day != today or now is None or any(not tip or tip > now for tip in tips)

    return plays


def games_in(snap, player, days):
    plays = plays_on(snap)
    return sum(1 for d in days if plays(player["pro"], d))


def find_matchup(matchups, matchup, team_id):
    """(my side, opponent side) of a matchup, or None for a bye or unknown week."""
    for m in matchups:
        home, away = m.get("home") or {}, m.get("away") or {}
        if m.get("matchupPeriodId") != matchup or not home or not away:
            continue
        if team_id in (home.get("teamId"), away.get("teamId")):
            return (home, away) if home.get("teamId") == team_id else (away, home)
    return None


def banked(side):
    """Raw stats a side has already scored in the matchup."""
    by_stat = (side.get("cumulativeScore") or {}).get("scoreByStat") or {}
    return [float((by_stat.get(str(i)) or {}).get("score") or 0.0) for i in val.RAW_IDS]


def week_contexts(ctx, snap):
    """Matchups worth optimising for: the rest of this week, then next week."""
    out, my, mp = [], ctx["my"], ctx["mp"]
    remaining = [p for p in ctx["periods"] if p >= ctx["current"]]
    now = find_matchup(snap["matchups"], mp, my) if mp else None
    if now and remaining:
        out.append({"label": "this wk", "opp": now[1]["teamId"], "days": remaining,
                    "my_done": banked(now[0]), "opp_done": banked(now[1])})
    nxt = find_matchup(snap["matchups"], mp + 1, my) if mp else None
    if nxt and ctx.get("next_periods"):
        out.append({"label": "next wk", "opp": nxt[1]["teamId"], "days": ctx["next_periods"],
                    "my_done": ZERO, "opp_done": ZERO})
    return out


def week_outlook(snap, week, roster):
    """Projected final categories and win chances for one matchup."""
    plays = plays_on(snap)
    my_todo, my_games = val.project_totals(roster, week["days"], plays)
    opp_todo, opp_games = val.project_totals(snap["by_team"].get(week["opp"], []), week["days"], plays)
    probs = val.cat_win_probs(week["my_done"], my_todo, week["opp_done"], opp_todo)
    return {"mine": val.to_cats(val.add_raw(week["my_done"], my_todo)),
            "theirs": val.to_cats(val.add_raw(week["opp_done"], opp_todo)),
            "probs": probs, "win": val.win_probability(probs), "games": (my_games, opp_games)}


def evaluator(snap, week):
    """roster -> chance of winning that week (opponent projection computed once)."""
    plays = plays_on(snap)
    opp_todo, _ = val.project_totals(snap["by_team"].get(week["opp"], []), week["days"], plays)

    def evaluate(roster):
        my_todo, _ = val.project_totals(roster, week["days"], plays)
        return val.win_probability(val.cat_win_probs(week["my_done"], my_todo, week["opp_done"], opp_todo))

    return evaluate


def my_team(ctx):
    return next(t for t in ctx["league"]["teams"] if t["id"] == ctx["my"])


def acquisitions(ctx):
    """(adds used this matchup, weekly limit or None when unlimited)."""
    counter = my_team(ctx).get("transactionCounter") or {}
    used = (counter.get("matchupAcquisitionTotals") or {}).get(str(ctx["mp"]), 0)
    settings = ctx["league"].get("settings", {}).get("acquisitionSettings", {})
    limit = settings.get("matchupAcquisitionLimit")
    if limit is None or limit < 0:
        return used, None
    if settings.get("matchupLimitPerScoringPeriod"):
        limit *= DAYS_PER_WEEK
    return used, int(round(limit))


def free_ir_slots(ctx):
    counts = ctx["league"].get("settings", {}).get("rosterSettings", {}).get("lineupSlotCounts", {})
    used = sum(1 for e in my_team(ctx).get("roster", {}).get("entries", []) if e.get("lineupSlotId") == IR_SLOT)
    return max(int(counts.get(str(IR_SLOT), 0)) - used, 0)


def fmt_cat(index, value):
    return f"{value:.3f}".lstrip("0") if index < 2 else f"{value:.0f}"


def pro_abbrev(snap, player):
    return snap["sched"].get(player["pro"], {}).get("abbrev", "FA")


def projection_block(ctx, snap):
    """Projected finish of the current matchup, as Telegram HTML ('' when there is none)."""
    weeks = week_contexts(ctx, snap)
    if not weeks or weeks[0]["label"] != "this wk":
        return ""
    out = week_outlook(snap, weeks[0], snap["by_team"].get(ctx["my"], []))
    rows = ["CAT     YOU    OPP  WIN%"]
    for i, cat in enumerate(val.CATS):
        rows.append(f"{cat:<4} {fmt_cat(i, out['mine'][i]):>6} {fmt_cat(i, out['theirs'][i]):>6}  {out['probs'][i] * 100:>4.0f}")
    groups = {"Swing": [], "Safe": [], "Lost": []}
    for cat, p in zip(val.CATS, out["probs"]):
        groups["Safe" if p >= SAFE_PROB else "Lost" if p <= LOST_PROB else "Swing"].append(cat)
    summary = " · ".join(f"{k}: {', '.join(v)}" for k, v in groups.items() if v)
    return (f"🔮 <b>Projected finish</b> · win chance <b>{out['win'] * 100:.0f}%</b>\n"
            f"<pre>{esc(chr(10).join(rows))}</pre>\n{esc(summary)}\n"
            f"<i>Games left: you {out['games'][0]} · them {out['games'][1]}</i>")


def _swap_lines(rank, swap, gains, snap, weights, weeks):
    add, drop = swap["add"], swap["drop"]
    where = "waivers" if add["waivers"] else "free agent"
    tag = " (day-to-day)" if add["inj"] == "DAY_TO_DAY" else ""
    parts = [f"{w['label']} {g * 100:+.1f}%" for w, g in zip(weeks, gains)]
    parts.append(f"fit {val.fit_value(add, weights) - val.fit_value(drop, weights):+.1f}")
    parts.append("games " + "/".join(str(games_in(snap, add, w["days"])) for w in weeks))
    if add.get("ext_rank"):
        parts.append(f"BBM #{add['ext_rank']}")
    return (f"{rank}. ➕ <b>{esc(add['name'])}</b> ({esc(pro_abbrev(snap, add))} {esc(add['pos'])}, {where}){tag}\n"
            f"   ➖ drop {esc(drop['name'])}\n   {esc(' · '.join(parts))}")


def pickup_report(ctx, snap, limit=5):
    """Best add/drop pairs ranked by the gain in win chance over this week and next."""
    roster, weights = snap["by_team"].get(ctx["my"], []), snap["weights"]
    used, cap = acquisitions(ctx)
    weeks = week_contexts(ctx, snap)
    if cap is not None and used >= cap:
        weeks = [w for w in weeks if w["label"] != "this wk"]
    head = "🛒 <b>Best pickups for your team</b>\n"
    head += f"<i>Adds used this week: {used}/{cap if cap is not None else '∞'}"
    if not weeks:
        return head + "</i>\n\nNo upcoming matchup to optimise for."
    head += f" · ranked by gain in win chance ({' + '.join(w['label'] for w in weeks)})</i>"
    candidates = sorted((p for p in snap["free"] if p["inj"] != "OUT"),
                        key=lambda p: -val.fit_value(p, weights))[:CANDIDATE_COUNT]
    droppable = sorted((p for p in roster if not p["ir"]), key=lambda p: val.fit_value(p, weights))[:DROPPABLE_COUNT]
    evals = [evaluator(snap, w) for w in weeks]
    swaps = val.best_swaps(roster, candidates, droppable, lambda r: sum(e(r) for e in evals), limit)
    blocks = []
    for swap in swaps:
        if swap["gain"] < MIN_GAIN:
            continue
        trial = [p for p in roster if p["id"] != swap["drop"]["id"]] + [swap["add"]]
        gains = [e(trial) - e(roster) for e in evals]
        blocks.append(_swap_lines(len(blocks) + 1, swap, gains, snap, weights, weeks))
    body = "\n\n".join(blocks) if blocks else "No free agent improves your win chance right now. Hold."
    stash = stash_line(ctx, snap)
    source = "" if snap["bbm"] else "\n<i>Basketball Monster unavailable: ESPN stats only.</i>"
    return f"{head}\n\n{body}" + (f"\n\n{stash}" if stash else "") + source


def stash_line(ctx, snap):
    slots = free_ir_slots(ctx)
    hurt = sorted((p for p in snap["free"] if p["inj"] == "OUT"), key=lambda p: -p["total"])[:STASH_COUNT]
    if not slots or not hurt:
        return ""
    names = ", ".join(f"{esc(p['name'])} ({esc(pro_abbrev(snap, p))}, {p['total']:+.1f})" for p in hurt)
    return (f"🏥 <b>IR stash</b> · {slots} free IR slot(s): {names}\n"
            "<i>Value shown is from before the injury. Check the return date first.</i>")


def team_report(ctx, snap):
    """My roster ranked by how much each player helps this particular team."""
    roster, weights = snap["by_team"].get(ctx["my"], []), snap["weights"]
    if not roster:
        return "📊 No roster data returned by ESPN."
    remaining = [p for p in ctx["periods"] if p >= ctx["current"]]
    rows = ["PLAYER           VAL   FIT  G"]
    for p in sorted(roster, key=lambda p: -val.fit_value(p, weights)):
        flag = "+" if p["ir"] else "*" if p["inj"] not in ("", "ACTIVE", "NORMAL") else " "
        rows.append(f"{(p['name'][:15] + flag):<16}{p['total']:>5.1f} {val.fit_value(p, weights):>5.1f} {games_in(snap, p, remaining):>2}")
    high = [c for c, w in zip(val.CATS, weights) if w >= HIGH_NEED]
    low = [c for c, w in zip(val.CATS, weights) if w <= LOW_NEED]
    notes = []
    if high:
        notes.append("Most valuable categories for you: " + ", ".join(high))
    if low:
        notes.append("Low priority (decided either way most weeks): " + ", ".join(low))
    if snap.get("unscored"):
        notes.append("Not counted (no stats yet): " + ", ".join(snap["unscored"]))
    return ("📊 <b>Your roster by value</b>\n"
            "<i>VAL = overall value, FIT = value for your team's needs, G = games left this week. "
            "* = injured, + = in IR</i>\n"
            f"<pre>{esc(chr(10).join(rows))}</pre>" + ("\n" + esc("\n".join(notes)) if notes else ""))


def power_report(ctx, snap):
    """Every team's rank in each category, from current roster strength."""
    strengths = snap["strengths"]
    if not strengths:
        return "🏆 No roster data returned by ESPN."
    abbrev = {t["id"]: (t.get("abbrev") or str(t["id"]))[:5] for t in ctx["league"]["teams"]}

    def rank(tid, i):
        return 1 + sum(1 for other in strengths.values() if other[i] > strengths[tid][i])

    rows = ["TEAM   FG FT 3P RB AS ST BL TO PT"]
    for tid in sorted(strengths, key=lambda t: -sum(strengths[t])):
        label = abbrev.get(tid, str(tid)) + ("*" if tid == ctx["my"] else "")
        rows.append(f"{label:<6} " + " ".join(f"{rank(tid, i):>2}" for i in range(len(val.CATS))))
    return ("🏆 <b>Category ranks by roster strength</b>\n"
            "<i>1 = best of the league. * = you. Sorted by overall strength.</i>\n"
            f"<pre>{esc(chr(10).join(rows))}</pre>")


def lineup_alerts(ctx, snap):
    """Warnings about today's lineup: idle starters, injured players outside IR."""
    today = ctx["current"]
    roster = snap["by_team"].get(ctx["my"], [])
    idle = [p for p in roster if p["slot"] not in (BENCH_SLOT, IR_SLOT)
            and (p["inj"] == "OUT" or not has_game(snap, p["pro"], today))]
    ready = [p for p in roster if p["slot"] == BENCH_SLOT and p["inj"] != "OUT" and has_game(snap, p["pro"], today)]
    lines = []
    if idle and ready:
        lines.append(f"⚠️ <b>Lineup</b>: bench has a game today ({esc(', '.join(p['name'] for p in ready))}) "
                     f"while these starters do not play ({esc(', '.join(p['name'] for p in idle))}).")
    hurt = [p for p in roster if p["inj"] == "OUT" and not p["ir"]]
    if hurt and free_ir_slots(ctx):
        lines.append(f"🏥 {esc(', '.join(p['name'] for p in hurt))} is OUT. Move to IR to free a roster spot.")
    return "\n".join(lines)


class Insights:
    """Fetches what the reports need from ESPN and Basketball Monster, with short caches."""

    def __init__(self, espn, cfg, log=print):
        self.espn, self.cfg, self.log = espn, cfg, log
        self.model = load_model()
        self._bbm = (0.0, None, 0)
        self._pool = (0.0, None, None)

    def external(self):
        """Basketball Monster rankings, cached for hours; a failed fetch is retried after a few minutes."""
        if not self.cfg.get("use_bbm", True):
            return {}
        stamp, data, ttl = self._bbm
        if data is not None and time.time() - stamp < ttl:
            return data
        try:
            data, ttl = bbm.fetch_rankings(), BBM_TTL_SECONDS
        except (requests.RequestException, ValueError) as e:
            self.log(f"Basketball Monster unavailable, using ESPN stats only: {e}")
            data, ttl = {}, BBM_RETRY_SECONDS
        self._bbm = (time.time(), data, ttl)
        return data

    def snapshot(self, ctx):
        stamp, period, cached = self._pool
        if cached is None or period != ctx["current"] or time.time() - stamp > POOL_TTL_SECONDS:
            cached = (self.espn.player_pool(ctx["current"]), self.espn.matchups(ctx["current"]))
            self._pool = (time.time(), ctx["current"], cached)
        pool, matchups = cached
        return build_snapshot(ctx, pool, self.espn.schedule(), matchups, self.model,
                              self.external(), self.cfg["season"], now_ms=time.time() * 1000)
