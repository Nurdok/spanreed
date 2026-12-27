import asyncio
import contextlib
import json
import pathlib
import tempfile
from typing import Any, Iterator
from unittest.mock import AsyncMock, patch

import pytest

from spanreed.apis import whatsapp
from spanreed.apis.whatsapp import (
    Chat,
    NotPaired,
    Session,
    UserConfig,
    WhatsApp,
    WhatsAppError,
    WhatsAppPlugin,
    ask_about_new_chats,
    picture_of,
    pictures_dir,
    raw_from_event,
    raws_from_history,
    session_path,
    text_of,
)
from spanreed.apis.whatsapp_test_utils import (
    DANA,
    FAMILY,
    NOAM,
    FakeClient,
    history,
    message,
    picture,
)
from spanreed.plugin import Plugin
from spanreed.test_utils import FakeRedis, mock_user_find_by_id

PATH = pathlib.Path(tempfile.mkdtemp()) / "whatsapp" / "user-4.db"
T = 1_800_000_000
GROUPS = {FAMILY: "Family"}
NOAM_CLASS = "120363000000000002@g.us"
CONTACTS = {DANA: "Dana Levi"}


@pytest.fixture
def redis(tmp_path: pathlib.Path) -> Iterator[FakeRedis]:
    fake = FakeRedis()
    WhatsApp._locks.clear()
    with patch("spanreed.apis.whatsapp.redis_api", new=fake), patch(
        "spanreed.plugin.redis_api", new=fake
    ), patch.dict("os.environ", {"SPANREED_DATA_DIR": str(tmp_path)}), patch.multiple(
        "spanreed.apis.whatsapp", QUIET_S=0.01, SYNC_TIMEOUT_S=0.2, SETUP_DRAIN_S=0.2
    ), patch(
        "spanreed.apis.whatsapp.time.time", return_value=float(T + 100)
    ):
        yield fake


def _with(client: FakeClient) -> Any:
    """Make the next connection use a stand-in for the library."""
    return patch("spanreed.apis.whatsapp._new_client", new=client)


async def _held(
    client: FakeClient, keep: Any = lambda chat, history: True
) -> list[Any]:
    """Connect to a stand-in, and return the messages it hands over."""
    async with Session(PATH.parent.parent / "x.db", client) as session:
        await session.drain(quiet_s=0.01, max_s=1)
        return await session.messages(keep)


# -- reading what WhatsApp sends ---------------------------------------------------


def test_the_words_of_a_message_are_its_text_or_its_caption() -> None:
    plain = message("1", DANA, "Dinner on Friday?").Message
    assert text_of(plain) == "Dinner on Friday?"

    reply = type(plain)()
    reply.extendedTextMessage.text = "Yes, 8 at ours"
    assert text_of(reply) == "Yes, 8 at ours"

    picture = type(plain)()
    picture.imageMessage.caption = "The invitation"
    assert text_of(picture) == "The invitation"

    vanishing = type(plain)()
    vanishing.ephemeralMessage.message.conversation = "See you at 8"
    assert text_of(vanishing) == "See you at 8"

    sticker = type(plain)()
    sticker.stickerMessage.mimetype = "image/webp"
    assert text_of(sticker) == ""


def test_a_message_that_arrives_is_read_without_the_device_of_its_sender() -> None:
    event = message(
        "m1", FAMILY, " Dinner on Friday? ", sender=DANA, at=T, push_name="Dana"
    )

    raw = raw_from_event(event)

    assert raw is not None
    assert (raw.id, raw.chat_id, raw.sender_id) == ("m1", FAMILY, DANA)
    assert (raw.push_name, raw.from_me, raw.timestamp) == ("Dana", False, T)
    assert raw.text == "Dinner on Friday?"


def test_a_time_in_milliseconds_is_read_as_seconds() -> None:
    raw = raw_from_event(message("m1", DANA, "Hi", at=T * 1000 + 250))

    assert raw is not None and raw.timestamp == T


def test_a_message_without_words_or_a_status_is_not_a_message() -> None:
    sticker = message("m1", DANA, "")
    sticker.Message.stickerMessage.mimetype = "image/webp"
    status = message("m2", "status@broadcast", "Look at this", sender=DANA)

    assert raw_from_event(sticker) is None
    assert raw_from_event(status) is None


def test_the_history_that_the_phone_sends_is_read_as_messages() -> None:
    event = history(
        FAMILY, ("h1", DANA, "Dinner on Friday?", T), ("h2", "", "Yes!", T + 60)
    )
    direct = history(DANA, ("h3", DANA, "Call me", T))

    first, second = raws_from_history(event)
    (third,) = raws_from_history(direct)

    assert (first.id, first.chat_id, first.sender_id, first.from_me) == (
        "h1",
        FAMILY,
        DANA,
        False,
    )
    assert (second.from_me, second.text, second.timestamp) == (True, "Yes!", T + 60)
    # In a chat with one person, what is not mine is theirs.
    assert (third.chat_id, third.sender_id) == (DANA, DANA)


# -- which chats are wanted --------------------------------------------------------


def test_a_chat_is_written_as_its_name_or_as_a_phone_number() -> None:
    family = Chat(FAMILY, "Family  Dinner", True)
    dana = Chat(DANA, "Dana Levi", False, "972501111111")

    assert family.is_one_of(["family dinner"])
    assert not family.is_one_of(["Family", ""])
    assert dana.is_one_of(["Work", " dana  levi "])
    assert dana.is_one_of(["+972 50-111-1111"])
    # A few digits are not a phone number, and a name is not matched by them.
    assert not dana.is_one_of(["972", "Dana"])
    assert not Chat("1@lid", "2", False).is_one_of([""])


# -- a connection ------------------------------------------------------------------


