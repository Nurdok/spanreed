import asyncio
import datetime
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from spanreed.apis.claude import Answer, ClaudePlugin
from spanreed.apis.google_calendar import CalendarEvent, GoogleCalendarPlugin
from spanreed.apis.whatsapp import (
    Chat,
    ChatMessage,
    NotPaired,
    UserConfig,
    WhatsAppPlugin,
)
from spanreed.apis.whatsapp_blocks import (
    ChatFilter,
    ListChats,
    NewMessages,
    React,
    ReactInput,
    SendInput,
    SendMessage,
    chat_events,
    whatsapp_blocks,
)
from spanreed.apis.whatsapp_test_utils import DANA, FAMILY
from spanreed.interaction import commands
from spanreed.plugin import Plugin
from spanreed.plugins.workflows import WorkflowsPlugin
from spanreed.test_utils import (
    async_return_true,
    mock_user_find_by_id,
    patch_user_interaction,
)
from spanreed.workflows.blocks import (
    BlockRegistry,
    NoInput,
    RunInfo,
    StepContext,
    TriggerContext,
)
from spanreed.workflows.engine import WorkflowEngine
from spanreed.workflows.recipes import all_recipes
from spanreed.workflows.testing import fake_plugin, fake_storage

UTC = datetime.timezone.utc
# Saturday 12 December 2026, 18:00 UTC.
T = int(datetime.datetime(2026, 12, 12, 18, 0, tzinfo=UTC).timestamp())
NOW = datetime.datetime(2026, 12, 12, 18, 10, tzinfo=UTC)


def setup_function() -> None:
    commands.reset_registry_for_tests()


def _message(
    message_id: str,
    text: str,
    at: int,
    *,
    chat: str = "Family",
    chat_id: str = FAMILY,
    sender: str = "Dana Levi",
    from_me: bool = False,
    picture: str = "",
) -> ChatMessage:
    return ChatMessage(
        id=message_id,
        chat_id=chat_id,
        chat=chat,
        is_group=chat_id.endswith("@g.us"),
        sender="Me" if from_me else sender,
        from_me=from_me,
        timestamp=at,
        text=text,
        picture=picture,
    )


FAMILY_CHAT = [
    _message("m1", "Anyone free on Friday?", T - 7200),
    _message("m2", "Dinner on Friday at 8?", T),
    _message("m3", "Yes, at ours", T + 60, from_me=True),
]
DANA_CHAT = [_message("m4", "Bring wine", T + 30, chat="Dana Levi", chat_id=DANA)]


def _cursor(at: int, *ids: str) -> str:
    return json.dumps({"at": at, "ids": list(ids)})


class _State:
    """What a trigger keeps, in memory."""

    def __init__(self) -> None:
        self.kept: dict[str, str] = {}

    async def get(self, name: str) -> str | None:
        return self.kept.get(name)

    async def set(self, name: str, value: str) -> None:
        self.kept[name] = value


def _poll(
    messages: list[ChatMessage],
    cursor: str | None = None,
    *,
    wanted: tuple[str, ...] = ("Family", "Dana Levi"),
    only: tuple[str, ...] = (),
    sync: AsyncMock | None = None,
    state: _State | None = None,
    pictures: dict[str, bytes] | None = None,
) -> tuple[Any, AsyncMock, AsyncMock]:
    """Poll once. Return what was found, the sync, and the bot."""
    sync = sync or AsyncMock(return_value=len(messages))
    bot = AsyncMock()
    ctx = TriggerContext(
        user=mock_user_find_by_id(4),
        workflow_id="wf_1",
        state=state or _State(),
        queue=MagicMock(),
    )
    with patch.multiple(
        "spanreed.apis.whatsapp_blocks.WhatsApp",
        sync=sync,
        messages=AsyncMock(return_value=messages),
        forget_ignored=AsyncMock(),
        known_chats=AsyncMock(return_value=[]),
        picture_of=MagicMock(side_effect=lambda m: (pictures or {}).get(m.id)),
    ), patch("spanreed.apis.whatsapp_blocks.start_asking", new=MagicMock()), patch(
        "spanreed.apis.whatsapp_blocks.WhatsAppPlugin.get_config",
        new=AsyncMock(return_value=UserConfig(chats=list(wanted))),
    ), patch(
        "spanreed.apis.whatsapp_blocks.UserInteractionApi.for_user",
        new=AsyncMock(return_value=bot),
    ), patch(
        "spanreed.apis.whatsapp_blocks.time.time", return_value=float(T + 600)
    ):
        found = asyncio.run(
            NewMessages().poll(
                ctx, ChatFilter(chats=list(only), pictures=pictures is not None), cursor
            )
        )
    return found, sync, bot


