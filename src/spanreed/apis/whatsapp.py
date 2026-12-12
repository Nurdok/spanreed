"""WhatsApp: a linked device of the user, and the messages of chosen chats.

WhatsApp has no API for the chats of a person. What there is, is what
WhatsApp Web does: a *linked device*, which the phone approves once and
which then receives every message of the account, encrypted for it. This
module is such a device, through ``neonize`` (a wrapper of the Go library
``whatsmeow``, which speaks WhatsApp's protocol). That is not something
WhatsApp allows in its terms of service: an account that does it can be
banned.

The device is not connected all the time. WhatsApp keeps what a linked
device missed and hands it over when the device connects, so ``sync``
connects, takes what is waiting, and disconnects.

**Only the chats that the user chose are kept.** A message of any other
chat is dropped as it arrives, before anything is stored.

On disk, in ``SPANREED_DATA_DIR`` (``~/.spanreed`` unless set):

- ``whatsapp/user-{id}.db``   the keys of the linked device (SQLite)

Redis keys:

- ``whatsapp:paired:user_id={id}``     set while the device is linked
- ``whatsapp:messages:user_id={id}``   hash: message id -> the message
- ``whatsapp:chats:user_id={id}``      hash: chat id -> its name, for choosing
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import logging
import os
import pathlib
import time
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from spanreed.config_form import HELP_KEY
from spanreed.interaction import UserInteractionApi
from spanreed.plugin import Plugin
from spanreed.storage import redis_api
from spanreed.user import User

if TYPE_CHECKING:
    from spanreed.workflows.blocks import Block

_logger = logging.getLogger(__name__)

# How long the messages of the chosen chats are kept.
KEEP_S = 14 * 24 * 60 * 60
# How long to wait for WhatsApp to take the connection.
CONNECT_TIMEOUT_S = 60.0
# How long to wait for WhatsApp to say that what was missed is handed over.
SYNC_TIMEOUT_S = 60.0
# The handing over is done when no message came for this long.
QUIET_S = 8.0
# The longest that one connection takes messages for.
DRAIN_MAX_S = 300.0
# How long the user has to enter the pairing code on the phone. The library
# closes a connection that is not linked 160 seconds after it opens, and a
# code entered after that fails on the phone, so the code is asked for right
# after connecting and the wait ends before the connection does.
PAIR_TIMEOUT_S = 140.0

GROUP_SERVER = "g.us"
PHONE_SERVER = "s.whatsapp.net"


class NotPaired(Exception):
    """WhatsApp does not know this device: it was never linked, or no longer."""

    def __init__(self) -> None:
        """Create the error, with what the user can do about it."""
        super().__init__(
            "WhatsApp is not linked. Set up the WhatsApp plugin to link it."
        )


class WhatsAppError(Exception):
    """WhatsApp could not be reached or refused. The message is for the user."""


@dataclass
class Chat:
    """A chat: a group, or the conversation with one person."""

    id: str
    name: str
    is_group: bool
    # The number of the person, digits only. Empty for a group, and for a
    # person whose number WhatsApp does not show.
    phone: str = ""

    def is_one_of(self, wanted: list[str]) -> bool:
        """Return whether a list of chats, as a user writes them, has this one.

        A chat is written as its name, without regard to case, or as the
        phone number of the person, with or without ``+``, spaces and dashes.
        """
        name = " ".join(self.name.split()).casefold()
        for entry in wanted:
            written = " ".join(entry.split()).casefold()
            digits = "".join(c for c in entry if c.isdigit())
            if written and written == name:
                return True
            if self.phone and len(digits) >= 7 and digits == self.phone:
                return True
        return False


@dataclass
class ChatMessage:
    """A message of a chat that the user chose."""

    id: str
    chat_id: str
    chat: str
    is_group: bool
    sender: str
    from_me: bool
    # Seconds since 1970.
    timestamp: int
    text: str

    def line(self, tz: datetime.tzinfo) -> str:
        """Return the message as a line of a transcript."""
        at = datetime.datetime.fromtimestamp(self.timestamp, tz)
        return f"[{at:%Y-%m-%d %H:%M}] {self.sender}: {self.text}"


@dataclass
class _Raw:
    """A message as it arrived, before the names of its chat and sender."""

    id: str
    chat_id: str
    sender_id: str
    push_name: str
    from_me: bool
    timestamp: int
    text: str


def data_dir() -> pathlib.Path:
    """Return the folder that Spanreed keeps files in."""
    return pathlib.Path(
        os.environ.get("SPANREED_DATA_DIR") or pathlib.Path.home() / ".spanreed"
    )


def session_path(user_id: int) -> pathlib.Path:
    """Return the file that holds the keys of a user's linked device."""
    return data_dir() / "whatsapp" / f"user-{user_id}.db"