def test_a_linked_device_gets_what_it_missed_with_names(redis: FakeRedis) -> None:
    client = FakeClient(
        groups=GROUPS,
        contacts=CONTACTS,
        arrives=(
            message("m2", FAMILY, "Yes, 8 at ours", sender=NOAM, at=T + 60),
            message("m1", FAMILY, "Dinner on Friday?", sender=DANA, at=T),
            message("m3", DANA, "Bring wine", at=T + 120),
            message("m4", DANA, "Will do", at=T + 180, from_me=True),
            message("m5", FAMILY, "Great", sender=NOAM, at=T + 240, push_name="Noam"),
        ),
    )

    found = asyncio.run(_held(client))

    assert [(m.id, m.chat, m.sender, m.text) for m in found] == [
        ("m1", "Family", "Dana Levi", "Dinner on Friday?"),
        # Not in the contacts: the name they gave themselves, which came
        # with a later message.
        ("m2", "Family", "Noam", "Yes, 8 at ours"),
        ("m3", "Dana Levi", "Dana Levi", "Bring wine"),
        ("m4", "Dana Levi", "Me", "Will do"),
        ("m5", "Family", "Noam", "Great"),
    ]
    assert [m.is_group for m in found] == [True, True, False, False, True]
    assert client.stopped.is_set()


def test_only_the_chats_to_keep_come_out_and_the_rest_is_forgotten(
    redis: FakeRedis,
) -> None:
    client = FakeClient(
        groups=GROUPS,
        contacts=CONTACTS,
        arrives=(
            message("m1", FAMILY, "Dinner on Friday?", sender=DANA),
            message("m2", DANA, "A secret"),
        ),
    )

    async def scenario() -> tuple[list[Any], list[Any]]:
        async with Session(PATH, client) as session:
            await session.drain(quiet_s=0.01, max_s=1)
            first = await session.messages(lambda chat, history: chat.is_group)
            return first, await session.messages(lambda chat, history: True)

    with patch.object(pathlib.Path, "mkdir"):
        kept, left = asyncio.run(scenario())

    assert [m.id for m in kept] == ["m1"]
    assert left == []


def test_a_person_whose_number_whatsapp_hides_is_found_by_it(redis: FakeRedis) -> None:
    hidden = "11112222@lid"
    client = FakeClient(
        phones={hidden: DANA}, arrives=(message("m1", hidden, "Hi", push_name="D"),)
    )

    async def scenario() -> dict[str, Chat]:
        async with Session(PATH, client) as session:
            await session.drain(quiet_s=0.01, max_s=1)
            return await session.chats()

    with patch.object(pathlib.Path, "mkdir"):
        chats = asyncio.run(scenario())

    assert chats[hidden].phone == "972501111111"
    assert chats[hidden].is_one_of(["+972 50 111 1111"])


def test_a_device_that_whatsapp_does_not_know_is_not_paired(redis: FakeRedis) -> None:
    client = FakeClient(linked=False, groups=GROUPS)

    async def scenario() -> tuple[bool, dict[str, Chat]]:
        async with Session(PATH, client) as session:
            return session.paired, await session.chats()

    with patch.object(pathlib.Path, "mkdir"):
        paired, chats = asyncio.run(scenario())

    # Nothing is asked about the account of a stranger.
    assert (paired, chats) == (False, {})
    assert client.stopped.is_set()


def test_pairing_gives_a_code_and_waits_for_the_phone(redis: FakeRedis) -> None:
    client = FakeClient(linked=False)

    async def scenario() -> tuple[str, bool]:
        async with Session(PATH, client) as session:
            code = await session.pair("972501111111")
            return code, await session.wait_paired(timeout=1)

    with patch.object(pathlib.Path, "mkdir"):
        assert asyncio.run(scenario()) == ("ABCD-1234", True)
    assert client.paired_with == ["972501111111"]


def test_a_code_that_is_not_entered_in_time_pairs_nothing(redis: FakeRedis) -> None:
    client = FakeClient(linked=False, pairs=False)

    async def scenario() -> bool:
        async with Session(PATH, client) as session:
            await session.pair("972501111111")
            return await session.wait_paired(timeout=0.05)

    with patch.object(pathlib.Path, "mkdir"):
        assert asyncio.run(scenario()) is False


def test_a_whatsapp_that_does_not_answer_fails_and_disconnects(
    redis: FakeRedis,
) -> None:
    client = FakeClient(answers=False)

    async def scenario() -> None:
        async with Session(PATH, client):
            pass

    with patch.object(pathlib.Path, "mkdir"), patch(
        "spanreed.apis.whatsapp.CONNECT_TIMEOUT_S", 0.05
    ):
        with pytest.raises(WhatsAppError, match="did not answer in time"):
            asyncio.run(scenario())
    assert client.stopped.is_set()


# -- what is kept ------------------------------------------------------------------


def _whatsapp() -> WhatsApp:
    return WhatsApp(mock_user_find_by_id(4))


def test_a_sync_keeps_the_wanted_chats_and_the_names_of_all(redis: FakeRedis) -> None:
    client = FakeClient(
        groups={**GROUPS, "120363000000000002@g.us": "Work"},
        contacts=CONTACTS,
        arrives=(
            message("m1", FAMILY, "Dinner on Friday?", sender=DANA, at=T),
            message("m2", DANA, "A secret", at=T),
            history(FAMILY, ("h1", DANA, "Before", T - 3600)),
        ),
    )

    async def scenario() -> tuple[int, list[Any], list[Chat]]:
        config = UserConfig(chats=["family"], ignored=["Dana Levi"])
        kept = await _whatsapp().sync(config)
        return kept, await _whatsapp().messages(), await _whatsapp().known_chats()

    with _with(client):
        kept, messages, chats = asyncio.run(scenario())

    assert kept == 2
    assert [(m.id, m.chat, m.text) for m in messages] == [
        ("h1", "Family", "Before"),
        ("m1", "Family", "Dinner on Friday?"),
    ]
    # Nothing of the ignored chat is stored, only that it is there.
    assert "A secret" not in json.dumps(redis.hashes)
    assert [(c.name, c.is_group) for c in chats] == [
        ("Family", True),
        ("Work", True),
        ("Dana Levi", False),
    ]
    # The keys of the device are kept for the user, in the data folder.
    assert client.path == str(session_path(4))
    assert client.path.endswith("/whatsapp/user-4.db")
    assert pathlib.Path(client.path).parent.is_dir()


