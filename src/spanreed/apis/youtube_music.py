"""YouTube Music: the user's login, their playlists, and songs to add to them.

YouTube Music has no API of its own. Its playlists are YouTube playlists
and its songs are YouTube videos, so this goes through the YouTube Data
API, which is Google's and official. What that means:

- A song is found with YouTube's search, among the videos of the Music
  category. YouTube Music's own songs are the videos of channels named
  "<artist> - Topic", so one of those is taken first.
- Google counts what is asked against a daily allowance of 10,000 units:
  a search costs 100, adding a song 50, everything else 1.
- The login asks for the ``youtube`` scope, which is all that Google has
  for changing a playlist: it lets Spanreed manage the YouTube account.

The Google Cloud project of the server's client must have the YouTube Data
API v3 turned on, and the client must list ``REDIRECT_URI``.
"""

from __future__ import annotations

import html
import logging
import re
import urllib.parse
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import aiohttp

from spanreed.apis.google_login import GoogleLogin, LoginError
from spanreed.config_form import described
from spanreed.interaction import UserInteractionApi
from spanreed.plugin import Plugin
from spanreed.user import User

if TYPE_CHECKING:
    from spanreed.workflows.blocks import Block

_logger = logging.getLogger(__name__)

API_URL = "https://www.googleapis.com/youtube/v3"
TIMEOUT_S = 30
# The category that YouTube files music under.
MUSIC_CATEGORY = "10"
# How many songs a search gives.
SONGS_FOUND = 5
# How many playlists of an account are looked through, in pages of 50.
MAX_PLAYLISTS = 500
# What YouTube calls the channel of an artist's songs: "Queen - Topic".
_TOPIC = " - Topic"

LOGIN = GoogleLogin(
    key="youtube-music",
    title="YouTube Music",
    scope="https://www.googleapis.com/auth/youtube",
    redirect_uri="https://spanreed.ink/youtube-music-oauth",
)


class YouTubeMusicError(Exception):
    """YouTube refused, or has not what was asked for. The message is for the user."""


class NoSuchSong(YouTubeMusicError):
    """A link leads to a video that YouTube does not have."""


@dataclass
class Song:
    """A song: a video of YouTube's."""

    title: str = described("The title of the song")
    artist: str = described("Who it is by, as YouTube names the channel")
    video_id: str = described("The id that YouTube gives the song")
    link: str = described("The address of the song in YouTube Music")
    is_song: bool = described(
        "Whether it is a song of YouTube Music's, and not another video such "
        "as a music video or a live recording",
    )

    @property
    def label(self) -> str:
        """Return the song in a line: Queen – Bohemian Rhapsody."""
        return f"{self.artist} – {self.title}" if self.artist else self.title


@dataclass
class Playlist:
    """A playlist of the user's."""

    id: str
    title: str

    @property
    def link(self) -> str:
        """Return the address of the playlist in YouTube Music."""
        return f"https://music.youtube.com/playlist?list={self.id}"


def song_from(video_id: str, snippet: dict[str, Any]) -> Song:
    """Return a song as YouTube describes its video."""
    channel = html.unescape(str(snippet.get("channelTitle", "")))
    is_song = channel.endswith(_TOPIC)
    return Song(
        title=html.unescape(str(snippet.get("title", ""))),
        artist=channel.removesuffix(_TOPIC),
        video_id=video_id,
        link=f"https://music.youtube.com/watch?v={video_id}",
        is_song=is_song,
    )


_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")


def video_id_in(text: str) -> str | None:
    """Return the id of the video that a link leads to, or ``None`` if it is none.

    Only a link counts. Eleven letters by themselves can be the name of a
    song as well as an id.
    """
    written = text.strip()
    if " " in written or "://" not in written:
        return None
    parts = urllib.parse.urlsplit(written)
    host = parts.netloc.casefold().removeprefix("www.")
    found = None
    if host == "youtu.be":
        found = parts.path.strip("/")
    elif host in ("youtube.com", "music.youtube.com", "m.youtube.com"):
        found = (urllib.parse.parse_qs(parts.query).get("v") or [""])[0]
    return found if found and _VIDEO_ID.fullmatch(found) else None


def playlist_id_in(text: str) -> str | None:
    """Return the id of the playlist that a link leads to, or ``None``."""
    written = text.strip()
    if " " in written or "://" not in written:
        return None
    found = urllib.parse.parse_qs(urllib.parse.urlsplit(written).query).get("list")
    return found[0] if found else None


