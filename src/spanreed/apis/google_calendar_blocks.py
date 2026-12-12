"""The Google Calendar blocks for workflows.

The plugin holds the Google login. The blocks here add an event to a
calendar and find the events of a stretch of time.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field

from spanreed.apis.google_calendar import CalendarEvent, GoogleCalendar
from spanreed.config_form import HELP_KEY, described
from spanreed.workflows.blocks import Action, Block, StepContext

_CALENDAR_HELP = (
    "“primary” is your main calendar. Another one goes by its calendar ID, "
    "from its settings in Google Calendar"
)
_HOUR = datetime.timedelta(hours=1)
_DAY = datetime.timedelta(days=1)


def _when(text: str, tz: datetime.tzinfo) -> datetime.datetime | datetime.date:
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


def _span(
    start_text: str, end_text: str, tz: datetime.tzinfo
) -> tuple[datetime.datetime, datetime.datetime] | tuple[datetime.date, datetime.date]:
    """Return the start and the end of an event: two moments, or two days.

    Without an end, the event takes an hour, or the one day. Raise
    ``ValueError`` if the two are not of a kind, or the end comes first.
    """
    start = _when(start_text, tz)
    end = _when(end_text, tz) if end_text.strip() else None
    if isinstance(start, datetime.datetime):
        end = start + _HOUR if end is None else end
        if isinstance(end, datetime.datetime) and end >= start:
            return start, end
    else:
        end = start if end is None else end
        if not isinstance(end, datetime.datetime) and end >= start:
            return start, end
    if isinstance(end, datetime.datetime) != isinstance(start, datetime.datetime):
        raise ValueError("The start and the end are both days, or both times on a day.")
    raise ValueError("The event ends before it starts.")


# -- adding an event -------------------------------------------------------------


@dataclass
class CreateEventInput:
    """What the event is, and when."""

    title: str
    start: str = field(
        metadata={
            HELP_KEY: "A time on a day (2026-12-18 20:00), in the timezone of "
            "your profile, or a day (2026-12-18) for an event that takes "
            "the whole day"
        }
    )
    end: str = field(
        default="",
        metadata={
            HELP_KEY: "As the start: a time, or the last day. Empty: an hour "
            "after the start, or the one day"
        },
    )
    location: str = ""
    description: str = field(default="", metadata={HELP_KEY: "The notes of the event"})
    calendar: str = field(default="primary", metadata={HELP_KEY: _CALENDAR_HELP})


@dataclass
class CreateEventOutput:
    """The event that is in the calendar now."""

    created: bool = described(
        "Whether the event was added now. Not if this title at this time "
        "was added before",
    )
    id: str = described("The id that Google Calendar gives the event")
    title: str = described("The title of the event")
    start: str = described("When it starts: 2026-12-18 20:00, or 2026-12-18")
    end: str = described("When it ends: 2026-12-18 21:00, or its last day")
    all_day: bool = described("Whether the event takes whole days")
    link: str = described("The address of the event in Google Calendar")
    label: str = described(
        "The event in a line, to send: Dinner at Dana's (2026-12-18 20:00)",
    )


class CreateEvent(Action[CreateEventInput, CreateEventOutput]):
    """Add an event to Google Calendar.

    The event with this title at this time is added once: a step that runs
    again, or a second workflow that finds the same event, adds nothing.
    """

    id = "google-calendar.create-event"
    title = "Create event"

    async def run(
        self, ctx: StepContext, inputs: CreateEventInput
    ) -> CreateEventOutput:
        """Add the event, and return it as the calendar has it."""
        if not inputs.title.strip():
            raise ValueError("An event needs a title.")
        start, end = _span(inputs.start, inputs.end, ctx.user.tzinfo)

        event, created = await GoogleCalendar(ctx.user).create_event(
            title=" ".join(inputs.title.split()),
            start=start,
            end=end,
            location=inputs.location.strip(),
            description=inputs.description.strip(),
            calendar=inputs.calendar.strip() or "primary",
        )
        return CreateEventOutput(
            created=created,
            id=event.id,
            title=event.title,
            start=event.start,
            end=event.end,
            all_day=event.all_day,
            link=event.link,
            label=event.label,
        )


# -- finding events --------------------------------------------------------------


@dataclass
class FindEventsInput:
    """Which stretch of time, and which events in it."""

    start: str = field(
        metadata={
            HELP_KEY: "A day (2026-12-18), or a time on a day (2026-12-18 "
            "20:00), in the timezone of your profile"
        }
    )
    end: str = field(
        default="",
        metadata={
            HELP_KEY: "As the start: a time, or the last day. Empty: the end "
            "of the day of the start"
        },
    )
    query: str = field(
        default="",
        metadata={
            HELP_KEY: "Words that the title, the place or the notes of the "
            "event hold. Empty: every event"
        },
    )
    calendar: str = field(default="primary", metadata={HELP_KEY: _CALENDAR_HELP})


@dataclass
class FindEventsOutput:
    """The events that were found."""

    events: list[CalendarEvent] = described(
        "The events that were found, the earliest first. Each has a “label” "
        "to show it by",
    )
    count: int = described("How many events were found")


def _midnight(day: datetime.date, tz: datetime.tzinfo) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(), tzinfo=tz)


class FindEvents(Action[FindEventsInput, FindEventsOutput]):
    """Find the events of a day, or of a longer stretch of time."""

    id = "google-calendar.find-events"
    title = "Find events"

    async def run(self, ctx: StepContext, inputs: FindEventsInput) -> FindEventsOutput:
        """Return the events between the start and the end."""
        tz = ctx.user.tzinfo
        start = _when(inputs.start, tz)
        end = _when(inputs.end, tz) if inputs.end.strip() else None
        if not isinstance(start, datetime.datetime):
            first = _midnight(start, tz)
        else:
            first = start
        if end is None:
            # To the end of the day that the start is on.
            last = _midnight(first.astimezone(tz).date(), tz) + _DAY
        elif not isinstance(end, datetime.datetime):
            last = _midnight(end, tz) + _DAY
        else:
            last = end
        if last <= first:
            raise ValueError("The stretch of time ends before it starts.")

        events = await GoogleCalendar(ctx.user).find_events(
            start=first,
            end=last,
            query=inputs.query.strip(),
            calendar=inputs.calendar.strip() or "primary",
        )
        return FindEventsOutput(events=events, count=len(events))


def google_calendar_blocks() -> list[Block]:
    """Return the blocks that the Google Calendar plugin publishes."""
    return [CreateEvent(), FindEvents()]