def test_a_message_that_comes_twice_is_kept_once(redis: FakeRedis) -> None:
    arrives = (message("m1", FAMILY, "Dinner on Friday?", sender=DANA, at=T),)

    async def scenario() -> list[Any]:
        for _ in range(2):
            with _with(FakeClient(groups=GROUPS, arrives=arrives)):
                await _whatsapp().sync(UserConfig(chats=["Family"]))
        return await _whatsapp().messages()

    assert [m.id for m in asyncio.run(scenario())] == ["m1"]


def test_messages_are_forgotten_after_two_weeks(redis: FakeRedis) -> None:
    old = T + 100 - whatsapp.KEEP_S - 1
    client = FakeClient(
        groups=GROUPS,
        arrives=(
            message("old", FAMILY, "Long ago", sender=DANA, at=old),
            message("new", FAMILY, "Just now", sender=DANA, at=T),
        ),
    )

    async def scenario() -> list[Any]:
        await _whatsapp().sync(UserConfig(chats=["Family"]))
        return await _whatsapp().messages()

    with _with(client):
        assert [m.id for m in asyncio.run(scenario())] == ["new"]


def test_a_new_chat_waits_with_what_arrived_and_without_its_history(
    redis: FakeRedis,
) -> None:
    client = FakeClient(
        groups=GROUPS,
        contacts=CONTACTS,
        arrives=(
            history(FAMILY, ("h1", DANA, "Before", T - 3600)),
            message("m1", FAMILY, "Dinner on Friday?", sender=DANA, at=T),
            message("m2", DANA, "Bring wine", at=T + 1),
        ),
    )
    config = UserConfig(ignored=["Dana Levi"])

    async def scenario() -> tuple[list[Any], list[Chat], list[Any]]:
        await _whatsapp().sync(config)
        return (
            await _whatsapp().messages(),
            await _whatsapp().waiting(config),
            await _whatsapp().messages_to_read(config),
        )

    with _with(client):
        kept, waiting, to_read = asyncio.run(scenario())

    assert [m.id for m in kept] == ["m1"]
    assert [chat.name for chat in waiting] == ["Family"]
    assert to_read == []


def test_a_reaction_goes_to_a_kept_message_and_what_arrives_meanwhile_is_kept(
    redis: FakeRedis,
) -> None:
    lid = "186955815997495@lid"
    first = FakeClient(
        groups=GROUPS,
        arrives=(message("m1", FAMILY, "Listen to this", sender=lid, at=T),),
    )
    second = FakeClient(
        groups=GROUPS,
        arrives=(message("m2", FAMILY, "And this", sender=lid, at=T + 60),),
    )
    config = UserConfig(chats=["Family"])

    async def scenario() -> tuple[Any, list[str]]:
        with _with(first):
            await _whatsapp().sync(config)
        with _with(second):
            reacted = await _whatsapp().react(config, " m1 ", "✅")
        return reacted, [m.id for m in await _whatsapp().messages()]

    reacted, kept = asyncio.run(scenario())

    # In a group, the reaction names who sent the message, without a device.
    assert second.reactions == [(FAMILY, lid, "m1", "✅")]
    assert (reacted.chat, reacted.text) == ("Family", "Listen to this")
    assert second.stopped.is_set()
    assert kept == ["m1", "m2"]


def test_a_reaction_in_a_group_names_a_sender_kept_by_phone_number_by_their_lid(
    redis: FakeRedis,
) -> None:
    # The phone knows the messages of others in a group by their LID: a
    # reaction that names the sender by phone number lands on no message.
    lid = "186955815997495@lid"
    client = FakeClient(
        groups=GROUPS,
        arrives=(
            message("m1", FAMILY, "Listen to this", sender=DANA, at=T),
            message("m2", FAMILY, "And this", sender=NOAM, at=T + 1),
        ),
    )
    client.lids = {DANA: lid}
    config = UserConfig(chats=["Family"])

    async def scenario() -> None:
        await _whatsapp().sync(config)
        await _whatsapp().react(config, "m1", "✅")
        # Noam's LID is not known: the phone number is all there is.
        await _whatsapp().react(config, "m2", "✅")

    with _with(client):
        asyncio.run(scenario())

    assert client.reactions == [
        (FAMILY, lid, "m1", "✅"),
        (FAMILY, NOAM, "m2", "✅"),
    ]


def test_a_reaction_to_a_message_of_a_person_or_of_the_user_names_its_sender(
    redis: FakeRedis,
) -> None:
    me = "972509999999@s.whatsapp.net"
    client = FakeClient(
        contacts=CONTACTS,
        arrives=(
            message("m1", DANA, "Listen to this", at=T),
            message("m2", DANA, "I will", sender=me, from_me=True, at=T + 1),
        ),
    )
    config = UserConfig(chats=["Dana Levi"])

    async def scenario() -> None:
        await _whatsapp().sync(config)
        await _whatsapp().react(config, "m1", "✅")
        await _whatsapp().react(config, "m2", "")

    with _with(client):
        asyncio.run(scenario())

    assert client.reactions == [(DANA, DANA, "m1", "✅"), (DANA, me, "m2", "")]