def _address(user: str, server: str) -> str:
    """Return the id of a chat or a person, without the device it is on."""
    return f"{user.split(':')[0].split('.')[0]}@{server}" if user else ""


def _address_of(jid: Any) -> str:
    """Return a JID of the library as the id of a chat or a person."""
    return _address(str(jid.User), str(jid.Server))


def _plain(address: str) -> str:
    """Return an id that was written with a device without it."""
    user, _, server = address.partition("@")
    return _address(user, server)


def _seconds(timestamp: int) -> int:
    """Return a time of WhatsApp in seconds, whether it came in ms or not."""
    return int(timestamp // 1000 if timestamp > 10**11 else timestamp)


def text_of(message: Any) -> str:
    """Return the words of a WhatsApp message, or nothing if it has none.

    The text of a text message, or the caption of a picture, a video or a
    document. A sticker, a voice note or a reaction has no words.
    """
    for wrapper in ("ephemeralMessage", "viewOnceMessage", "viewOnceMessageV2"):
        if message.HasField(wrapper):
            return text_of(getattr(message, wrapper).message)
    if message.HasField("documentWithCaptionMessage"):
        return text_of(message.documentWithCaptionMessage.message)
    if message.conversation:
        return str(message.conversation)
    if message.HasField("extendedTextMessage"):
        return str(message.extendedTextMessage.text)
    for media in ("imageMessage", "videoMessage", "documentMessage"):
        if message.HasField(media):
            return str(getattr(message, media).caption)
    return ""


def raw_from_event(event: Any) -> _Raw | None:
    """Return a message that arrived now, or ``None`` if it has no words."""
    info, source = event.Info, event.Info.MessageSource
    text = text_of(event.Message).strip()
    chat_id = _address_of(source.Chat)
    if not text or not chat_id or source.Chat.Server == "broadcast":
        return None
    return _Raw(
        id=str(info.ID),
        chat_id=chat_id,
        sender_id=_address_of(source.Sender),
        push_name=str(info.Pushname),
        from_me=bool(source.IsFromMe),
        timestamp=_seconds(int(info.Timestamp)),
        text=text,
    )


def raws_from_history(event: Any) -> list[_Raw]:
    """Return the messages with words in a piece of history from the phone."""
    found = []
    for conversation in event.Data.conversations:
        chat_id = _plain(str(conversation.ID))
        if not chat_id or chat_id.endswith("@broadcast"):
            continue
        for entry in conversation.messages:
            web = entry.message
            text = text_of(web.message).strip()
            if not text or not web.key.ID:
                continue
            sender = web.key.participant or web.participant
            if not sender and not web.key.fromMe:
                sender = chat_id
            found.append(
                _Raw(
                    id=str(web.key.ID),
                    chat_id=chat_id,
                    sender_id=_plain(str(sender)),
                    push_name=str(web.pushName),
                    from_me=bool(web.key.fromMe),
                    timestamp=_seconds(int(web.messageTimestamp)),
                    text=text,
                )
            )
    return found


def _new_client(path: str) -> Any:
    """Return a client of the library for a file of keys."""
    # Imported here: loading the library loads its Go code.
    from neonize.aioze.client import NewAClient
    from neonize.proto.waCompanionReg.WAWebProtobufsCompanionReg_pb2 import (
        DeviceProps,
    )

    # The library logs what the Go code says at the level of its own
    # logger. Below a warning that holds what is sent and received.
    for name in ("neonize", "neonize.utils.log", "whatsmeow", "Whatsmeow"):
        logging.getLogger(name).setLevel(logging.WARNING)

    # What the phone lists under Linked devices. The library asks for a
    # pairing code as the browser named here, so the two agree.
    props = DeviceProps(os="Spanreed", platformType=DeviceProps.CHROME)
    return NewAClient(path, props=props)


class Session:
    """One connection of the linked device, from connect to disconnect.

    Use it as ``async with``. Inside, ``paired`` says whether WhatsApp knows
    the device. Every message with words that arrives is held in memory
    until ``messages`` gives it a name: nothing is stored here.
    """

    def __init__(
        self, path: pathlib.Path, new_client: Callable[[str], Any] | None = None
    ) -> None:
        """Create the session for a file of keys. Nothing is connected yet."""
        self._path = path
        self._new_client = new_client or _new_client
        self._client: Any = None
        self._task: asyncio.Future[Any] | None = None
        self._raws: dict[str, _Raw] = {}
        self._connected = asyncio.Event()
        self._unpaired = asyncio.Event()
        self._synced = asyncio.Event()
        self._last_message = 0.0
        self.paired = False

    async def __aenter__(self) -> "Session":
        """Connect, and wait until WhatsApp takes the device or asks to link it."""
        from neonize.aioze import events

        self._path.parent.mkdir(parents=True, exist_ok=True)
        client = self._client = self._new_client(str(self._path))

        async def on_qr(_: Any, data: bytes) -> None:
            # WhatsApp offers to link the device: it does not know it.
            self._unpaired.set()

        async def on_connected(_: Any, event: Any) -> None:
            self._connected.set()

        async def on_logged_out(_: Any, event: Any) -> None:
            self._connected.clear()
            self._unpaired.set()

        async def on_message(_: Any, event: Any) -> None:
            self._hold([raw] if (raw := raw_from_event(event)) else [])

        async def on_history(_: Any, event: Any) -> None:
            self._hold(raws_from_history(event))

        async def on_synced(_: Any, event: Any) -> None:
            self._synced.set()

        client.event.qr(on_qr)
        client.event(events.ConnectedEv)(on_connected)
        client.event(events.LoggedOutEv)(on_logged_out)
        client.event(events.MessageEv)(on_message)
        client.event(events.HistorySyncEv)(on_history)
        client.event(events.OfflineSyncCompletedEv)(on_synced)

        self._task = await client.connect()
        try:
            await self._first_of(self._connected, self._unpaired, CONNECT_TIMEOUT_S)
        except BaseException:
            await self._stop()
            raise
        self.paired = self._connected.is_set()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        """Disconnect."""
        await self._stop()

    def _hold(self, raws: list[_Raw]) -> None:
        for raw in raws:
            self._raws[raw.id] = raw
        self._last_message = time.monotonic()

    async def _first_of(
        self, one: asyncio.Event, other: asyncio.Event, timeout: float
    ) -> None:
        """Wait for one of two things, or for the connection to end.

        Raise ``WhatsAppError`` if neither comes in time.
        """
        waits = [asyncio.ensure_future(e.wait()) for e in (one, other)]
        try:
            ends = [self._task] if self._task is not None else []
            done, _ = await asyncio.wait(
                [*waits, *ends], timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for wait in waits:
                wait.cancel()
        if one.is_set() or other.is_set():
            return
        if self._task is not None and self._task in done:
            error = self._task.exception()
            raise WhatsAppError(
                f"WhatsApp ended the connection: {error or 'no reason'}"
            )
        raise WhatsAppError("WhatsApp did not answer in time.")

    async def _stop(self) -> None:
        if self._client is None:
            return
        with contextlib.suppress(Exception):
            await self._client.stop()
        if self._task is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._task, 15)
        self._client = None

    async def pair(self, phone: str) -> str:
        """Ask WhatsApp for a code that links this device to a phone number.

        The user enters the code in WhatsApp on the phone, under Linked
        devices, "Link with phone number instead".
        """
        try:
            return str(await self._client.PairPhone(phone, True))
        except Exception as e:
            raise WhatsAppError(f"WhatsApp gave no pairing code: {e}") from e

    async def wait_paired(self, timeout: float | None = None) -> bool:
        """Wait until the user entered the code. Return whether they did."""
        try:
            await asyncio.wait_for(
                self._connected.wait(), PAIR_TIMEOUT_S if timeout is None else timeout
            )
        except asyncio.TimeoutError:
            return False
        self.paired = True
        return True

    async def drain(
        self, quiet_s: float | None = None, max_s: float | None = None
    ) -> None:
        """Wait until WhatsApp has handed over what the device missed.

        WhatsApp says when it is done. Messages can still trickle in after
        that, and a piece of history can come without it, so the wait goes
        on until no message came for a while.
        """
        quiet_s = QUIET_S if quiet_s is None else quiet_s
        max_s = DRAIN_MAX_S if max_s is None else max_s
        started = time.monotonic()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._synced.wait(), min(SYNC_TIMEOUT_S, max_s))
        while time.monotonic() - started < max_s:
            since = time.monotonic() - max(self._last_message, started)
            if since >= quiet_s:
                return
            await asyncio.sleep(min(1.0, quiet_s - since))

    async def chats(self) -> dict[str, Chat]:
        """Return the groups of the account, and the chats that messages came in."""
        found: dict[str, Chat] = {}
        if not self.paired:
            # WhatsApp answers nothing about an account to a stranger.
            return found
        try:
            for group in await self._client.get_joined_groups():
                chat_id = _address_of(group.JID)
                found[chat_id] = Chat(chat_id, str(group.GroupName.Name), True)
        except Exception:
            _logger.exception("Could not read the groups of the account.")
        for raw in self._raws.values():
            if raw.chat_id in found:
                continue
            if raw.chat_id.endswith("@" + GROUP_SERVER):
                # A group that the list of groups does not have.
                found[raw.chat_id] = Chat(raw.chat_id, raw.chat_id, True)
            else:
                name, phone = await self._person(raw.chat_id)
                found[raw.chat_id] = Chat(raw.chat_id, name, False, phone)
        return found

    async def _person(self, address: str, push_name: str = "") -> tuple[str, str]:
        """Return the name of a person, and their phone number if it shows.

        The name is the one in the address book of the phone, or else the
        one the person gave themselves, or else the number.
        """
        user, _, server = address.partition("@")
        phone = user if server == PHONE_SERVER else ""
        name = ""
        try:
            from neonize.utils.jid import build_jid

            jid = build_jid(user, server)
            if server == "lid":
                with contextlib.suppress(Exception):
                    phone = str((await self._client.get_pn_from_lid(jid)).User)
            contact = await self._client.contact.get_contact(jid)
            if contact.Found:
                name = str(contact.FullName or contact.PushName)
        except Exception:
            _logger.debug("No contact for a sender.", exc_info=True)
        return name or push_name or (f"+{phone}" if phone else user), phone

    async def messages(self, keep: Callable[[Chat], bool]) -> list[ChatMessage]:
        """Return the messages that arrived in the chats to keep, oldest first.

        The rest is forgotten here.
        """
        chats = await self.chats()
        kept: list[ChatMessage] = []
        # The name a person gave themselves comes with some of their
        # messages only: any of them names all of them.
        own_names = {
            r.sender_id: r.push_name for r in self._raws.values() if r.push_name
        }
        names: dict[str, str] = {}
        for raw in sorted(self._raws.values(), key=lambda r: (r.timestamp, r.id)):
            chat = chats.get(raw.chat_id)
            if chat is None or not keep(chat):
                continue
            if raw.from_me:
                sender = "Me"
            elif not chat.is_group:
                sender = chat.name
            else:
                if raw.sender_id not in names:
                    names[raw.sender_id], _ = await self._person(
                        raw.sender_id, own_names.get(raw.sender_id, "")
                    )
                sender = names[raw.sender_id]
            kept.append(
                ChatMessage(
                    id=raw.id,
                    chat_id=chat.id,
                    chat=chat.name,
                    is_group=chat.is_group,
                    sender=sender,
                    from_me=raw.from_me,
                    timestamp=raw.timestamp,
                    text=raw.text,
                )
            )
        self._raws.clear()
        return kept


