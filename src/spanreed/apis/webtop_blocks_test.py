import asyncio
import datetime
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from spanreed.apis.webtop import Webtop
from spanreed.apis.webtop_blocks import (
    STARTED,
    GetHomework,
    HomeworkInput,
    HomeworkPoll,
    InboxPoll,
    NewHomework,
    NewMessage,
    webtop_blocks,
)
from spanreed.apis.webtop_test_data import HOMEWORK_ANSWER, INBOX_ANSWER, FakeClient
from spanreed.test_utils import mock_user_find_by_id
from spanreed.workflows.blocks import (
    BlockRegistry,
    ManualError,
    NoQuestion,
    StepContext,
    TriggerContext,
    RunInfo,
)
from spanreed.workflows.store import WorkflowQueue
from spanreed.workflows.testing import fake_plugin

TODAY = datetime.date(2026, 12, 27)


class _State:
    """A trigger's state, kept in a dict."""

    def __init__(self, **values: str) -> None:
        self.values = dict(values)

    async def get(self, name: str) -> str | None:
        return self.values.get(name)

    async def set(self, name: str, value: str) -> None:
        self.values[name] = value


def _context(**state: str) -> TriggerContext:
    return TriggerContext(
        user=mock_user_find_by_id(4),
        workflow_id="wf_1",
        state=_State(**state),
        queue=WorkflowQueue("wf_1"),
    )


def _inbox(*messages: dict[str, Any]) -> dict[str, Any]:
    return {"status": True, "data": list(messages)}


@pytest.fixture
def client() -> Iterator[FakeClient]:
    """Stand in for Webtop. A test sets what it answers."""
    fake = FakeClient()
    with (
        patch(
            "spanreed.apis.webtop_blocks.Webtop.for_user",
            new=AsyncMock(
                side_effect=lambda user: Webtop("parent", "secret", client_factory=fake)
            ),
        ),
        patch("spanreed.apis.webtop_blocks.today", new=lambda: TODAY),
    ):
        yield fake


def test_the_webtop_blocks_are_well_formed() -> None:
    registry = BlockRegistry()
    for block in webtop_blocks():
        registry.register(block, fake_plugin())
    assert [block.id for block in registry.all()] == [
        "webtop.new-message",
        "webtop.get-homework",
        "webtop.new-homework",
    ]


# -- a new message ------------------------------------------------------------------


def test_the_first_look_at_the_inbox_runs_for_none_of_its_messages(
    client: FakeClient,
) -> None:
    ctx = _context()
    trigger = NewMessage()

    async def look() -> list[Any]:
        return (await trigger.poll(ctx, InboxPoll(), None)).events

    assert asyncio.run(look()) == []
    state = ctx.state.values  # type: ignore[attr-defined]
    assert state["cursor"] == STARTED
    assert set(json.loads(state["seen"])) == {"m-1", "m-2"}


def test_a_message_that_comes_later_runs_once(client: FakeClient) -> None:
    ctx = _context()
    trigger = NewMessage()
    old = INBOX_ANSWER["data"]["messagesList"]
    new = {
        "messageId": "m-3",
        "subject": "תזכורת",
        "senderName": "מחנכת א׳3",
        "sendingDate": "2026-12-27T19:00:00",
    }

    async def look_twice() -> list[str]:
        await trigger.poll(ctx, InboxPoll(), None)
        client.inbox = _inbox(new, *old)
        found = await trigger.poll(ctx, InboxPoll(), STARTED)
        seen = await trigger._seen(ctx)
        return [e.subject for e in found.events if trigger._is_new(e, seen)]

    assert asyncio.run(look_twice()) == ["תזכורת"]