def test_a_reaction_needs_a_kept_message_of_a_chat_that_is_read(
    redis: FakeRedis,
) -> None:
    client = FakeClient(
        groups=GROUPS,
        contacts=CONTACTS,
        arrives=(
            message("m1", FAMILY, "Listen to this", sender=DANA, at=T),
            message("m2", NOAM, "Hello", at=T),
        ),
    )
    config = UserConfig(chats=["Family"])

    async def scenario() -> list[str]:
        await _whatsapp().sync(config)
        said = []
        # One that was never kept, and one of a chat that waits to be asked about.
        for message_id in ("m9", "m2"):
            with pytest.raises(WhatsAppError) as error:
                await _whatsapp().react(config, message_id, "✅")
            said.append(str(error.value))
        return said

    with _with(client):
        said = asyncio.run(scenario())

    assert client.connections == 1
    assert client.reactions == []
    assert said[0].startswith("No message with the id “m9” is kept.")
    assert "of the last 14 days" in said[0]


def test_a_message_that_was_kept_without_its_sender_cannot_be_reacted_to(
    redis: FakeRedis,
) -> None:
    client = FakeClient(groups=GROUPS)
    config = UserConfig(chats=["Family"])
    old = {
        "id": "m1",
        "chat_id": FAMILY,
        "chat": "Family",
        "is_group": True,
        "sender": "Dana Levi",
        "from_me": False,
        "timestamp": T,
        "text": "Listen to this",
    }

    async def scenario() -> None:
        await redis.hset("whatsapp:messages:user_id=4", mapping={"m1": json.dumps(old)})
        await redis.hset(
            "whatsapp:chats:user_id=4",
            mapping={
                FAMILY: json.dumps({"id": FAMILY, "name": "Family", "is_group": True})
            },
        )
        await _whatsapp().react(config, "m1", "✅")

    with _with(client), pytest.raises(WhatsAppError, match="kept before"):
        asyncio.run(scenario())

    assert client.connections == 0


def test_a_reaction_that_whatsapp_refuses_or_a_device_that_is_unlinked_fails(
    redis: FakeRedis,
) -> None:
    linked = FakeClient(
        groups=GROUPS,
        arrives=(message("m1", FAMILY, "Listen to this", sender=DANA, at=T),),
    )
    config = UserConfig(chats=["Family"])

    async def scenario() -> None:
        with _with(linked):
            await _whatsapp().sync(config)
            linked.takes_reactions = False
            with pytest.raises(WhatsAppError, match="not-authorized"):
                await _whatsapp().react(config, "m1", "✅")
        assert linked.stopped.is_set()
        with _with(FakeClient(linked=False)), pytest.raises(NotPaired):
            await _whatsapp().react(config, "m1", "✅")

    asyncio.run(scenario())


def test_a_message_goes_to_a_known_chat_by_name_and_what_arrives_is_kept(
    redis: FakeRedis,
) -> None:
    first = FakeClient(groups={FAMILY: "Family", NOAM_CLASS: "כיתה א׳3"})
    second = FakeClient(
        groups={FAMILY: "Family", NOAM_CLASS: "כיתה א׳3"},
        arrives=(message("m2", FAMILY, "And this", sender=DANA, at=T + 60),),
    )
    # The class group is not one that the user reads.
    config = UserConfig(chats=["Family"])

    async def scenario() -> tuple[Any, str, list[str]]:
        with _with(first):
            await _whatsapp().sync(config)
        with _with(second):
            chat, message_id = await _whatsapp().send(
                config, "  כיתה  א׳3 ", "חשבון: עמוד 12"
            )
        return chat, message_id, [m.id for m in await _whatsapp().messages()]

    chat, message_id, kept = asyncio.run(scenario())

    assert second.sent == [(NOAM_CLASS, "חשבון: עמוד 12")]
    assert (chat.name, message_id) == ("כיתה א׳3", "sent-1")
    assert second.stopped.is_set()
    assert kept == ["m2"]


def test_a_message_needs_text_and_one_known_chat_of_its_name(
    redis: FakeRedis,
) -> None:
    client = FakeClient(groups={FAMILY: "Family", NOAM_CLASS: "family"})
    config = UserConfig(chats=["Family"])

    async def scenario() -> None:
        with _with(client):
            await _whatsapp().sync(config)
            connections = client.connections
            with pytest.raises(WhatsAppError, match="nothing to send"):
                await _whatsapp().send(config, "Family", "  ")
            with pytest.raises(WhatsAppError, match="No chat named “Work”"):
                await _whatsapp().send(config, "Work", "Hi")
            with pytest.raises(WhatsAppError, match="More than one chat"):
                await _whatsapp().send(config, "Family", "Hi")
            assert client.connections == connections

    asyncio.run(scenario())
    assert client.sent == []


def test_a_message_that_whatsapp_refuses_or_a_device_that_is_unlinked_fails(
    redis: FakeRedis,
) -> None:
    linked = FakeClient(groups=GROUPS)
    config = UserConfig(chats=["Family"])

    async def scenario() -> None:
        with _with(linked):
            await _whatsapp().sync(config)
            linked.takes_reactions = False
            with pytest.raises(WhatsAppError, match="did not take the message"):
                await _whatsapp().send(config, "Family", "Hi")
        assert linked.stopped.is_set()
        with _with(FakeClient(linked=False)), pytest.raises(NotPaired):
            await _whatsapp().send(config, "Family", "Hi")

    asyncio.run(scenario())


def test_a_group_without_a_name_keeps_the_one_it_had_or_is_not_asked_about(
    redis: FakeRedis,
) -> None:
    other = "120363000000000009@g.us"
    arrives = (
        message("m1", FAMILY, "Dinner on Friday?", sender=DANA, at=T),
        message("m2", other, "Hello", sender=DANA, at=T),
    )

    async def scenario() -> tuple[list[str], list[str]]:
        with _with(FakeClient(groups=GROUPS, arrives=arrives[:1])):
            await _whatsapp().sync(UserConfig())
        # WhatsApp names no group this time.
        with _with(FakeClient(arrives=arrives)):
            await _whatsapp().sync(UserConfig())
        return (
            [m.chat for m in await _whatsapp().messages()],
            [chat.name for chat in await _whatsapp().waiting(UserConfig())],
        )

    chats, waiting = asyncio.run(scenario())

    assert chats == ["Family", other]
    assert waiting == ["Family"]


