"""Webtop (SmartSchool): the portal of many schools in Israel.

Webtop has no public API. Its website and app talk to
``webtopserver.smartschool.co.il``, and the unofficial library ``pywebtop``
talks to it the same way: it logs in with a parent's user name and
password and reads the messages, and the homework of each child.

What the server answers is not documented. It is read here as loosely as
it can be: a field is looked for under the names it is likely to have, in
any case, and each item keeps everything the server gave for it as JSON,
so that a workflow can get at what this module does not know about.
"""

from __future__ import annotations

import datetime
import html
import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import dateutil.tz
from webtop import WebtopClient, WebtopError, WebtopLoginError

from spanreed.config_form import described
from spanreed.interaction import UserInteractionApi
from spanreed.plugin import Plugin
from spanreed.user import User

if TYPE_CHECKING:
    from spanreed.workflows.blocks import Block

# pywebtop logs the user name of every login. Only its warnings and errors
# go to Spanreed's log.
logging.getLogger("webtop").setLevel(logging.WARNING)

TIMEOUT_S = 30.0


class WebtopNotSetUp(Exception):
    """The user has not entered a Webtop user name and password."""


class WebtopAnswerError(Exception):
    """Webtop answered with something that cannot be read."""


@dataclass
class UserConfig:
    """The parent's login to Webtop."""

    username: str = described("The user name you log in to Webtop with", default="")
    password: str = described("The password you log in to Webtop with", default="")


# -- reading what the server answers ---------------------------------------------


def field_of(item: Mapping[str, Any], *names: str) -> Any:
    """Return the first value of ``item`` under one of ``names``.

    Names are compared without case and without underscores, so that
    ``"sender_name"`` finds ``SenderName``. A value that is ``None`` or an
    empty string counts as missing. Return ``None`` if none is there.
    """
    by_name = {_plain(key): value for key, value in item.items()}
    for name in names:
        value = by_name.get(_plain(name))
        if value is not None and value != "":
            return value
    return None


def _plain(name: str) -> str:
    return name.replace("_", "").lower()


def text_of(value: Any) -> str:
    """Return a value as plain text: HTML tags out, entities read, spaces tidy."""
    if value is None:
        return ""
    text = str(value)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text).replace("\xa0", " ")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def raw_of(item: Mapping[str, Any]) -> str:
    """Return everything the server gave for an item, as JSON."""
    return json.dumps(item, ensure_ascii=False, default=str, sort_keys=True)


_ISRAEL = dateutil.tz.gettz("Asia/Jerusalem")
_DOTNET_DATE_RE = re.compile(r"/Date\((-?\d+)")
_DAY_FORMATS = ("%d/%m/%Y", "%d.%m.%Y", "%d-%m-%Y", "%d/%m/%y", "%d.%m.%y")


def day_of(value: Any) -> str | None:
    """Return the day of a date as 2026-12-27, or ``None`` if it can't be read.

    Webtop may give a date as ISO text, as an Israeli 27/12/2026 or as the
    ``/Date(1798329600000)/`` of .NET.
    """
    if value is None or value == "":
        return None
    text = str(value).strip()
    if match := _DOTNET_DATE_RE.search(text):
        moment = datetime.datetime.fromtimestamp(
            int(match.group(1)) / 1000, tz=datetime.timezone.utc
        )
        return moment.astimezone(_ISRAEL).date().isoformat()
    try:
        moment = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        pass
    else:
        # A time with an offset is a moment: its day is the one in Israel.
        if moment.tzinfo is not None:
            moment = moment.astimezone(_ISRAEL)
        return moment.date().isoformat()
    day_part = text.split()[0] if text.split() else text
    for day_format in _DAY_FORMATS:
        try:
            return datetime.datetime.strptime(day_part, day_format).date().isoformat()
        except ValueError:
            continue
    return None


def items_of(body: Any, *preferred: str) -> list[dict[str, Any]]:
    """Return the list of items in an answer of the server.

    An answer is ``{"status": true, "data": ...}``, where ``data`` is the
    list itself, or an object that holds it: under one of ``preferred``,
    or as its only list of objects. Raise ``WebtopAnswerError`` for an
    answer whose status is false.
    """
    data = body
    if isinstance(body, Mapping):
        if body.get("status") is False:
            reason = body.get("errorDescription") or body.get("errorId") or "no reason"
            raise WebtopAnswerError(f"Webtop refused: {reason}")
        if "data" in body:
            data = body["data"]
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if not isinstance(data, Mapping):
        return []
    found = field_of(data, *preferred) if preferred else None
    if isinstance(found, list):
        return [item for item in found if isinstance(item, dict)]
    lists = [
        value
        for value in data.values()
        if isinstance(value, list) and any(isinstance(v, dict) for v in value)
    ]
    if len(lists) == 1:
        return [item for item in lists[0] if isinstance(item, dict)]
    return []


