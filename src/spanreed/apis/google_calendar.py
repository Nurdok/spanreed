"""Google Calendar: the user's login, and the events of their calendars.

The login is Google's OAuth for a web server, with the client that the
other Google integrations of this server use (see
``spanreed.web.google_auth.get_client_config``). It asks for one scope,
``calendar.events``: to read and to write events, and nothing else of the
account. The client must list ``REDIRECT_URI`` as an authorized redirect
URI, and its Google Cloud project must have the Google Calendar API turned
on.

Redis keys:

- ``google-calendar:login:{state}``            a login that was started (10 min)
- ``google-calendar:tokens:user_id={id}``      the user's tokens
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import secrets
import time
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import aiohttp

from spanreed.config_form import described
from spanreed.interaction import UserInteractionApi
from spanreed.plugin import Plugin
from spanreed.storage import redis_api
from spanreed.user import User
from spanreed.web import google_auth

if TYPE_CHECKING:
    from spanreed.workflows.blocks import Block

_logger = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/calendar.events"
REDIRECT_URI = "https://spanreed.ink/google-calendar-oauth"
API_URL = "https://www.googleapis.com/calendar/v3"
LOGIN_TTL_S = 10 * 60
TIMEOUT_S = 30
# A token is renewed this long before Google stops taking it.
RENEW_BEFORE_S = 60
# How many events one search gives at most.
MAX_FOUND = 250


class NotLoggedIn(Exception):
    """The user has no Google Calendar login that Google accepts."""

    def __init__(self) -> None:
        """Create the error, with what the user can do about it."""
        super().__init__(
            "Google Calendar is not connected. Set up the Google Calendar "
            "plugin to log in."
        )


class CalendarError(Exception):
    """Google Calendar refused a request. The message is for the user."""


@dataclass
class CalendarEvent:
    """An event of a calendar."""

    id: str = described("The id that Google Calendar gives the event")
    title: str = described("The title of the event")
    start: str = described(
        "When it starts: 2026-12-18 20:00, or 2026-12-18 for an event that "
        "takes the whole day",
    )
    end: str = described(
        "When it ends: 2026-12-18 21:00, or its last day if it takes whole days",
    )
    all_day: bool = described("Whether the event takes whole days")
    location: str = described("Where it is. Empty if the event does not say")
    description: str = described("The notes of the event")
    link: str = described("The address of the event in Google Calendar")
    guests: list[str] = described(
        "The email addresses of the guests of the event. Empty if it has none",
        default_factory=list,
    )

    @property
    def label(self) -> str:
        """Return the event in a line: Dinner at Dana's (2026-12-18 20:00)."""
        return f"{self.title} ({self.start})"


def _decode(raw: Any) -> str:
    return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)


def _login_key(state: str) -> str:
    return f"google-calendar:login:{state}"


def _tokens_key(user_id: int) -> str:
    return f"google-calendar:tokens:user_id={user_id}"


def _moment(value: dict[str, Any], tz: datetime.tzinfo, end: bool) -> tuple[str, bool]:
    """Return a start or an end of Google's as text, and whether it is a day.

    Google gives the end of an event of whole days as the day after its
    last one.
    """
    if "date" in value:
        day = datetime.date.fromisoformat(value["date"])
        if end:
            day -= datetime.timedelta(days=1)
        return day.isoformat(), True
    moment = datetime.datetime.fromisoformat(str(value.get("dateTime", "")))
    return moment.astimezone(tz).strftime("%Y-%m-%d %H:%M"), False


def event_from(item: dict[str, Any], tz: datetime.tzinfo) -> CalendarEvent:
    """Return an event as Google Calendar gave it, in a timezone."""
    start, all_day = _moment(item.get("start") or {}, tz, end=False)
    end, _ = _moment(item.get("end") or item.get("start") or {}, tz, end=True)
    return CalendarEvent(
        id=str(item.get("id", "")),
        title=str(item.get("summary", "")),
        start=start,
        end=end,
        all_day=all_day,
        location=str(item.get("location", "")),
        description=str(item.get("description", "")),
        link=str(item.get("htmlLink", "")),
        guests=[
            str(guest["email"])
            for guest in item.get("attendees") or []
            if isinstance(guest, dict) and guest.get("email")
        ],
    )


def event_id(calendar: str, title: str, start: str, end: str) -> str:
    """Return the id of the event with this title at this time.

    The same event gets the same id, so Google Calendar refuses to make it
    twice. The id is in the letters that Google takes for one.
    """
    said = "\n".join([calendar, " ".join(title.split()).casefold(), start, end])
    return "spanreed" + hashlib.sha256(said.encode("utf-8")).hexdigest()[:32]