def test_a_chat_that_is_ignored_is_forgotten(redis: FakeRedis) -> None:
    client = FakeClient(
        groups=GROUPS,
        contacts=CONTACTS,
        arrives=(
            message("m1", FAMILY, "Dinner on Friday?", sender=DANA, at=T),
            message("m2", DANA, "Bring wine", at=T),
        ),
    )

    async def scenario() -> list[Any]:
        await _whatsapp().sync(UserConfig(chats=["Family", "Dana Levi"]))
        await _whatsapp().forget_ignored(UserConfig(ignored=["Family"]))
        return await _whatsapp().messages()

    with _with(client):
        assert [m.id for m in asyncio.run(scenario())] == ["m2"]


def test_a_sync_of_a_device_that_was_unlinked_says_so(redis: FakeRedis) -> None:
    redis.strings["whatsapp:paired:user_id=4"] = "1"

    async def scenario() -> bool:
        with pytest.raises(NotPaired, match="Set up the WhatsApp plugin"):
            await _whatsapp().sync(UserConfig(chats=["Family"]))
        return await _whatsapp().is_paired()

    with _with(FakeClient(linked=False)):
        assert asyncio.run(scenario()) is False


# -- setting the plugin up ---------------------------------------------------------


def _bot(typed: tuple[str, ...] = (), chosen: tuple[int, ...] = ()) -> AsyncMock:
    """Return a conversation with a user who types and chooses these."""
    bot = AsyncMock()
    bot.request_user_input = AsyncMock(side_effect=list(typed))
    bot.request_user_choice = AsyncMock(side_effect=list(chosen))
    bot.user_interaction = lambda: contextlib.nullcontext()
    return bot


def _set_up(
    redis: FakeRedis, client: FakeClient, *typed: str, chosen: tuple[int, ...] = ()
) -> AsyncMock:
    """Set the plugin up for user 4, who types and chooses these answers."""
    bot = _bot(typed, chosen)
    with _with(client), patch(
        "spanreed.apis.whatsapp.UserInteractionApi.for_user",
        new=AsyncMock(return_value=bot),
    ):
        asyncio.run(WhatsAppPlugin.ask_for_user_config(mock_user_find_by_id(4)))
    return bot


def _said(bot: AsyncMock) -> list[str]:
    return [call.args[0] for call in bot.send_message.await_args_list]


def _config(redis: FakeRedis) -> Any:
    (raw,) = [v for k, v in redis.strings.items() if k.startswith("config:plugin")]
    return json.loads(raw)


def test_the_plugin_publishes_the_blocks() -> None:
    Plugin.reset_registry()
    plugin = WhatsAppPlugin()

    assert (plugin.name(), plugin.canonical_name()) == ("WhatsApp", "whatsapp")
    assert plugin.has_user_config() is True
    assert plugin.get_config_class() is UserConfig
    assert [block.id for block in plugin.blocks()] == [
        "whatsapp.new-messages",
        "whatsapp.list-chats",
        "whatsapp.react",
        "whatsapp.send-message",
    ]


def test_setting_up_links_the_device_and_keeps_nothing(redis: FakeRedis) -> None:
    client = FakeClient(
        linked=False,
        groups=GROUPS,
        contacts=CONTACTS,
        arrives=(history(FAMILY, ("h1", DANA, "Dinner on Friday?", T)),),
    )

    bot = _set_up(redis, client, "+972 50-111-1111")

    (phone_question,) = [
        call.args[0] for call in bot.request_user_input.await_args_list
    ]
    assert "there is a risk" in phone_question and "bans the account" in phone_question
    assert "within two minutes" in phone_question
    assert client.paired_with == ["972501111111"]
    # The code is asked for on a connection opened after the number is known:
    # one that waited for the number would close before the code is entered.
    assert (client.connections, client.paired_on) == (1, [1])
    said = _said(bot)
    assert "Link with phone number instead" in said[0] and "ABCD-1234" in said[0]
    assert said[-1].startswith("Linked. When a message comes in a chat")
    assert redis.strings["whatsapp:paired:user_id=4"] == "1"
    # No chat is read yet, and nothing of the phone's history is kept.
    assert asyncio.run(_whatsapp().messages()) == []
    bot.request_user_choice.assert_not_awaited()


def test_setting_up_a_linked_device_says_what_is_read(redis: FakeRedis) -> None:
    redis.strings["whatsapp:paired:user_id=4"] = "1"
    redis.strings["config:plugin:name=whatsapp:user_id=4"] = json.dumps(
        {"chats": ["Family"], "ignored": ["Work", "Dana Levi"]}
    )
    client = FakeClient(groups=GROUPS)

    bot = _set_up(redis, client, chosen=(0,))

    (question,) = [call.args[0] for call in bot.request_user_choice.await_args_list]
    assert "Spanreed reads: Family. It ignores 2 chats." in question
    assert client.paired_with == []
    assert _config(redis) == {"chats": ["Family"], "ignored": ["Work", "Dana Levi"]}


def test_setting_up_a_linked_device_can_forget_the_answers(redis: FakeRedis) -> None:
    redis.strings["whatsapp:paired:user_id=4"] = "1"
    redis.strings["config:plugin:name=whatsapp:user_id=4"] = json.dumps(
        {"chats": ["Family"], "ignored": ["Work"]}
    )

    bot = _set_up(redis, FakeClient(groups=GROUPS), chosen=(1,))

    assert _config(redis) == {"chats": [], "ignored": []}
    assert _said(bot)[-1].startswith("Forgotten.")


def test_setting_up_a_device_that_was_unlinked_links_it_again(redis: FakeRedis) -> None:
    redis.strings["whatsapp:paired:user_id=4"] = "1"
    client = FakeClient(linked=False)

    bot = _set_up(redis, client, "972501111111")

    assert client.paired_on == [2]
    assert _said(bot)[-1].startswith("Linked.")
    assert redis.strings["whatsapp:paired:user_id=4"] == "1"


