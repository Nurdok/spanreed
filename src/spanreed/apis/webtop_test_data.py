"""Made-up answers of Webtop, and a client that gives them.

Webtop's answers are not documented. These are shaped as pywebtop
describes them, with field names that the reading code looks for. They
are not copied from the real server.
"""

from typing import Any

from webtop import WebtopLoginError, WebtopSession

INBOX_ANSWER: dict[str, Any] = {
    "status": True,
    "data": {
        "totalCount": 2,
        "messagesList": [
            {
                "messageId": "m-2",
                "subject": "טיול שנתי",
                "senderName": "מחנכת א׳3",
                "sendingDate": "2026-12-27T08:15:00",
                "preview": "<p>שלום הורים,</p><p>מחר יוצאים&nbsp;לטיול.</p>",
                "isRead": False,
            },
            {
                "messageId": "m-1",
                "subject": "אסיפת הורים",
                "senderName": "מזכירות",
                "sendingDate": "20/12/2026",
                "isRead": True,
            },
        ],
    },
}

LINKED_STUDENTS: list[dict[str, Any]] = [
    {"studentId": "enc-segev", "firstName": "שגב", "lastName": "רחום"},
    {"studentId": "enc-daphne", "firstName": "דפנה", "lastName": "רחום"},
]

HOMEWORK_ANSWER: dict[str, Any] = {
    "status": True,
    "data": [
        {
            "subjectName": "חשבון",
            "homeWork": "עמוד 12 תרגילים 1-4",
            "homeworkDate": "2026-12-28T00:00:00",
            "teacherName": "רונית",
        },
        {
            "subjectName": "עברית",
            "homeWork": "לקרוא את הסיפור",
            "homeworkDate": "29/12/2026",
        },
        {"subjectName": "אנגלית", "homeWork": "שיר", "homeworkDate": "soon"},
    ],
}

SEGEV_DATA: dict[str, Any] = {
    "id": "enc-id-segev",
    "classCode": 1,
    "classNumber": "3",
    "firstName": "שגב",
    "lastName": "רחום",
}


def fake_session(data: dict[str, Any] | None = None) -> WebtopSession:
    """Return a session as pywebtop makes one from a login's data."""
    data = dict(SEGEV_DATA if data is None else data)
    return WebtopSession(
        token="token",
        first_name=data.get("firstName"),
        last_name=data.get("lastName"),
        raw_login_data=data,
    )


class FakeClient:
    """Stands in for pywebtop's ``WebtopClient``, and its factory.

    Calling it, as ``Webtop`` calls the class, returns it.
    """

    def __init__(
        self,
        *,
        refuse_login: bool = False,
        linked: list[dict[str, Any]] | None = None,
        switched_data: dict[str, Any] | None = None,
        inbox: dict[str, Any] | None = None,
        homework: dict[str, Any] | None = None,
    ) -> None:
        self.refuse_login = refuse_login
        self.linked = LINKED_STUDENTS if linked is None else linked
        self.switched_data = switched_data
        self.inbox = INBOX_ANSWER if inbox is None else inbox
        self.homework_answer = HOMEWORK_ANSWER if homework is None else homework
        self.logged_in = False
        self.closed = False
        self.switched_to: list[str] = []
        self.homework_asked: list[dict[str, Any]] = []
        self.made_with: tuple[Any, ...] = ()
        self.session = fake_session()

    def __call__(self, *args: Any, **kwargs: Any) -> "FakeClient":
        self.made_with = (args, kwargs)
        return self

    async def login(self) -> WebtopSession:
        if self.refuse_login:
            raise WebtopLoginError("Login returned status=false.")
        self.logged_in = True
        return self.session

    async def close(self) -> None:
        self.closed = True

    async def get_messages_inbox(self, *, page_id: int = 1, **_: Any) -> Any:
        return self.inbox

    async def get_linked_students(self) -> list[dict[str, Any]]:
        return self.linked

    async def switch_student(self, student_id: str) -> WebtopSession:
        self.switched_to.append(student_id)
        self.session = fake_session(self.switched_data)
        return self.session

    async def get_homework(self, **asked: Any) -> Any:
        self.homework_asked.append(asked)
        return self.homework_answer
