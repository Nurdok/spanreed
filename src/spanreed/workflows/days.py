"""Which days a run by hand of a per-day trigger covers.

A trigger that fires once for each date, such as one for a day's health
data, asks this before a run by hand. Besides today and the last week, the
user can replay one past date, or every date from one up to today.
"""

from __future__ import annotations

import datetime
from dataclasses import field
from typing import Any

from spanreed.workflows.blocks import ManualError

TODAY = "Today"
LAST_WEEK = "The last week"
SINCE = "Since a date"
ONE_DATE = "One date"


def date_question(asked_for: str = "days") -> Any:
    """Return the field of a ``Manual`` that asks for the date.

    It is asked when the answer to ``asked_for`` is ``SINCE`` or
    ``ONE_DATE``, and is empty otherwise.
    """
    return field(
        default="",
        metadata={
            "prompt": "Which date? Write it as 2026-05-09",
            "ask_if": {asked_for: [SINCE, ONE_DATE]},
        },
    )


def manual_dates(days: str, date: str, today: datetime.date) -> list[datetime.date]:
    """Return the dates that a run by hand covers, oldest first.

    ``days`` is one of ``TODAY``, ``LAST_WEEK``, ``SINCE`` and ``ONE_DATE``.
    ``date`` is the date that the last two need, as ``YYYY-MM-DD``.
    ``today`` is the date where the user is.

    Raise ``ManualError`` if the date is not one, or is after today.
    """
    if days == TODAY:
        return [today]
    if days == LAST_WEEK:
        return [today - datetime.timedelta(days=i) for i in reversed(range(7))]
    if days not in (SINCE, ONE_DATE):
        raise ValueError(f"Unknown range of days: {days}")
    try:
        start = datetime.date.fromisoformat(date.strip())
    except ValueError:
        raise ManualError(f"“{date}” is not a date. Write it as 2026-05-09.") from None
    if start > today:
        raise ManualError(f"{start.isoformat()} has not come yet.")
    if days == ONE_DATE:
        return [start]
    count = (today - start).days + 1
    return [start + datetime.timedelta(days=i) for i in range(count)]
