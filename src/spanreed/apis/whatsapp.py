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

The device sends only what a workflow asks for, and it goes out as the
user's own: a reaction to a kept message (``react``), and a text message to
a chat that a connection has seen (``send``).

A picture of a kept message is downloaded while the device is connected,
and kept as long as its message. A picture that is meant to be seen once
is not.

On disk, in ``SPANREED_DATA_DIR`` (``~/.spanreed`` unless set):

- ``whatsapp/user-{id}.db``          the keys of the linked device (SQLite)
- ``whatsapp/pictures/user-{id}/``   the pictures of kept messages, by id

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
import re
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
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

# The largest picture that is downloaded. Claude reads pictures of up to 5 MB.
MAX_PICTURE_BYTES = 5 * 1024 * 1024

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

    @property
    def has_name(self) -> bool:
        """Return whether WhatsApp gave the chat a name to ask about it by.

        A group without a name goes by its id, and an empty name is no name.
        """
        return bool(self.name.strip()) and self.name != self.id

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


def _group_name(chat_id: str, given: str, known: dict[str, Chat]) -> str:
    """Return the name of a group, from WhatsApp, from before, or its id.

    WhatsApp can give a group an empty name. Such a group keeps the name it
    had before, and without one it goes by its id, which says it has none.
    """
    if given.strip():
        return given
    before = known.get(chat_id)
    if before is not None and before.has_name:
        return before.name
    return chat_id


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
    # The id that WhatsApp gives who sent it, which a reaction to the
    # message names. Empty for a message that was kept before it was.
    sender_id: str = ""
    # The MIME type of the picture that is kept with the message, which
    # ``text`` is the caption of. Empty for a message without one.
    picture: str = ""

    def line(self, tz: datetime.tzinfo, label: str = "") -> str:
        """Return the message as a line of a transcript.

        ``label`` goes before the text, such as “(picture 1)”.
        """
        at = datetime.datetime.fromtimestamp(self.timestamp, tz)
        said = " ".join(part for part in (label, self.text) if part)
        return f"[{at:%Y-%m-%d %H:%M}] {self.sender}: {said}"

    @property
    def reacted_to_as(self) -> str:
        """Return the sender that a reaction to the message names, if known.

        A message that a person sent in a chat of the two is theirs. In a
        group, and for a message of the user, only the kept id says.
        """
        if self.sender_id:
            return self.sender_id
        return "" if self.is_group or self.from_me else self.chat_id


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
    # Whether it came in the history that the phone sends a new device,
    # and not as a message that arrived.
    history: bool = False
    # The message of the library that holds a picture, to download it by.
    picture: Any = None


def data_dir() -> pathlib.Path:
    """Return the folder that Spanreed keeps files in."""
    return pathlib.Path(
        os.environ.get("SPANREED_DATA_DIR") or pathlib.Path.home() / ".spanreed"
    )


def session_path(user_id: int) -> pathlib.Path:
    """Return the file that holds the keys of a user's linked device."""
    return data_dir() / "whatsapp" / f"user-{user_id}.db"


def pictures_dir(user_id: int) -> pathlib.Path:
    """Return the folder that holds the pictures of a user's kept messages."""
    return data_dir() / "whatsapp" / "pictures" / f"user-{user_id}"


def _picture_path(user_id: int, message_id: str) -> pathlib.Path:
    """Return the file of the picture of a kept message."""
    return pictures_dir(user_id) / re.sub(r"[^A-Za-z0-9_-]", "_", message_id)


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


def picture_of(message: Any) -> Any:
    """Return the part of a WhatsApp message that holds a picture, or ``None``.

    A sticker is no picture, and neither is one that is meant to be seen
    once: that one is not kept.
    """
    if message.HasField("ephemeralMessage"):
        return picture_of(message.ephemeralMessage.message)
    if message.HasField("viewOnceMessage") or message.HasField("viewOnceMessageV2"):
        return None
    if message.HasField("imageMessage") and not message.imageMessage.viewOnce:
        return message
    return None


def picture_type(picture: Any) -> str:
    """Return the MIME type of a picture that ``picture_of`` gave."""
    given = str(picture.imageMessage.mimetype).split(";")[0].strip().lower()
    return given if given.startswith("image/") else "image/jpeg"


