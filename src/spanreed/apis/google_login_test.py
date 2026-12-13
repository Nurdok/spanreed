import asyncio
import json
import urllib.parse
from typing import Any, Iterator
from unittest.mock import patch

import pytest

from spanreed.apis.google_calendar_test_utils import FakeGoogle
from spanreed.apis.google_login import GoogleLogin, LoginError, NotLoggedIn
from spanreed.test_utils import FakeRedis
from spanreed.web.google_auth import ClientConfig

LOGIN = GoogleLogin(
    key="some-service",
    title="Some Service",
    scope="https://www.googleapis.com/auth/some",
    redirect_uri="https://spanreed.ink/some-oauth",
)
TOKENS = "some-service:tokens:user_id=4"


@pytest.fixture(autouse=True)
def redis() -> Iterator[FakeRedis]:
    fake = FakeRedis()
    with patch("spanreed.apis.google_login.redis_api", new=fake), patch(
        "spanreed.apis.google_login.google_auth.get_client_config",
        return_value=ClientConfig("the-client", "the-secret"),
    ), patch("spanreed.apis.google_login.time.time", return_value=1000.0):
        yield fake


def _google(*answers: tuple[int, Any]) -> Any:
    return patch("aiohttp.ClientSession", new=FakeGoogle(*answers))


def test_a_login_asks_for_its_scope_and_for_a_lasting_login(redis: FakeRedis) -> None:
    url = asyncio.run(LOGIN.url(4))

    address, _, query = url.partition("?")
    asked = dict(urllib.parse.parse_qsl(query))
    assert address == "https://accounts.google.com/o/oauth2/v2/auth"
    assert asked["scope"] == "https://www.googleapis.com/auth/some"
    assert asked["redirect_uri"] == "https://spanreed.ink/some-oauth"
    assert (asked["access_type"], asked["prompt"]) == ("offline", "consent")
    # Whose login it is waits under a state that cannot be guessed.
    assert redis.strings[f"some-service:login:{asked['state']}"] == "4"
    assert len(asked["state"]) >= 32


def test_a_login_needs_a_google_client_on_the_server() -> None:
    with patch(
        "spanreed.apis.google_login.google_auth.get_client_config", return_value=None
    ):
        with pytest.raises(LoginError, match="isn't set up on this server"):
            asyncio.run(LOGIN.url(4))


def test_the_login_that_google_sends_back_is_kept_for_its_user_once(
    redis: FakeRedis,
) -> None:
    redis.strings["some-service:login:s3cret"] = "4"
    tokens = {"access_token": "short", "expires_in": 3600, "refresh_token": "long"}

    with _google((200, tokens)) as google:
        user_id = asyncio.run(LOGIN.complete("the-code", "s3cret"))

    assert user_id == 4
    (_, address, how) = google.asked[0]
    assert address == "https://oauth2.googleapis.com/token"
    assert how["data"]["code"] == "the-code"
    assert how["data"]["redirect_uri"] == "https://spanreed.ink/some-oauth"
    assert json.loads(redis.strings[TOKENS]) == {
        "access_token": "short",
        "expires_at": 4600.0,
        "refresh_token": "long",
    }
    with pytest.raises(LoginError, match="expired"):
        asyncio.run(LOGIN.complete("the-code", "s3cret"))


@pytest.mark.parametrize(
    "answer, error",
    [
        ((400, {"error": "invalid_grant"}), "didn't accept the login"),
        ((200, {"access_token": "short", "expires_in": 3600}), "no lasting login"),
    ],
)
def test_a_login_that_google_does_not_go_through_with_keeps_nothing(
    redis: FakeRedis, answer: tuple[int, Any], error: str
) -> None:
    redis.strings["some-service:login:s3cret"] = "4"

    with _google(answer), pytest.raises(LoginError, match=error):
        asyncio.run(LOGIN.complete("the-code", "s3cret"))

    assert TOKENS not in redis.strings


def test_a_token_that_still_works_is_used_as_it_is(redis: FakeRedis) -> None:
    redis.strings[TOKENS] = json.dumps(
        {"access_token": "short", "expires_at": 5000.0, "refresh_token": "long"}
    )

    with _google() as google:
        assert asyncio.run(LOGIN.token(4)) == "short"

    assert google.asked == []


def test_a_token_that_ran_out_is_renewed_and_the_login_goes_on(
    redis: FakeRedis,
) -> None:
    redis.strings[TOKENS] = json.dumps(
        {"access_token": "old", "expires_at": 1030.0, "refresh_token": "long"}
    )

    with _google((200, {"access_token": "new", "expires_in": 3600})) as google:
        assert asyncio.run(LOGIN.token(4)) == "new"

    assert google.asked[0][2]["data"]["refresh_token"] == "long"
    # Google sent no new token to renew with: the old one is kept.
    assert json.loads(redis.strings[TOKENS])["refresh_token"] == "long"


def test_without_a_login_that_google_takes_the_user_is_not_logged_in(
    redis: FakeRedis,
) -> None:
    with pytest.raises(NotLoggedIn, match="Set up the Some Service plugin"):
        asyncio.run(LOGIN.token(4))
    assert asyncio.run(LOGIN.is_logged_in(4)) is False

    # A login that the user took back at Google.
    redis.strings[TOKENS] = json.dumps(
        {"access_token": "old", "expires_at": 0.0, "refresh_token": "gone"}
    )
    with _google((400, {"error": "invalid_grant"})):
        assert asyncio.run(LOGIN.is_logged_in(4)) is False