def test_the_trigger_runs_only_for_messages_that_come_after_it_starts(
    client: FakeClient,
) -> None:
    ctx = _context()
    new = {"messageId": "m-3", "subject": "תזכורת", "sendingDate": "2026-12-27"}

    async def sleep(_: float) -> None:
        # Between the first poll and the second, a message comes.
        client.inbox = _inbox(new, *INBOX_ANSWER["data"]["messagesList"])

    async def first_run() -> str:
        events = NewMessage().events(ctx, InboxPoll())
        with patch("spanreed.workflows.blocks._sleep", new=sleep):
            event = await events.__anext__()
        await events.aclose()
        return event.subject

    assert asyncio.run(first_run()) == "תזכורת"


def test_the_messages_of_a_poll_come_oldest_first(client: FakeClient) -> None:
    async def look() -> list[str]:
        found = await NewMessage().poll(_context(), InboxPoll(), STARTED)
        return [e.id for e in found.events]

    assert asyncio.run(look()) == ["m-1", "m-2"]


def test_messages_whose_day_cant_be_read_are_taken_as_newest_first(
    client: FakeClient,
) -> None:
    client.inbox = _inbox(
        {"messageId": "b", "subject": "b"}, {"messageId": "a", "subject": "a"}
    )

    async def look() -> list[str]:
        found = await NewMessage().poll(_context(), InboxPoll(), STARTED)
        return [e.id for e in found.events]

    assert asyncio.run(look()) == ["a", "b"]


def test_a_message_gives_what_webtop_said_of_it(client: FakeClient) -> None:
    async def look() -> Any:
        found = await NewMessage().poll(_context(), InboxPoll(), STARTED)
        return found.events[-1]

    event = asyncio.run(look())
    assert (event.id, event.subject, event.sender) == ("m-2", "טיול שנתי", "מחנכת א׳3")
    assert (event.date, event.day, event.read) == (
        "2026-12-27T08:15:00",
        "2026-12-27",
        False,
    )
    assert event.preview == "שלום הורים,\nמחר יוצאים לטיול."
    assert json.loads(event.raw)["isRead"] is False


def test_checking_by_hand_runs_for_what_is_new(client: FakeClient) -> None:
    ctx = _context(cursor=STARTED, seen=json.dumps({"m-1": ""}))

    async def check() -> list[str]:
        found = await NewMessage().manual_events(ctx, InboxPoll(), NoQuestion())
        return [e.id for e in found]

    assert asyncio.run(check()) == ["m-2"]


def test_checking_by_hand_with_nothing_new_says_so(client: FakeClient) -> None:
    ctx = _context(cursor=STARTED, seen=json.dumps({"m-1": "", "m-2": ""}))

    with pytest.raises(ManualError, match="No new Webtop message"):
        asyncio.run(NewMessage().manual_events(ctx, InboxPoll(), NoQuestion()))


def test_the_inbox_is_looked_at_every_15_minutes_unless_said_otherwise() -> None:
    assert InboxPoll().interval == datetime.timedelta(minutes=15)


# -- homework -------------------------------------------------------------------------


def _step() -> StepContext:
    return StepContext(
        user=mock_user_find_by_id(4),
        workflow_id="wf_1",
        run=RunInfo(id="run_1", manual=False),
    )


def test_the_homework_of_a_named_child_is_given_with_a_line_each(
    client: FakeClient,
) -> None:
    output = asyncio.run(GetHomework().run(_step(), HomeworkInput(student="שגב")))

    assert client.switched_to == ["enc-segev"]
    assert (output.student, output.count) == ("שגב רחום", 3)
    assert output.summary == (
        "חשבון: עמוד 12 תרגילים 1-4 (2026-12-28)\n"
        "עברית: לקרוא את הסיפור (2026-12-29)\n"
        "אנגלית: שיר"
    )
    assert output.items[0].teacher == "רונית"


def test_the_homework_of_tomorrow_keeps_what_has_no_readable_day(
    client: FakeClient,
) -> None:
    output = asyncio.run(
        GetHomework().run(_step(), HomeworkInput(student="שגב", day="tomorrow"))
    )

    assert [item.subject for item in output.items] == ["חשבון", "אנגלית"]


