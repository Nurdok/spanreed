"""A login to one of Google's services, for a plugin that needs one.

The login is Google's OAuth for a web server, with the client that the
other Google integrations of this server use (see
``spanreed.web.google_auth.get_client_config``). Each service has a login
of its own, with its own scope and its own address for Google to send the
user back to, so that a user gives each plugin only what it needs. The
client must list that address as an authorized redirect URI.

Redis keys, for a login with the key ``youtube-music``:

- ``youtube-music:login:{state}``            a login that was started (10 min)
- ``youtube-music:tokens:user_id={id}``      the user's tokens
"""

from __future__ import annotations

import json
import logging
import secrets
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any

import aiohttp

from spanreed.storage import redis_api
from spanreed.web import google_auth

_logger = logging.getLogger(__name__)

LOGIN_TTL_S = 10 * 60
TIMEOUT_S = 30
# A token is renewed this long before Google stops taking it.
RENEW_BEFORE_S = 60


class NotLoggedIn(Exception):
    """The user has no login to the service that Google accepts."""


class LoginError(Exception):
    """Google did not go through with a login. The message is for the user."""


def _decode(raw: Any) -> str:
    return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)


@dataclass(frozen=True)
class GoogleLogin:
    """The login to one service of Google's, for every user."""

    # What the Redis keys of the login start with: ``youtube-music``.
    key: str
    # What the service is called to the user: ``YouTube Music``.
    title: str
    scope: str
    redirect_uri: str

    def _login_key(self, state: str) -> str:
        return f"{self.key}:login:{state}"

    def _tokens_key(self, user_id: int) -> str:
        return f"{self.key}:tokens:user_id={user_id}"

    async def url(self, user_id: int) -> str:
        """Start a login, and return the address at Google that it goes on at.

        Raise ``LoginError`` if the server has no Google client.
        """
        config = await google_auth.get_client_config()
        if config is None:
            raise LoginError("Google isn't set up on this server.")
        state = secrets.token_urlsafe(24)
        await redis_api.set(self._login_key(state), str(user_id), ex=LOGIN_TTL_S)
        params = {
            "client_id": config.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": self.scope,
            "state": state,
            # Without these Google gives no token to renew the login with.
            "access_type": "offline",
            "prompt": "consent",
        }
        return f"{google_auth.AUTH_ENDPOINT}?{urllib.parse.urlencode(params)}"

    async def complete(self, code: str, state: str) -> int:
        """Finish the login that Google sent back, and return whose it is.

        Raise ``LoginError`` if the login was not started here in the last
        ten minutes, or if Google does not go through with it.
        """
        raw = await redis_api.get(self._login_key(state)) if state else None
        if raw is None:
            raise LoginError("This login expired. Start it again.")
        await redis_api.delete(self._login_key(state))
        user_id = int(_decode(raw))
        tokens = await self._ask_for_tokens(
            {
                "code": code,
                "redirect_uri": self.redirect_uri,
                "grant_type": "authorization_code",
            }
        )
        if "refresh_token" not in tokens:
            raise LoginError("Google gave no lasting login. Start it again.")
        await self._keep(user_id, tokens, tokens["refresh_token"])
        return user_id

    async def is_logged_in(self, user_id: int) -> bool:
        """Return whether Google takes the user's login."""
        try:
            await self.token(user_id)
        except (NotLoggedIn, LoginError):
            return False
        return True

    async def token(self, user_id: int) -> str:
        """Return a token that Google takes now, renewing the kept one.

        Raise ``NotLoggedIn`` if the user has no login, or took it back.
        """
        raw = await redis_api.get(self._tokens_key(user_id))
        if raw is None:
            raise NotLoggedIn(self._not_connected())
        kept = json.loads(_decode(raw))
        if kept["expires_at"] - RENEW_BEFORE_S > time.time():
            return str(kept["access_token"])
        try:
            tokens = await self._ask_for_tokens(
                {"refresh_token": kept["refresh_token"], "grant_type": "refresh_token"}
            )
        except LoginError:
            # Google no longer takes the login: the user took it back.
            raise NotLoggedIn(self._not_connected()) from None
        await self._keep(user_id, tokens, kept["refresh_token"])
        return str(tokens["access_token"])

    def _not_connected(self) -> str:
        return (
            f"{self.title} is not connected. Set up the {self.title} plugin "
            "to log in."
        )

    async def _ask_for_tokens(self, grant: dict[str, str]) -> dict[str, Any]:
        """Ask Google for tokens, for a code or for a token that renews."""
        config = await google_auth.get_client_config()
        if config is None:
            raise LoginError("Google isn't set up on this server.")
        data = {
            **grant,
            "client_id": config.client_id,
            "client_secret": config.client_secret,
        }
        timeout = aiohttp.ClientTimeout(total=TIMEOUT_S)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(google_auth.TOKEN_ENDPOINT, data=data) as response:
                body = await response.json(content_type=None)
                if response.status != 200 or not isinstance(body, dict):
                    # Not the body: it can hold what was sent.
                    _logger.warning(f"Google gave no tokens (HTTP {response.status}).")
                    raise LoginError("Google didn't accept the login. Start it again.")
                return body

    async def _keep(
        self, user_id: int, tokens: dict[str, Any], renew_with: str
    ) -> None:
        """Keep the tokens of a user, and when the short one stops working."""
        kept = {
            "access_token": tokens["access_token"],
            "expires_at": time.time() + float(tokens.get("expires_in", 0)),
            # Google sends a new one only sometimes. The old one goes on working.
            "refresh_token": tokens.get("refresh_token") or renew_with,
        }
        await redis_api.set(self._tokens_key(user_id), json.dumps(kept))
