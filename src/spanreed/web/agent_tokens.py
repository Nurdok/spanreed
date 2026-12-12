"""Access tokens for agents: how an MCP client says which user it is.

A user makes a token under Settings → Account and gives it to an agent,
which sends it with every request (``Authorization: Bearer …``). The token
is shown once. Only its SHA-256 digest is stored, as for a session, with a
name the user gave it and the day it was made. A token does not run out:
it works until the user revokes it.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import secrets
from dataclasses import dataclass
from typing import Any

from spanreed.storage import redis_api

# What a token starts with, so that one found in a file can be told apart.
PREFIX = "spanreed_"
MAX_NAME = 60
MAX_TOKENS = 20


@dataclass
class AgentToken:
    """What is kept of a token: not the token itself."""

    id: str
    name: str
    created: str


class TooManyTokens(ValueError):
    """The user has as many tokens as one user can have."""


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _token_key(token: str) -> str:
    return f"web-ui:agent-token:{_digest(token)}"


def _user_key(user_id: int) -> str:
    return f"web-ui:user:{user_id}:agent-tokens"


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _today() -> str:
    # Indirection so that tests can set the day.
    return datetime.datetime.now(datetime.timezone.utc).date().isoformat()


async def create(user_id: int, name: str) -> tuple[AgentToken, str]:
    """Make a token for a user. Return what is kept of it, and the token.

    Raise ``TooManyTokens`` if the user has ``MAX_TOKENS`` already.
    """
    if len(await listed(user_id)) >= MAX_TOKENS:
        raise TooManyTokens(
            f"You have {MAX_TOKENS} tokens. Revoke one before you make another."
        )
    token = PREFIX + secrets.token_urlsafe(32)
    kept = AgentToken(
        id=secrets.token_hex(6),
        name=" ".join(name.split())[:MAX_NAME] or "Agent",
        created=_today(),
    )
    await redis_api.set(_token_key(token), str(user_id))
    await redis_api.hset(
        _user_key(user_id),
        kept.id,
        json.dumps(
            {"name": kept.name, "created": kept.created, "digest": _digest(token)}
        ),
    )
    return kept, token


async def listed(user_id: int) -> list[AgentToken]:
    """Return what is kept of the tokens of a user, oldest first."""
    stored = await redis_api.hgetall(_user_key(user_id))
    found = []
    for token_id, raw in stored.items():
        data = json.loads(_text(raw))
        found.append(
            AgentToken(id=_text(token_id), name=data["name"], created=data["created"])
        )
    return sorted(found, key=lambda kept: (kept.created, kept.name, kept.id))


async def revoke(user_id: int, token_id: str) -> bool:
    """Make a token of a user stop working. Return whether there was one."""
    raw = await redis_api.hget(_user_key(user_id), token_id)
    if raw is None:
        return False
    digest = json.loads(_text(raw))["digest"]
    await redis_api.delete(f"web-ui:agent-token:{digest}")
    await redis_api.hdel(_user_key(user_id), token_id)
    return True


async def user_id_for(token: str | None) -> int | None:
    """Return the id of the user a token is of, or ``None`` if it is none."""
    if not token or not token.startswith(PREFIX):
        return None
    raw = await redis_api.get(_token_key(token))
    return None if raw is None else int(_text(raw))
