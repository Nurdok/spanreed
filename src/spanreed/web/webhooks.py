"""The web addresses of workflows: how a device runs a workflow by itself.

A workflow whose trigger is "When its web address is called" can have an
address, ``/app/hooks/wh_<id>``, and a token for it, both made on the
workflow's page. A POST to the address with the token in its
``Authorization: Bearer …`` header runs the workflow (see the route in
``routes``).

The id of the address is not a secret: the token is. It is shown once,
and only its SHA-256 digest is kept, as for an agent token. Making the
token again (rotating it) keeps the address and stops the old token.
Revoking it keeps the address too, with no token, so that nothing can run
the workflow from there until a new token is made.

Neither the token nor what a call sends is ever written to the log.
"""

from __future__ import annotations

import collections
import datetime
import hashlib
import hmac
import json
import math
import secrets
import time
from dataclasses import dataclass
from typing import Any

from spanreed.storage import redis_api
from spanreed.web import auth

# What an id and a token start with, so that one found in a file can be
# told apart from other ids and tokens.
ID_PREFIX = "wh_"
TOKEN_PREFIX = "spanreed_hook_"
# The path of an address, after ``/app``.
PATH = "/hooks/"


@dataclass
class Hook:
    """What is kept of the address of a workflow: not its token."""

    id: str
    workflow_id: str
    user_id: int
    # The day the token was made, and empty if it was revoked.
    token_created: str

    @property
    def has_token(self) -> bool:
        """Return whether a token can run the workflow from the address."""
        return bool(self.token_created)

    @property
    def address(self) -> str:
        """Return the whole address, as a device calls it."""
        return address_of(self.id)


def address_of(hook_id: str, base_url: str = auth.BASE_URL) -> str:
    """Return the address of a hook id."""
    return f"{base_url}/app{PATH}{hook_id}"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _hook_key(hook_id: str) -> str:
    return f"web-ui:webhook:{hook_id}"


def _workflow_key(workflow_id: str) -> str:
    return f"web-ui:workflow:{workflow_id}:webhook"


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _today() -> str:
    # Indirection so that tests can set the day.
    return datetime.datetime.now(datetime.timezone.utc).date().isoformat()


async def _stored(hook_id: str) -> dict[str, Any] | None:
    raw = await redis_api.get(_hook_key(hook_id))
    return None if raw is None else dict(json.loads(_text(raw)))


async def _hook_id_of(workflow_id: str) -> str | None:
    raw = await redis_api.get(_workflow_key(workflow_id))
    return None if raw is None else _text(raw)


def _hook(hook_id: str, data: dict[str, Any]) -> Hook:
    return Hook(
        id=hook_id,
        workflow_id=data["workflow_id"],
        user_id=int(data["user_id"]),
        token_created=data["created"] if data.get("digest") else "",
    )


async def of_workflow(workflow_id: str) -> Hook | None:
    """Return the address of a workflow, or ``None`` if it has none yet."""
    hook_id = await _hook_id_of(workflow_id)
    if hook_id is None:
        return None
    data = await _stored(hook_id)
    return None if data is None else _hook(hook_id, data)


async def make_token(workflow_id: str, user_id: int) -> tuple[Hook, str]:
    """Make a token for the address of a workflow. Return the address and it.

    The workflow keeps its address if it has one, and gets one if not. A
    token it had before stops working.
    """
    hook_id = await _hook_id_of(workflow_id) or ID_PREFIX + secrets.token_urlsafe(12)
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    data = {
        "workflow_id": workflow_id,
        "user_id": user_id,
        "digest": _digest(token),
        "created": _today(),
    }
    await redis_api.set(_hook_key(hook_id), json.dumps(data))
    await redis_api.set(_workflow_key(workflow_id), hook_id)
    return _hook(hook_id, data), token


async def revoke(workflow_id: str) -> bool:
    """Make the token of a workflow's address stop working.

    The address stays, with no token. Return whether there was a token.
    """
    hook_id = await _hook_id_of(workflow_id)
    data = None if hook_id is None else await _stored(hook_id)
    if hook_id is None or data is None or not data.get("digest"):
        return False
    data["digest"] = ""
    await redis_api.set(_hook_key(hook_id), json.dumps(data))
    return True


async def forget(workflow_id: str) -> None:
    """Delete the address of a workflow, which is deleted itself."""
    hook_id = await _hook_id_of(workflow_id)
    if hook_id is not None:
        await redis_api.delete(_hook_key(hook_id))
    await redis_api.delete(_workflow_key(workflow_id))


async def checked(hook_id: str, token: str | None) -> Hook | None:
    """Return the address that a token is for, or ``None`` if it is not.

    ``None`` for an address that does not exist, one with no token, and a
    token that is not its own: whoever calls cannot tell them apart.
    """
    given = _digest(token or "")
    data = await _stored(hook_id) if hook_id.startswith(ID_PREFIX) else None
    kept = str(data.get("digest") or "") if data else ""
    # Compared even when there is nothing to compare with, so that the
    # time an answer takes says nothing either.
    same = hmac.compare_digest(given, kept or _digest(secrets.token_hex(16)))
    if data is None or not kept or not token or not same:
        return None
    return _hook(hook_id, data)


class Limit:
    """At most so many calls in a minute, for each key, kept in memory.

    A key is a hook id, for the calls that run its workflow, or a client,
    for the calls whose token was wrong. A restart forgets the counts,
    which is fine for what they guard against: a device gone wild, and one
    who tries tokens.
    """

    WINDOW_S = 60.0

    def __init__(self, most: int) -> None:
        self.most = most
        self._times: dict[str, collections.deque[float]] = {}

    def _recent(self, key: str, now: float) -> collections.deque[float]:
        times = self._times.setdefault(key, collections.deque())
        while times and times[0] <= now - self.WINDOW_S:
            times.popleft()
        if not times:
            # Forget keys that are quiet, so that the counts do not grow.
            del self._times[key]
            times = self._times.setdefault(key, collections.deque())
        return times

    def reached(self, key: str) -> bool:
        """Return whether a key has had its calls for this minute."""
        return len(self._recent(key, _monotonic())) >= self.most

    def count(self, key: str) -> None:
        """Count a call of a key."""
        self._recent(key, _monotonic()).append(_monotonic())

    def wait_s(self, key: str) -> int:
        """Return in how many seconds a key can call again."""
        times = self._recent(key, _monotonic())
        if len(times) < self.most:
            return 0
        return max(1, math.ceil(times[0] + self.WINDOW_S - _monotonic()))

    def reset(self) -> None:
        """Forget every count. For tests."""
        self._times.clear()


def _monotonic() -> float:
    # Indirection so that tests can move the clock.
    return time.monotonic()