def sniffed_type(data: bytes) -> str:
    """Return the MIME type of a picture by its first bytes, JPEG if unknown."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"GIF8":
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def raw_from_event(event: Any) -> _Raw | None:
    """Return a message that arrived now, or ``None`` if it has no words.

    A picture without a caption is a message too.
    """
    info, source = event.Info, event.Info.MessageSource
    text = text_of(event.Message).strip()
    picture = picture_of(event.Message)
    chat_id = _address_of(source.Chat)
    if not (text or picture) or not chat_id or source.Chat.Server == "broadcast":
        return None
    return _Raw(
        id=str(info.ID),
        chat_id=chat_id,
        sender_id=_address_of(source.Sender),
        push_name=str(info.Pushname),
        from_me=bool(source.IsFromMe),
        timestamp=_seconds(int(info.Timestamp)),
        text=text,
        picture=picture,
    )


def raws_from_history(event: Any) -> list[_Raw]:
    """Return the messages with words or a picture in history from the phone."""
    found = []
    for conversation in event.Data.conversations:
        chat_id = _plain(str(conversation.ID))
        if not chat_id or chat_id.endswith("@broadcast"):
            continue
        for entry in conversation.messages:
            web = entry.message
            text = text_of(web.message).strip()
            picture = picture_of(web.message)
            if not (text or picture) or not web.key.ID:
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
                    history=True,
                    picture=picture,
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
    # A name of its own for each connection: the library keeps its clients
    # by name, and what it does for one that ended must not reach the next.
    return NewAClient(path, uuid=uuid.uuid4().hex, props=props)


class Session:
    """One connection of the linked device, from connect to disconnect.

    Use it as ``async with``. Inside, ``paired`` says whether WhatsApp knows
    the device. Every message with words or a picture that arrives is held
    in memory until ``messages`` gives it a name, and the pictures of the
    messages it gives are in ``pictures``: nothing is stored here.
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
        # The pictures of the messages that ``messages`` gave, by message id.
        self.pictures: dict[str, bytes] = {}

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

    async def chats(self, known: dict[str, Chat] | None = None) -> dict[str, Chat]:
        """Return the groups of the account, and the chats that messages came in.

        ``known`` are chats from before: a group that WhatsApp does not name
        now keeps the name it had.
        """
        known = known or {}
        found: dict[str, Chat] = {}
        if not self.paired:
            # WhatsApp answers nothing about an account to a stranger.
            return found
        try:
            groups = list(await self._client.get_joined_groups())
        except Exception:
            _logger.exception("Could not read the groups of the account.")
            groups = []
        named = {
            _address_of(g.JID): str(g.GroupName.Name)
            for g in groups
            if str(g.GroupName.Name).strip()
        }
        for group in groups:
            chat_id = _address_of(group.JID)
            given = str(group.GroupName.Name)
            if not given.strip():
                given = await self._asked_name(group)
            name = _group_name(chat_id, given, known)
            if name == chat_id:
                name = await self._name_for_nameless(group, named) or chat_id
            found[chat_id] = Chat(chat_id, name, True)
        for raw in self._raws.values():
            if raw.chat_id in found:
                continue
            if raw.chat_id.endswith("@" + GROUP_SERVER):
                # A group that the list of groups does not have.
                name = _group_name(raw.chat_id, "", known)
                found[raw.chat_id] = Chat(raw.chat_id, name, True)
            else:
                name, phone = await self._person(raw.chat_id)
                found[raw.chat_id] = Chat(raw.chat_id, name, False, phone)
        return found

    async def _asked_name(self, group: Any) -> str:
        """Return the name of a group as WhatsApp gives it when asked for that one.

        The list of groups can leave a name out that the group has.
        """
        try:
            return str((await self._client.get_group_info(group.JID)).GroupName.Name)
        except Exception:
            _logger.debug("No name for a group, asked alone.", exc_info=True)
            return ""

    async def _name_for_nameless(self, group: Any, named: dict[str, str]) -> str:
        """Return a name for a group that WhatsApp gives none, as the phone shows it.

        The announcements of a community go by the name of the community.
        Any other group without a name goes by the names of its members,
        the user left out. Nothing if neither can be found.
        """
        try:
            if group.GroupIsDefaultSub.IsDefaultSubGroup and str(
                group.GroupLinkedParent.LinkedParentJID.User
            ):
                parent = group.GroupLinkedParent.LinkedParentJID
                community = named.get(_address_of(parent), "")
                if not community.strip():
                    info = await self._client.get_group_info(parent)
                    community = str(info.GroupName.Name)
                if community.strip():
                    return f"{community.strip()} announcements"
            return await self._members_name(group)
        except Exception:
            _logger.debug("No name for a group without one.", exc_info=True)
            return ""

    async def _members_name(self, group: Any) -> str:
        """Return the names of the members of a group, as "A, B and 3 more"."""
        me = await self._client.get_me()
        mine = {str(me.JID.User), str(me.LID.User)} - {""}
        names = []
        for member in group.Participants:
            if {str(member.JID.User), str(member.LID.User)} & mine:
                continue
            who = member.PhoneNumber if str(member.PhoneNumber.User) else member.JID
            name, _ = await self._person(_address_of(who), str(member.DisplayName))
            names.append(name)
        shown, rest = names[:MEMBERS_NAMED], len(names) - MEMBERS_NAMED
        if rest > 0:
            return f"{', '.join(shown)} and {rest} more"
        if len(shown) > 1:
            return f"{', '.join(shown[:-1])} and {shown[-1]}"
        return "".join(shown)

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

    async def messages(
        self,
        keep: Callable[[Chat, bool], bool],
        known: dict[str, Chat] | None = None,
    ) -> list[ChatMessage]:
        """Return the messages to keep that arrived, oldest first.

        ``keep`` gets the chat of a message and whether the message is from
        the history of the phone. The rest is forgotten here. The picture of
        a message to keep is downloaded into ``pictures``. A message that is
        only a picture that can't be downloaded is left out.
        """
        chats = await self.chats(known)
        kept: list[ChatMessage] = []
        # The name a person gave themselves comes with some of their
        # messages only: any of them names all of them.
        own_names = {
            r.sender_id: r.push_name for r in self._raws.values() if r.push_name
        }
        names: dict[str, str] = {}
        for raw in sorted(self._raws.values(), key=lambda r: (r.timestamp, r.id)):
            chat = chats.get(raw.chat_id)
            if chat is None or not keep(chat, raw.history):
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
            picture = await self._download(raw)
            if not raw.text and picture is None:
                continue
            if picture is not None:
                self.pictures[raw.id] = picture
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
                    sender_id=raw.sender_id,
                    picture=picture_type(raw.picture) if picture is not None else "",
                )
            )
        self._raws.clear()
        return kept

    async def _download(self, raw: _Raw) -> bytes | None:
        """Return the picture of a message, or ``None`` if it has none or it fails.

        A picture older than messages are kept for is not downloaded, nor
        one that is too large to read.
        """
        if raw.picture is None or raw.timestamp < time.time() - KEEP_S:
            return None
        if int(raw.picture.imageMessage.fileLength) > MAX_PICTURE_BYTES:
            _logger.info("The picture of %s is too large to keep.", raw.id)
            return None
        try:
            data = await self._client.download_any(raw.picture)
        except Exception:
            # WhatsApp keeps media for a while only.
            _logger.info("The picture of %s could not be downloaded.", raw.id)
            return None
        if not data or len(data) > MAX_PICTURE_BYTES:
            return None
        return bytes(data)

    async def react(self, message: ChatMessage, emoji: str) -> None:
        """Put a reaction of the user on a message. No emoji takes it off."""
        from neonize.utils.jid import build_jid

        try:
            chat = build_jid(*message.chat_id.split("@", 1))
            sender = await self._sender_for_reaction(message)
            _logger.info(
                "Reacting to message %s in %s, sent by a %s id.",
                message.id,
                message.chat_id,
                sender.Server,
            )
            reaction = await self._client.build_reaction(
                chat, sender, message.id, emoji
            )
            await self._client.send_message(chat, reaction)
        except Exception as e:
            raise WhatsAppError(f"WhatsApp did not take the reaction: {e}") from e

    async def send_text(self, chat_id: str, text: str) -> str:
        """Send a text message to a chat, and return the id WhatsApp gave it."""
        from neonize.utils.jid import build_jid

        try:
            chat = build_jid(*chat_id.split("@", 1))
            _logger.info("Sending a message to %s.", chat_id)
            sent = await self._client.send_message(chat, text)
        except Exception as e:
            raise WhatsAppError(f"WhatsApp did not take the message: {e}") from e
        return str(getattr(sent, "ID", "") or "")

    async def _sender_for_reaction(self, message: ChatMessage) -> Any:
        """Return who sent a message, as a reaction to it has to name them.

        In a group, the phone knows the messages of others by the hidden id
        (LID) that WhatsApp gives each person, not by their phone number. A
        reaction whose key names the sender by phone number reaches the
        phone, which shows "You reacted" in the chat list, but it lands on
        no message in the group. So a sender that was kept by phone number
        is named by their LID, when the device knows it.
        """
        from neonize.utils.jid import build_jid

        user, _, server = message.reacted_to_as.partition("@")
        sender = build_jid(user, server)
        if not message.is_group or message.from_me or server != PHONE_SERVER:
            return sender
        try:
            lid = await self._client.get_lid_from_pn(sender)
        except Exception:
            _logger.info("No LID is known for the sender of %s.", message.id)
            return sender
        if not lid.User:
            return sender
        # Without the device that the library may add to it.
        return build_jid(*_address(str(lid.User), "lid").split("@", 1))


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

    async def sync(self, config: "UserConfig") -> int:
        """Connect, keep what was missed, and disconnect.

        Return how many messages were kept. Raise ``NotPaired`` if WhatsApp
        no longer knows the device.
        """
        async with self.lock:
            async with self.session() as session:
                if not session.paired:
                    await self.set_paired(False)
                    raise NotPaired()
                await session.drain()
                return await self.keep_from(session, config)

    async def react(
        self, config: "UserConfig", message_id: str, emoji: str
    ) -> ChatMessage:
        """React to a kept message of a chat that the user reads, as the user.

        Return the message. Connect for it, and keep what the device missed
        meanwhile, as ``sync`` does: WhatsApp hands that over to any
        connection, and only once. Raise ``WhatsAppError`` if no such
        message is kept, and ``NotPaired`` if WhatsApp no longer knows the
        device.
        """
        wanted = message_id.strip()
        found = [m for m in await self.messages_to_read(config) if m.id == wanted]
        if not found:
            raise WhatsAppError(
                f"No message with the id “{wanted}” is kept. A reaction goes "
                "to a message of a chat that is read, of the last "
                f"{KEEP_S // 86400} days."
            )
        message = found[0]
        if not message.reacted_to_as:
            raise WhatsAppError(
                "This message was kept before Spanreed could react to "
                "messages, without what a reaction needs."
            )
        async with self.lock:
            async with self.session() as session:
                if not session.paired:
                    await self.set_paired(False)
                    raise NotPaired()
                await session.react(message, emoji)
                await session.drain()
                await self.keep_from(session, config)
        return message

    async def send(self, config: "UserConfig", to: str, text: str) -> tuple[Chat, str]:
        """Send a text message to a chat, as the user.

        ``to`` is the name of a group or of a person, as WhatsApp shows it,
        or the phone number of a person: any chat that a connection has
        seen, read or not. Return the chat and the id of the message.
        Connect for it, and keep what the device missed meanwhile, as
        ``sync`` does. Raise ``WhatsAppError`` if there is nothing to send,
        or if no chat, or more than one, goes by ``to``, and ``NotPaired``
        if WhatsApp no longer knows the device.
        """
        if not text.strip():
            raise WhatsAppError("There is nothing to send: the message is empty.")
        fits = [chat for chat in await self.known_chats() if chat.is_one_of([to])]
        if not fits:
            raise WhatsAppError(
                f"No chat named “{to.strip()}” is known. “List chats” gives "
                "the names of the chats, as WhatsApp shows them."
            )
        if len(fits) > 1:
            raise WhatsAppError(
                f"More than one chat is named “{to.strip()}”. Rename one of "
                "them in WhatsApp, or write a person by their phone number."
            )
        chat = fits[0]
        async with self.lock:
            async with self.session() as session:
                if not session.paired:
                    await self.set_paired(False)
                    raise NotPaired()
                message_id = await session.send_text(chat.id, text)
                await session.drain()
                await self.keep_from(session, config)
        return chat, message_id

    async def keep_from(self, session: Session, config: "UserConfig") -> int:
        """Keep what a connection got, and the names of its chats.

        Kept are the messages of the chats that the user reads, and the
        messages that arrived in a chat that the user was not asked about
        yet: those wait for the answer. The history of such a chat is not
        kept, and nothing of a chat that the user ignores.
        """
        known = {chat.id: chat for chat in await self.known_chats()}

        def keep(chat: Chat, history: bool) -> bool:
            standing = config.standing(chat)
            return standing == READ or (standing == NEW and not history)

        chats = await session.chats(known)
        messages = await session.messages(keep, known)
        if chats:
            await redis_api.hset(
                self._key("chats"),
                mapping={c.id: json.dumps(asdict(c)) for c in chats.values()},
            )
        for message in messages:
            data = session.pictures.get(message.id)
            if data is not None:
                self._keep_picture(message.id, data)
            elif not message.picture:
                # It came again, and its picture could not be downloaded
                # this time: the one from before is still there.
                before = self.picture_of(message)
                message.picture = sniffed_type(before) if before else ""
        if messages:
            await redis_api.hset(
                self._key("messages"),
                mapping={m.id: json.dumps(asdict(m)) for m in messages},
            )
        await self._forget_old()
        return len(messages)

    def _keep_picture(self, message_id: str, data: bytes) -> None:
        """Write the picture of a kept message, for the user's eyes only."""
        folder = pictures_dir(self._user.id)
        folder.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            folder.chmod(0o700)
        path = _picture_path(self._user.id, message_id)
        path.write_bytes(data)
        with contextlib.suppress(OSError):
            path.chmod(0o600)

    def picture_of(self, message: ChatMessage) -> bytes | None:
        """Return the picture that is kept with a message, if there is one."""
        try:
            return _picture_path(self._user.id, message.id).read_bytes()
        except OSError:
            return None

    async def _forget(self, message_ids: list[str]) -> None:
        """Drop kept messages and their pictures."""
        if not message_ids:
            return
        await redis_api.hdel(self._key("messages"), *message_ids)
        for message_id in message_ids:
            with contextlib.suppress(OSError):
                _picture_path(self._user.id, message_id).unlink()

    async def _forget_old(self) -> None:
        """Drop the kept messages that are older than they are kept for."""
        oldest = time.time() - KEEP_S
        await self._forget(
            [m.id for m in await self.messages() if m.timestamp < oldest]
        )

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

    async def _chat_of(self, message: ChatMessage, known: dict[str, Chat]) -> Chat:
        return known.get(message.chat_id) or Chat(
            message.chat_id, message.chat, message.is_group
        )

    async def messages_to_read(self, config: "UserConfig") -> list[ChatMessage]:
        """Return the kept messages of the chats that the user reads.

        Each goes by the name its chat has now, not the one it had when the
        message came: a group can get a name, or another one, meanwhile.
        """
        known = {chat.id: chat for chat in await self.known_chats()}
        found = []
        for message in await self.messages():
            chat = await self._chat_of(message, known)
            if config.standing(chat) == READ:
                found.append(replace(message, chat=chat.name, is_group=chat.is_group))
        return found

    async def waiting(self, config: "UserConfig") -> list[Chat]:
        """Return the chats with kept messages that the user was not asked about.

        A group that WhatsApp gave no name for is left out: there is nothing
        to ask about it by. Oldest message first.
        """
        known = {chat.id: chat for chat in await self.known_chats()}
        found: dict[str, Chat] = {}
        for message in await self.messages():
            chat = await self._chat_of(message, known)
            if chat.has_name and config.standing(chat) == NEW:
                found.setdefault(chat.id, chat)
        return list(found.values())

    async def forget_ignored(self, config: "UserConfig") -> None:
        """Drop the kept messages of the chats that the user ignores."""
        known = {chat.id: chat for chat in await self.known_chats()}
        gone = [
            m.id
            for m in await self.messages()
            if config.standing(await self._chat_of(m, known)) == IGNORED
        ]
        await self._forget(gone)


