from datetime import date

import periods
from conftest import make_sched, tip

START = date(2026, 10, 20)  # a Tuesday
WEEKS = {7: [7], 8: [8], 21: [21, 22]}


def test_game_date_uses_us_eastern_calendar_day():
    # 01:00 UTC on 21 Oct is still the evening of 20 Oct in the US.
    assert periods.game_date(tip(1)) == START


def test_season_start_is_derived_from_any_scheduled_game():
    assert periods.season_start(make_sched()) == START


def test_season_start_is_none_without_games():
    assert periods.season_start({1: {"games": {}}, 2: {"games": {5: [None]}}}) is None


def test_week_of_changes_on_monday():
    assert periods.week_of(1, START) == 1    # Tue 20 Oct
    assert periods.week_of(6, START) == 1    # Sun 25 Oct
    assert periods.week_of(7, START) == 2    # Mon 26 Oct
    assert periods.week_of(41, START) == 6   # Sun 29 Nov
    assert periods.week_of(42, START) == 7   # Mon 30 Nov
    assert periods.week_of(44, START) == 7   # Wed 2 Dec


def test_matchup_periods_cover_monday_to_sunday():
    assert periods.matchup_periods(7, WEEKS, START, 160) == list(range(42, 49))
    assert periods.matchup_periods(8, WEEKS, START, 160) == list(range(49, 56))


def test_first_week_is_short_when_season_starts_midweek():
    assert periods.matchup_periods(1, {1: [1]}, START, 160) == [1, 2, 3, 4, 5, 6]


def test_two_week_matchup_spans_fourteen_days():
    days = periods.matchup_periods(21, WEEKS, START, 200)
    assert len(days) == 14 and days[0] == 140 and days[-1] == 153


def test_matchup_periods_stop_at_final_period():
    assert periods.matchup_periods(8, WEEKS, START, 51) == [49, 50, 51]


def test_matchup_of_finds_week_and_handles_unknown():
    assert periods.matchup_of(44, WEEKS, START) == 7
    assert periods.matchup_of(150, WEEKS, START) == 21
    assert periods.matchup_of(100, WEEKS, START) is None
