"""A stand-in for the WhatsApp library, for tests.

The events are the library's own, so that what reads them is tested
against the shapes that WhatsApp's messages have.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Callable

from neonize.proto.Neonize_pb2 import JID, ContactInfo, Device, GroupInfo
from neonize.proto.Neonize_pb2 import HistorySync as HistorySyncEv
from neonize.proto.Neonize_pb2 import Message as MessageEv

FAMILY = "120363000000000001@g.us"
DANA = "972501111111@s.whatsapp.net"
NOAM = "972502222222@s.whatsapp.net"


def jid(address: str, device: int = 0) -> JID:
    """Return the JID of the library for user@server."""
    user, _, server = address.partition("@")
    return JID(User=user, Server=server, Device=device)


def message(
    message_id: str,
    chat: str,
    text: str,
    *,
    sender: str = "",
    at: int = 1_800_000_000,
    from_me: bool = False,
    push_name: str = "",
) -> MessageEv:
    """Return a text message as it arrives on a linked device."""
    event = MessageEv()
    event.Info.ID = message_id
    event.Info.Timestamp = at
    event.Info.Pushname = push_name
    source = event.Info.MessageSource
    source.Chat.CopyFrom(jid(chat))
    # A sender comes with the device that sent.
    source.Sender.CopyFrom(jid(sender or chat, device=7))
    source.IsFromMe = from_me
    source.IsGroup = chat.endswith("@g.us")
    event.Message.conversation = text
    return event


def picture(
    message_id: str,
    chat: str,
    caption: str = "",
    *,
    sender: str = "",
    at: int = 1_800_000_000,
    size: int = 1000,
) -> MessageEv:
    """Return a picture as it arrives, which a ``FakeClient`` downloads by its id."""
    event = message(message_id, chat, "", sender=sender, at=at)
    image = event.Message.imageMessage
    image.mimetype = "image/jpeg"
    image.caption = caption
    image.fileLength = size
    image.directPath = f"/{message_id}"
    return event


def history(chat: str, *entries: tuple[str, str, str, int]) -> HistorySyncEv:
    """Return a piece of history: (id, sender or "" for me, text, time) each."""
    event = HistorySyncEv()
    conversation = event.Data.conversations.add()
    conversation.ID = chat
    for message_id, sender, text, at in entries:
        web = conversation.messages.add().message
        web.key.ID = message_id
        web.key.remoteJID = chat
        web.key.fromMe = not sender
        if sender and chat.endswith("@g.us"):
            web.key.participant = sender
        web.messageTimestamp = at
        web.message.conversation = text
    return event


class _Events:
    def __init__(self) -> None:
        self.handlers: dict[Any, Callable[..., Any]] = {}
        self.on_qr: Callable[..., Any] | None = None

    def __call__(self, event: Any) -> Callable[[Callable[..., Any]], None]:
        def register(handler: Callable[..., Any]) -> None:
            self.handlers[event] = handler

        return register

    def qr(self, handler: Callable[..., Any]) -> None:
        self.on_qr = handler


class _Contacts:
    def __init__(self, names: dict[str, str]) -> None:
        self._names = names

    async def get_contact(self, who: JID) -> ContactInfo:
        name = self._names.get(f"{who.User}@{who.Server}")
        return ContactInfo(Found=name is not None, FullName=name or "")


class FakeClient:
    """Stands in for ``NewAClient``: it delivers what it was given.

    A linked client says that it is connected, hands over ``arrives`` and
    says that it is done. An unlinked one offers a QR code, and becomes
    linked when ``PairPhone`` is called, unless ``pairs`` is false.
    """

    def __init__(
        self,
        *,
        linked: bool = True,
        arrives: tuple[Any, ...] = (),
        groups: dict[str, str] | None = None,
        members: dict[str, list[str]] | None = None,
        communities: dict[str, str] | None = None,
        outside: dict[str, str] | None = None,
        alone: dict[str, str] | None = None,
        me: str = "972500000000@s.whatsapp.net",
        contacts: dict[str, str] | None = None,
        phones: dict[str, str] | None = None,
        pairs: bool = True,
        answers: bool = True,
    ) -> None:
        self.linked = linked
        self.arrives = arrives
        self.groups = groups or {}
        # The members of a group, and the community that a group announces in.
        self.members = members or {}
        self.communities = communities or {}
        # Groups that WhatsApp knows of but the user is not in, by name.
        self.outside = outside or {}
        # Names that a group has only when asked for alone.
        self.alone = alone or {}
        self.me = me
        self.contact = _Contacts(contacts or {})
        self.phones = phones or {}
        self.pairs = pairs
        self.answers = answers
        self.event = _Events()
        self.path = ""
        self.paired_with: list[str] = []
        self.stopped = asyncio.Event()
        self.connections = 0
        # How many connections there were when a pairing code was asked for.
        self.paired_on: list[int] = []
        # The reactions that were sent: chat, sender, message id, emoji.
        self.reactions: list[tuple[str, str, str, str]] = []
        self.takes_reactions = True
        # The text messages that were sent: chat, text.
        self.sent: list[tuple[str, str]] = []
        # What a picture downloads as, by the id of its message. A picture
        # that is not here fails to download.
        self.downloads: dict[str, bytes] = {}
        self.downloaded: list[str] = []

    def __call__(self, path: str) -> "FakeClient":
        self.path = path
        self.stopped = asyncio.Event()
        return self

    async def _fire(self, name: str, event: Any = None) -> None:
        from neonize.aioze import events

        handler = self.event.handlers.get(getattr(events, name))
        if handler is not None:
            await handler(self, event)

    async def _hand_over(self) -> None:
        from neonize.aioze import events

        await self._fire("ConnectedEv")
        for event in self.arrives:
            name = "HistorySyncEv" if isinstance(event, HistorySyncEv) else "MessageEv"
            await self._fire(name, event)
        await self._fire("OfflineSyncCompletedEv", events.OfflineSyncCompletedEv())

    async def connect(self) -> "asyncio.Task[None]":
        self.connections += 1

        async def run() -> None:
            if not self.answers:
                pass
            elif self.linked:
                await self._hand_over()
            elif self.event.on_qr is not None:
                await self.event.on_qr(self, b"a-qr-code")
            await self.stopped.wait()

        return asyncio.ensure_future(run())

    async def stop(self) -> None:
        self.stopped.set()

    async def PairPhone(self, phone: str, show_push_notification: bool) -> str:
        self.paired_with.append(phone)
        self.paired_on.append(self.connections)
        if self.pairs:
            self.linked = True
            asyncio.ensure_future(self._hand_over())
        return "ABCD-1234"

    def _group(self, address: str) -> GroupInfo:
        group = GroupInfo()
        group.JID.CopyFrom(jid(address))
        group.GroupName.Name = self.groups.get(address, self.outside.get(address, ""))
        for member in self.members.get(address, []):
            group.Participants.add().JID.CopyFrom(jid(member))
        if address in self.communities:
            group.GroupIsDefaultSub.IsDefaultSubGroup = True
            group.GroupLinkedParent.LinkedParentJID.CopyFrom(
                jid(self.communities[address])
            )
        return group

    async def get_joined_groups(self) -> list[GroupInfo]:
        return [self._group(address) for address in self.groups]

    async def get_group_info(self, group: JID) -> GroupInfo:
        address = f"{group.User}@{group.Server}"
        found = self._group(address)
        if address in self.alone:
            found.GroupName.Name = self.alone[address]
        return found

    async def get_me(self) -> Device:
        return Device(JID=jid(self.me))

    async def build_reaction(
        self, chat: JID, sender: JID, message_id: str, reaction: str
    ) -> tuple[str, str, str, str]:
        return (
            f"{chat.User}@{chat.Server}",
            f"{sender.User}@{sender.Server}",
            message_id,
            reaction,
        )

    async def send_message(self, to: JID, message: Any) -> Any:
        if not self.takes_reactions:
            raise RuntimeError("not-authorized")
        if isinstance(message, str):
            self.sent.append((f"{to.User}@{to.Server}", message))
            return SimpleNamespace(ID=f"sent-{len(self.sent)}")
        assert message[0] == f"{to.User}@{to.Server}"
        self.reactions.append(message)
        return None

    async def download_any(self, message: Any) -> bytes:
        message_id = str(message.imageMessage.directPath).lstrip("/")
        self.downloaded.append(message_id)
        if message_id not in self.downloads:
            raise RuntimeError("download failed with status code 410")
        return self.downloads[message_id]

    async def get_pn_from_lid(self, who: JID) -> JID:
        return jid(self.phones[f"{who.User}@{who.Server}"])

    # The hidden id (LID) of a person, by phone number, that the device knows.
    lids: dict[str, str] = {}

    async def get_lid_from_pn(self, who: JID) -> JID:
        found = self.lids.get(f"{who.User}@{who.Server}")
        if found is None:
            raise RuntimeError("no LID for this phone number")
        return jid(found, device=3)