def test_the_blocks_are_well_formed() -> None:
    registry = BlockRegistry()
    for block in whatsapp_blocks():
        registry.register(block, fake_plugin())
    assert [block.id for block in registry.all()] == [
        "whatsapp.new-messages",
        "whatsapp.list-chats",
        "whatsapp.react",
        "whatsapp.send-message",
    ]
    assert (ChatFilter().every, ChatFilter().unit) == (4, "hours")


def test_each_chat_with_new_messages_is_an_event_with_all_of_them() -> None:
    events, cursor = chat_events(FAMILY_CHAT + DANA_CHAT, _cursor(T - 3600), UTC, NOW)

    family, dana = events
    assert (family.chat, family.is_group, family.count) == ("Family", True, 2)
    assert family.text == (
        "[2026-12-12 18:00] Dana Levi: Dinner on Friday at 8?\n"
        "[2026-12-12 18:01] Me: Yes, at ours"
    )
    # What the new messages answer comes along, apart from them.
    assert family.earlier == "[2026-12-12 16:00] Dana Levi: Anyone free on Friday?"
    assert family.now == "Saturday 2026-12-12 18:10"
    assert [(m.sender, m.time, m.from_me) for m in family.messages] == [
        ("Dana Levi", "2026-12-12 18:00", False),
        ("Me", "2026-12-12 18:01", True),
    ]
    # Each message comes with its id, for a step that reacts to one.
    assert [m.id for m in family.messages] == ["m2", "m3"]
    assert family.text_with_ids == (
        "m2 | [2026-12-12 18:00] Dana Levi: Dinner on Friday at 8?\n"
        "m3 | [2026-12-12 18:01] Me: Yes, at ours"
    )
    assert (family.chat_id, family.last_id) == (FAMILY, "m3")
    assert (dana.chat, dana.is_group, dana.count, dana.earlier) == (
        "Dana Levi",
        False,
        1,
        "",
    )
    # The cursor stands at the newest message of each chat by itself, and
    # keeps where a chat that it has not seen starts.
    assert json.loads(cursor or "") == {
        "at": T - 3600,
        "ids": [],
        "chats": {
            FAMILY: {"at": T + 60, "ids": ["m3"]},
            DANA: {"at": T + 30, "ids": ["m4"]},
        },
    }


def test_a_chat_that_is_read_only_now_gives_what_waited_in_it() -> None:
    # Family was given up to m3. Dana's message is older than that, and
    # waited until the user said to read the chat.
    _, cursor = chat_events(FAMILY_CHAT, _cursor(T - 3600), UTC, NOW)

    events, after = chat_events(FAMILY_CHAT + DANA_CHAT, cursor, UTC, NOW)

    (dana,) = events
    assert (dana.chat, [m.text for m in dana.messages]) == ("Dana Levi", ["Bring wine"])
    assert json.loads(after or "")["chats"][FAMILY] == {"at": T + 60, "ids": ["m3"]}
    assert chat_events(FAMILY_CHAT + DANA_CHAT, after, UTC, NOW) == ([], None)


def test_a_message_of_the_second_of_the_cursor_is_new_if_it_was_not_there() -> None:
    late = _message("m5", "Me too", T + 60, sender="Noam")

    events, cursor = chat_events(FAMILY_CHAT + [late], _cursor(T + 60, "m3"), UTC, NOW)

    (family,) = events
    assert [m.text for m in family.messages] == ["Me too"]
    assert "Yes, at ours" in family.earlier
    assert json.loads(cursor or "")["chats"] == {
        FAMILY: {"at": T + 60, "ids": ["m3", "m5"]}
    }


