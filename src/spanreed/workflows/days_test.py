import datetime

import pytest

from spanreed.workflows.blocks import ManualError
from spanreed.workflows.days import (
    LAST_WEEK,
    ONE_DATE,
    SINCE,
    TODAY,
    manual_dates,
)

DAY = datetime.date(2026, 5, 9)


def _iso(days: str, date: str = "") -> list[str]:
    return [day.isoformat() for day in manual_dates(days, date, DAY)]


def test_today_and_the_last_week_end_today() -> None:
    assert _iso(TODAY) == ["2026-05-09"]
    assert _iso(LAST_WEEK) == [f"2026-05-0{day}" for day in range(3, 10)]


def test_one_date_is_that_date_however_long_ago() -> None:
    assert _iso(ONE_DATE, "2026-01-10") == ["2026-01-10"]
    assert _iso(ONE_DATE, " 2026-05-09 ") == ["2026-05-09"]


def test_since_a_date_is_every_date_from_it_to_today() -> None:
    assert _iso(SINCE, "2026-04-29") == [
        "2026-04-29",
        "2026-04-30",
        *[f"2026-05-0{day}" for day in range(1, 10)],
    ]
    assert _iso(SINCE, "2026-05-09") == ["2026-05-09"]


@pytest.mark.parametrize("days", [SINCE, ONE_DATE])
def test_a_date_that_is_not_one_or_has_not_come_is_refused(days: str) -> None:
    with pytest.raises(ManualError, match="is not a date"):
        manual_dates(days, "10/12", DAY)
    with pytest.raises(ManualError, match="is not a date"):
        manual_dates(days, "", DAY)
    with pytest.raises(ManualError, match="has not come yet"):
        manual_dates(days, "2026-05-10", DAY)
