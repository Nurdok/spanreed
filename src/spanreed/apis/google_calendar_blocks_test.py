import asyncio
import dataclasses
import datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from spanreed.apis.google_calendar import CalendarEvent
from spanreed.apis.google_calendar_blocks import (
    CreateEvent,
    CreateEventInput,
    FindEvents,
    FindEventsInput,
    google_calendar_blocks,
)
from spanreed.test_utils import mock_user_find_by_id
from spanreed.workflows.asking import option_text
from spanreed.workflows.blocks import BlockRegistry, RunInfo, StepContext
from spanreed.workflows.testing import fake_plugin

UTC = datetime.timezone.utc
DINNER = CalendarEvent(
    id="abc",
    title="Dinner at Dana's",
    start="2026-12-18 20:00",
    end="2026-12-18 21:00",
    all_day=False,
    location="",
    description="",
    link="https://calendar.google.com/event?eid=abc",
)


def _ctx() -> StepContext:
    return StepContext(
        user=mock_user_find_by_id(4),
        workflow_id="wf_1",
        run=RunInfo(id="run_1", manual=True),
    )


def _create(made: bool = True, **inputs: Any) -> tuple[Any, AsyncMock]:
    """Run "Create event", and return its outputs and what the calendar got."""
    create = AsyncMock(return_value=(DINNER, made))
    with patch(
        "spanreed.apis.google_calendar_blocks.GoogleCalendar.create_event", new=create
    ):
        output = asyncio.run(CreateEvent().run(_ctx(), CreateEventInput(**inputs)))
    return output, create


def _find(**inputs: Any) -> tuple[Any, AsyncMock]:
    """Run "Find events", and return its outputs and what the calendar got."""
    find = AsyncMock(return_value=[DINNER])
    with patch(
        "spanreed.apis.google_calendar_blocks.GoogleCalendar.find_events", new=find
    ):
        output = asyncio.run(FindEvents().run(_ctx(), FindEventsInput(**inputs)))
    return output, find


def test_the_blocks_are_well_formed() -> None:
    registry = BlockRegistry()
    for block in google_calendar_blocks():
        registry.register(block, fake_plugin())
    assert [block.id for block in registry.all()] == [
        "google-calendar.create-event",
        "google-calendar.find-events",
    ]


def test_an_event_takes_an_hour_in_the_users_timezone_unless_told_otherwise() -> None:
    output, create = _create(title=" Dinner  at Dana's ", start="2026-12-18 20:00")

    create.assert_awaited_once_with(
        title="Dinner at Dana's",
        start=datetime.datetime(2026, 12, 18, 20, 0, tzinfo=UTC),
        end=datetime.datetime(2026, 12, 18, 21, 0, tzinfo=UTC),
        location="",
        description="",
        calendar="primary",
        guests=[],
    )
    assert output.guests == []
    assert (output.created, output.id, output.title) == (
        True,
        "abc",
        "Dinner at Dana's",
    )
    assert (output.start, output.end, output.all_day) == (
        "2026-12-18 20:00",
        "2026-12-18 21:00",
        False,
    )
    assert output.link == "https://calendar.google.com/event?eid=abc"
    assert output.label == "Dinner at Dana's (2026-12-18 20:00)"


def test_an_event_with_an_end_a_place_and_notes_in_another_calendar() -> None:
    _, create = _create(
        title="Dinner",
        start="2026-12-18T20:00+02:00",
        end="2026-12-18 23:30",
        location=" Ramat Gan ",
        description="Bring wine",
        calendar="family@group.calendar.google.com",
    )

    sent = create.await_args_list[0].kwargs
    # A time that says its own offset keeps it.
    assert sent["start"].isoformat() == "2026-12-18T20:00:00+02:00"
    assert sent["end"] == datetime.datetime(2026, 12, 18, 23, 30, tzinfo=UTC)
    assert (sent["location"], sent["description"]) == ("Ramat Gan", "Bring wine")
    assert sent["calendar"] == "family@group.calendar.google.com"


def test_a_day_is_an_event_of_the_whole_day() -> None:
    _, one_day = _create(title="Birthday", start="2026-12-18")
    _, three_days = _create(title="Trip", start="2026-12-18", end="2026-12-20")

    assert (
        one_day.await_args_list[0].kwargs["start"],
        one_day.await_args_list[0].kwargs["end"],
    ) == (
        datetime.date(2026, 12, 18),
        datetime.date(2026, 12, 18),
    )
    assert three_days.await_args_list[0].kwargs["end"] == datetime.date(2026, 12, 20)


def test_the_guests_are_a_list_or_a_text_and_each_is_invited_once() -> None:
    _, listed = _create(
        title="Dinner",
        start="2026-12-18 20:00",
        guests=[" dana@example.com ", "noam@example.org", "Dana@Example.com", ""],
    )
    _, written = _create(
        title="Dinner",
        start="2026-12-18 20:00",
        guests="dana@example.com, noam@example.org;\nmaya+cal@example.co.il",
    )
    _, none = _create(title="Dinner", start="2026-12-18 20:00", guests=" ")

    assert listed.await_args_list[0].kwargs["guests"] == [
        "dana@example.com",
        "noam@example.org",
    ]
    assert written.await_args_list[0].kwargs["guests"] == [
        "dana@example.com",
        "noam@example.org",
        "maya+cal@example.co.il",
    ]
    assert none.await_args_list[0].kwargs["guests"] == []