def _decode(raw: Any) -> str:
    return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)


class WhatsApp:
    """The WhatsApp of one user: what is kept, and the device that gets it."""

    # One connection at a time for a user: a second one would take over
    # the first, and each would get a part of what was missed.
    _locks: dict[int, asyncio.Lock] = {}

    def __init__(self, user: User) -> None:
        """Create the WhatsApp of a user. Nothing is connected yet."""
        self._user = user

    @property
    def lock(self) -> asyncio.Lock:
        """Return the lock that a connection of this user holds."""
        return self._locks.setdefault(self._user.id, asyncio.Lock())

    def session(self) -> Session:
        """Return a connection of the user's device, to use as ``async with``."""
        return Session(session_path(self._user.id))

    def _key(self, what: str) -> str:
        return f"whatsapp:{what}:user_id={self._user.id}"

    async def is_paired(self) -> bool:
        """Return whether the device was linked, and not unlinked since."""
        return await redis_api.get(self._key("paired")) is not None

    async def set_paired(self, paired: bool) -> None:
        """Keep whether WhatsApp knows the device."""
        if paired:
            await redis_api.set(self._key("paired"), "1")
        else:
            await redis_api.delete(self._key("paired"))

    async def sync(self, wanted: list[str]) -> int:
        """Connect, keep what was missed in the wanted chats, and disconnect.

        Return how many messages were kept. Raise ``NotPaired`` if WhatsApp
        no longer knows the device.
        """
        async with self.lock:
            async with self.session() as session:
                if not session.paired:
                    await self.set_paired(False)
                    raise NotPaired()
                await session.drain()
                return await self.keep_from(session, wanted)

    async def keep_from(self, session: Session, wanted: list[str]) -> int:
        """Keep what a connection got in the wanted chats, and its chats' names."""
        chats = await session.chats()
        messages = await session.messages(lambda chat: chat.is_one_of(wanted))
        if chats:
            await redis_api.hset(
                self._key("chats"),
                mapping={c.id: json.dumps(asdict(c)) for c in chats.values()},
            )
        if messages:
            await redis_api.hset(
                self._key("messages"),
                mapping={m.id: json.dumps(asdict(m)) for m in messages},
            )
        await self._forget_old()
        return len(messages)

    async def _forget_old(self) -> None:
        """Drop the kept messages that are older than they are kept for."""
        oldest = time.time() - KEEP_S
        old = [m.id for m in await self.messages() if m.timestamp < oldest]
        if old:
            await redis_api.hdel(self._key("messages"), *old)

    async def messages(self) -> list[ChatMessage]:
        """Return every kept message, oldest first."""
        stored = await redis_api.hgetall(self._key("messages"))
        found = [ChatMessage(**json.loads(_decode(raw))) for raw in stored.values()]
        return sorted(found, key=lambda m: (m.timestamp, m.id))

    async def known_chats(self) -> list[Chat]:
        """Return the chats that a connection has seen, by name."""
        stored = await redis_api.hgetall(self._key("chats"))
        chats = [Chat(**json.loads(_decode(raw))) for raw in stored.values()]
        return sorted(chats, key=lambda c: (not c.is_group, c.name.casefold()))

    async def forget_chats_not_in(self, wanted: list[str]) -> None:
        """Drop the kept messages of chats that are no longer wanted."""
        chats = {c.id: c for c in await self.known_chats()}
        gone = [
            m.id
            for m in await self.messages()
            if m.chat_id not in chats or not chats[m.chat_id].is_one_of(wanted)
        ]
        if gone:
            await redis_api.hdel(self._key("messages"), *gone)