# -- what Webtop has ---------------------------------------------------------------


@dataclass
class Message:
    """A message in the inbox."""

    id: str
    subject: str
    sender: str
    date: str
    day: str | None
    preview: str
    read: bool | None
    raw: str

    @classmethod
    def from_json(cls, item: Mapping[str, Any]) -> Message:
        """Read a message of the inbox."""
        date = field_of(
            item,
            "sendingDate",
            "sendDate",
            "sentDate",
            "messageDate",
            "date",
            "createDate",
        )
        subject = text_of(field_of(item, "subject", "title", "messageSubject"))
        sender = text_of(
            field_of(item, "senderName", "sender", "fromName", "from", "teacherName")
        )
        read = field_of(item, "isRead", "hasRead", "read", "wasRead")
        message_id = field_of(item, "messageId", "id", "msgId", "messageID")
        if message_id is None:
            # A message with no id is told apart by what it is.
            message_id = f"{sender}|{date}|{subject}"
        return cls(
            id=str(message_id),
            subject=subject,
            sender=sender,
            date="" if date is None else str(date),
            day=day_of(date),
            preview=text_of(
                field_of(
                    item,
                    "preview",
                    "bodyPreview",
                    "shortBody",
                    "body",
                    "content",
                    "text",
                )
            ),
            read=read if isinstance(read, bool) else None,
            raw=raw_of(item),
        )


@dataclass
class Student:
    """A child that the parent's login is linked to."""

    name: str
    # The id to switch to the child with. Empty for the only child of a
    # login that is not linked to others.
    switch_id: str
    raw: Mapping[str, Any]

    @classmethod
    def from_json(cls, item: Mapping[str, Any]) -> Student:
        """Read a child of the list of linked students."""
        first = field_of(item, "firstName", "studentFirstName", "privateName")
        last = field_of(item, "lastName", "studentLastName", "familyName")
        name = field_of(item, "studentName", "fullName", "name", "studentLogin")
        if first or last:
            name = " ".join(str(part) for part in (first, last) if part)
        return cls(
            name=text_of(name),
            switch_id=str(field_of(item, "studentId", "id", "userId") or ""),
            raw=item,
        )


@dataclass
class Homework:
    """A piece of homework."""

    # The id that Webtop gives it, or, without one, what it is.
    id: str
    subject: str
    text: str
    date: str
    day: str | None
    teacher: str
    raw: str

    @classmethod
    def from_json(cls, item: Mapping[str, Any]) -> Homework:
        """Read a piece of homework."""
        date = field_of(
            item,
            "homeworkDate",
            "homeWorkDate",
            "dueDate",
            "date",
            "lessonDate",
            "toDate",
            "createDate",
        )
        subject = text_of(
            field_of(item, "subjectName", "subject", "lessonName", "lesson", "title")
        )
        text = text_of(
            field_of(
                item,
                "homeWork",
                "homework",
                "homeworkText",
                "description",
                "content",
                "text",
                "remark",
            )
        )
        homework_id = field_of(item, "homeworkId", "homeWorkId", "id", "ID")
        if homework_id is None:
            # Homework with no id is told apart by what it is.
            homework_id = f"{subject}|{date}|{text}"
        return cls(
            id=str(homework_id),
            subject=subject,
            text=text,
            date="" if date is None else str(date),
            day=day_of(date),
            teacher=text_of(field_of(item, "teacherName", "teacher")),
            raw=raw_of(item),
        )