# -- asking about new chats ------------------------------------------------------


def _ask(redis: FakeRedis, *chosen: int) -> AsyncMock:
    """Ask user 4, who chooses these, about the chats that wait."""
    bot = _bot(chosen=chosen)
    with patch(
        "spanreed.apis.whatsapp.UserInteractionApi.for_user",
        new=AsyncMock(return_value=bot),
    ):
        asyncio.run(ask_about_new_chats(mock_user_find_by_id(4)))
    return bot


def test_each_new_chat_is_asked_about_once_and_the_answer_is_kept(
    redis: FakeRedis,
) -> None:
    client = FakeClient(
        groups=GROUPS,
        contacts=CONTACTS,
        arrives=(
            message("m1", FAMILY, "Dinner on Friday?", sender=DANA, at=T),
            message("m2", DANA, "A secret", at=T + 1),
            message("m3", FAMILY, "Yes", sender=NOAM, at=T + 2),
        ),
    )
    with _with(client):
        asyncio.run(_whatsapp().sync(UserConfig()))

    bot = _ask(redis, 0, 1)

    questions = [call.args[0] for call in bot.request_user_choice.await_args_list]
    assert questions == [
        "WhatsApp: a message came in the group “Family”. Should Spanreed read "
        "this chat? 1 more to ask about.",
        "WhatsApp: a message came in the chat with “Dana Levi”. Should Spanreed "
        "read this chat?",
    ]
    assert bot.request_user_choice.await_args_list[0].args[1] == [
        "Read it",
        "Ignore it",
    ]
    assert _config(redis) == {"chats": ["Family"], "ignored": ["Dana Levi"]}
    # What waited in the chat to read is there, and of the other nothing.
    assert [m.id for m in asyncio.run(_whatsapp().messages())] == ["m1", "m3"]
    # Nothing is left to ask.
    assert _ask(redis).request_user_choice.await_count == 0


def test_asking_that_fails_leaves_the_chat_to_be_asked_about_again(
    redis: FakeRedis,
) -> None:
    client = FakeClient(
        groups=GROUPS,
        arrives=(message("m1", FAMILY, "Dinner on Friday?", sender=DANA, at=T),),
    )
    with _with(client):
        asyncio.run(_whatsapp().sync(UserConfig()))

    # The user has no answer to give: the question fails.
    _ask(redis)

    assert [m.id for m in asyncio.run(_whatsapp().messages())] == ["m1"]
    assert "config:plugin:name=whatsapp:user_id=4" not in redis.strings


def test_setting_up_with_something_that_is_no_number_links_nothing(
    redis: FakeRedis,
) -> None:
    client = FakeClient(linked=False)

    bot = _set_up(redis, client, "later")

    assert _said(bot) == ["That is not a phone number. Nothing was linked."]
    assert client.paired_with == []
    assert "whatsapp:paired:user_id=4" not in redis.strings


def test_setting_up_without_entering_the_code_says_to_try_again(
    redis: FakeRedis,
) -> None:
    client = FakeClient(linked=False, pairs=False)

    with patch("spanreed.apis.whatsapp.PAIR_TIMEOUT_S", 0.05):
        bot = _set_up(redis, client, "972501111111")

    assert _said(bot)[-1].startswith("The code was not entered in time.")
    assert "whatsapp:paired:user_id=4" not in redis.strings


def test_setting_up_while_whatsapp_does_not_answer_says_so(redis: FakeRedis) -> None:
    with patch("spanreed.apis.whatsapp.CONNECT_TIMEOUT_S", 0.05):
        bot = _set_up(redis, FakeClient(answers=False), "972501111111")

    assert _said(bot) == [
        "WhatsApp can't be set up now: WhatsApp did not answer in time."
    ]


def test_a_group_that_whatsapp_names_with_nothing_is_not_asked_about(
    redis: FakeRedis,
) -> None:
    nameless = "120363000000000009@g.us"
    client = FakeClient(
        groups={**GROUPS, nameless: ""},
        arrives=(
            message("m1", nameless, "Hello", sender=DANA, at=T),
            message("m2", FAMILY, "Dinner on Friday?", sender=DANA, at=T + 1),
        ),
    )
    with _with(client):
        asyncio.run(_whatsapp().sync(UserConfig()))

    chats = {c.id: c.name for c in asyncio.run(_whatsapp().known_chats())}
    bot = _ask(redis, 1)

    # It goes by its id, which says it has no name, and only Family is asked.
    assert chats[nameless] == nameless
    questions = [call.args[0] for call in bot.request_user_choice.await_args_list]
    assert questions == [
        "WhatsApp: a message came in the group “Family”. Should Spanreed read "
        "this chat?"
    ]
    assert _config(redis) == {"chats": [], "ignored": ["Family"]}


def test_a_group_that_whatsapp_names_with_nothing_keeps_the_name_it_had(
    redis: FakeRedis,
) -> None:
    arrives = (message("m1", FAMILY, "Dinner on Friday?", sender=DANA, at=T),)

    async def scenario() -> list[str]:
        with _with(FakeClient(groups=GROUPS, arrives=arrives)):
            await _whatsapp().sync(UserConfig())
        with _with(FakeClient(groups={FAMILY: " "}, arrives=arrives)):
            await _whatsapp().sync(UserConfig())
        return [chat.name for chat in await _whatsapp().known_chats()]

    assert asyncio.run(scenario()) == ["Family"]