# -- the plugin ------------------------------------------------------------------

# How long the setup stays connected after linking, for what the phone
# sends a new device: the names of the contacts among it.
SETUP_DRAIN_S = 45.0
# How many members name a group that WhatsApp gives no name.
MEMBERS_NAMED = 3
# How many chats the setup names of those that are read.
CHATS_SHOWN = 40

# Where a chat stands with the user.
READ, IGNORED, NEW = "read", "ignored", "new"

_RISK = (
    "Spanreed reads WhatsApp as a linked device, the way WhatsApp Web does. "
    "WhatsApp does not allow other apps to do that, so there is a risk, a "
    "small one for reading only, that it bans the account."
)


@dataclass
class UserConfig:
    """Which chats Spanreed reads, and which it was told to leave alone."""

    chats: list[str] = field(
        default_factory=list,
        metadata={
            HELP_KEY: "The chats whose messages are read: the name of a group "
            "or of a person as WhatsApp shows it, or a phone number with its "
            "country code. Spanreed adds a chat here when you say to read it"
        },
    )
    ignored: list[str] = field(
        default_factory=list,
        metadata={
            HELP_KEY: "The chats that are not read, written the same way. "
            "Spanreed adds a chat here when you say to ignore it. A chat "
            "that is on neither list is asked about when a message comes"
        },
    )

    def standing(self, chat: Chat) -> str:
        """Return whether a chat is read, ignored, or not asked about yet."""
        if chat.is_one_of(self.chats):
            return READ
        if chat.is_one_of(self.ignored):
            return IGNORED
        return NEW


