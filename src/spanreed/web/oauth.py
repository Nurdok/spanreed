"""OAuth for agents: how an app such as Claude connects as a user.

An app that is added as a "connector" does not take a token that the user
pasted. It sends the user to Spanreed, the user allows it, and the app
gets tokens of its own. This is OAuth 2.1 as the Model Context Protocol
asks for it:

- The app **registers** itself (RFC 7591) and gets a client id. Anyone can
  register, so a client is worth nothing until a user allows it.
- The user allows it on a page of the web UI. The app gets a **code**,
  bound to the app, the address it goes back to, and a PKCE challenge.
- The app trades the code for an **access token**, which lasts an hour,
  and a **refresh token**, which gets it the next one. A refresh token is
  used once: each use gives a new one.

What a user allowed is a **connection**. It is listed under Settings →
Account, and ends when the user disconnects it or the app stays away for
``REFRESH_TTL_S``. Codes and tokens are stored as SHA-256 digests only.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import json
import secrets
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any

from spanreed.storage import redis_api

ACCESS_PREFIX = "spanreed_oat_"
REFRESH_PREFIX = "spanreed_ort_"
CODE_TTL_S = 5 * 60
ACCESS_TTL_S = 60 * 60
REFRESH_TTL_S = 90 * 24 * 60 * 60
# A client that no user ever allowed is forgotten after this long.
CLIENT_TTL_S = 90 * 24 * 60 * 60
MAX_REDIRECT_URIS = 10
MAX_URI = 2000
MAX_NAME = 80
# The one thing a token allows. There is nothing narrower to ask for.
SCOPE = "workflows"
# How a client says who it is when it trades a code for a token.
AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")


class OAuthError(Exception):
    """A request that OAuth refuses, with the error code of the protocol."""

    def __init__(self, error: str, description: str, status: int = 400) -> None:
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status


@dataclass
class Client:
    """An app that registered itself."""

    id: str
    name: str
    redirect_uris: list[str]
    auth_method: str
    created: int
    secret_digest: str | None = None


@dataclass
class Connection:
    """What a user allowed an app: shown in Settings, and can be ended."""

    id: str
    client_id: str
    name: str
    created: str


def _now() -> float:
    # Indirection so that tests can let time pass.
    return time.time()


def _today() -> str:
    return datetime.datetime.fromtimestamp(_now(), datetime.timezone.utc).strftime(
        "%Y-%m-%d"
    )


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _client_key(client_id: str) -> str:
    return f"web-ui:oauth:client:{client_id}"


def _code_key(code: str) -> str:
    return f"web-ui:oauth:code:{_digest(code)}"


def _access_key(digest: str) -> str:
    return f"web-ui:oauth:access:{digest}"


def _refresh_key(digest: str) -> str:
    return f"web-ui:oauth:refresh:{digest}"


def _connections_key(user_id: int) -> str:
    return f"web-ui:user:{user_id}:oauth-connections"


async def _load(key: str) -> dict[str, Any] | None:
    """Return what is stored under a key, unless it ran out."""
    raw = await redis_api.get(key)
    if raw is None:
        return None
    data: dict[str, Any] = json.loads(_text(raw))
    if data.get("expires", float("inf")) <= _now():
        await redis_api.delete(key)
        return None
    return data


async def _store(key: str, data: dict[str, Any], ttl: int) -> None:
    await redis_api.set(key, json.dumps({**data, "expires": _now() + ttl}), ex=ttl)


# -- clients -----------------------------------------------------------------------


def redirect_uri_is_allowed(uri: Any) -> bool:
    """Return whether an app may be sent back to an address.

    It is ``https``, or ``http`` on this machine (an app that runs on the
    user's computer listens there). It has no fragment.
    """
    if not isinstance(uri, str) or not uri or len(uri) > MAX_URI:
        return False
    try:
        parts = urllib.parse.urlsplit(uri)
        host = parts.hostname
    except ValueError:
        return False
    if not host or parts.fragment or "#" in uri:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")


async def register(metadata: Any) -> tuple[Client, str | None]:
    """Register an app from what it says of itself.

    Return the client, and its secret if it asked to have one. Raise
    ``OAuthError`` if what it sent cannot be a client.
    """
    if not isinstance(metadata, dict):
        raise OAuthError("invalid_client_metadata", "Send a JSON object.")
    uris = metadata.get("redirect_uris")
    if not isinstance(uris, list) or not 1 <= len(uris) <= MAX_REDIRECT_URIS:
        raise OAuthError(
            "invalid_redirect_uri",
            f"redirect_uris is a list of 1 to {MAX_REDIRECT_URIS} addresses.",
        )
    if not all(redirect_uri_is_allowed(uri) for uri in uris):
        raise OAuthError(
            "invalid_redirect_uri",
            "A redirect URI is https, or http on localhost, without a fragment.",
        )
    method = metadata.get("token_endpoint_auth_method", "none")
    if method not in AUTH_METHODS:
        raise OAuthError(
            "invalid_client_metadata",
            f"token_endpoint_auth_method is one of {', '.join(AUTH_METHODS)}.",
        )
    grants = metadata.get("grant_types", ["authorization_code"])
    if not isinstance(grants, list) or "authorization_code" not in grants:
        raise OAuthError(
            "invalid_client_metadata", "grant_types must have authorization_code."
        )
    name = metadata.get("client_name")
    name = " ".join(name.split())[:MAX_NAME] if isinstance(name, str) else ""
    secret = None if method == "none" else secrets.token_urlsafe(32)
    client = Client(
        id=secrets.token_urlsafe(16),
        name=name or "An app without a name",
        redirect_uris=list(uris),
        auth_method=method,
        created=int(_now()),
        secret_digest=None if secret is None else _digest(secret),
    )
    await _store(_client_key(client.id), _client_data(client), CLIENT_TTL_S)
    return client, secret


def _client_data(client: Client) -> dict[str, Any]:
    return {
        "name": client.name,
        "redirect_uris": client.redirect_uris,
        "auth_method": client.auth_method,
        "created": client.created,
        "secret_digest": client.secret_digest,
    }


async def client(client_id: Any) -> Client | None:
    """Return a registered client, or ``None`` if there is no such one."""
    if not isinstance(client_id, str) or not client_id or len(client_id) > 200:
        return None
    data = await _load(_client_key(client_id))
    if data is None:
        return None
    return Client(
        id=client_id,
        name=data["name"],
        redirect_uris=data["redirect_uris"],
        auth_method=data["auth_method"],
        created=data["created"],
        secret_digest=data.get("secret_digest"),
    )


def secret_is_right(client: Client, secret: str | None) -> bool:
    """Return whether a client proved who it is, if it has to."""
    if client.secret_digest is None:
        return True
    return secret is not None and hmac.compare_digest(
        _digest(secret), client.secret_digest
    )


# -- codes -------------------------------------------------------------------------


def challenge_is_usable(challenge: Any) -> bool:
    """Return whether a PKCE challenge has the form of a SHA-256 one."""
    return (
        isinstance(challenge, str)
        and 43 <= len(challenge) <= 128
        and all(c.isascii() and (c.isalnum() or c in "-_") for c in challenge)
    )


def _challenge_of(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii", errors="replace")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


async def create_code(
    user_id: int, client: Client, redirect_uri: str, challenge: str
) -> str:
    """Make the code an app gets once the user allowed it."""
    code = secrets.token_urlsafe(32)
    await _store(
        _code_key(code),
        {
            "user_id": user_id,
            "client_id": client.id,
            "redirect_uri": redirect_uri,
            "challenge": challenge,
        },
        CODE_TTL_S,
    )
    return code


async def redeem_code(
    code: Any, client: Client, redirect_uri: Any, verifier: Any
) -> dict[str, Any]:
    """Trade a code for tokens. Return the answer of the token endpoint.

    A code works once. It is used up even if the rest does not fit, so
    that one who took it cannot try again.
    """
    refused = OAuthError("invalid_grant", "The code is invalid or has expired.")
    if not isinstance(code, str) or not code:
        raise refused
    key = _code_key(code)
    data = await _load(key)
    if data is None:
        raise refused
    await redis_api.delete(key)
    if data["client_id"] != client.id or data["redirect_uri"] != redirect_uri:
        raise refused
    if not isinstance(verifier, str) or not hmac.compare_digest(
        _challenge_of(verifier), data["challenge"]
    ):
        raise OAuthError("invalid_grant", "The code verifier does not fit.")
    user_id = int(data["user_id"])
    # An app that connects again replaces what it had.
    for old in await connections(user_id):
        if old.client_id == client.id:
            await disconnect(user_id, old.id)
    connection_id = secrets.token_hex(6)
    # The client is in use: it stays for as long as its connection can.
    await _store(_client_key(client.id), _client_data(client), REFRESH_TTL_S)
    return await _issue(
        user_id,
        connection_id,
        {"client_id": client.id, "name": client.name, "created": _today()},
    )


async def _issue(
    user_id: int, connection_id: str, connection: dict[str, Any]
) -> dict[str, Any]:
    """Give a connection new tokens, in place of the ones it has."""
    access = ACCESS_PREFIX + secrets.token_urlsafe(32)
    refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
    owner = {"user_id": user_id, "connection": connection_id}
    await _store(_access_key(_digest(access)), owner, ACCESS_TTL_S)
    await _store(_refresh_key(_digest(refresh)), owner, REFRESH_TTL_S)
    await redis_api.hset(
        _connections_key(user_id),
        connection_id,
        json.dumps(
            {
                **connection,
                "access": _digest(access),
                "refresh": _digest(refresh),
                "expires": _now() + REFRESH_TTL_S,
            }
        ),
    )
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL_S,
        "refresh_token": refresh,
        "scope": SCOPE,
    }


async def refresh(token: Any, client: Client) -> dict[str, Any]:
    """Trade a refresh token for new tokens. The old ones stop working."""
    refused = OAuthError("invalid_grant", "The refresh token is invalid.")
    if not isinstance(token, str) or not token.startswith(REFRESH_PREFIX):
        raise refused
    owner = await _load(_refresh_key(_digest(token)))
    if owner is None:
        raise refused
    user_id, connection_id = int(owner["user_id"]), owner["connection"]
    raw = await redis_api.hget(_connections_key(user_id), connection_id)
    if raw is None:
        raise refused
    connection = json.loads(_text(raw))
    if connection["client_id"] != client.id:
        raise refused
    await redis_api.delete(
        _access_key(connection["access"]), _refresh_key(connection["refresh"])
    )
    await _store(_client_key(client.id), _client_data(client), REFRESH_TTL_S)
    kept = {key: connection[key] for key in ("client_id", "name", "created")}
    return await _issue(user_id, connection_id, kept)


# -- connections -------------------------------------------------------------------


async def connections(user_id: int) -> list[Connection]:
    """Return what a user allowed and is still good, oldest first."""
    stored = await redis_api.hgetall(_connections_key(user_id))
    found = []
    for connection_id, raw in stored.items():
        data = json.loads(_text(raw))
        if data.get("expires", float("inf")) <= _now():
            # The app stayed away for too long: its tokens ran out.
            await redis_api.hdel(_connections_key(user_id), _text(connection_id))
            continue
        found.append(
            Connection(
                id=_text(connection_id),
                client_id=data["client_id"],
                name=data["name"],
                created=data["created"],
            )
        )
    return sorted(found, key=lambda c: (c.created, c.name, c.id))


async def disconnect(user_id: int, connection_id: str) -> bool:
    """End a connection of a user. Return whether there was one."""
    raw = await redis_api.hget(_connections_key(user_id), connection_id)
    if raw is None:
        return False
    data = json.loads(_text(raw))
    await redis_api.delete(_access_key(data["access"]), _refresh_key(data["refresh"]))
    await redis_api.hdel(_connections_key(user_id), connection_id)
    return True


async def user_id_for(token: str | None) -> int | None:
    """Return the id of the user an access token is of, or ``None``."""
    if not token or not token.startswith(ACCESS_PREFIX):
        return None
    owner = await _load(_access_key(_digest(token)))
    return None if owner is None else int(owner["user_id"])
