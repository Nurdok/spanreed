import asyncio
import json
from typing import Any, Iterator
from unittest.mock import AsyncMock, patch

import pytest

from spanreed.apis.google_calendar_test_utils import FakeGoogle
from spanreed.apis.youtube_music import (
    Playlist,
    Song,
    UserConfig,
    YouTubeMusic,
    YouTubeMusicError,
    YouTubeMusicPlugin,
    playlist_id_in,
    video_id_in,
)
from spanreed.plugin import Plugin
from spanreed.test_utils import FakeRedis, mock_user_find_by_id
from spanreed.web.google_auth import ClientConfig

TOKENS = "youtube-music:tokens:user_id=4"
API = "https://www.googleapis.com/youtube/v3"
PLAYLISTS = {
    "items": [
        {"id": "PLroad", "snippet": {"title": "Road trip"}},
        {"id": "PLgym", "snippet": {"title": "Gym"}},
    ]
}


def _item(video_id: str, title: str, channel: str) -> dict[str, Any]:
    return {
        "id": {"videoId": video_id},
        "snippet": {"title": title, "channelTitle": channel},
    }


@pytest.fixture(autouse=True)
def redis() -> Iterator[FakeRedis]:
    fake = FakeRedis()
    fake.strings[TOKENS] = json.dumps(
        {"access_token": "short", "expires_at": 5000.0, "refresh_token": "long"}
    )
    with patch("spanreed.apis.google_login.redis_api", new=fake), patch(
        "spanreed.apis.google_login.google_auth.get_client_config",
        return_value=ClientConfig("the-client", "the-secret"),
    ), patch("spanreed.apis.google_login.time.time", return_value=1000.0):
        yield fake


def _google(*answers: tuple[int, Any]) -> Any:
    return patch("aiohttp.ClientSession", new=FakeGoogle(*answers))


def _music() -> YouTubeMusic:
    return YouTubeMusic(mock_user_find_by_id(4))


@pytest.mark.parametrize(
    "written, video_id",
    [
        ("https://music.youtube.com/watch?v=fJ9rUzIMcZQ&list=PLroad", "fJ9rUzIMcZQ"),
        ("https://www.youtube.com/watch?v=fJ9rUzIMcZQ", "fJ9rUzIMcZQ"),
        # As the app shares it, with what it adds for itself.
        (
            "https://music.youtube.com/watch?v=fJ9rUzIMcZQ&si=_aBcDeFgHiJkLmNo&drli=1",
            "fJ9rUzIMcZQ",
        ),
        (" https://music.youtube.com/watch?si=_aBcDeFg&v=fJ9rUzIMcZQ\n", "fJ9rUzIMcZQ"),
        ("https://youtu.be/fJ9rUzIMcZQ?t=10", "fJ9rUzIMcZQ"),
        # Eleven letters can be the name of a song: only a link is a video.
        ("Radioactive", None),
        ("fJ9rUzIMcZQ", None),
        ("Queen Bohemian Rhapsody", None),
        ("https://example.com/watch?v=fJ9rUzIMcZQ", None),
        ("https://music.youtube.com/playlist?list=PLroad", None),
    ],
)
def test_only_a_link_to_a_video_is_a_video(written: str, video_id: str | None) -> None:
    assert video_id_in(written) == video_id


def test_a_link_to_a_playlist_gives_its_id() -> None:
    assert playlist_id_in("https://music.youtube.com/playlist?list=PLroad") == "PLroad"
    assert playlist_id_in("Road trip") is None


def test_the_playlists_of_the_user_are_read_page_by_page() -> None:
    first = {**PLAYLISTS, "nextPageToken": "more"}
    second = {"items": [{"id": "PLcalm", "snippet": {"title": "Calm"}}]}

    with _google((200, first), (200, second)) as google:
        playlists = asyncio.run(_music().playlists())

    assert [(p.id, p.title) for p in playlists] == [
        ("PLroad", "Road trip"),
        ("PLgym", "Gym"),
        ("PLcalm", "Calm"),
    ]
    (method, address, how), (_, _, again) = google.asked
    assert (method, address) == ("GET", f"{API}/playlists")
    assert how["params"] == {"part": "snippet", "mine": "true", "maxResults": "50"}
    assert how["headers"] == {"Authorization": "Bearer short"}
    assert again["params"]["pageToken"] == "more"


