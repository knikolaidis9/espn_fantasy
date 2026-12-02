"""Synthetic ESPN-shaped data shared by the tests. No real league data."""
from datetime import datetime, timezone

import valuation as val
from notify import HOSTED, POLLED

SEASON = 2027
MY_TEAM, OPP_TEAM = 1, 2
SWID = "{AAAA-BBBB}"
CHAT_ID = "99"
DAY_MS = 86_400_000
# Scoring period 1 is Tuesday 20 Oct 2026; tip-off at 20:00 US Eastern = 01:00 UTC next day.
PERIOD1_TIP_MS = int(datetime(2026, 10, 21, 1, 0, tzinfo=timezone.utc).timestamp() * 1000)
TODAY, WEEK = 44, 7
THIS_WEEK, NEXT_WEEK = list(range(42, 49)), list(range(49, 56))
PRO_GAMES = {
    1: ("AAA", [42, 44, 46, 48, 49, 51, 53]),
    2: ("BBB", [43, 45, 47, 50, 52]),
    3: ("CCC", [44, 45, 46, 47, 48, 49, 50, 51, 52]),
}


def tip(period):
    return PERIOD1_TIP_MS + (period - 1) * DAY_MS


def line(fgm=4.0, fga=9.0, ftm=2.0, fta=2.5, tpm=1.5, reb=5.0, ast=3.0, stl=1.0, blk=0.5, tov=1.5, pts=11.5):
    return [fgm, fga, ftm, fta, tpm, reb, ast, stl, blk, tov, pts]


GOOD = line(fgm=7.5, fga=15.0, ftm=3.0, fta=3.6, tpm=2.0, reb=8.0, ast=5.0, stl=1.2, blk=0.8, tov=2.0, pts=20.0)
WEAK = line(fgm=1.5, fga=4.0, ftm=0.7, fta=1.0, tpm=0.3, reb=2.0, ast=1.0, stl=0.3, blk=0.1, tov=0.6, pts=4.0)


def player(pid, v=None, minutes=30.0, pro=1, inj="", ir=False, **extra):
    """A player dict in the shape valuation.py works with."""
    base = {"id": pid, "key": f"p{pid}", "name": f"P{pid}", "v": list(v or line()), "min": minutes,
            "pro": pro, "inj": inj, "ir": ir}
    return {**base, **extra}


def stat_entry(prefix, gp, stat_line, minutes=30.0):
    averages = {"40": minutes, **{str(i): x for i, x in zip(val.RAW_IDS, stat_line)}}
    return {"id": f"{prefix}{SEASON}", "stats": {"42": gp}, "averageStats": averages}


def pool_entry(pid, name, team, stat_line, pro=1, inj="ACTIVE", status="ONTEAM", slots=(0, 1)):
    """One entry of ESPN's kona_player_info view."""
    return {"id": pid, "onTeamId": team, "status": status, "player": {
        "id": pid, "fullName": name, "proTeamId": pro, "injuryStatus": inj, "defaultPositionId": 1,
        "eligibleSlots": list(slots), "ownership": {"percentOwned": 50.0},
        "stats": [stat_entry("00", 20, stat_line)]}}


def make_pool():
    return [
        pool_entry(11, "My One", MY_TEAM, GOOD),
        pool_entry(12, "My Two", MY_TEAM, GOOD),
        pool_entry(13, "My Three", MY_TEAM, WEAK),
        pool_entry(21, "Opp One", OPP_TEAM, GOOD, pro=2),
        pool_entry(22, "Opp Two", OPP_TEAM, GOOD, pro=2),
        pool_entry(23, "Opp Three", OPP_TEAM, GOOD, pro=2),
        pool_entry(31, "Free Star", 0, GOOD, pro=3, status="FREEAGENT"),
        pool_entry(32, "Free Scrub", 0, WEAK, pro=3, status="WAIVERS"),
        pool_entry(33, "Hurt Star", 0, GOOD, pro=3, inj="OUT", status="FREEAGENT"),
    ]


def make_sched():
    return {pro: {"abbrev": abbrev, "name": abbrev, "games": {p: [tip(p)] for p in days}}
            for pro, (abbrev, days) in PRO_GAMES.items()}


def roster_entry(pid, slot, name, pro):
    info = {"id": pid, "fullName": name, "proTeamId": pro, "defaultPositionId": 1, "injuryStatus": "ACTIVE"}
    return {"playerId": pid, "lineupSlotId": slot, "playerPoolEntry": {"player": info}}


