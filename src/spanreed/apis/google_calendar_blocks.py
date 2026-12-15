"""The Google Calendar blocks for workflows.

The plugin holds the Google login. The blocks here add an event to a
calendar and find the events of a stretch of time.
"""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass, field
from typing import Any

from spanreed.apis.google_calendar import CalendarEvent, GoogleCalendar
from spanreed.config_form import HELP_KEY, described
from spanreed.workflows.blocks import Action, Block, StepContext
from spanreed.workflows.when import when as _when

_CALENDAR_HELP = (
    "“primary” is your main calendar. Another one goes by its calendar ID, "
    "from its settings in Google Calendar"
)
_HOUR = datetime.timedelta(hours=1)
_DAY = datetime.timedelta(days=1)
# What an email address looks like: something, an @, and a name with a dot.
_EMAIL_RE = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;.]+$")


def _guests(written: Any) -> list[str]:
    """Return the email addresses of the guests, each once.

    ``written`` is a list of addresses, or a text with commas between
    them. Raise ``ValueError`` that names what is not an email address.
    """
    if written is None:
        return []
    if isinstance(written, str):
        written = re.split(r"[,;\n]", written)
    if not isinstance(written, (list, tuple)):
        raise ValueError(
            "The guests are a list of email addresses, or a text with commas "
            "between them."
        )
    found: dict[str, str] = {}
    wrong = []
    for entry in written:
        address = entry.strip() if isinstance(entry, str) else entry
        if address == "":
            continue
        if not isinstance(address, str) or not _EMAIL_RE.match(address):
            wrong.append(f"“{address}”")
        else:
            found.setdefault(address.casefold(), address)
    if wrong:
        is_not = (
            "is not an email address" if len(wrong) == 1 else "are not email addresses"
        )
        raise ValueError(f"The guest {', '.join(wrong)} {is_not}. No event was added.")
    return list(found.values())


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
    guests: list[str] | str = field(
        default_factory=list,
        metadata={
            HELP_KEY: "The email addresses of the people to invite: a list, "
            "or a text with commas between them. Google sends each an "
            "invitation. Empty: no guests"
        },
    )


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
    guests: list[str] = described(
        "The email addresses of the guests that the event has. Empty if it " "has none",
    )


class CreateEvent(Action[CreateEventInput, CreateEventOutput]):
    """Add an event to Google Calendar, and invite guests to it if wanted.

    The event with this title at this time is added once: a step that runs
    again, or a second workflow that finds the same event, adds nothing.
    The guests are not part of that: an event that is there already keeps
    the guests it has, and nobody is invited again or added to it.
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
        guests = _guests(inputs.guests)

        event, created = await GoogleCalendar(ctx.user).create_event(
            title=" ".join(inputs.title.split()),
            start=start,
            end=end,
            location=inputs.location.strip(),
            description=inputs.description.strip(),
            calendar=inputs.calendar.strip() or "primary",
            guests=guests,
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
            guests=list(event.guests),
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