class Webtop:
    """A parent's login to Webtop, for as long as a ``with`` lasts.

    ``async with Webtop(username, password) as webtop:`` logs in.
    """

    def __init__(
        self,
        username: str,
        password: str,
        client_factory: Callable[..., Any] = WebtopClient,
    ) -> None:
        """Keep the login. Nothing is asked of Webtop yet."""
        self._username = username
        self._password = password
        self._client_factory = client_factory
        self._client: Any = None

    @classmethod
    async def for_user(cls, user: User) -> Webtop:
        """Return the user's login, from the settings of the plugin.

        Raise ``WebtopNotSetUp`` if the user name or the password is missing.
        """
        config = await WebtopPlugin.get_config(user)
        if not config.username or not config.password:
            raise WebtopNotSetUp(
                "Enter your Webtop user name and password in the settings of "
                "the Webtop plugin."
            )
        return cls(config.username, config.password)

    async def __aenter__(self) -> Webtop:
        """Log in."""
        self._client = self._client_factory(
            self._username, self._password, timeout=TIMEOUT_S
        )
        try:
            await self._client.login()
        except WebtopLoginError as e:
            await self._client.close()
            raise WebtopLoginError(
                "Webtop did not let Spanreed log in with the user name and "
                f"password in the settings of the Webtop plugin. ({e})"
            ) from None
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Close the connection."""
        if self._client is not None:
            await self._client.close()
            self._client = None

    async def messages(self) -> list[Message]:
        """Return the first page of the inbox, as the server orders it."""
        body = await self._client.get_messages_inbox(page_id=1)
        return [
            Message.from_json(item)
            for item in items_of(body, "messages", "messagesList", "items", "inbox")
        ]

    async def students(self) -> list[Student]:
        """Return the children the login is linked to.

        A login that is not linked to others is the one child's.
        """
        linked = await self._client.get_linked_students()
        students = [
            Student.from_json(item)
            for item in (linked if isinstance(linked, list) else [])
            if isinstance(item, Mapping)
        ]
        if students:
            return students
        session = self._client.session
        data = session.raw_login_data or {}
        name = " ".join(
            part for part in (session.first_name, session.last_name) if part
        )
        return [
            Student(
                name=name or text_of(field_of(data, "studentName")),
                switch_id="",
                raw=data,
            )
        ]

    async def homework(self, student: Student) -> list[Homework]:
        """Return the homework of a child."""
        if student.switch_id:
            session = await self._client.switch_student(student.switch_id)
        else:
            session = self._client.session
        data = session.raw_login_data or {}
        encrypted_id = field_of(data, "id", "encryptedStudentId", "studentEncryptedId")
        class_code = field_of(data, "classCode", "class_code")
        class_number = field_of(data, "classNumber", "class_number")
        if encrypted_id is None or class_code is None or class_number is None:
            raise WebtopAnswerError(
                "Webtop did not say which class the child is in. It gave: "
                + ", ".join(sorted(str(key) for key in data))
            )
        body = await self._client.get_homework(
            encrypted_student_id=str(encrypted_id),
            class_code=int(class_code),
            class_number=int(class_number),
        )
        return [
            Homework.from_json(item)
            for item in items_of(body, "homework", "homeWork", "homeworks", "items")
        ]


def pick_student(students: Iterable[Student], wanted: str) -> Student:
    """Return the child whose name has ``wanted`` in it.

    With no name, return the only child. Raise ``ValueError`` if no child,
    or more than one, fits.
    """
    students = list(students)
    wanted = wanted.strip()
    if not students:
        raise ValueError("Webtop lists no child for this login.")
    names = ", ".join(student.name or "(no name)" for student in students)
    if not wanted:
        if len(students) == 1:
            return students[0]
        raise ValueError(f"Say which child: {names}.")
    fits = [s for s in students if wanted.casefold() in s.name.casefold()]
    if len(fits) == 1:
        return fits[0]
    exact = [s for s in fits if s.name.casefold() == wanted.casefold()]
    if len(exact) == 1:
        return exact[0]
    if not fits:
        raise ValueError(f"No child named {wanted} in Webtop. It lists: {names}.")
    raise ValueError(f"More than one child fits {wanted}: {names}.")


class WebtopPlugin(Plugin[UserConfig]):
    """The parent's login to Webtop, and the Webtop blocks."""

    @classmethod
    def name(cls) -> str:
        return "Webtop"

    @classmethod
    def has_user_config(cls) -> bool:
        return True

    @classmethod
    def get_config_class(cls) -> type[UserConfig]:
        return UserConfig

    def blocks(self) -> list["Block"]:
        """Return the Webtop blocks for workflows."""
        # Imported here: the blocks import this module.
        from spanreed.apis.webtop_blocks import webtop_blocks

        return webtop_blocks()

    @classmethod
    async def ask_for_user_config(cls, user: User) -> None:
        """Save empty settings, and say where to enter the login.

        The password is not asked for in chat, where it would stay. The
        settings page of the web UI keeps it as a secret.
        """
        if await cls.get_saved_config_data(user) is None:
            await cls.set_config(user, UserConfig())
        bot: UserInteractionApi = await UserInteractionApi.for_user(user)
        await bot.send_message(
            "Enter your Webtop user name and password in Settings → Webtop "
            "on Spanreed's web page."
        )


__all__ = [
    "Homework",
    "Message",
    "Student",
    "UserConfig",
    "Webtop",
    "WebtopAnswerError",
    "WebtopError",
    "WebtopLoginError",
    "WebtopNotSetUp",
    "WebtopPlugin",
    "pick_student",
]
