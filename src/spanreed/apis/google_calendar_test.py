import asyncio
import datetime
import json
import re
import urllib.parse
from typing import Any, Iterator
from unittest.mock import AsyncMock, patch

import pytest

from spanreed.apis import google_calendar
from spanreed.apis.google_calendar import (
    CalendarError,
    GoogleCalendar,
    GoogleCalendarPlugin,
    NotLoggedIn,
    event_from,
    event_id,
)
from spanreed.apis.google_calendar_test_utils import FakeGoogle
from spanreed.plugin import Plugin
from spanreed.test_utils import FakeRedis, mock_user_find_by_id
from spanreed.web.google_auth import ClientConfig

UTC = datetime.timezone.utc
TOKENS = "google-calendar:tokens:user_id=4"
EVENTS = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
DINNER = {
    "id": "abc",
    "summary": "Dinner at Dana's",
    "start": {"dateTime": "2026-12-18T20:00:00+02:00"},
    "end": {"dateTime": "2026-12-18T22:00:00+02:00"},
    "location": "Ramat Gan",
    "htmlLink": "https://calendar.google.com/event?eid=abc",
}


@pytest.fixture
def redis() -> Iterator[FakeRedis]:
    fake = FakeRedis()
    config = AsyncMock(return_value=ClientConfig("client-id", "client-secret"))
    with patch("spanreed.apis.google_calendar.redis_api", new=fake), patch(
        "spanreed.web.google_auth.get_client_config", new=config
    ), patch("spanreed.apis.google_calendar.time.time", return_value=1000.0):
        yield fake


def _calendar() -> GoogleCalendar:
    return GoogleCalendar(mock_user_find_by_id(4))


def _logged_in(redis: FakeRedis, expires_at: float = 5000.0) -> None:
    redis.strings[TOKENS] = json.dumps(
        {"access_token": "short", "expires_at": expires_at, "refresh_token": "long"}
    )


def _google(*answers: tuple[int, Any]) -> Any:
    return patch("aiohttp.ClientSession", new=FakeGoogle(*answers))


# -- logging in ------------------------------------------------------------------


def test_a_login_asks_google_for_the_events_only_and_for_a_lasting_login(
    redis: FakeRedis,
) -> None:
    with patch.object(redis, "set", wraps=redis.set) as kept:
        url = asyncio.run(_calendar().login_url())

    address, _, query = url.partition("?")
    asked = dict(urllib.parse.parse_qsl(query))
    assert address == "https://accounts.google.com/o/oauth2/v2/auth"
    assert asked["scope"] == "https://www.googleapis.com/auth/calendar.events"
    assert asked["redirect_uri"] == "https://spanreed.ink/google-calendar-oauth"
    assert (asked["access_type"], asked["prompt"]) == ("offline", "consent")
    assert asked["client_id"] == "client-id"
    # Whose login it is waits under a state that cannot be guessed.
    key = f"google-calendar:login:{asked['state']}"
    kept.assert_awaited_once_with(key, "4", ex=600)
    assert redis.strings[key] == "4"
    assert len(asked["state"]) >= 32


def test_a_login_needs_a_google_client_on_the_server(redis: FakeRedis) -> None:
    with patch(
        "spanreed.web.google_auth.get_client_config", new=AsyncMock(return_value=None)
    ):
        with pytest.raises(CalendarError, match="isn't set up on this server"):
            asyncio.run(_calendar().login_url())


def test_the_login_that_google_sends_back_is_kept_for_its_user(
    redis: FakeRedis,
) -> None:
    redis.strings["google-calendar:login:s3cret"] = "4"
    tokens = {"access_token": "short", "expires_in": 3600, "refresh_token": "long"}

    with _google((200, tokens)) as google:
        user_id = asyncio.run(GoogleCalendar.complete_login("the-code", "s3cret"))

    assert user_id == 4
    ((method, url, how),) = google.asked
    assert (method, url) == ("POST", "https://oauth2.googleapis.com/token")
    assert how["data"] == {
        "code": "the-code",
        "redirect_uri": "https://spanreed.ink/google-calendar-oauth",
        "grant_type": "authorization_code",
        "client_id": "client-id",
        "client_secret": "client-secret",
    }
    assert json.loads(redis.strings[TOKENS]) == {
        "access_token": "short",
        "expires_at": 4600.0,
        "refresh_token": "long",
    }
    # The state works once.
    assert "google-calendar:login:s3cret" not in redis.strings


@pytest.mark.parametrize("state", ["", "never-started"])
def test_a_login_that_was_not_started_here_is_refused(
    redis: FakeRedis, state: str
) -> None:
    with _google() as google:
        with pytest.raises(CalendarError, match="expired"):
            asyncio.run(GoogleCalendar.complete_login("the-code", state))

    assert google.asked == [] and TOKENS not in redis.strings