# -- the plugin ------------------------------------------------------------------

# How long the setup waits for the history that the phone sends a new device.
SETUP_DRAIN_S = 45.0
# How many groups the setup names when it asks which chats to read.
GROUPS_SHOWN = 40

_RISK = (
    "Spanreed reads WhatsApp as a linked device, the way WhatsApp Web does. "
    "WhatsApp does not allow other apps to do that, so there is a risk, a "
    "small one for reading only, that it bans the account."
)


@dataclass
class UserConfig:
    """Which chats Spanreed reads."""

    chats: list[str] = field(
        default_factory=list,
        metadata={
            HELP_KEY: "The chats whose messages are kept: the name of a group "
            "or of a person as WhatsApp shows it, or a phone number with its "
            "country code. The messages of every other chat are dropped"
        },
    )


def chats_written(answer: str) -> list[str]:
    """Return the chats that a user named: one on a line, or with commas."""
    parts = answer.splitlines() if "\n" in answer.strip() else answer.split(",")
    return [" ".join(part.split()) for part in parts if part.strip()]


class WhatsAppPlugin(Plugin[UserConfig]):
    """The user's linked WhatsApp device, the chats to read, and the blocks."""

    @classmethod
    def name(cls) -> str:
        return "WhatsApp"

    @classmethod
    def has_user_config(cls) -> bool:
        return True

    @classmethod
    def get_config_class(cls) -> type[UserConfig]:
        return UserConfig

    def blocks(self) -> list["Block"]:
        """Return the WhatsApp blocks for workflows."""
        # Imported here: the blocks import this module for ``WhatsApp``.
        from spanreed.apis.whatsapp_blocks import whatsapp_blocks

        return whatsapp_blocks()

    @classmethod
    async def ask_for_user_config(cls, user: User) -> None:
        """Link the device if it is not linked, and ask which chats to read."""
        bot = await UserInteractionApi.for_user(user)
        whatsapp = WhatsApp(user)
        try:
            async with whatsapp.lock:
                async with whatsapp.session() as session:
                    if session.paired:
                        await cls._choose_chats(user, bot, whatsapp, session)
                        return
                # Not linked. That connection is closed before anything is
                # asked: one that is not linked lives too short to wait for
                # an answer and then for the code to be entered.
                await whatsapp.set_paired(False)
                answer = await bot.request_user_input(
                    f"{_RISK}\n\nTo go on, send the phone number of your "
                    "WhatsApp with its country code, such as 972501234567. You "
                    "then get a code to enter in WhatsApp within two minutes, "
                    "so have the phone at hand."
                )
                phone = "".join(c for c in answer if c.isdigit())
                if len(phone) < 7:
                    await bot.send_message(
                        "That is not a phone number. Nothing was linked."
                    )
                    return
                async with whatsapp.session() as session:
                    if not session.paired and not await cls._link(bot, session, phone):
                        return
                    await cls._choose_chats(user, bot, whatsapp, session)
        except WhatsAppError as e:
            await bot.send_message(f"WhatsApp can't be set up now: {e}")

    @classmethod
    async def _link(cls, bot: UserInteractionApi, session: Session, phone: str) -> bool:
        """Give the user a pairing code, and return whether they entered it."""
        code = await session.pair(phone)
        await bot.send_message(
            "On your phone, open WhatsApp → Settings → Linked devices → "
            "Link a device → Link with phone number instead, and enter "
            f"this code in the next two minutes:\n\n{code}",
            parse_html=False,
        )
        if not await session.wait_paired():
            await bot.send_message(
                "The code was not entered in time. Set the plugin up again "
                "for a new one."
            )
            return False
        await bot.send_message("Linked. Looking at what your phone sends…")
        return True

    @classmethod
    async def _choose_chats(
        cls, user: User, bot: UserInteractionApi, whatsapp: WhatsApp, session: Session
    ) -> None:
        await whatsapp.set_paired(True)
        await session.drain(max_s=SETUP_DRAIN_S)

        chats = await session.chats()
        groups = sorted(c.name for c in chats.values() if c.is_group)
        before = (await cls.get_config(user)).chats
        shown = ", ".join(groups[:GROUPS_SHOWN]) or "none found"
        more = (
            f", and {len(groups) - GROUPS_SHOWN} more"
            if len(groups) > GROUPS_SHOWN
            else ""
        )
        now = f"\n\nNow: {', '.join(before)}." if before else ""
        answer = await bot.request_user_input(
            "Which chats should Spanreed read? Only their messages are kept. "
            "Send the names with commas between them, or one on a line: a "
            "group by its name, a person by their name in your contacts or "
            f"by their phone number.\n\nYour groups: {shown}{more}.{now}"
        )
        wanted = chats_written(answer)
        await cls.set_config(user, UserConfig(chats=wanted))
        kept = await whatsapp.keep_from(session, wanted)
        await whatsapp.forget_chats_not_in(wanted)

        unknown = [
            name
            for name in wanted
            if not any(chat.is_one_of([name]) for chat in chats.values())
        ]
        said = f"Spanreed reads {len(wanted)} chats, and kept {kept} messages of them."
        if unknown:
            said += (
                " Not seen yet, so check how they are written: "
                f"{', '.join(unknown)}. A person shows up once a message of "
                "theirs comes."
            )
        await bot.send_message(said, parse_html=False)