def test_a_chat_whose_answer_does_not_hold_is_asked_about_once(
    redis: FakeRedis,
) -> None:
    nameless = "120363000000000009@g.us"
    client = FakeClient(
        groups=GROUPS,
        arrives=(message("m1", FAMILY, "Dinner on Friday?", sender=DANA, at=T),),
    )
    with _with(client):
        asyncio.run(_whatsapp().sync(UserConfig()))
    # A chat that the settings can't name: an answer to it never holds.
    stuck = Chat(nameless, "", True)

    async def waiting(self: Any, config: UserConfig) -> list[Chat]:
        return [stuck]

    with patch.object(WhatsApp, "waiting", new=waiting):
        bot = _ask(redis, 0, 0, 0)

    assert bot.request_user_choice.await_count == 1


def test_empty_entries_left_in_the_settings_are_dropped_with_the_next_answer(
    redis: FakeRedis,
) -> None:
    redis.strings["config:plugin:name=whatsapp:user_id=4"] = json.dumps(
        {"chats": ["", "Work"], "ignored": ["", " "]}
    )
    client = FakeClient(
        groups=GROUPS,
        arrives=(message("m1", FAMILY, "Dinner on Friday?", sender=DANA, at=T),),
    )
    with _with(client):
        asyncio.run(_whatsapp().sync(UserConfig()))

    _ask(redis, 0)

    assert _config(redis) == {"chats": ["Work", "Family"], "ignored": []}


NAMELESS = "120363000000000009@g.us"


def _names(client: FakeClient) -> dict[str, str]:
    """Sync once with a stand-in, and return the names of the known chats."""

    async def scenario() -> dict[str, str]:
        await _whatsapp().sync(UserConfig())
        return {c.id: c.name for c in await _whatsapp().known_chats()}

    with _with(client):
        return asyncio.run(scenario())


def test_a_group_without_a_name_goes_by_its_members_as_the_phone_shows_it(
    redis: FakeRedis,
) -> None:
    me = "972500000000@s.whatsapp.net"
    client = FakeClient(
        groups={NAMELESS: ""},
        members={NAMELESS: [me, DANA, NOAM]},
        contacts=CONTACTS,
        me=me,
        arrives=(message("m1", NAMELESS, "Hello", sender=DANA, at=T),),
    )

    names = _names(client)
    bot = _ask(redis, 0)

    # The user is left out, and a member without a contact goes by number.
    assert names[NAMELESS] == "Dana Levi and +972502222222"
    questions = [call.args[0] for call in bot.request_user_choice.await_args_list]
    assert questions == [
        "WhatsApp: a message came in the group “Dana Levi and +972502222222”. "
        "Should Spanreed read this chat?"
    ]
    assert _config(redis) == {"chats": ["Dana Levi and +972502222222"], "ignored": []}
    assert [m.id for m in asyncio.run(_whatsapp().messages())] == ["m1"]


def test_a_large_group_without_a_name_names_a_few_members_and_counts_the_rest(
    redis: FakeRedis,
) -> None:
    others = [f"97250333333{i}@s.whatsapp.net" for i in range(3)]
    client = FakeClient(
        groups={NAMELESS: ""},
        members={NAMELESS: [DANA, NOAM, *others]},
        contacts=CONTACTS,
        arrives=(message("m1", NAMELESS, "Hello", sender=DANA, at=T),),
    )

    assert _names(client)[NAMELESS] == (
        "Dana Levi, +972502222222, +972503333330 and 2 more"
    )


def test_the_announcements_of_a_community_go_by_the_community(
    redis: FakeRedis,
) -> None:
    community = "120363000000000010@g.us"
    elsewhere = "120363000000000011@g.us"
    other = "120363000000000012@g.us"
    client = FakeClient(
        groups={NAMELESS: "", community: "School", other: ""},
        communities={NAMELESS: community, other: elsewhere},
        # The community of the other is not among the user's groups.
        outside={elsewhere: "Building"},
        arrives=(
            message("m1", NAMELESS, "No school tomorrow", sender=DANA, at=T),
            message("m2", other, "Water is off", sender=DANA, at=T),
        ),
    )

    names = _names(client)

    assert names[NAMELESS] == "School announcements"
    assert names[other] == "Building announcements"


def test_a_group_named_from_its_members_keeps_that_name_when_they_change(
    redis: FakeRedis,
) -> None:
    arrives = (message("m1", NAMELESS, "Hello", sender=DANA, at=T),)
    _names(
        FakeClient(
            groups={NAMELESS: ""},
            members={NAMELESS: [DANA]},
            contacts=CONTACTS,
            arrives=arrives,
        )
    )

    names = _names(
        FakeClient(
            groups={NAMELESS: ""},
            members={NAMELESS: [DANA, NOAM]},
            contacts=CONTACTS,
            arrives=arrives,
        )
    )

    # The answer is kept under the name, so the name stays as it was.
    assert names[NAMELESS] == "Dana Levi"


def test_a_group_the_list_leaves_unnamed_takes_its_name_from_asking_for_it(
    redis: FakeRedis,
) -> None:
    client = FakeClient(
        groups={NAMELESS: ""},
        alone={NAMELESS: "Lunch & beer"},
        members={NAMELESS: [DANA, NOAM]},
        contacts=CONTACTS,
        arrives=(message("m1", NAMELESS, "Hello", sender=DANA, at=T),),
    )

    assert _names(client)[NAMELESS] == "Lunch & beer"


def test_messages_go_to_workflows_by_the_name_their_chat_has_now(
    redis: FakeRedis,
) -> None:
    first = (message("m1", NAMELESS, "Lunch on Thursday?", sender=DANA, at=T),)
    later = (message("m2", NAMELESS, "Works for me", sender=NOAM, at=T + 60),)
    config = UserConfig(chats=["Lunch & beer"])

    async def scenario() -> list[tuple[str, str]]:
        # The first message came while WhatsApp gave the group no name.
        with _with(FakeClient(groups={NAMELESS: ""}, arrives=first)):
            await _whatsapp().sync(config)
        with _with(FakeClient(groups={NAMELESS: "Lunch & beer"}, arrives=later)):
            await _whatsapp().sync(config)
        return [(m.id, m.chat) for m in await _whatsapp().messages_to_read(config)]

    assert asyncio.run(scenario()) == [("m1", "Lunch & beer"), ("m2", "Lunch & beer")]


