import datetime
from zoneinfo import ZoneInfo

import pytest

from spanreed.workflows.when import when

TZ = ZoneInfo("Asia/Jerusalem")


def test_ten_characters_are_a_day() -> None:
    assert when(" 2026-12-18 ", TZ) == datetime.date(2026, 12, 18)


def test_a_time_on_a_day_is_a_moment_in_the_timezone() -> None:
    assert when("2026-12-18 20:00", TZ) == datetime.datetime(
        2026, 12, 18, 20, 0, tzinfo=TZ
    )


def test_a_moment_that_says_its_offset_keeps_it() -> None:
    moment = when("2026-12-18T20:00+00:00", TZ)

    assert isinstance(moment, datetime.datetime)
    assert moment.utcoffset() == datetime.timedelta(0)


@pytest.mark.parametrize("text", ["", "Friday", "2026-13-40", "18/12/2026 20:00"])
def test_anything_else_is_refused_with_what_was_written(text: str) -> None:
    with pytest.raises(ValueError, match="is not a day"):
        when(text, TZ)