def make_league(used=1, limit=4 / 7):
    mine = [roster_entry(11, 0, "My One", 1), roster_entry(12, 1, "My Two", 1), roster_entry(13, 12, "My Three", 1)]
    theirs = [roster_entry(21, 0, "Opp One", 2), roster_entry(22, 1, "Opp Two", 2), roster_entry(23, 2, "Opp Three", 2)]
    return {
        "seasonId": SEASON, "scoringPeriodId": TODAY,
        "status": {"currentMatchupPeriod": WEEK, "finalScoringPeriod": 160, "latestScoringPeriod": TODAY},
        "settings": {
            "scheduleSettings": {"matchupPeriods": {"7": [7], "8": [8]}},
            "acquisitionSettings": {"matchupAcquisitionLimit": limit, "matchupLimitPerScoringPeriod": True},
            "rosterSettings": {"lineupSlotCounts": {"13": 3}},
        },
        "teams": [
            {"id": MY_TEAM, "name": "My Team", "abbrev": "ME", "owners": [SWID], "roster": {"entries": mine},
             "transactionCounter": {"matchupAcquisitionTotals": {str(WEEK): used}}},
            {"id": OPP_TEAM, "name": "Their Team", "abbrev": "OPP", "owners": ["{ZZZZ}"], "roster": {"entries": theirs}},
        ],
    }


def score_side(team_id, pts):
    by_stat = {str(i): {"score": 0.0, "result": "TIE"} for i in list(val.RAW_IDS) + [19, 20]}
    by_stat.update({"0": {"score": pts, "result": "WIN"}, "13": {"score": 40.0}, "14": {"score": 90.0},
                    "15": {"score": 20.0}, "16": {"score": 25.0}, "19": {"score": 0.444}, "20": {"score": 0.8}})
    return {"teamId": team_id, "cumulativeScore": {"wins": 1, "losses": 0, "ties": 8, "scoreByStat": by_stat}}


def make_matchups():
    return [
        {"matchupPeriodId": WEEK, "home": score_side(MY_TEAM, 110.0), "away": score_side(OPP_TEAM, 100.0)},
        {"matchupPeriodId": WEEK + 1, "home": {"teamId": OPP_TEAM}, "away": {"teamId": MY_TEAM}},
        {"matchupPeriodId": WEEK + 2, "home": {"teamId": MY_TEAM}},
    ]


def make_ctx(league=None):
    """The ctx dict that Bot.refresh() builds."""
    return {"league": league or make_league(), "my": MY_TEAM, "mp": WEEK, "current": TODAY,
            "periods": THIS_WEEK, "next_periods": NEXT_WEEK, "teams": {MY_TEAM: "My Team", OPP_TEAM: "Their Team"}}


class FakeEspn:
    """Stands in for fantasy_bot.Espn; counts calls so caching can be checked."""

    def __init__(self, league=None, transactions=None):
        self._league = league or make_league()
        self._transactions = transactions or []
        self.calls = {}

    def _count(self, name):
        self.calls[name] = self.calls.get(name, 0) + 1

    def league(self):
        self._count("league")
        return self._league

    def schedule(self):
        self._count("schedule")
        return make_sched()

    def matchups(self, period):
        self._count("matchups")
        return make_matchups()

    def player_pool(self, period, limit=500):
        self._count("player_pool")
        return make_pool()

    def free_agents(self, period, limit=80):
        self._count("free_agents")
        return [e for e in make_pool() if not e["onTeamId"]]

    def transactions(self, periods):
        self._count("transactions")
        return list(self._transactions)

    def players(self, ids):
        return {}

    def game_logs(self, period, limit, top_periods):
        self._count("game_logs")
        return []


class FakeTelegram:
    def __init__(self, chat_id=CHAT_ID, incoming=None, webhook=""):
        self.chat_id, self.offset, self.sent = chat_id, None, []
        self._incoming = incoming or []
        self.webhook, self.secret, self.polled = webhook, "", 0
        self.web = None  # set to (status, detail) to script what web_status() reports

    def send(self, text):
        self.sent.append(text)

    def set_commands(self, commands):
        self.commands = commands

    def updates(self, timeout=25):
        self.polled += 1
        out, self._incoming = self._incoming, []
        return out

    def webhook_url(self):
        return self.webhook

    def web_status(self):
        return self.web or ((HOSTED if self.webhook else POLLED), "")

    def set_webhook(self, url, secret):
        self.webhook, self.secret = url, secret
        return ""