# The task that asks a user about new chats, while there is one.
_asking: dict[int, "asyncio.Task[None]"] = {}


def start_asking(user: User) -> None:
    """Ask the user about the chats that wait for an answer, if nobody is."""
    task = _asking.get(user.id)
    if task is None or task.done():
        _asking[user.id] = asyncio.ensure_future(ask_about_new_chats(user))


async def ask_about_new_chats(user: User) -> None:
    """Ask the user, a chat at a time, whether to read each new chat.

    A new chat is one that a message arrived in and that the user neither
    reads nor ignores. The answer goes to the plugin's settings, under the
    name of the chat. The messages of a chat that is ignored are dropped;
    those of a chat to read are there for the next time a workflow looks.
    """
    whatsapp = WhatsApp(user)
    # The chats asked about this time. One whose answer did not hold, as
    # one that the settings can't name, is not asked about again now.
    asked: set[str] = set()
    try:
        bot = await UserInteractionApi.for_user(user)
        while True:
            config = await WhatsAppPlugin.get_config(user)
            waiting = [
                chat for chat in await whatsapp.waiting(config) if chat.id not in asked
            ]
            if not waiting:
                return
            chat = waiting[0]
            asked.add(chat.id)
            what = "the group" if chat.is_group else "the chat with"
            more = f" {len(waiting) - 1} more to ask about." if waiting[1:] else ""
            async with bot.user_interaction():
                choice = await bot.request_user_choice(
                    f"WhatsApp: a message came in {what} “{chat.name}”. "
                    f"Should Spanreed read this chat?{more}",
                    ["Read it", "Ignore it"],
                )
            # Read again: the settings can have changed while the question stood.
            config = await WhatsAppPlugin.get_config(user)
            if config.standing(chat) == NEW:
                (config.chats if choice == 0 else config.ignored).append(chat.name)
                # An empty entry names no chat: drop any left from before.
                config.chats = [c for c in config.chats if c.strip()]
                config.ignored = [c for c in config.ignored if c.strip()]
                await WhatsAppPlugin.set_config(user, config)
            await whatsapp.forget_ignored(config)
    except Exception:
        # Asked again the next time the device connects.
        _logger.exception("Asking about new WhatsApp chats stopped.")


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
        """Link the device if it is not linked, and say which chats are read."""
        bot = await UserInteractionApi.for_user(user)
        whatsapp = WhatsApp(user)
        try:
            async with whatsapp.lock:
                if await whatsapp.is_paired():
                    # Ask WhatsApp whether it still is.
                    async with whatsapp.session() as session:
                        linked = session.paired
                    if linked:
                        await cls._review(user, bot)
                        return
                    await whatsapp.set_paired(False)
                # The questions come before the connection: one that is not
                # linked lives too short to wait for an answer and then for
                # the code to be entered.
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
                    await whatsapp.set_paired(True)
                    # Nothing is kept of this: no chat is read yet.
                    await session.drain(max_s=SETUP_DRAIN_S)
            await bot.send_message(
                "Linked. When a message comes in a chat that Spanreed has not "
                "asked about, it asks whether to read that chat. Only the "
                "chats you say yes to are read.",
                parse_html=False,
            )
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
        return True

    @classmethod
    async def _review(cls, user: User, bot: UserInteractionApi) -> None:
        """Say which chats are read, and offer to ask about all of them again."""
        config = await cls.get_config(user)
        read = ", ".join(config.chats[:CHATS_SHOWN]) or "none yet"
        if len(config.chats) > CHATS_SHOWN:
            read += f", and {len(config.chats) - CHATS_SHOWN} more"
        choice = await bot.request_user_choice(
            f"WhatsApp is linked. Spanreed reads: {read}. It ignores "
            f"{len(config.ignored)} chats. A chat that is on neither list is "
            "asked about when a message comes in it.",
            ["Leave it so", "Forget my answers and ask again"],
        )
        if choice == 1:
            await cls.set_config(user, UserConfig())
            await bot.send_message(
                "Forgotten. Spanreed asks about each chat again when a "
                "message comes in it.",
                parse_html=False,
            )
