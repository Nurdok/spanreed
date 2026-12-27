import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from spanreed.apis.webtop import (
    Homework,
    Message,
    Student,
    Webtop,
    WebtopAnswerError,
    WebtopLoginError,
    WebtopNotSetUp,
    WebtopPlugin,
    UserConfig,
    day_of,
    field_of,
    items_of,
    pick_student,
    text_of,
)
from spanreed.apis.webtop_test_data import (
    HOMEWORK_ANSWER,
    INBOX_ANSWER,
    LINKED_STUDENTS,
    FakeClient,
    fake_session,
)
from spanreed.config_form import form_schema
from spanreed.test_utils import mock_user_find_by_id


def _webtop(client: FakeClient) -> Webtop:
    return Webtop("parent", "secret", client_factory=client)


# -- reading the answers ------------------------------------------------------


def test_a_field_is_found_under_any_case_and_without_underscores() -> None:
    item = {"SenderName": "המורה", "subject": "", "Title": "טיול"}

    assert field_of(item, "sender_name") == "המורה"
    # An empty value counts as missing: the next name is tried.
    assert field_of(item, "subject", "title") == "טיול"
    assert field_of(item, "nothing") is None


def test_text_loses_its_html_and_keeps_its_lines() -> None:
    assert text_of("<p>שלום&nbsp;הורים</p><p>מחר  <b>טיול</b></p>") == (
        "שלום הורים\nמחר טיול"
    )
    assert text_of(None) == ""


@pytest.mark.parametrize(
    "value,day",
    [
        ("2026-12-27T08:30:00", "2026-12-27"),
        # A moment late at night in UTC is the next day in Israel.
        ("2026-12-27T22:30:00Z", "2026-12-28"),
        ("27/12/2026", "2026-12-27"),
        ("27.12.2026 08:30", "2026-12-27"),
        # Midnight of Israel, as .NET gives it.
        ("/Date(1798322400000)/", "2026-12-27"),
        ("tomorrow", None),
        ("", None),
        (None, None),
    ],
)
def test_a_day_is_read_from_the_dates_webtop_may_give(value: Any, day: str) -> None:
    assert day_of(value) == day


def test_the_items_are_found_in_the_data_of_an_answer() -> None:
    assert items_of({"status": True, "data": [{"a": 1}, "x"]}) == [{"a": 1}]
    assert items_of({"status": True, "data": {"messages": [{"a": 1}], "total": 1}}) == [
        {"a": 1}
    ]
    # An object with one list of objects holds the items under any name.
    assert items_of({"data": {"rows": [{"a": 1}], "tags": ["x"]}}) == [{"a": 1}]
    assert items_of({"data": None}) == []


def test_an_answer_whose_status_is_false_is_an_error() -> None:
    with pytest.raises(WebtopAnswerError, match="session expired"):
        items_of({"status": False, "errorDescription": "session expired"})


# -- messages --------------------------------------------------------------------


def test_the_messages_of_the_inbox_are_read() -> None:
    client = FakeClient()

    async def read() -> list[Message]:
        async with _webtop(client) as webtop:
            return await webtop.messages()

    messages = asyncio.run(read())

    assert client.logged_in and client.closed
    assert [(m.id, m.subject, m.sender, m.day, m.read) for m in messages] == [
        ("m-2", "טיול שנתי", "מחנכת א׳3", "2026-12-27", False),
        ("m-1", "אסיפת הורים", "מזכירות", "2026-12-20", True),
    ]
    assert messages[0].preview == "שלום הורים,\nמחר יוצאים לטיול."
    assert json.loads(messages[0].raw)["messageId"] == "m-2"


def test_a_message_with_no_id_is_told_apart_by_what_it_is() -> None:
    message = Message.from_json({"subject": "x", "senderName": "y", "date": "z"})

    assert message.id == "y|z|x"


def test_a_login_that_webtop_refuses_says_where_the_login_is() -> None:
    client = FakeClient(refuse_login=True)

    async def read() -> None:
        async with _webtop(client) as webtop:
            await webtop.messages()

    with pytest.raises(WebtopLoginError, match="settings of the Webtop plugin"):
        asyncio.run(read())
    assert client.closed