class YouTubeMusic:
    """The YouTube Music of one user."""

    def __init__(self, user: User) -> None:
        """Create the YouTube Music of a user. Nothing is asked of Google yet."""
        self._user = user

    async def playlists(self) -> list[Playlist]:
        """Return the playlists that the user made, in YouTube's order."""
        found: list[Playlist] = []
        page = ""
        while len(found) < MAX_PLAYLISTS:
            params = {"part": "snippet", "mine": "true", "maxResults": "50"}
            if page:
                params["pageToken"] = page
            answer = await self._ask("GET", "/playlists", params=params)
            found += [
                Playlist(str(item["id"]), str(item["snippet"]["title"]))
                for item in answer.get("items", [])
            ]
            page = str(answer.get("nextPageToken") or "")
            if not page:
                break
        return found

    async def playlist(self, written: str) -> Playlist:
        """Return the playlist that a user means: by its name, or by a link to it.

        Raise ``YouTubeMusicError`` if the user has no playlist of that
        name, with the names there are.
        """
        playlists = await self.playlists()
        linked = playlist_id_in(written)
        name = " ".join(written.split()).casefold()
        for playlist in playlists:
            if playlist.id == linked or playlist.title.casefold() == name:
                return playlist
        if linked:
            # A playlist of someone else's that the user may add to.
            return Playlist(linked, linked)
        names = ", ".join(p.title for p in playlists) or "none"
        raise YouTubeMusicError(
            f"You have no playlist named “{written}”. Your playlists: {names}."
        )

    async def find_songs(self, query: str) -> list[Song]:
        """Return the songs that YouTube finds for some words, the best first.

        A song of YouTube Music's comes before another video of it.
        """
        params = {
            "part": "snippet",
            "type": "video",
            "videoCategoryId": MUSIC_CATEGORY,
            "q": query,
            "maxResults": str(SONGS_FOUND),
        }
        answer = await self._ask("GET", "/search", params=params)
        songs = [
            song_from(str(item["id"]["videoId"]), item.get("snippet") or {})
            for item in answer.get("items", [])
            if (item.get("id") or {}).get("videoId")
        ]
        # Stable: among the songs, and among the rest, YouTube's order stays.
        return sorted(songs, key=lambda song: not song.is_song)

    async def song(self, video_id: str) -> Song:
        """Return the song with an id. Raise ``NoSuchSong`` if there is none."""
        answer = await self._ask(
            "GET", "/videos", params={"part": "snippet", "id": video_id}
        )
        items = answer.get("items", [])
        if not items:
            raise NoSuchSong(f"YouTube has no video with the id {video_id}.")
        return song_from(video_id, items[0].get("snippet") or {})

    async def add(self, playlist: Playlist, song: Song) -> bool:
        """Add a song to the end of a playlist, unless it is in it.

        Return whether it was added now.
        """
        there = await self._ask(
            "GET",
            "/playlistItems",
            params={
                "part": "id",
                "playlistId": playlist.id,
                "videoId": song.video_id,
                "maxResults": "1",
            },
        )
        if there.get("items"):
            return False
        await self._ask(
            "POST",
            "/playlistItems",
            params={"part": "snippet"},
            json={
                "snippet": {
                    "playlistId": playlist.id,
                    "resourceId": {
                        "kind": "youtube#video",
                        "videoId": song.video_id,
                    },
                }
            },
        )
        return True

    async def _ask(self, method: str, path: str, **how: Any) -> dict[str, Any]:
        """Ask YouTube, and return the answer. Raise ``YouTubeMusicError`` on a no."""
        headers = {"Authorization": f"Bearer {await LOGIN.token(self._user.id)}"}
        timeout = aiohttp.ClientTimeout(total=TIMEOUT_S)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(
                method, API_URL + path, headers=headers, **how
            ) as response:
                body = await response.json(content_type=None)
                answer: dict[str, Any] = body if isinstance(body, dict) else {}
                if response.status != 200:
                    raise YouTubeMusicError(_refusal(response.status, answer))
                return answer


def _refusal(status: int, answer: dict[str, Any]) -> str:
    """Return what YouTube said when it refused, for the user."""
    error = answer.get("error")
    said = error.get("message") if isinstance(error, dict) else None
    reasons = error.get("errors") if isinstance(error, dict) else None
    reason = reasons[0].get("reason") if reasons else None
    if reason == "quotaExceeded":
        return (
            "YouTube takes no more requests from Spanreed today: its daily "
            "allowance is used up. It starts again at midnight, Pacific time."
        )
    said = re.sub(r"<[^>]+>", "", str(said)) if said else "no reason given"
    return f"YouTube refused (HTTP {status}): {said}"


@dataclass
class UserConfig:
    """Nothing: the login is kept by ``LOGIN``, not in a config."""


class YouTubeMusicPlugin(Plugin[UserConfig]):
    """The user's YouTube Music login, and the blocks."""

    @classmethod
    def name(cls) -> str:
        return "YouTube Music"

    @classmethod
    def has_user_config(cls) -> bool:
        return True

    @classmethod
    def get_config_class(cls) -> type[UserConfig]:
        return UserConfig

    @classmethod
    async def get_config(cls, user: User) -> UserConfig:
        """Return the user's config, which holds nothing."""
        return UserConfig()

    def blocks(self) -> list["Block"]:
        """Return the YouTube Music blocks for workflows."""
        # Imported here: the blocks import this module.
        from spanreed.apis.youtube_music_blocks import youtube_music_blocks

        return youtube_music_blocks()

    @classmethod
    async def ask_for_user_config(cls, user: User) -> None:
        """Give the user a link to log in to Google with, unless they are."""
        bot = await UserInteractionApi.for_user(user)
        if await cls.get_saved_config_data(user) is None:
            await cls.set_config(user, UserConfig())
        if await LOGIN.is_logged_in(user.id):
            await bot.send_message("YouTube Music is connected already.")
            return
        try:
            url = await LOGIN.url(user.id)
        except LoginError as e:
            await bot.send_message(f"YouTube Music can't be connected: {e}")
            return
        # A question, and not a message: it stays until it is answered.
        choice = await bot.request_user_choice(
            f'Open <a href="{url}">this link</a> and let Spanreed manage your '
            "YouTube account: that is what Google asks for to add songs to "
            "your playlists. The link works for ten minutes. Answer here "
            "once Google says that it is connected.",
            ["I logged in", "Not now"],
        )
        if choice != 0:
            return
        if await LOGIN.is_logged_in(user.id):
            await bot.send_message("YouTube Music is connected.")
        else:
            await bot.send_message(
                "YouTube Music is not connected: the login at Google did not "
                "come back to Spanreed. Set the plugin up again for a new link."
            )

    @staticmethod
    async def handle_oauth_redirect(code: str, state: str) -> str:
        """Finish a login that Google sent back, and return what to show."""
        try:
            await LOGIN.complete(code, state)
        except LoginError as e:
            return str(e)
        return "YouTube Music is connected. You can close this tab."