def test_the_guests_that_the_event_has_come_back() -> None:
    invited = dataclasses.replace(DINNER, guests=["dana@example.com"])
    create = AsyncMock(return_value=(invited, True))
    inputs = CreateEventInput(
        title="Dinner", start="2026-12-18 20:00", guests=["dana@example.com"]
    )

    with patch(
        "spanreed.apis.google_calendar_blocks.GoogleCalendar.create_event", new=create
    ):
        output = asyncio.run(CreateEvent().run(_ctx(), inputs))

    assert output.guests == ["dana@example.com"]


@pytest.mark.parametrize(
    "guests, said",
    [
        (["dana@example.com", "Noam"], "The guest “Noam” is not an email address."),
        ("dana@example, a b@example.com", "“dana@example”, “a b@example.com” are not"),
        (["Dana <dana@example.com>"], "is not an email address"),
        ([3], "The guest “3” is not an email address"),
        ({"dana@example.com": True}, "The guests are a list of email addresses"),
    ],
)
def test_a_guest_that_is_no_email_address_adds_no_event(guests: Any, said: str) -> None:
    create = AsyncMock()
    inputs = CreateEventInput(title="Dinner", start="2026-12-18 20:00", guests=guests)

    with patch(
        "spanreed.apis.google_calendar_blocks.GoogleCalendar.create_event", new=create
    ), pytest.raises(ValueError, match=said):
        asyncio.run(CreateEvent().run(_ctx(), inputs))

    create.assert_not_awaited()


def test_an_event_that_was_there_says_that_it_was_not_added() -> None:
    output, _ = _create(made=False, title="Dinner", start="2026-12-18 20:00")

    assert output.created is False


@pytest.mark.parametrize(
    "inputs, said",
    [
        ({"title": "  ", "start": "2026-12-18"}, "needs a title"),
        ({"title": "Dinner", "start": "Friday at 8"}, "“Friday at 8” is not a day"),
        ({"title": "Dinner", "start": "2026-12-18", "end": "soon"}, "is not a day"),
        (
            {"title": "Dinner", "start": "2026-12-18 20:00", "end": "2026-12-19"},
            "both days, or both times",
        ),
        (
            {"title": "Dinner", "start": "2026-12-18", "end": "2026-12-18 20:00"},
            "both days, or both times",
        ),
        (
            {"title": "Dinner", "start": "2026-12-18 20:00", "end": "2026-12-18 19:00"},
            "ends before it starts",
        ),
        (
            {"title": "Trip", "start": "2026-12-18", "end": "2026-12-17"},
            "ends before it starts",
        ),
    ],
)
def test_an_event_that_makes_no_sense_is_not_added(
    inputs: dict[str, str], said: str
) -> None:
    create = AsyncMock()
    with patch(
        "spanreed.apis.google_calendar_blocks.GoogleCalendar.create_event", new=create
    ):
        with pytest.raises(ValueError, match=said):
            asyncio.run(CreateEvent().run(_ctx(), CreateEventInput(**inputs)))

    create.assert_not_awaited()


def test_the_events_of_a_day_are_those_from_midnight_to_midnight() -> None:
    output, find = _find(start="2026-12-18")

    find.assert_awaited_once_with(
        start=datetime.datetime(2026, 12, 18, tzinfo=UTC),
        end=datetime.datetime(2026, 12, 19, tzinfo=UTC),
        query="",
        calendar="primary",
    )
    assert (output.events, output.count) == ([DINNER], 1)
    # An event can be an option of "Ask me to choose" as it is.
    assert option_text(output.events[0]) == "Dinner at Dana's (2026-12-18 20:00)"


def test_the_events_of_a_stretch_of_days_or_of_hours() -> None:
    _, days = _find(start="2026-12-18", end="2026-12-20", query=" dinner ")
    _, hours = _find(start="2026-12-18 19:00", end="2026-12-18 22:00")
    _, rest = _find(start="2026-12-18 19:00")

    assert days.await_args_list[0].kwargs["end"] == datetime.datetime(
        2026, 12, 21, tzinfo=UTC
    )
    assert days.await_args_list[0].kwargs["query"] == "dinner"
    assert hours.await_args_list[0].kwargs["start"].hour == 19
    assert hours.await_args_list[0].kwargs["end"].hour == 22
    # Without an end: the rest of the day.
    assert rest.await_args_list[0].kwargs["end"] == datetime.datetime(
        2026, 12, 19, tzinfo=UTC
    )


def test_a_stretch_of_time_that_ends_before_it_starts_finds_nothing() -> None:
    with pytest.raises(ValueError, match="ends before it starts"):
        _find(start="2026-12-18 19:00", end="2026-12-18 19:00")
