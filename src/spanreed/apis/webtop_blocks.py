"""The Webtop blocks for workflows.

A trigger runs a workflow for each new message in the parent's Webtop
inbox, another for each piece of homework that a child is given, and an
action gets a child's homework. Messages and homework each
keep, as ``raw``, everything Webtop gave for them, since what it gives is
not documented.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar

import dateutil.tz

from spanreed.apis.webtop import Homework, Message, Webtop, pick_student
from spanreed.config_form import HELP_KEY, described
from spanreed.workflows.blocks import (
    Action,
    Block,
    ManualError,
    NoQuestion,
    Poll,
    PollTrigger,
    Repeat,
    StepContext,
    TriggerContext,
)

EventT = TypeVar("EventT")

# The cursor of a trigger that has looked at Webtop once. The first
# look only takes note of what is there already.
STARTED = "started"

_STUDENT_HELP = (
    "The child's name, or part of it, as Webtop lists it: Segev. Leave it "
    "empty if the login has one child"
)
_RAW_HELP = (
    "Everything Webtop gave for it, as JSON. Webtop's answers are not "
    "documented, so what the other outputs miss may be here"
)


def today() -> datetime.date:
    """Return the date that it is in Israel now."""
    return datetime.datetime.now(dateutil.tz.gettz("Asia/Jerusalem")).date()


# -- a new message ------------------------------------------------------------------


@dataclass
class InboxPoll(Repeat):
    """How often to look at the inbox."""

    every: int = 15
    unit: Literal["minutes", "hours", "days"] = "minutes"


@dataclass
class MessageEvent:
    """A message in the Webtop inbox."""

    id: str = described("The id that Webtop gives the message")
    subject: str = described("The subject of the message")
    sender: str = described("Who sent it: the teacher or the school")
    date: str = described("When it was sent, as Webtop gives it")
    day: str | None = described(
        "The day it was sent, as 2026-12-27. Nothing if Webtop's date can't be read",
    )
    preview: str = described(
        "The start of the message, as the inbox shows it. Empty if Webtop gives none",
    )
    read: bool | None = described(
        "Whether the message was read in Webtop. Nothing if Webtop does not say",
    )
    raw: str = described(_RAW_HELP)


def message_event(message: Message) -> MessageEvent:
    """Return a message as the event of the trigger."""
    return MessageEvent(
        id=message.id,
        subject=message.subject,
        sender=message.sender,
        date=message.date,
        day=message.day,
        preview=message.preview,
        read=message.read,
        raw=message.raw,
    )


class NewMessage(PollTrigger[InboxPoll, MessageEvent]):
    """Run for each new message in the parent's Webtop inbox.

    The first look at the inbox takes note of the messages that are there,
    and runs for none of them. After that, each message that comes runs
    the workflow once.
    """

    id = "webtop.new-message"
    title = "New Webtop message"
    Manual = NoQuestion

    async def poll(
        self, ctx: TriggerContext, params: InboxPoll, cursor: str | None
    ) -> Poll[MessageEvent]:
        """Return the messages of the first page of the inbox, oldest first."""
        webtop = await Webtop.for_user(ctx.user)
        async with webtop:
            messages = await webtop.messages()
        events = [message_event(m) for m in _oldest_first(messages)]
        return await _after_first_look(self, ctx, cursor, events)

    def key(self, event: MessageEvent) -> str:
        """Return the id of the message."""
        return event.id

    async def manual_events(
        self, ctx: TriggerContext, params: InboxPoll, answer: NoQuestion
    ) -> list[MessageEvent]:
        """Look at the inbox now, and return the messages that are new."""
        found = await self.new_events(ctx, params)
        if not found:
            raise ManualError("No new Webtop message.")
        return found


async def _after_first_look(
    trigger: PollTrigger[Any, EventT],
    ctx: TriggerContext,
    cursor: str | None,
    events: list[EventT],
) -> Poll[EventT]:
    """Return what a poll found, but nothing of the first poll.

    What is there at the first look is not new: it is only taken note of,
    so that it never runs the workflow.
    """
    if cursor is None:
        await PollTrigger.start_from(
            ctx.state, cursor=STARTED, keys=[trigger.key(e) for e in events]
        )
        return Poll(events=[], cursor=STARTED)
    return Poll(events=events, cursor=STARTED)


def _oldest_first(messages: list[Message]) -> list[Message]:
    """Return the messages oldest first.

    By the day each was sent, if every one has a day that can be read.
    Otherwise the inbox is taken to list the newest first, as inboxes do.
    """
    if messages and all(m.day for m in messages):
        # Sorted is stable: messages of one day keep the inbox's order,
        # turned around.
        return sorted(reversed(messages), key=lambda m: m.day or "")
    return list(reversed(messages))


# -- homework -------------------------------------------------------------------------

DayChoice = Literal["any day", "today", "tomorrow"]


@dataclass
class HomeworkInput:
    """Whose homework, and for when."""

    student: str = field(default="", metadata={HELP_KEY: _STUDENT_HELP})
    day: DayChoice = field(
        default="any day",
        metadata={
            HELP_KEY: "Keep only the homework of this day. Homework whose "
            "date Webtop gives in a way that can't be read is kept"
        },
    )


@dataclass
class HomeworkItem:
    """A piece of homework."""

    subject: str = described("The subject: מתמטיקה")
    text: str = described("What to do")
    date: str = described("Its date, as Webtop gives it")
    day: str | None = described(
        "Its date, as 2026-12-28. Nothing if Webtop's date can't be read",
    )
    teacher: str = described("The teacher. Empty if Webtop gives none")
    line: str = described("It in a line, to send: מתמטיקה: עמוד 12 (2026-12-28)")
    raw: str = described(_RAW_HELP)


@dataclass
class HomeworkOutput:
    """The child's homework."""

    student: str = described("The child, as Webtop names them")
    items: list[HomeworkItem] = described("Each piece of homework")
    count: int = described("How many pieces of homework there are")
    summary: str = described(
        "All of it, a line each, to send. Empty if there is no homework",
    )