@pytest.mark.parametrize(
    "written",
    ["road  TRIP", "https://music.youtube.com/playlist?list=PLroad"],
)
def test_a_playlist_is_meant_by_its_name_or_by_a_link(written: str) -> None:
    with _google((200, PLAYLISTS)):
        playlist = asyncio.run(_music().playlist(written))

    assert playlist == Playlist("PLroad", "Road trip")
    assert playlist.link == "https://music.youtube.com/playlist?list=PLroad"


def test_a_playlist_that_is_not_there_names_the_ones_that_are() -> None:
    with _google((200, PLAYLISTS)), pytest.raises(
        YouTubeMusicError,
        match="no playlist named “Party”. Your playlists: Road trip, Gym.",
    ):
        asyncio.run(_music().playlist("Party"))


def test_a_song_of_youtube_musics_comes_before_another_video() -> None:
    found = {
        "items": [
            _item("video000001", "Queen &amp; Friends (Live)", "Queen Official"),
            _item("song0000001", "Bohemian Rhapsody", "Queen - Topic"),
            {"id": {"kind": "youtube#channel"}, "snippet": {"title": "Queen"}},
        ]
    }

    with _google((200, found)) as google:
        songs = asyncio.run(_music().find_songs("Queen Bohemian Rhapsody"))

    assert songs == [
        Song(
            title="Bohemian Rhapsody",
            artist="Queen",
            video_id="song0000001",
            link="https://music.youtube.com/watch?v=song0000001",
            is_song=True,
        ),
        Song(
            title="Queen & Friends (Live)",
            artist="Queen Official",
            video_id="video000001",
            link="https://music.youtube.com/watch?v=video000001",
            is_song=False,
        ),
    ]
    assert songs[0].label == "Queen – Bohemian Rhapsody"
    (_, address, how) = google.asked[0]
    assert address == f"{API}/search"
    assert how["params"] == {
        "part": "snippet",
        "type": "video",
        "videoCategoryId": "10",
        "q": "Queen Bohemian Rhapsody",
        "maxResults": "5",
    }


def test_a_song_is_read_by_its_id_and_one_that_is_not_there_says_so() -> None:
    video = {"snippet": {"title": "Bohemian Rhapsody", "channelTitle": "Queen - Topic"}}

    with _google((200, {"items": [video]})):
        song = asyncio.run(_music().song("fJ9rUzIMcZQ"))
    assert (song.title, song.artist, song.video_id) == (
        "Bohemian Rhapsody",
        "Queen",
        "fJ9rUzIMcZQ",
    )

    with _google((200, {"items": []})), pytest.raises(
        YouTubeMusicError, match="no video with the id fJ9rUzIMcZQ"
    ):
        asyncio.run(_music().song("fJ9rUzIMcZQ"))


SONG = Song("Bohemian Rhapsody", "Queen", "fJ9rUzIMcZQ", "", True)


def test_a_song_is_added_to_the_end_of_a_playlist() -> None:
    with _google((200, {"items": []}), (200, {"id": "item1"})) as google:
        added = asyncio.run(_music().add(Playlist("PLroad", "Road trip"), SONG))

    assert added is True
    (_, _, looked), (method, address, how) = google.asked
    assert looked["params"] == {
        "part": "id",
        "playlistId": "PLroad",
        "videoId": "fJ9rUzIMcZQ",
        "maxResults": "1",
    }
    assert (method, address) == ("POST", f"{API}/playlistItems")
    assert how["json"] == {
        "snippet": {
            "playlistId": "PLroad",
            "resourceId": {"kind": "youtube#video", "videoId": "fJ9rUzIMcZQ"},
        }
    }


def test_a_song_that_is_in_the_playlist_is_not_added_again() -> None:
    with _google((200, {"items": [{"id": "item1"}]})) as google:
        added = asyncio.run(_music().add(Playlist("PLroad", "Road trip"), SONG))

    assert added is False
    assert len(google.asked) == 1