def test_nothing_new_is_no_event_and_leaves_the_cursor_alone() -> None:
    assert chat_events(FAMILY_CHAT, _cursor(T + 60, "m3"), UTC, NOW) == ([], None)


def test_the_first_poll_looks_back_a_day() -> None:
    old = _message("m0", "Last week", T - 7 * 86400)

    found, sync, _ = _poll([old] + FAMILY_CHAT)

    (family,) = found.events
    assert [m.text for m in family.messages] == [
        "Anyone free on Friday?",
        "Dinner on Friday at 8?",
        "Yes, at ours",
    ]
    assert family.earlier == "[2026-12-05 18:00] Dana Levi: Last week"
    # The device connects for the chats of the plugin.
    sync.assert_awaited_once_with(UserConfig(chats=["Family", "Dana Levi"]))
    assert json.loads(found.cursor) == {
        "at": T + 600 - 86400,
        "ids": [],
        "chats": {FAMILY: {"at": T + 60, "ids": ["m3"]}},
    }


def test_a_cursor_that_cannot_be_read_is_taken_as_none() -> None:
    found, _, _ = _poll(FAMILY_CHAT, cursor="yesterday")

    assert [event.count for event in found.events] == [3]


def test_a_workflow_can_run_for_some_of_the_chats_only() -> None:
    found, _, _ = _poll(FAMILY_CHAT + DANA_CHAT, only=("dana levi",))

    assert [event.chat for event in found.events] == ["Dana Levi"]


def test_a_chat_fires_again_when_it_has_more_messages() -> None:
    trigger = NewMessages()
    first, _, _ = _poll(FAMILY_CHAT[:2])
    second, _, _ = _poll(FAMILY_CHAT)

    assert trigger.key(first.events[0]) == f"{FAMILY}:m2"
    assert trigger.key(second.events[0]) == f"{FAMILY}:m3"


def test_a_chat_that_a_run_worked_for_is_not_read_again_while_the_cursor_waits() -> (
    None
):
    # The run for Family worked up to m3 and the one for Dana did not, so
    # the cursor stayed where it was. Then Family got another message.
    more = _message("m5", "Me too", T + 120, sender="Noam")
    done = {FAMILY: {"m3"}}

    events, _ = chat_events(
        FAMILY_CHAT + [more] + DANA_CHAT, _cursor(T - 3600), UTC, NOW, done
    )

    dana, family = sorted(events, key=lambda event: event.chat)
    assert [m.text for m in dana.messages] == ["Bring wine"]
    assert [m.text for m in family.messages] == ["Me too"]
    # What was read before is there to understand the new message by.
    assert "Yes, at ours" in family.earlier


def test_a_chat_with_nothing_after_what_a_run_worked_for_is_no_event() -> None:
    done = {FAMILY: {"m2", "m3"}, "another chat": {"m9"}}

    assert chat_events(FAMILY_CHAT, _cursor(T - 3600), UTC, NOW, done) == ([], None)


def test_a_poll_leaves_out_what_the_workflow_ran_for() -> None:
    state = _State()
    state.kept["seen"] = json.dumps({f"{FAMILY}:m2": ""})

    found, _, _ = _poll(FAMILY_CHAT + DANA_CHAT, state=state)

    assert {event.chat: [m.id for m in event.messages] for event in found.events} == {
        "Family": ["m3"],
        "Dana Levi": ["m4"],
    }


def test_a_device_that_was_unlinked_is_said_once_and_finds_nothing() -> None:
    state = _State()
    unlinked = AsyncMock(side_effect=NotPaired())

    found, _, bot = _poll(FAMILY_CHAT, sync=unlinked, state=state)
    again, _, quiet = _poll(FAMILY_CHAT, sync=unlinked, state=state)

    assert (found.events, found.cursor) == ([], None)
    (said,) = [call.args[0] for call in bot.send_message.await_args_list]
    assert "no longer linked" in said and "Set up the WhatsApp plugin" in said
    assert again.events == [] and quiet.send_message.await_count == 0
    # Linked again, and unlinked again later: that is said again.
    _poll(FAMILY_CHAT, state=state)
    _, _, bot = _poll(FAMILY_CHAT, sync=unlinked, state=state)
    assert bot.send_message.await_count == 1


