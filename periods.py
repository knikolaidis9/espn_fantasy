"""Map ESPN matchup weeks to daily scoring periods.

ESPN basketball numbers every day of the season (scoring period 1, 2, 3 ...), while
settings.scheduleSettings.matchupPeriods maps a matchup to fantasy WEEK numbers
(for example {"7": [7], "21": [21, 22]}). Weeks run Monday to Sunday.
"""
from datetime import datetime, timedelta, timezone

# NBA games tip off between about 12:00 and 22:30 US Eastern. Shifting UTC back six hours
# puts every tip-off on its Eastern calendar day in both winter and summer time.
EASTERN_SHIFT_HOURS = 6
DAYS_PER_WEEK = 7


def game_date(ms):
    """Epoch milliseconds of a tip-off -> US Eastern calendar date."""
    return (datetime.fromtimestamp(ms / 1000, tz=timezone.utc) - timedelta(hours=EASTERN_SHIFT_HOURS)).date()


def season_start(sched):
    """Date of scoring period 1, derived from any scheduled game.

    sched: {pro_team_id: {"games": {scoring_period: [epoch_ms, ...]}}}. Returns None if empty.
    """
    for team in sched.values():
        for period, dates in team.get("games", {}).items():
            for ms in dates:
                if ms:
                    return game_date(ms) - timedelta(days=int(period) - 1)
    return None


def week_of(period, start):
    """1-based fantasy week of a scoring period, given the date of scoring period 1."""
    return (period - 1 + start.weekday()) // DAYS_PER_WEEK + 1


def matchup_periods(matchup, matchup_weeks, start, final_period):
    """All scoring periods (days) that belong to a matchup."""
    weeks = set(matchup_weeks.get(matchup) or [matchup])
    return [p for p in range(1, final_period + 1) if week_of(p, start) in weeks]


def matchup_of(period, matchup_weeks, start):
    """Matchup that contains a scoring period, or None."""
    week = week_of(period, start)
    return next((m for m, weeks in sorted(matchup_weeks.items()) if week in weeks), None)
