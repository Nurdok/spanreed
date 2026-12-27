"""The WhatsApp blocks for workflows.

The plugin holds the linked device and the list of chats to read. The
trigger here connects at an interval, takes what the device missed, and
fires once for each chat that has new messages, with all of them: what a
chat says is spread over messages, so a step that reads it wants them
together. A workflow can have the pictures of the new messages too, to
give Claude, which reads them. An action lists the chats that the device
has seen, to choose from, another reacts to a message, and another sends
a text message to a chat.
"""

from __future__ import annotations

import datetime
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Literal

from spanreed.apis.whatsapp import (
    Chat,
    ChatMessage,
    NotPaired,
    WhatsApp,
    WhatsAppPlugin,
    start_asking,
)
from spanreed.config_form import HELP_KEY, described
from spanreed.workflows.files import File, file_of
from spanreed.interaction import UserInteractionApi
from spanreed.workflows.blocks import (
    Action,
    Block,
    NoInput,
    NoQuestion,
    Poll,
    PollTrigger,
    Repeat,
    StepContext,
    TriggerContext,
)

_logger = logging.getLogger(__name__)

# How far back the first poll of a workflow looks.
FIRST_LOOK_BACK_S = 24 * 60 * 60
# How many messages from before the new ones an event carries.
EARLIER_MESSAGES = 15
# How many pictures an event carries at most: those of the first new messages.
MAX_PICTURES = 10
_EXTENSIONS = {"image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}
# Kept by the trigger while the user was told that the device is not linked.
_TOLD = "told_not_paired"


@dataclass
class ChatFilter(Repeat):
    """How often to connect, and which chats to run for."""

    every: int = 4
    unit: Literal["minutes", "hours", "days"] = "hours"
    chats: list[str] = field(
        default_factory=list,
        metadata={
            HELP_KEY: "Only these of the chats that the plugin reads. Empty: "
            "all of them"
        },
    )
    pictures: bool = field(
        default=False,
        metadata={
            HELP_KEY: "Also pictures: a message that is only a picture is new "
            "too, and the pictures of the new messages come with them, to "
            "give Claude. Off: only messages with words, as their text"
        },
    )


@dataclass
class Message:
    """A message of a chat."""

    sender: str = described("Who sent it: a name, or “Me”")
    time: str = described("When it was sent: 2026-12-12 18:03")
    text: str = described("What it says")
    from_me: bool = described("Whether you sent it")
    id: str = described("The id that WhatsApp gives the message, to react to it by")
    picture: int = described(
        "For a message whose picture the event carries: which of the "
        "pictures it is, from 1. The text is its caption. 0 otherwise",
        default=0,
    )


@dataclass
class ChatMessages:
    """The new messages of one chat."""

    chat: str = described("The name of the group or of the person")
    is_group: bool = described("Whether the chat is a group")
    count: int = described("How many new messages there are")
    messages: list[Message] = described("The new messages, oldest first")
    text: str = described(
        "The new messages as text, a line each: [2026-12-12 18:03] Dana: "
        "Dinner on Friday?",
    )
    text_with_ids: str = described(
        "The new messages as text, each after its id: 3EB0C1 | [2026-12-12 "
        "18:03] Dana: Dinner on Friday?",
    )
    earlier: str = described(
        "The messages just before the new ones, as text: what the new ones "
        "answer. Empty if none are kept",
    )
    now: str = described(
        "The day and the time of the poll, with the day of the week: "
        "Saturday 2026-12-12 18:10",
    )
    chat_id: str = described("The id that WhatsApp gives the chat")
    last_id: str = described("The id of the newest message")
    pictures: list[File] = described(
        "The pictures of the new messages, oldest first, if the trigger is "
        "set to give them. In the text, “(picture 1)” marks the message of "
        "the first. Empty otherwise",
        default_factory=list,
    )


_Mark = tuple[int, set[str]]


def _after(cursor: str | None) -> tuple[_Mark, dict[str, _Mark]]:
    """Return where a cursor stands: for a chat it has not seen, and for the rest.

    A mark is a time, and the messages of that second that were given.
    """
    if cursor:
        try:
            kept = json.loads(cursor)
            start = (int(kept["at"]), set(kept["ids"]))
            chats = {
                chat: (int(mark["at"]), set(mark["ids"]))
                for chat, mark in kept.get("chats", {}).items()
            }
            return start, chats
        except (ValueError, KeyError, TypeError, AttributeError):
            _logger.warning("A WhatsApp cursor could not be read.")
    return (int(time.time()) - FIRST_LOOK_BACK_S, set()), {}


def picture_file(number: int, kind: str, data: bytes) -> File:
    """Return the picture of a message as a file: “picture 1.jpg”."""
    return file_of(f"picture {number}{_EXTENSIONS.get(kind, '.jpg')}", kind, data)


def chat_events(
    messages: list[ChatMessage],
    cursor: str | None,
    tz: datetime.tzinfo,
    now: datetime.datetime,
    done: dict[str, set[str]] | None = None,
    picture: Callable[[ChatMessage], bytes | None] | None = None,
) -> tuple[list[ChatMessages], str | None]:
    """Return an event for each chat with messages after a cursor, and the next one.

    The cursor stands at the newest message of each chat by itself: the
    messages of a chat that the user said to read only now waited from
    before, and are older than what other chats were given. A mark names
    the messages of its second, so that another one of it is still new.

    ``done`` holds, for a chat, the ids of messages that a run worked up
    to. The cursor only moves when every run of a poll worked, so it can
    stand before such a message: while the run for another chat fails, or
    after a run by hand. The messages of a chat up to the last of them are
    not new, whatever the cursor says.

    ``picture`` gives the picture of a message, for a workflow that wants
    them. Without it, the messages are their words only, and a message
    that is only a picture is not there.
    """
    start, marks = _after(cursor)
    done = done or {}
    if picture is None:
        messages = [m for m in messages if m.text]
    by_chat: dict[str, list[ChatMessage]] = {}
    for message in messages:
        by_chat.setdefault(message.chat_id, []).append(message)

    events = []
    moved = False
    for chat_id, chat in by_chat.items():
        at, had = marks.get(chat_id, start)
        worked_to = max(
            (i for i, m in enumerate(chat) if m.id in done.get(chat_id, ())),
            default=-1,
        )
        new = [
            m
            for i, m in enumerate(chat)
            if i > worked_to
            and (m.timestamp > at or (m.timestamp == at and m.id not in had))
        ]
        if not new:
            continue
        moved = True
        last = new[-1].timestamp
        ids = {m.id for m in chat if m.timestamp == last}
        marks[chat_id] = (last, ids | had if last == at else ids)
        earlier = [m for m in chat if m not in new and m.timestamp <= new[0].timestamp]
        pictures: list[File] = []
        numbers: dict[str, int] = {}
        for m in new:
            data = picture(m) if picture and m.picture else None
            if data and len(pictures) < MAX_PICTURES:
                pictures.append(picture_file(len(pictures) + 1, m.picture, data))
                numbers[m.id] = len(pictures)

        def label(m: ChatMessage) -> str:
            if picture is None or not m.picture:
                return ""
            return f"(picture {numbers[m.id]})" if m.id in numbers else "(picture)"

        events.append(
            ChatMessages(
                chat=new[0].chat,
                is_group=new[0].is_group,
                count=len(new),
                messages=[
                    Message(
                        sender=m.sender,
                        time=datetime.datetime.fromtimestamp(m.timestamp, tz).strftime(
                            "%Y-%m-%d %H:%M"
                        ),
                        text=m.text,
                        from_me=m.from_me,
                        id=m.id,
                        picture=numbers.get(m.id, 0),
                    )
                    for m in new
                ],
                text="\n".join(m.line(tz, label(m)) for m in new),
                text_with_ids="\n".join(
                    f"{m.id} | {m.line(tz, label(m))}" for m in new
                ),
                earlier="\n".join(
                    m.line(tz, label(m)) for m in earlier[-EARLIER_MESSAGES:]
                ),
                now=now.astimezone(tz).strftime("%A %Y-%m-%d %H:%M"),
                chat_id=new[0].chat_id,
                last_id=new[-1].id,
                pictures=pictures,
            )
        )
    if not moved:
        return [], None
    events.sort(key=lambda event: event.messages[0].time)
    return events, json.dumps(
        {
            "at": start[0],
            "ids": sorted(start[1]),
            "chats": {
                chat: {"at": at, "ids": sorted(ids)}
                for chat, (at, ids) in sorted(marks.items())
            },
        }
    )


def _worked_to(seen: dict[str, str]) -> dict[str, set[str]]:
    """Return the messages that runs worked up to, by chat, from the keys kept."""
    done: dict[str, set[str]] = {}
    for key in seen:
        chat_id, colon, last_id = key.rpartition(":")
        if colon:
            done.setdefault(chat_id, set()).add(last_id)
    return done


class NewMessages(PollTrigger[ChatFilter, ChatMessages]):
    """Fire for each chat that has new messages, with all of them.

    Each poll connects the linked device, takes what it missed, and
    disconnects. The first poll of a workflow looks back a day.
    """

    id = "whatsapp.new-messages"
    title = "New messages in a chat"
    Manual = NoQuestion
    # A question about the messages of a chat that the user left for
    # another conversation is asked again: the messages are not done.
    again_if_taken_over = True

    async def poll(
        self, ctx: TriggerContext, params: ChatFilter, cursor: str | None
    ) -> Poll[ChatMessages]:
        """Connect, and return the chats that have messages after the cursor."""
        whatsapp = WhatsApp(ctx.user)
        config = await WhatsAppPlugin.get_config(ctx.user)
        try:
            await whatsapp.sync(config)
        except NotPaired:
            await self._tell_not_paired(ctx)
            return Poll(events=[])
        await ctx.state.set(_TOLD, "")
        # A chat that the user has not been asked about: its messages wait,
        # and the question does not hold this poll up.
        start_asking(ctx.user)
        await whatsapp.forget_ignored(config)

        messages = await whatsapp.messages_to_read(config)
        if params.chats:
            messages = [
                m
                for m in messages
                if Chat(m.chat_id, m.chat, m.is_group).is_one_of(params.chats)
            ]
        events, next_cursor = chat_events(
            messages,
            cursor,
            ctx.user.tzinfo,
            datetime.datetime.fromtimestamp(time.time(), datetime.timezone.utc),
            _worked_to(await self._seen(ctx)),
            whatsapp.picture_of if params.pictures else None,
        )
        return Poll(events=events, cursor=next_cursor)

    def key(self, event: ChatMessages) -> str:
        """Return the chat and its newest message: more messages, a new key."""
        return f"{event.chat_id}:{event.last_id}"

    async def manual_events(
        self, ctx: TriggerContext, params: ChatFilter, answer: NoQuestion
    ) -> list[ChatMessages]:
        """Connect now, and return the chats with messages that are new."""
        return await self.new_events(ctx, params)

    @staticmethod
    async def _tell_not_paired(ctx: TriggerContext) -> None:
        """Tell the user, once, that WhatsApp unlinked the device."""
        if await ctx.state.get(_TOLD):
            return
        await ctx.state.set(_TOLD, "yes")
        bot = await UserInteractionApi.for_user(ctx.user)
        await bot.send_message(
            "⚠️ WhatsApp is no longer linked, so its messages are not read. "
            "Set up the WhatsApp plugin again to link it.",
            parse_html=False,
        )


@dataclass
class ListChatsOutput:
    """The chats that the linked device has seen."""

    groups: list[str] = described("The names of the groups of the account")
    people: list[str] = described(
        "The names of the people that a message came from or went to",
    )
    count: int = described("How many chats there are")


class ListChats(Action[NoInput, ListChatsOutput]):
    """List the chats that WhatsApp has shown the linked device.

    Nothing is connected for this: the list is from the last time the
    device was.
    """

    id = "whatsapp.list-chats"
    title = "List chats"

    async def run(self, ctx: StepContext, inputs: NoInput) -> ListChatsOutput:
        """Return the names of the groups and of the people."""
        chats = await WhatsApp(ctx.user).known_chats()
        groups = [chat.name for chat in chats if chat.is_group]
        people = [chat.name for chat in chats if not chat.is_group]
        return ListChatsOutput(
            groups=groups, people=people, count=len(groups) + len(people)
        )


@dataclass
class ReactInput:
    """Which message to react to, and with what."""

    message: str = field(
        metadata={
            HELP_KEY: "The id of the message, as the trigger gives it: of a "
            "chat that the plugin reads"
        }
    )
    emoji: str = field(
        default="✅",
        metadata={HELP_KEY: "The reaction. Empty takes your reaction off"},
    )


@dataclass
class ReactOutput:
    """The message that was reacted to."""

    chat: str = described("The name of the group or of the person")
    sender: str = described("Who sent the message: a name, or “Me”")
    text: str = described("What the message says")


class React(Action[ReactInput, ReactOutput]):
    """React to a message with an emoji, as yourself.

    The others in the chat see the reaction as yours. Reacting again with
    the same emoji changes nothing. The device connects for it.
    """

    id = "whatsapp.react"
    title = "React to a message"

    async def run(self, ctx: StepContext, inputs: ReactInput) -> ReactOutput:
        """Put the reaction on the message."""
        config = await WhatsAppPlugin.get_config(ctx.user)
        message = await WhatsApp(ctx.user).react(
            config, inputs.message, inputs.emoji.strip()
        )
        return ReactOutput(chat=message.chat, sender=message.sender, text=message.text)


@dataclass
class SendInput:
    """Where to send, and what."""

    chat: str = field(
        metadata={
            HELP_KEY: "The name of the group or of the person, as WhatsApp "
            "shows it, or the person's phone number. “List chats” gives the names"
        }
    )
    text: str = field(metadata={HELP_KEY: "The message"})


@dataclass
class SendOutput:
    """The message that was sent."""

    chat: str = described("The name of the group or of the person")
    message_id: str = described("The id that WhatsApp gave the message")


class SendMessage(Action[SendInput, SendOutput]):
    """Send a text message to a group or a person, as yourself.

    The others in the chat see it as yours. The chat can be any that
    WhatsApp has shown the device, read or not. The device connects for it.
    """

    id = "whatsapp.send-message"
    title = "Send a message"

    async def run(self, ctx: StepContext, inputs: SendInput) -> SendOutput:
        """Send the message."""
        config = await WhatsAppPlugin.get_config(ctx.user)
        chat, message_id = await WhatsApp(ctx.user).send(
            config, inputs.chat, inputs.text
        )
        return SendOutput(chat=chat.name, message_id=message_id)


def whatsapp_blocks() -> list[Block]:
    """Return the blocks that the WhatsApp plugin publishes."""
    return [NewMessages(), ListChats(), React(), SendMessage()]