@pytest.mark.parametrize(
    "answer, said",
    [
        ((400, {"error": "invalid_grant"}), "didn't accept the login"),
        ((200, {"access_token": "short", "expires_in": 3600}), "no lasting login"),
    ],
)
def test_a_login_that_google_does_not_go_through_with_keeps_nothing(
    redis: FakeRedis, answer: tuple[int, Any], said: str
) -> None:
    redis.strings["google-calendar:login:s3cret"] = "4"

    with _google(answer):
        with pytest.raises(CalendarError, match=said):
            asyncio.run(GoogleCalendar.complete_login("the-code", "s3cret"))

    assert TOKENS not in redis.strings


def test_a_token_that_still_works_is_used_as_it_is(redis: FakeRedis) -> None:
    _logged_in(redis)

    with _google() as google:
        assert asyncio.run(_calendar()._token()) == "short"
        assert asyncio.run(_calendar().is_logged_in()) is True

    assert google.asked == []


def test_a_token_that_ran_out_is_renewed_and_the_login_goes_on(
    redis: FakeRedis,
) -> None:
    # A minute before it runs out is too late already.
    _logged_in(redis, expires_at=1030.0)

    with _google((200, {"access_token": "fresh", "expires_in": 3600})) as google:
        assert asyncio.run(_calendar()._token()) == "fresh"

    assert google.asked[0][2]["data"]["grant_type"] == "refresh_token"
    assert google.asked[0][2]["data"]["refresh_token"] == "long"
    # Google sent no new token to renew with: the old one is kept.
    assert json.loads(redis.strings[TOKENS]) == {
        "access_token": "fresh",
        "expires_at": 4600.0,
        "refresh_token": "long",
    }


def test_without_a_login_that_google_takes_the_user_is_not_logged_in(
    redis: FakeRedis,
) -> None:
    with pytest.raises(NotLoggedIn, match="Set up the Google Calendar plugin"):
        asyncio.run(_calendar()._token())

    _logged_in(redis, expires_at=0.0)
    with _google((400, {"error": "invalid_grant"})):
        assert asyncio.run(_calendar().is_logged_in()) is False


# -- events ----------------------------------------------------------------------


def test_an_event_at_a_time_is_added_with_its_place_and_its_notes(
    redis: FakeRedis,
) -> None:
    _logged_in(redis)
    tz = datetime.timezone(datetime.timedelta(hours=2))
    start = datetime.datetime(2026, 12, 18, 20, 0, tzinfo=tz)

    with _google((200, DINNER)) as google:
        event, made = asyncio.run(
            _calendar().create_event(
                "Dinner at Dana's",
                start,
                start + datetime.timedelta(hours=2),
                location="Ramat Gan",
                description="Bring wine",
            )
        )

    ((method, url, how),) = google.asked
    assert (method, url) == ("POST", EVENTS)
    assert how["headers"] == {"Authorization": "Bearer short"}
    assert how["json"] == {
        "id": event_id(
            "primary",
            "Dinner at Dana's",
            "2026-12-18T20:00:00+02:00",
            "2026-12-18T22:00:00+02:00",
        ),
        "summary": "Dinner at Dana's",
        "start": {"dateTime": "2026-12-18T20:00:00+02:00"},
        "end": {"dateTime": "2026-12-18T22:00:00+02:00"},
        "location": "Ramat Gan",
        "description": "Bring wine",
    }
    assert made is True
    # In the timezone of the user, which is UTC in tests.
    assert (event.id, event.title) == ("abc", "Dinner at Dana's")
    assert (event.start, event.end, event.all_day) == (
        "2026-12-18 18:00",
        "2026-12-18 20:00",
        False,
    )
    assert event.link == "https://calendar.google.com/event?eid=abc"
    assert event.label == "Dinner at Dana's (2026-12-18 18:00)"


def test_the_guests_of_an_event_are_invited_by_google_and_come_back(
    redis: FakeRedis,
) -> None:
    _logged_in(redis)
    start = datetime.datetime(2026, 12, 18, 20, 0, tzinfo=UTC)
    answer = {
        **DINNER,
        "attendees": [
            {"email": "dana@example.com", "responseStatus": "needsAction"},
            {"email": "noam@example.org"},
            {"displayName": "Someone without an address"},
        ],
    }

    with _google((200, answer), (200, DINNER)) as google:
        event, _ = asyncio.run(
            _calendar().create_event(
                "Dinner", start, start, guests=["dana@example.com", "noam@example.org"]
            )
        )
        alone, _ = asyncio.run(_calendar().create_event("Dinner", start, start))

    invited, plain = google.asked
    assert invited[2]["json"]["attendees"] == [
        {"email": "dana@example.com"},
        {"email": "noam@example.org"},
    ]
    # Without this Google adds the guests and sends them nothing.
    assert invited[2]["params"] == {"sendUpdates": "all"}
    assert event.guests == ["dana@example.com", "noam@example.org"]
    # An event without guests is asked for as before.
    assert "attendees" not in plain[2]["json"] and "params" not in plain[2]
    assert alone.guests == []
    # The guests are no part of what makes an event the same one.
    assert invited[2]["json"]["id"] == plain[2]["json"]["id"]