class GoogleCalendar:
    """The Google Calendar of one user."""

    def __init__(self, user: User) -> None:
        """Create the calendar of a user. Nothing is asked of Google yet."""
        self._user = user

    # -- logging in ------------------------------------------------------------

    async def login_url(self) -> str:
        """Start a login, and return the address at Google that it goes on at.

        Raise ``CalendarError`` if the server has no Google client.
        """
        config = await google_auth.get_client_config()
        if config is None:
            raise CalendarError("Google isn't set up on this server.")
        state = secrets.token_urlsafe(24)
        await redis_api.set(_login_key(state), str(self._user.id), ex=LOGIN_TTL_S)
        params = {
            "client_id": config.client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": SCOPE,
            "state": state,
            # Without these Google gives no token to renew the login with.
            "access_type": "offline",
            "prompt": "consent",
        }
        return f"{google_auth.AUTH_ENDPOINT}?{urllib.parse.urlencode(params)}"

    @staticmethod
    async def complete_login(code: str, state: str) -> int:
        """Finish the login that Google sent back, and return whose it is.

        Raise ``CalendarError`` if the login was not started here in the
        last ten minutes, or if Google does not go through with it.
        """
        raw = await redis_api.get(_login_key(state)) if state else None
        if raw is None:
            raise CalendarError("This login expired. Start it again.")
        await redis_api.delete(_login_key(state))
        user_id = int(_decode(raw))
        tokens = await _ask_for_tokens(
            {
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "grant_type": "authorization_code",
            }
        )
        if "refresh_token" not in tokens:
            raise CalendarError("Google gave no lasting login. Start it again.")
        await _keep_tokens(user_id, tokens, tokens["refresh_token"])
        return user_id

    async def is_logged_in(self) -> bool:
        """Return whether Google takes the user's login."""
        try:
            await self._token()
        except (NotLoggedIn, CalendarError):
            return False
        return True

    async def _token(self) -> str:
        """Return a token that Google takes now, renewing the kept one."""
        raw = await redis_api.get(_tokens_key(self._user.id))
        if raw is None:
            raise NotLoggedIn()
        kept = json.loads(_decode(raw))
        if kept["expires_at"] - RENEW_BEFORE_S > time.time():
            return str(kept["access_token"])
        try:
            tokens = await _ask_for_tokens(
                {"refresh_token": kept["refresh_token"], "grant_type": "refresh_token"}
            )
        except CalendarError:
            # Google no longer takes the login: the user took it back.
            raise NotLoggedIn() from None
        await _keep_tokens(self._user.id, tokens, kept["refresh_token"])
        return str(tokens["access_token"])

    # -- events ----------------------------------------------------------------

    async def create_event(
        self,
        title: str,
        start: datetime.datetime | datetime.date,
        end: datetime.datetime | datetime.date,
        location: str = "",
        description: str = "",
        calendar: str = "primary",
        guests: Sequence[str] = (),
    ) -> tuple[CalendarEvent, bool]:
        """Add an event to a calendar, unless it is there.

        ``start`` and ``end`` are two moments, or two days for an event of
        whole days: its first day and its last. Return the event, and
        whether it was made now: the event with this title at this time is
        made once, however often it is asked for.

        ``guests`` are email addresses. Each is a guest of the event that
        is made, and Google sends each an invitation. The guests are no
        part of what makes an event the same one, and an event that is
        there already keeps the guests it has.
        """
        made_id = event_id(calendar, title, start.isoformat(), end.isoformat())
        body: dict[str, Any] = {"id": made_id, "summary": title}
        if isinstance(start, datetime.datetime) and isinstance(end, datetime.datetime):
            body["start"] = {"dateTime": start.isoformat()}
            body["end"] = {"dateTime": end.isoformat()}
        else:
            last = end + datetime.timedelta(days=1)
            body["start"] = {"date": start.isoformat()}
            body["end"] = {"date": last.isoformat()}
        if location:
            body["location"] = location
        if description:
            body["description"] = description
        how: dict[str, Any] = {"json": body}
        if guests:
            body["attendees"] = [{"email": guest} for guest in guests]
            # Google sends no invitation for an event that is made through
            # the API unless it is asked to.
            how["params"] = {"sendUpdates": "all"}

        events = f"/calendars/{urllib.parse.quote(calendar, safe='')}/events"
        status, answer = await self._request("POST", events, **how)
        made = status == 200
        if status == 409:
            # It is there already, or it was and the user deleted it.
            status, answer = await self._request("GET", f"{events}/{made_id}")
        if status != 200:
            raise CalendarError(_refusal(status, answer))
        return event_from(answer, self._user.tzinfo), made

    async def find_events(
        self,
        start: datetime.datetime,
        end: datetime.datetime,
        query: str = "",
        calendar: str = "primary",
    ) -> list[CalendarEvent]:
        """Return the events between two moments, the earliest first.

        ``query`` keeps the events that have these words in their title,
        their place or their notes. A repeating event is there once for
        each time it comes up.
        """
        params = {
            "timeMin": start.isoformat(),
            "timeMax": end.isoformat(),
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": str(MAX_FOUND),
        }
        if query:
            params["q"] = query
        events = f"/calendars/{urllib.parse.quote(calendar, safe='')}/events"
        status, answer = await self._request("GET", events, params=params)
        if status != 200:
            raise CalendarError(_refusal(status, answer))
        return [
            event_from(item, self._user.tzinfo)
            for item in answer.get("items", [])
            if item.get("status") != "cancelled"
        ]

    async def _request(
        self, method: str, path: str, **how: Any
    ) -> tuple[int, dict[str, Any]]:
        """Ask Google Calendar, and return the status and the answer."""
        headers = {"Authorization": f"Bearer {await self._token()}"}
        timeout = aiohttp.ClientTimeout(total=TIMEOUT_S)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(
                method, API_URL + path, headers=headers, **how
            ) as response:
                answer = await response.json(content_type=None)
                return response.status, answer if isinstance(answer, dict) else {}


