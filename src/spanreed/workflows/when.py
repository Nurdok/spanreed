"""How a block reads a day or a time that is written in an input."""

import datetime


def when(text: str, tz: datetime.tzinfo) -> datetime.datetime | datetime.date:
    """Return a day or a moment as it is written in an input.

    ``2026-12-18`` is a day. ``2026-12-18 20:00`` is a moment, in ``tz``
    unless it says its own offset. Raise ``ValueError`` for anything else.
    """
    written = text.strip()
    try:
        if len(written) == 10:
            return datetime.date.fromisoformat(written)
        moment = datetime.datetime.fromisoformat(written)
    except ValueError:
        raise ValueError(
            f"“{text}” is not a day (2026-12-18) or a time on a day "
            "(2026-12-18 20:00)."
        ) from None
    return moment if moment.tzinfo else moment.replace(tzinfo=tz)