@pytest.mark.parametrize(
    "answer, said",
    [
        (
            (403, {"error": {"message": "x", "errors": [{"reason": "quotaExceeded"}]}}),
            "daily allowance is used up",
        ),
        (
            (404, {"error": {"message": "Playlist <b>not</b> found."}}),
            r"YouTube refused \(HTTP 404\): Playlist not found.",
        ),
        ((500, "not json"), r"YouTube refused \(HTTP 500\): no reason given"),
    ],
)
def test_what_youtube_refuses_is_said_to_the_user(
    answer: tuple[int, Any], said: str
) -> None:
    with _google(answer), pytest.raises(YouTubeMusicError, match=said):
        asyncio.run(_music().playlists())


# -- the plugin ----------------------------------------------------------------


def test_the_plugin_publishes_the_blocks() -> None:
    Plugin.reset_registry()
    plugin = YouTubeMusicPlugin()

    assert (plugin.name(), plugin.canonical_name()) == (
        "YouTube Music",
        "youtube-music",
    )
    assert plugin.has_user_config() is True
    assert plugin.get_config_class() is UserConfig
    assert [block.id for block in plugin.blocks()] == [
        "youtube-music.add-to-playlist",
        "youtube-music.find-song",
        "youtube-music.list-playlists",
    ]


def _set_up(redis: FakeRedis, choice: int = 1, logs_in: bool = False) -> AsyncMock:
    """Set the plugin up for user 4, who answers the link, and return the bot."""
    bot = AsyncMock()
    tokens = redis.strings.pop(TOKENS)

    async def answer(*args: Any, **kwargs: Any) -> int:
        if logs_in:
            redis.strings[TOKENS] = tokens
        return choice

    bot.request_user_choice = AsyncMock(side_effect=answer)
    with patch(
        "spanreed.apis.youtube_music.UserInteractionApi.for_user",
        new=AsyncMock(return_value=bot),
    ), patch("spanreed.plugin.redis_api", new=redis):
        asyncio.run(YouTubeMusicPlugin.ask_for_user_config(mock_user_find_by_id(4)))
    return bot


def test_setting_the_plugin_up_asks_with_a_link_and_says_what_it_lets_do(
    redis: FakeRedis,
) -> None:
    bot = _set_up(redis)

    (asked,) = bot.request_user_choice.await_args_list
    assert 'href="https://accounts.google.com/o/oauth2/v2/auth?' in asked.args[0]
    assert "auth%2Fyoutube&" in asked.args[0]
    assert "manage your YouTube account" in asked.args[0]
    assert asked.args[1] == ["I logged in", "Not now"]
    bot.send_message.assert_not_awaited()


def test_setting_the_plugin_up_says_whether_the_login_came_through(
    redis: FakeRedis,
) -> None:
    connected = _set_up(redis, choice=0, logs_in=True)
    connected.send_message.assert_awaited_once_with("YouTube Music is connected.")

    (said,) = [c.args[0] for c in _set_up(redis, choice=0).send_message.await_args_list]
    assert said.startswith("YouTube Music is not connected")


def test_setting_the_plugin_up_again_says_that_it_is_connected(
    redis: FakeRedis,
) -> None:
    bot = AsyncMock()
    with patch(
        "spanreed.apis.youtube_music.UserInteractionApi.for_user",
        new=AsyncMock(return_value=bot),
    ), patch("spanreed.plugin.redis_api", new=redis):
        asyncio.run(YouTubeMusicPlugin.ask_for_user_config(mock_user_find_by_id(4)))

    bot.send_message.assert_awaited_once_with("YouTube Music is connected already.")


def test_the_redirect_from_google_finishes_the_login(redis: FakeRedis) -> None:
    del redis.strings[TOKENS]
    redis.strings["youtube-music:login:s3cret"] = "4"
    tokens = {"access_token": "short", "expires_in": 3600, "refresh_token": "long"}

    with _google((200, tokens)):
        shown = asyncio.run(YouTubeMusicPlugin.handle_oauth_redirect("code", "s3cret"))
        again = asyncio.run(YouTubeMusicPlugin.handle_oauth_redirect("code", "s3cret"))

    assert shown == "YouTube Music is connected. You can close this tab."
    assert TOKENS in redis.strings
    assert again == "This login expired. Start it again."
