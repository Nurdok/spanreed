"""The YouTube Music blocks for workflows."""

from __future__ import annotations

from dataclasses import dataclass, field

from spanreed.apis.youtube_music import (
    NoSuchSong,
    Song,
    YouTubeMusic,
    YouTubeMusicError,
    video_id_in,
)
from spanreed.config_form import HELP_KEY, described
from spanreed.workflows.blocks import Action, Block, NoInput, StepContext

_SONG_HELP = (
    "The song, in words as you would search for it (Queen Bohemian "
    "Rhapsody), or a link to it in YouTube or YouTube Music"
)


async def _song(music: YouTubeMusic, written: str) -> tuple[Song | None, list[Song]]:
    """Return the song that some words or a link mean, and what else was found."""
    if not written.strip():
        raise ValueError("Which song? The input is empty.")
    video_id = video_id_in(written)
    if video_id:
        return await music.song(video_id), []
    songs = await music.find_songs(written.strip())
    return (songs[0] if songs else None), songs


@dataclass
class FindSongInput:
    """Which song to find."""

    song: str = field(metadata={HELP_KEY: _SONG_HELP})


@dataclass
class FindSongOutput:
    """The song that was found."""

    found: bool = described("Whether a song was found")
    title: str = described("The title of the song. Empty if none was found")
    artist: str = described("Who it is by, as YouTube names the channel")
    video_id: str = described("The id that YouTube gives the song")
    link: str = described("The address of the song in YouTube Music")
    label: str = described("The song in a line: Queen – Bohemian Rhapsody")
    songs: list[Song] = described(
        "Everything that was found, the best first: up to 5 songs, each with "
        "its title, artist, video_id, link, and is_song",
    )


def _found(song: Song | None, songs: list[Song]) -> FindSongOutput:
    return FindSongOutput(
        found=song is not None,
        title=song.title if song else "",
        artist=song.artist if song else "",
        video_id=song.video_id if song else "",
        link=song.link if song else "",
        label=song.label if song else "",
        songs=songs or ([song] if song else []),
    )


class FindSong(Action[FindSongInput, FindSongOutput]):
    """Find a song in YouTube Music.

    Finding nothing is an answer, not a failure: ``found`` is no, also for
    a link to a video that is not there. A search counts 100 of the 10,000
    units that Google gives Spanreed a day. A link costs 1.
    """

    id = "youtube-music.find-song"
    title = "Find a song"

    async def run(self, ctx: StepContext, inputs: FindSongInput) -> FindSongOutput:
        """Return the song that the words or the link mean."""
        try:
            return _found(*await _song(YouTubeMusic(ctx.user), inputs.song))
        except NoSuchSong:
            return _found(None, [])


@dataclass
class AddToPlaylistInput:
    """Which song to add, and to which playlist."""

    playlist: str = field(
        metadata={HELP_KEY: "The name of a playlist of yours, or a link to one"}
    )
    song: str = field(metadata={HELP_KEY: _SONG_HELP})


@dataclass
class AddToPlaylistOutput:
    """The song, and whether it was added."""

    added: bool = described(
        "Whether the song was added now. No if it was in the playlist already",
    )
    title: str = described("The title of the song")
    artist: str = described("Who it is by, as YouTube names the channel")
    video_id: str = described("The id that YouTube gives the song")
    link: str = described("The address of the song in YouTube Music")
    label: str = described("The song in a line: Queen – Bohemian Rhapsody")
    playlist: str = described("The name of the playlist")
    playlist_link: str = described("The address of the playlist in YouTube Music")


class AddToPlaylist(Action[AddToPlaylistInput, AddToPlaylistOutput]):
    """Add a song to one of the user's playlists, at its end.

    A song that is in the playlist is not added again, so a run that is
    repeated adds it once. The step fails if no song is found for the
    words, or the user has no playlist of that name.
    """

    id = "youtube-music.add-to-playlist"
    title = "Add a song to a playlist"

    async def run(
        self, ctx: StepContext, inputs: AddToPlaylistInput
    ) -> AddToPlaylistOutput:
        """Find the playlist and the song, and add the one to the other."""
        music = YouTubeMusic(ctx.user)
        # The playlist first: looking for it costs next to nothing, and a
        # wrong name then spends no search.
        playlist = await music.playlist(inputs.playlist)
        song, _ = await _song(music, inputs.song)
        if song is None:
            raise YouTubeMusicError(f"YouTube found no song for “{inputs.song}”.")
        added = await music.add(playlist, song)
        return AddToPlaylistOutput(
            added=added,
            title=song.title,
            artist=song.artist,
            video_id=song.video_id,
            link=song.link,
            label=song.label,
            playlist=playlist.title,
            playlist_link=playlist.link,
        )


@dataclass
class ListPlaylistsOutput:
    """The playlists of the user."""

    playlists: list[str] = described("The names of the playlists that you made")
    count: int = described("How many playlists there are")


class ListPlaylists(Action[NoInput, ListPlaylistsOutput]):
    """List the playlists that the user made."""

    id = "youtube-music.list-playlists"
    title = "List playlists"

    async def run(self, ctx: StepContext, inputs: NoInput) -> ListPlaylistsOutput:
        """Return the names of the playlists."""
        playlists = await YouTubeMusic(ctx.user).playlists()
        return ListPlaylistsOutput(
            playlists=[playlist.title for playlist in playlists], count=len(playlists)
        )


def youtube_music_blocks() -> list[Block]:
    """Return the blocks that the YouTube Music plugin publishes."""
    return [AddToPlaylist(), FindSong(), ListPlaylists()]