def test_no_homework_gives_an_empty_summary(client: FakeClient) -> None:
    client.homework_answer = {"status": True, "data": []}

    output = asyncio.run(GetHomework().run(_step(), HomeworkInput(student="דפנה")))

    assert (output.count, output.summary, output.items) == (0, "", [])


def test_homework_with_no_child_named_asks_which_one(client: FakeClient) -> None:
    with pytest.raises(ValueError, match="Say which child"):
        asyncio.run(GetHomework().run(_step(), HomeworkInput()))
    assert client.closed


# -- new homework ---------------------------------------------------------------------


def _homework(*items: dict[str, Any]) -> dict[str, Any]:
    return {"status": True, "data": list(items)}


GIVEN = {
    "homeworkId": 77,
    "subjectName": "מדעים",
    "homeWork": "להביא עלה",
    "homeworkDate": "2026-12-30T00:00:00",
}


def test_the_first_look_at_the_homework_runs_for_none_of_it(
    client: FakeClient,
) -> None:
    ctx = _context()

    async def look() -> list[Any]:
        found = await NewHomework().poll(ctx, HomeworkPoll(student="שגב"), None)
        return found.events

    assert asyncio.run(look()) == []
    state = ctx.state.values  # type: ignore[attr-defined]
    assert state["cursor"] == STARTED
    # Homework with no id goes by what it is.
    assert set(json.loads(state["seen"])) == {
        "חשבון|2026-12-28T00:00:00|עמוד 12 תרגילים 1-4",
        "עברית|29/12/2026|לקרוא את הסיפור",
        "אנגלית|soon|שיר",
    }


def test_homework_that_is_given_later_runs_once_for_the_child(
    client: FakeClient,
) -> None:
    ctx = _context()

    async def sleep(_: float) -> None:
        # Between the first poll and the second, homework is given.
        client.homework_answer = _homework(GIVEN, *HOMEWORK_ANSWER["data"])

    async def first_run() -> Any:
        events = NewHomework().events(ctx, HomeworkPoll(student="שגב"))
        with patch("spanreed.workflows.blocks._sleep", new=sleep):
            event = await events.__anext__()
        await events.aclose()
        return event

    event = asyncio.run(first_run())
    assert (event.student, event.subject, event.text) == (
        "שגב רחום",
        "מדעים",
        "להביא עלה",
    )
    assert (event.id, event.day, event.line) == (
        "77",
        "2026-12-30",
        "מדעים: להביא עלה (2026-12-30)",
    )
    assert client.switched_to[-1] == "enc-segev"


def test_the_homework_of_a_poll_comes_by_day(client: FakeClient) -> None:
    client.homework_answer = _homework(GIVEN, *HOMEWORK_ANSWER["data"])

    async def look() -> list[str]:
        found = await NewHomework().poll(
            _context(), HomeworkPoll(student="שגב"), STARTED
        )
        return [e.subject for e in found.events]

    # The one whose day can't be read comes last.
    assert asyncio.run(look()) == ["חשבון", "עברית", "מדעים", "אנגלית"]


def test_checking_homework_by_hand_runs_for_what_is_new(client: FakeClient) -> None:
    client.homework_answer = _homework(GIVEN)
    ctx = _context(cursor=STARTED, seen=json.dumps({}))

    async def check() -> list[str]:
        params = HomeworkPoll(student="שגב")
        found = await NewHomework().manual_events(ctx, params, NoQuestion())
        return [e.id for e in found]

    assert asyncio.run(check()) == ["77"]

    with pytest.raises(ManualError, match="No new homework"):
        asyncio.run(
            NewHomework().manual_events(
                _context(cursor=STARTED, seen=json.dumps({"77": ""})),
                HomeworkPoll(student="שגב"),
                NoQuestion(),
            )
        )


def test_the_homework_is_looked_at_every_15_minutes_unless_said_otherwise() -> None:
    assert HomeworkPoll().interval == datetime.timedelta(minutes=15)