def test_an_event_that_is_there_already_keeps_the_guests_it_has(
    redis: FakeRedis,
) -> None:
    _logged_in(redis)
    start = datetime.datetime(2026, 12, 18, 20, 0, tzinfo=UTC)
    conflict = {"error": {"message": "The requested identifier already exists."}}
    there = {**DINNER, "attendees": [{"email": "dana@example.com"}]}

    with _google((409, conflict), (200, there)) as google:
        event, made = asyncio.run(
            _calendar().create_event(
                "Dinner", start, start, guests=["noam@example.org"]
            )
        )

    # Asked for, and nothing more: no guest is added to what is there.
    assert [method for method, _, _ in google.asked] == ["POST", "GET"]
    assert (made, event.guests) == (False, ["dana@example.com"])


def test_an_event_of_whole_days_ends_the_day_after_its_last_at_google(
    redis: FakeRedis,
) -> None:
    _logged_in(redis)
    answer = {
        "id": "trip",
        "summary": "Trip",
        "start": {"date": "2026-12-18"},
        "end": {"date": "2026-12-21"},
    }

    with _google((200, answer)) as google:
        event, _ = asyncio.run(
            _calendar().create_event(
                "Trip",
                datetime.date(2026, 12, 18),
                datetime.date(2026, 12, 20),
                calendar="family@group.calendar.google.com",
            )
        )

    (_, url, how) = google.asked[0]
    assert url.endswith("/calendars/family%40group.calendar.google.com/events")
    assert how["json"]["start"] == {"date": "2026-12-18"}
    assert how["json"]["end"] == {"date": "2026-12-21"}
    assert "location" not in how["json"] and "description" not in how["json"]
    assert (event.start, event.end, event.all_day) == ("2026-12-18", "2026-12-20", True)


def test_an_event_that_is_there_already_is_not_added_again(redis: FakeRedis) -> None:
    _logged_in(redis)
    start = datetime.datetime(2026, 12, 18, 20, 0, tzinfo=UTC)
    conflict = {"error": {"message": "The requested identifier already exists."}}

    with _google((409, conflict), (200, DINNER)) as google:
        event, made = asyncio.run(
            _calendar().create_event("Dinner at Dana's", start, start)
        )

    made_id = google.asked[0][2]["json"]["id"]
    assert [(method, url) for method, url, _ in google.asked] == [
        ("POST", EVENTS),
        ("GET", f"{EVENTS}/{made_id}"),
    ]
    assert (event.id, made) == ("abc", False)


def test_what_google_refuses_fails_with_what_google_said(redis: FakeRedis) -> None:
    _logged_in(redis)
    start = datetime.datetime(2026, 12, 18, 20, 0, tzinfo=UTC)

    with _google((404, {"error": {"message": "Not Found"}})):
        with pytest.raises(CalendarError, match=r"refused \(HTTP 404\): Not Found"):
            asyncio.run(_calendar().create_event("Dinner", start, start))


def test_the_same_event_has_the_same_id_and_another_one_another() -> None:
    dinner = event_id("primary", "Dinner at Dana's", "2026-12-18T20:00", "x")

    assert dinner == event_id("primary", " dinner  at dana's ", "2026-12-18T20:00", "x")
    assert dinner != event_id("primary", "Dinner at Dana's", "2026-12-19T20:00", "x")
    assert dinner != event_id("other", "Dinner at Dana's", "2026-12-18T20:00", "x")
    # What Google takes for an id: the letters a to v and digits.
    assert re.fullmatch(r"[a-v0-9]{5,1024}", dinner)


