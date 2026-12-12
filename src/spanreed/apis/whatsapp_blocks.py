"""The WhatsApp blocks for workflows.

The plugin holds the linked device and the list of chats to read. The
trigger here connects at an interval, takes what the device missed, and
fires once for each chat that has new messages, with all of them: what a
chat says is spread over messages, so a step that reads it wants them
together. An action lists the chats that the device has seen, to choose
from.
"""

from __future__ import annotations

import datetime
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Literal

from spanreed.apis.whatsapp import (
    Chat,
    ChatMessage,
    NotPaired,
    WhatsApp,
    WhatsAppPlugin,
)
from spanreed.config_form import HELP_KEY, described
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


@dataclass
class Message:
    """A message of a chat."""

    sender: str = described("Who sent it: a name, or “Me”")
    time: str = described("When it was sent: 2026-12-12 18:03")
    text: str = described("What it says")
    from_me: bool = described("Whether you sent it")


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


def _after(cursor: str | None) -> tuple[int, set[str]]:
    """Return the time a cursor stands at, and the messages it has at that time."""
    if cursor:
        try:
            kept = json.loads(cursor)
            return int(kept["at"]), set(kept["ids"])
        except (ValueError, KeyError, TypeError):
            _logger.warning("A WhatsApp cursor could not be read.")
    return int(time.time()) - FIRST_LOOK_BACK_S, set()


def chat_events(
    messages: list[ChatMessage],
    cursor: str | None,
    tz: datetime.tzinfo,
    now: datetime.datetime,
) -> tuple[list[ChatMessages], str | None]:
    """Return an event for each chat with messages after a cursor, and the next one.

    The next cursor stands at the newest message. It names the messages of
    that second, so that another one of the same second is still new.
    """
    at, had = _after(cursor)
    by_chat: dict[str, list[ChatMessage]] = {}
    for message in messages:
        by_chat.setdefault(message.chat_id, []).append(message)

    events = []
    newest: list[ChatMessage] = []
    for chat in by_chat.values():
        new = [
            m
            for m in chat
            if m.timestamp > at or (m.timestamp == at and m.id not in had)
        ]
        if not new:
            continue
        newest += new
        earlier = [m for m in chat if m not in new and m.timestamp <= new[0].timestamp]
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
                    )
                    for m in new
                ],
                text="\n".join(m.line(tz) for m in new),
                earlier="\n".join(m.line(tz) for m in earlier[-EARLIER_MESSAGES:]),
                now=now.astimezone(tz).strftime("%A %Y-%m-%d %H:%M"),
                chat_id=new[0].chat_id,
                last_id=new[-1].id,
            )
        )
    if not newest:
        return [], None
    last = max(m.timestamp for m in newest)
    ids = sorted(m.id for m in messages if m.timestamp == last)
    if last == at:
        ids = sorted(had | set(ids))
    events.sort(key=lambda event: event.messages[0].time)
    return events, json.dumps({"at": last, "ids": ids})


class NewMessages(PollTrigger[ChatFilter, ChatMessages]):
    """Fire for each chat that has new messages, with all of them.

    Each poll connects the linked device, takes what it missed, and
    disconnects. The first poll of a workflow looks back a day.
    """

    id = "whatsapp.new-messages"
    title = "New messages in a chat"
    Manual = NoQuestion

    async def poll(
        self, ctx: TriggerContext, params: ChatFilter, cursor: str | None
    ) -> Poll[ChatMessages]:
        """Connect, and return the chats that have messages after the cursor."""
        whatsapp = WhatsApp(ctx.user)
        config = await WhatsAppPlugin.get_config(ctx.user)
        try:
            await whatsapp.sync(config.chats)
        except NotPaired:
            await self._tell_not_paired(ctx)
            return Poll(events=[])
        await ctx.state.set(_TOLD, "")
        await whatsapp.forget_chats_not_in(config.chats)

        messages = await whatsapp.messages()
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
            datetime.datetime.now(datetime.timezone.utc),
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


def whatsapp_blocks() -> list[Block]:
    """Return the blocks that the WhatsApp plugin publishes."""
    return [NewMessages(), ListChats()]