def test_the_chats_that_the_device_saw_are_listed_without_connecting() -> None:
    chats = [
        Chat(FAMILY, "Family", True),
        Chat("2@g.us", "Work", True),
        Chat(DANA, "Dana Levi", False, "972501111111"),
    ]
    ctx = StepContext(
        user=mock_user_find_by_id(4),
        workflow_id="wf_1",
        run=RunInfo(id="run_1", manual=True),
    )

    with patch(
        "spanreed.apis.whatsapp_blocks.WhatsApp.known_chats",
        new=AsyncMock(return_value=chats),
    ):
        output = asyncio.run(ListChats().run(ctx, NoInput()))

    assert (output.groups, output.people, output.count) == (
        ["Family", "Work"],
        ["Dana Levi"],
        3,
    )


def test_reacting_puts_the_emoji_on_the_message_as_the_user() -> None:
    ctx = StepContext(
        user=mock_user_find_by_id(4),
        workflow_id="wf_1",
        run=RunInfo(id="run_1", manual=True),
    )
    config = UserConfig(chats=["Family"])
    react = AsyncMock(return_value=FAMILY_CHAT[1])

    with patch("spanreed.apis.whatsapp_blocks.WhatsApp.react", new=react), patch(
        "spanreed.apis.whatsapp_blocks.WhatsAppPlugin.get_config",
        new=AsyncMock(return_value=config),
    ):
        output = asyncio.run(React().run(ctx, ReactInput(message="m2")))
        asyncio.run(React().run(ctx, ReactInput(message="m2", emoji=" 👍 ")))

    assert [call.args for call in react.await_args_list] == [
        (config, "m2", "✅"),
        (config, "m2", "👍"),
    ]
    assert (output.chat, output.sender, output.text) == (
        "Family",
        "Dana Levi",
        "Dinner on Friday at 8?",
    )


def test_sending_a_message_sends_it_as_the_user() -> None:
    ctx = StepContext(
        user=mock_user_find_by_id(4),
        workflow_id="wf_1",
        run=RunInfo(id="run_1", manual=True),
    )
    config = UserConfig(chats=["Family"])
    send = AsyncMock(return_value=(Chat("g@g.us", "כיתה א׳3", True), "sent-1"))

    with patch("spanreed.apis.whatsapp_blocks.WhatsApp.send", new=send), patch(
        "spanreed.apis.whatsapp_blocks.WhatsAppPlugin.get_config",
        new=AsyncMock(return_value=config),
    ):
        output = asyncio.run(
            SendMessage().run(ctx, SendInput(chat="כיתה א", text="חשבון"))
        )

    assert send.await_args is not None
    assert send.await_args.args == (config, "כיתה א", "חשבון")
    assert (output.chat, output.message_id) == ("כיתה א׳3", "sent-1")


# -- the recipe ------------------------------------------------------------------

DINNER = {
    "title": "Dinner at Dana's",
    "start": "2026-12-18 20:00",
    "end": "",
    "location": "Ramat Gan",
    "quote": "Dinner on Friday at 8?",
}
PARTY = {
    "title": "Noam's birthday",
    "start": "2026-12-20",
    "end": "",
    "location": "",
    "quote": "Noam's birthday is on the 20th",
}