def homework_item(homework: Homework) -> HomeworkItem:
    """Return a piece of homework as an output."""
    line = f"{homework.subject}: {homework.text}" if homework.subject else homework.text
    if homework.day:
        line += f" ({homework.day})"
    return HomeworkItem(
        subject=homework.subject,
        text=homework.text,
        date=homework.date,
        day=homework.day,
        teacher=homework.teacher,
        line=line,
        raw=homework.raw,
    )


class GetHomework(Action[HomeworkInput, HomeworkOutput]):
    """Get a child's homework from Webtop."""

    id = "webtop.get-homework"
    title = "Get homework"

    async def run(self, ctx: StepContext, inputs: HomeworkInput) -> HomeworkOutput:
        """Return the child's homework, of the day if one is chosen."""
        webtop = await Webtop.for_user(ctx.user)
        async with webtop:
            student = pick_student(await webtop.students(), inputs.student)
            homework = await webtop.homework(student)
        if inputs.day != "any day":
            wanted = today() + datetime.timedelta(
                days=1 if inputs.day == "tomorrow" else 0
            )
            homework = [h for h in homework if h.day in (None, wanted.isoformat())]
        items = [homework_item(h) for h in homework]
        return HomeworkOutput(
            student=student.name,
            items=items,
            count=len(items),
            summary="\n".join(item.line for item in items),
        )


# -- new homework ---------------------------------------------------------------------


@dataclass
class HomeworkPoll(Repeat):
    """Whose homework, and how often to look."""

    student: str = field(default="", metadata={HELP_KEY: _STUDENT_HELP})
    every: int = 15
    unit: Literal["minutes", "hours", "days"] = "minutes"


@dataclass
class HomeworkEvent:
    """A piece of homework that was just given."""

    student: str = described("The child, as Webtop names them")
    subject: str = described("The subject: מתמטיקה")
    text: str = described("What to do")
    date: str = described("Its date, as Webtop gives it")
    day: str | None = described(
        "Its date, as 2026-12-28. Nothing if Webtop's date can't be read",
    )
    teacher: str = described("The teacher. Empty if Webtop gives none")
    line: str = described("It in a line, to send: מתמטיקה: עמוד 12 (2026-12-28)")
    id: str = described(
        "The id that Webtop gives it, or, if it gives none, its subject, "
        "date and text",
    )
    raw: str = described(_RAW_HELP)


def homework_event(student: str, homework: Homework) -> HomeworkEvent:
    """Return a piece of homework as the event of the trigger."""
    item = homework_item(homework)
    return HomeworkEvent(
        student=student,
        subject=item.subject,
        text=item.text,
        date=item.date,
        day=item.day,
        teacher=item.teacher,
        line=item.line,
        id=homework.id,
        raw=item.raw,
    )


class NewHomework(PollTrigger[HomeworkPoll, HomeworkEvent]):
    """Run for each piece of homework that a child is given in Webtop.

    The first look takes note of the homework that is there, and runs for
    none of it. After that, each piece that is given runs the workflow
    once. Homework that the teacher changes is new again.
    """

    id = "webtop.new-homework"
    title = "New homework"
    Manual = NoQuestion
    # Homework of a whole year: one that is forgotten while Webtop still
    # lists it would run again.
    remembers = 5000

    async def poll(
        self, ctx: TriggerContext, params: HomeworkPoll, cursor: str | None
    ) -> Poll[HomeworkEvent]:
        """Return the child's homework, oldest first."""
        webtop = await Webtop.for_user(ctx.user)
        async with webtop:
            student = pick_student(await webtop.students(), params.student)
            homework = await webtop.homework(student)
        events = [homework_event(student.name, h) for h in _by_day(homework)]
        return await _after_first_look(self, ctx, cursor, events)

    def key(self, event: HomeworkEvent) -> str:
        """Return the id of the homework."""
        return event.id

    async def manual_events(
        self, ctx: TriggerContext, params: HomeworkPoll, answer: NoQuestion
    ) -> list[HomeworkEvent]:
        """Look at the homework now, and return what is new."""
        found = await self.new_events(ctx, params)
        if not found:
            raise ManualError("No new homework in Webtop.")
        return found


def _by_day(homework: list[Homework]) -> list[Homework]:
    """Return the homework by its day, keeping Webtop's order otherwise.

    Homework whose day can't be read stays where Webtop put it, after the
    homework whose day can.
    """
    return sorted(homework, key=lambda h: (h.day is None, h.day or ""))


def webtop_blocks() -> list[Block]:
    """Return the blocks that the Webtop plugin publishes."""
    return [NewMessage(), GetHomework(), NewHomework()]