def test_the_events_of_a_stretch_of_time_are_asked_for_in_order(
    redis: FakeRedis,
) -> None:
    _logged_in(redis)
    gone = {**DINNER, "id": "gone", "status": "cancelled"}
    start = datetime.datetime(2026, 12, 18, tzinfo=UTC)

    with _google((200, {"items": [DINNER, gone]})) as google:
        events = asyncio.run(
            _calendar().find_events(
                start, start + datetime.timedelta(days=1), query="dinner"
            )
        )

    ((method, url, how),) = google.asked
    assert (method, url) == ("GET", EVENTS)
    assert how["params"] == {
        "timeMin": "2026-12-18T00:00:00+00:00",
        "timeMax": "2026-12-19T00:00:00+00:00",
        "singleEvents": "true",
        "orderBy": "startTime",
        "maxResults": "250",
        "q": "dinner",
    }
    assert [event.id for event in events] == ["abc"]
    assert events[0].location == "Ramat Gan"


def test_an_event_without_a_title_or_an_end_is_still_an_event() -> None:
    event = event_from({"id": "x", "start": {"date": "2026-12-18"}}, UTC)

    assert (event.title, event.start, event.all_day) == ("", "2026-12-18", True)


# -- the plugin ------------------------------------------------------------------


def test_the_plugin_publishes_the_blocks_and_logs_in_when_set_up() -> None:
    Plugin.reset_registry()
    plugin = GoogleCalendarPlugin()

    assert plugin.name() == "Google Calendar"
    assert plugin.canonical_name() == "google-calendar"
    assert plugin.has_user_config() is True
    assert [block.id for block in plugin.blocks()] == [
        "google-calendar.create-event",
        "google-calendar.find-events",
    ]


def _set_up(redis: FakeRedis, choice: int = 1, logs_in: bool = False) -> AsyncMock:
    """Set the plugin up for user 4, who answers the link, and return the bot."""
    bot = AsyncMock()

    async def answer(*args: Any, **kwargs: Any) -> int:
        if logs_in:
            _logged_in(redis)
        return choice

    bot.request_user_choice = AsyncMock(side_effect=answer)
    with patch(
        "spanreed.apis.google_calendar.UserInteractionApi.for_user",
        new=AsyncMock(return_value=bot),
    ), patch("spanreed.plugin.redis_api", new=redis):
        asyncio.run(GoogleCalendarPlugin.ask_for_user_config(mock_user_find_by_id(4)))
    return bot


def test_setting_the_plugin_up_asks_with_a_link_to_log_in_with(
    redis: FakeRedis,
) -> None:
    bot = _set_up(redis)

    # A question stays until it is answered: a message would be gone from
    # the conversation as soon as the setup ends.
    (asked,) = bot.request_user_choice.await_args_list
    assert 'href="https://accounts.google.com/o/oauth2/v2/auth?' in asked.args[0]
    assert "works for ten minutes" in asked.args[0]
    assert asked.args[1] == ["I logged in", "Not now"]
    bot.send_message.assert_not_awaited()


def test_setting_the_plugin_up_says_whether_the_login_came_through(
    redis: FakeRedis,
) -> None:
    connected = _set_up(redis, choice=0, logs_in=True)
    connected.send_message.assert_awaited_once_with("Google Calendar is connected.")


def test_setting_the_plugin_up_says_when_the_login_did_not_come_back(
    redis: FakeRedis,
) -> None:
    bot = _set_up(redis, choice=0)

    (said,) = [call.args[0] for call in bot.send_message.await_args_list]
    assert said.startswith("Google Calendar is not connected")


def test_setting_the_plugin_up_again_says_that_it_is_connected(
    redis: FakeRedis,
) -> None:
    _logged_in(redis)

    bot = _set_up(redis)

    bot.send_message.assert_awaited_once_with("Google Calendar is connected already.")


def test_the_redirect_from_google_finishes_the_login_and_tells_the_user(
    redis: FakeRedis,
) -> None:
    redis.strings["google-calendar:login:s3cret"] = "4"
    tokens = {"access_token": "short", "expires_in": 3600, "refresh_token": "long"}
    bot = AsyncMock()

    with _google((200, tokens)), patch(
        "spanreed.apis.google_calendar.UserInteractionApi.for_user",
        new=AsyncMock(return_value=bot),
    ), patch(
        "spanreed.apis.google_calendar.User.find_by_id",
        new=AsyncMock(side_effect=mock_user_find_by_id),
    ):
        shown = asyncio.run(
            GoogleCalendarPlugin.handle_oauth_redirect("the-code", "s3cret")
        )

    assert shown == "Google Calendar is connected. You can close this tab."
    bot.send_message.assert_awaited_once_with("Google Calendar is connected.")
    assert TOKENS in redis.strings


def test_the_redirect_of_a_login_that_expired_says_so(redis: FakeRedis) -> None:
    shown = asyncio.run(GoogleCalendarPlugin.handle_oauth_redirect("code", "old"))

    assert shown == "This login expired. Start it again."
    assert google_calendar._tokens_key(4) not in redis.strings
