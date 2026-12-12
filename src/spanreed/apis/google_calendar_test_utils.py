"""A stand-in for Google, for the tests of the calendar."""

from __future__ import annotations

from typing import Any


class _Answer:
    def __init__(self, status: int, body: Any) -> None:
        self.status = status
        self._body = body

    async def json(self, content_type: str | None = None) -> Any:
        return self._body

    async def __aenter__(self) -> "_Answer":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


class FakeGoogle:
    """Stands in for ``aiohttp.ClientSession``: it answers in order.

    ``asked`` holds each request: the method, the address, and how it was
    made.
    """

    def __init__(self, *answers: tuple[int, Any]) -> None:
        self._answers = list(answers)
        self.asked: list[tuple[str, str, dict[str, Any]]] = []

    def __call__(self, **how: Any) -> "FakeGoogle":
        return self

    async def __aenter__(self) -> "FakeGoogle":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    def request(self, method: str, url: str, **how: Any) -> _Answer:
        self.asked.append((method, url, how))
        return _Answer(*self._answers.pop(0))

    def post(self, url: str, **how: Any) -> _Answer:
        return self.request("POST", url, **how)