def _calendar_events(
    mock_bot: AsyncMock,
    found: list[dict[str, str]],
    choices: list[int],
    messages: list[ChatMessage] = FAMILY_CHAT,
    pictures: dict[str, bytes] | None = None,
) -> tuple[AsyncMock, AsyncMock, dict[str, Any]]:
    """Run "WhatsApp → calendar events" by hand for the family chat.

    Claude finds these events, and the user chooses as said (0 adds, 1
    skips). Return Claude's mock, the calendar's, and the trace of the run.
    """
    Plugin.reset_registry()
    registry = BlockRegistry.from_plugins(
        [WorkflowsPlugin(), WhatsAppPlugin(), ClaudePlugin(), GoogleCalendarPlugin()]
    )
    mock_bot.request_user_choice.side_effect = choices
    claude = MagicMock()
    claude.ask = AsyncMock(
        return_value=Answer(data={"events": found}, model="claude-opus-5-5")
    )
    made = CalendarEvent(
        id="abc",
        title="Dinner at Dana's",
        start="2026-12-18 20:00",
        end="2026-12-18 21:00",
        all_day=False,
        location="Ramat Gan",
        description="",
        link="https://calendar.google.com/event?eid=abc",
    )
    create = AsyncMock(return_value=(made, True))

    async def scenario() -> dict[str, Any]:
        engine = WorkflowEngine(registry)
        user = mock_user_find_by_id(4)
        recipe = all_recipes()["whatsapp-calendar-events"]
        workflow = await engine.install(user, recipe)
        await engine.run_by_hand(workflow.id, user)
        runs = await engine.store.recent_runs(workflow.id, 10)
        await engine.stop()
        (run,) = [run for run in runs if run["manual"]]
        return run

    with fake_storage(), patch.multiple(
        "spanreed.apis.whatsapp_blocks.WhatsApp",
        sync=AsyncMock(return_value=3),
        messages=AsyncMock(return_value=messages),
        forget_ignored=AsyncMock(),
        known_chats=AsyncMock(return_value=[]),
        picture_of=MagicMock(side_effect=lambda m: (pictures or {}).get(m.id)),
    ), patch("spanreed.apis.whatsapp_blocks.start_asking", new=MagicMock()), patch(
        "spanreed.apis.whatsapp_blocks.WhatsAppPlugin.get_config",
        new=AsyncMock(return_value=UserConfig(chats=["Family"])),
    ), patch(
        "spanreed.apis.whatsapp_blocks.time.time", return_value=float(T + 600)
    ), patch(
        "spanreed.apis.claude_blocks.ClaudeApi.for_user", AsyncMock(return_value=claude)
    ), patch(
        "spanreed.apis.google_calendar_blocks.GoogleCalendar.create_event", new=create
    ), patch.object(
        Plugin, "is_registered", async_return_true
    ), patch(
        "spanreed.workflows.blocks.UserInteractionApi", new=mock_bot
    ), patch(
        # The trigger waits for its interval instead of polling too.
        "spanreed.workflows.store.StoredTriggerState.get",
        new=AsyncMock(return_value=None),
    ):
        return claude, create, asyncio.run(scenario())


@patch_user_interaction("spanreed.workflows.engine")
def test_the_recipe_adds_the_events_that_the_user_says_yes_to(
    mock_bot: AsyncMock,
) -> None:
    claude, create, run = _calendar_events(mock_bot, [DINNER, PARTY], choices=[0, 1])

    assert run["status"] == "finished"
    # Claude gets the new messages, what came before them, and the day.
    prompt = claude.ask.await_args_list[0].args[0]
    assert "It is now Saturday 2026-12-12" in prompt and "“Family”" in prompt
    assert "[2026-12-12 18:00] Dana Levi: Dinner on Friday at 8?" in prompt
    # Each event is asked about, with the words it comes from.
    first, second = [c.args[0] for c in mock_bot.request_user_choice.await_args_list]
    assert first == (
        "Family: “Dinner on Friday at 8?”\n\n"
        "Add “Dinner at Dana's” on 2026-12-18 20:00 at Ramat Gan to your calendar?"
    )
    assert second.endswith("Add “Noam's birthday” on 2026-12-20 to your calendar?")
    assert mock_bot.request_user_choice.await_args_list[0].args[1] == [
        "Add to calendar",
        "Skip",
    ]
    # Only the one that was said yes to is added.
    create.assert_awaited_once()
    sent = create.await_args_list[0].kwargs
    assert (sent["title"], sent["location"]) == ("Dinner at Dana's", "Ramat Gan")
    assert sent["start"] == datetime.datetime(2026, 12, 18, 20, 0, tzinfo=UTC)
    assert sent["description"] == "From WhatsApp, Family: “Dinner on Friday at 8?”"
    mock_bot.send_message.assert_any_await(
        "Added: Dinner at Dana's (2026-12-18 20:00)\n"
        "https://calendar.google.com/event?eid=abc",
        parse_html=False,
        parse_markdown=False,
    )