# -- pictures ----------------------------------------------------------------------

JPEG = b"\xff\xd8\xff\xe0 an invitation"


def test_a_picture_is_a_message_even_without_a_caption() -> None:
    plain = message("1", DANA, "").Message
    image = type(plain)()
    image.imageMessage.mimetype = "image/jpeg"
    vanishing = type(plain)()
    vanishing.ephemeralMessage.message.imageMessage.mimetype = "image/png"
    sticker = type(plain)()
    sticker.stickerMessage.mimetype = "image/webp"
    once = type(plain)()
    once.viewOnceMessage.message.imageMessage.mimetype = "image/jpeg"
    marked_once = type(plain)()
    marked_once.imageMessage.viewOnce = True

    assert picture_of(image) is image
    assert picture_of(vanishing) is not None
    # A sticker is no picture, and one to be seen once is not kept.
    assert [picture_of(m) for m in (sticker, once, marked_once)] == [None] * 3

    raw = raw_from_event(picture("p1", FAMILY, sender=DANA, at=T))
    assert raw is not None and (raw.id, raw.text) == ("p1", "")
    assert raw.picture is not None


def test_a_picture_in_the_history_from_the_phone_is_a_message() -> None:
    event = history(FAMILY, ("h1", DANA, "", T))
    event.Data.conversations[0].messages[
        0
    ].message.message.imageMessage.mimetype = "image/jpeg"

    (raw,) = raws_from_history(event)

    assert (raw.id, raw.text) == ("h1", "")
    assert raw.picture is not None


def test_the_picture_of_a_kept_message_is_kept_with_it(redis: FakeRedis) -> None:
    client = FakeClient(
        groups=GROUPS,
        contacts=CONTACTS,
        arrives=(
            picture("p1", FAMILY, sender=DANA, at=T),
            picture("p2", FAMILY, "The invitation", sender=DANA, at=T + 1),
            picture("p3", DANA, at=T + 2),
        ),
    )
    client.downloads = {"p1": JPEG, "p2": JPEG + b"2", "p3": JPEG + b"3"}

    async def scenario() -> list[Any]:
        await _whatsapp().sync(UserConfig(chats=["Family"], ignored=["Dana Levi"]))
        return await _whatsapp().messages()

    with _with(client):
        kept = asyncio.run(scenario())

    assert [(m.id, m.text, m.picture) for m in kept] == [
        ("p1", "", "image/jpeg"),
        ("p2", "The invitation", "image/jpeg"),
    ]
    assert [_whatsapp().picture_of(m) for m in kept] == [JPEG, JPEG + b"2"]
    # Nothing of a chat that is ignored is downloaded or kept.
    assert "p3" not in client.downloaded
    assert sorted(p.name for p in pictures_dir(4).iterdir()) == ["p1", "p2"]
    assert pictures_dir(4).stat().st_mode & 0o777 == 0o700
    assert "an invitation" not in json.dumps(redis.hashes)


def test_a_picture_that_cannot_be_downloaded_leaves_its_caption_only(
    redis: FakeRedis,
) -> None:
    client = FakeClient(
        groups=GROUPS,
        arrives=(
            picture("gone", FAMILY, sender=DANA, at=T),
            picture("captioned", FAMILY, "Party at 5", sender=DANA, at=T + 1),
            picture("huge", FAMILY, "Too big", sender=DANA, at=T + 2, size=6 << 20),
        ),
    )
    client.downloads = {"huge": JPEG}

    async def scenario() -> list[Any]:
        await _whatsapp().sync(UserConfig(chats=["Family"]))
        return await _whatsapp().messages()

    with _with(client):
        kept = asyncio.run(scenario())

    assert [(m.id, m.text, m.picture) for m in kept] == [
        ("captioned", "Party at 5", ""),
        ("huge", "Too big", ""),
    ]
    # A picture that is too large is not even downloaded.
    assert "huge" not in client.downloaded


def test_a_picture_that_comes_again_keeps_the_one_from_before(
    redis: FakeRedis,
) -> None:
    arrives = (picture("p1", FAMILY, "Party", sender=DANA, at=T),)

    async def scenario() -> list[Any]:
        first = FakeClient(groups=GROUPS, arrives=arrives)
        first.downloads = {"p1": JPEG}
        with _with(first):
            await _whatsapp().sync(UserConfig(chats=["Family"]))
        with _with(FakeClient(groups=GROUPS, arrives=arrives)):
            await _whatsapp().sync(UserConfig(chats=["Family"]))
        return await _whatsapp().messages()

    (kept,) = asyncio.run(scenario())

    assert kept.picture == "image/jpeg"
    assert _whatsapp().picture_of(kept) == JPEG


def test_a_picture_goes_with_its_message(redis: FakeRedis) -> None:
    old = T + 100 - whatsapp.KEEP_S + 10
    client = FakeClient(
        groups=GROUPS,
        contacts=CONTACTS,
        arrives=(
            picture("old", FAMILY, sender=DANA, at=old),
            picture("p2", DANA, at=T),
        ),
    )
    client.downloads = {"old": JPEG, "p2": JPEG}

    async def scenario() -> list[Any]:
        await _whatsapp().sync(UserConfig(chats=["Family", "Dana Levi"]))
        with patch("spanreed.apis.whatsapp.time.time", return_value=float(T + 100)):
            await _whatsapp().forget_ignored(UserConfig(ignored=["Dana Levi"]))
        with patch("spanreed.apis.whatsapp.time.time", return_value=float(T + 200)):
            await _whatsapp()._forget_old()
        return await _whatsapp().messages()

    with _with(client):
        assert asyncio.run(scenario()) == []
    assert list(pictures_dir(4).iterdir()) == []