def _refusal(status: int, answer: dict[str, Any]) -> str:
    """Return what Google said when it refused, for the user."""
    error = answer.get("error")
    said = error.get("message") if isinstance(error, dict) else None
    return f"Google Calendar refused (HTTP {status}): {said or 'no reason given'}"


async def _ask_for_tokens(grant: dict[str, str]) -> dict[str, Any]:
    """Ask Google for tokens, for a code or for a token that renews."""
    config = await google_auth.get_client_config()
    if config is None:
        raise CalendarError("Google isn't set up on this server.")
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
                raise CalendarError("Google didn't accept the login. Start it again.")
            return body


async def _keep_tokens(user_id: int, tokens: dict[str, Any], renew_with: str) -> None:
    """Keep the tokens of a user, and when the short one stops working."""
    kept = {
        "access_token": tokens["access_token"],
        "expires_at": time.time() + float(tokens.get("expires_in", 0)),
        # Google sends a new one only sometimes. The old one goes on working.
        "refresh_token": tokens.get("refresh_token") or renew_with,
    }
    await redis_api.set(_tokens_key(user_id), json.dumps(kept))


@dataclass
class UserConfig:
    """Nothing: the login is kept by ``GoogleCalendar``, not in a config."""


class GoogleCalendarPlugin(Plugin[UserConfig]):
    """The user's Google Calendar login, and the calendar blocks."""

    @classmethod
    def name(cls) -> str:
        return "Google Calendar"

    @classmethod
    def has_user_config(cls) -> bool:
        # There is nothing to configure, but setting the plugin up logs in
        # to Google, and that is what ``ask_for_user_config`` is called for.
        return True

    @classmethod
    def get_config_class(cls) -> type[UserConfig]:
        return UserConfig

    @classmethod
    async def get_config(cls, user: User) -> UserConfig:
        """Return the user's config, which holds nothing."""
        return UserConfig()

    def blocks(self) -> list["Block"]:
        """Return the calendar blocks for workflows."""
        # Imported here: the blocks import this module for the calendar.
        from spanreed.apis.google_calendar_blocks import google_calendar_blocks

        return google_calendar_blocks()

    @classmethod
    async def ask_for_user_config(cls, user: User) -> None:
        """Give the user a link to log in to Google with, unless they are."""
        bot = await UserInteractionApi.for_user(user)
        if await cls.get_saved_config_data(user) is None:
            await cls.set_config(user, UserConfig())
        calendar = GoogleCalendar(user)
        if await calendar.is_logged_in():
            await bot.send_message("Google Calendar is connected already.")
            return
        try:
            url = await calendar.login_url()
        except CalendarError as e:
            await bot.send_message(f"Google Calendar can't be connected: {e}")
            return
        # A question, and not a message: it stays until it is answered. A
        # message is gone from a conversation when the setup ends, which is
        # right after it is sent.
        choice = await bot.request_user_choice(
            f'Open <a href="{url}">this link</a> and let Spanreed read and add '
            "events in your Google Calendar. The link works for ten minutes. "
            "Answer here once Google says that it is connected.",
            ["I logged in", "Not now"],
        )
        if choice != 0:
            return
        if await calendar.is_logged_in():
            await bot.send_message("Google Calendar is connected.")
        else:
            await bot.send_message(
                "Google Calendar is not connected: the login at Google did "
                "not come back to Spanreed. Set the plugin up again for a new "
                "link."
            )

    @staticmethod
    async def handle_oauth_redirect(code: str, state: str) -> str:
        """Finish a login that Google sent back, and return what to show."""
        try:
            user_id = await GoogleCalendar.complete_login(code, state)
        except CalendarError as e:
            return str(e)
        try:
            bot = await UserInteractionApi.for_user(await User.find_by_id(user_id))
            await bot.send_message("Google Calendar is connected.")
        except Exception:
            # The login is kept. Only the message about it is lost.
            _logger.exception(f"Could not tell user {user_id} about the login.")
        return "Google Calendar is connected. You can close this tab."