@patch_user_interaction("spanreed.workflows.engine")
def test_the_recipe_asks_nothing_when_claude_finds_no_event(
    mock_bot: AsyncMock,
) -> None:
    _, create, run = _calendar_events(mock_bot, [], choices=[])

    assert run["status"] == "finished"
    mock_bot.request_user_choice.assert_not_awaited()
    create.assert_not_awaited()


# -- pictures ----------------------------------------------------------------------

JPEG = b"\xff\xd8\xff an invitation"
WITH_PICTURES = [
    _message("m1", "Anyone free on Friday?", T - 7200),
    _message("p0", "", T - 3600, picture="image/jpeg"),
    _message("p1", "", T, picture="image/jpeg"),
    _message("m2", "Who's coming?", T + 30),
    _message("p2", "Party at 5", T + 60, sender="Noam", picture="image/png"),
]


def test_a_trigger_without_pictures_reads_the_words_only() -> None:
    events, _ = chat_events(WITH_PICTURES, _cursor(T - 60), UTC, NOW)

    (family,) = events
    # A message that is only a picture is not there, and a caption is text.
    assert [m.id for m in family.messages] == ["m2", "p2"]
    assert family.text == (
        "[2026-12-12 18:00] Dana Levi: Who's coming?\n"
        "[2026-12-12 18:01] Noam: Party at 5"
    )
    assert family.pictures == []


def test_a_trigger_with_pictures_gives_them_and_marks_their_messages() -> None:
    kept = {"p0": JPEG + b"0", "p1": JPEG + b"1", "p2": b"\x89PNG party"}

    events, _ = chat_events(
        WITH_PICTURES, _cursor(T - 60), UTC, NOW, picture=lambda m: kept.get(m.id)
    )

    (family,) = events
    assert [m.id for m in family.messages] == ["p1", "m2", "p2"]
    assert family.text == (
        "[2026-12-12 18:00] Dana Levi: (picture 1)\n"
        "[2026-12-12 18:00] Dana Levi: Who's coming?\n"
        "[2026-12-12 18:01] Noam: (picture 2) Party at 5"
    )
    assert [m.picture for m in family.messages] == [1, 0, 2]
    assert [(f.name, f.type, f.data) for f in family.pictures] == [
        ("picture 1.jpg", "image/jpeg", JPEG + b"1"),
        ("picture 2.png", "image/png", b"\x89PNG party"),
    ]
    # An earlier picture is said to be there, and does not come along.
    assert family.earlier == (
        "[2026-12-12 16:00] Dana Levi: Anyone free on Friday?\n"
        "[2026-12-12 17:00] Dana Levi: (picture)"
    )


def test_an_event_carries_a_few_pictures_at_most() -> None:
    many = [_message(f"p{n:02}", "", T + n, picture="image/jpeg") for n in range(12)]

    events, _ = chat_events(many, _cursor(T - 60), UTC, NOW, picture=lambda m: JPEG)

    (family,) = events
    assert len(family.pictures) == 10
    assert family.text.splitlines()[9].endswith("(picture 10)")
    assert family.text.splitlines()[10].endswith(": (picture)")


def test_a_poll_with_pictures_gives_those_that_are_kept() -> None:
    found, _, _ = _poll(WITH_PICTURES, _cursor(T - 60), pictures={"p1": JPEG})

    (family,) = found.events
    assert [m.id for m in family.messages] == ["p1", "m2", "p2"]
    # The picture of p2 is not kept: its caption is still there.
    assert [f.data for f in family.pictures] == [JPEG]
    assert family.text.splitlines()[2].endswith("Noam: (picture) Party at 5")


@patch_user_interaction("spanreed.workflows.engine")
def test_the_recipe_gives_claude_the_pictures_of_the_messages(
    mock_bot: AsyncMock,
) -> None:
    invite = _message("p1", "", T + 120, picture="image/jpeg")

    claude, _, run = _calendar_events(
        mock_bot, [], [], messages=FAMILY_CHAT + [invite], pictures={"p1": JPEG}
    )

    assert run["status"] == "finished"
    call = claude.ask.await_args_list[0]
    assert "[2026-12-12 18:02] Dana Levi: (picture 1)" in call.args[0]
    assert [(f.name, f.data) for f in call.kwargs["files"]] == [("picture 1.jpg", JPEG)]
    assert "(picture 1)" in call.kwargs["instructions"]