# -- students and homework -----------------------------------------------------


def test_the_linked_children_are_listed() -> None:
    client = FakeClient()

    async def read() -> list[Student]:
        async with _webtop(client) as webtop:
            return await webtop.students()

    assert [(s.name, s.switch_id) for s in asyncio.run(read())] == [
        ("שגב רחום", "enc-segev"),
        ("דפנה רחום", "enc-daphne"),
    ]


def test_a_login_with_no_linked_children_is_the_childs_own() -> None:
    client = FakeClient(linked=[])

    async def read() -> list[Student]:
        async with _webtop(client) as webtop:
            return await webtop.students()

    [student] = asyncio.run(read())
    assert (student.name, student.switch_id) == ("שגב רחום", "")


def test_the_homework_of_a_child_is_read_after_switching_to_them() -> None:
    client = FakeClient()

    async def read() -> list[Homework]:
        async with _webtop(client) as webtop:
            [segev, _] = await webtop.students()
            return await webtop.homework(segev)

    homework = asyncio.run(read())

    assert client.switched_to == ["enc-segev"]
    assert client.homework_asked == [
        {"encrypted_student_id": "enc-id-segev", "class_code": 1, "class_number": 3}
    ]
    assert [(h.subject, h.text, h.day, h.teacher) for h in homework] == [
        ("חשבון", "עמוד 12 תרגילים 1-4", "2026-12-28", "רונית"),
        ("עברית", "לקרוא את הסיפור", "2026-12-29", ""),
        ("אנגלית", "שיר", None, ""),
    ]


def test_a_child_whose_class_webtop_does_not_give_is_an_error() -> None:
    client = FakeClient(switched_data={"id": "enc-id-segev", "token": "t"})

    async def read() -> None:
        async with _webtop(client) as webtop:
            await webtop.homework(Student("שגב", "enc-segev", {}))

    # The error names the fields, never their values.
    with pytest.raises(WebtopAnswerError, match="It gave: id, token$"):
        asyncio.run(read())


@pytest.mark.parametrize(
    "wanted,name",
    [("שגב", "שגב רחום"), ("  דפנה ", "דפנה רחום"), ("segev", "Segev R")],
)
def test_a_child_is_picked_by_part_of_their_name(wanted: str, name: str) -> None:
    students = [
        Student("שגב רחום", "1", {}),
        Student("דפנה רחום", "2", {}),
        Student("Segev R", "3", {}),
    ]
    assert pick_student(students, wanted).name == name


def test_picking_a_child_says_which_children_there_are() -> None:
    students = [Student("שגב רחום", "1", {}), Student("דפנה רחום", "2", {})]

    with pytest.raises(ValueError, match="Say which child: שגב רחום, דפנה רחום"):
        pick_student(students, "")
    with pytest.raises(ValueError, match="More than one child fits רחום"):
        pick_student(students, "רחום")
    with pytest.raises(ValueError, match="No child named יואב"):
        pick_student(students, "יואב")
    assert pick_student(students[:1], "").name == "שגב רחום"


# -- the plugin ------------------------------------------------------------------


def test_the_password_is_a_secret_of_the_settings_form() -> None:
    modes = {f["name"]: f["mode"] for f in form_schema(UserConfig)["fields"]}

    assert modes == {"username": "plain", "password": "secret"}


def test_a_login_needs_a_user_name_and_a_password() -> None:
    config = AsyncMock(return_value=UserConfig(username="parent"))
    with patch.object(WebtopPlugin, "get_config", new=config):
        with pytest.raises(WebtopNotSetUp, match="settings of the Webtop plugin"):
            asyncio.run(Webtop.for_user(mock_user_find_by_id(4)))


def test_test_data_is_shaped_like_answers() -> None:
    # Guards the fake: its answers go through the same reading as real ones.
    assert items_of(INBOX_ANSWER) and items_of(HOMEWORK_ANSWER)
    assert LINKED_STUDENTS and fake_session().raw_login_data
