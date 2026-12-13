import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from spanreed.apis.youtube_music import Playlist, Song, YouTubeMusicError
from spanreed.apis.youtube_music_blocks import (
    AddToPlaylist,
    AddToPlaylistInput,
    AddToPlaylistOutput,
    FindSong,
    FindSongInput,
    ListPlaylists,
    youtube_music_blocks,
)
from spanreed.test_utils import mock_user_find_by_id
from spanreed.workflows.blocks import BlockRegistry, NoInput, RunInfo, StepContext
from spanreed.workflows.testing import fake_plugin

SONG = Song(
    title="Bohemian Rhapsody",
    artist="Queen",
    video_id="fJ9rUzIMcZQ",
    link="https://music.youtube.com/watch?v=fJ9rUzIMcZQ",
    is_song=True,
)
LIVE = Song("Bohemian Rhapsody (Live)", "Queen Official", "live0000001", "", False)
ROAD = Playlist("PLroad", "Road trip")


def _context() -> StepContext:
    return StepContext(
        user=mock_user_find_by_id(4),
        workflow_id="wf_1",
        run=RunInfo(id="r1", manual=False),
    )


def _music(mock: MagicMock, **does: Any) -> Any:
    music = mock.return_value
    for name, value in does.items():
        setattr(music, name, value)
    return music


def test_the_blocks_are_well_formed() -> None:
    registry = BlockRegistry()
    for block in youtube_music_blocks():
        registry.register(block, fake_plugin())
    assert [block.id for block in registry.all()] == [
        "youtube-music.add-to-playlist",
        "youtube-music.find-song",
        "youtube-music.list-playlists",
    ]


@patch("spanreed.apis.youtube_music_blocks.YouTubeMusic", autospec=True)
def test_add_to_playlist_finds_the_song_and_adds_it(mock: MagicMock) -> None:
    music = _music(
        mock,
        playlist=AsyncMock(return_value=ROAD),
        find_songs=AsyncMock(return_value=[SONG, LIVE]),
        add=AsyncMock(return_value=True),
    )

    output = asyncio.run(
        AddToPlaylist().run(
            _context(),
            AddToPlaylistInput(playlist="Road trip", song=" Queen Bohemian Rhapsody "),
        )
    )

    music.playlist.assert_awaited_once_with("Road trip")
    music.find_songs.assert_awaited_once_with("Queen Bohemian Rhapsody")
    music.add.assert_awaited_once_with(ROAD, SONG)
    assert output == AddToPlaylistOutput(
        added=True,
        title="Bohemian Rhapsody",
        artist="Queen",
        video_id="fJ9rUzIMcZQ",
        link="https://music.youtube.com/watch?v=fJ9rUzIMcZQ",
        label="Queen – Bohemian Rhapsody",
        playlist="Road trip",
        playlist_link="https://music.youtube.com/playlist?list=PLroad",
    )


@patch("spanreed.apis.youtube_music_blocks.YouTubeMusic", autospec=True)
def test_add_to_playlist_takes_a_link_without_searching(mock: MagicMock) -> None:
    music = _music(
        mock,
        playlist=AsyncMock(return_value=ROAD),
        song=AsyncMock(return_value=SONG),
        find_songs=AsyncMock(),
        add=AsyncMock(return_value=False),
    )

    output = asyncio.run(
        AddToPlaylist().run(
            _context(),
            AddToPlaylistInput(
                playlist="Road trip",
                song="https://music.youtube.com/watch?v=fJ9rUzIMcZQ",
            ),
        )
    )

    music.song.assert_awaited_once_with("fJ9rUzIMcZQ")
    music.find_songs.assert_not_awaited()
    # It was in the playlist already.
    assert (output.added, output.label) == (False, "Queen – Bohemian Rhapsody")


@patch("spanreed.apis.youtube_music_blocks.YouTubeMusic", autospec=True)
def test_add_to_playlist_fails_before_it_searches_for_a_playlist_that_is_not_there(
    mock: MagicMock,
) -> None:
    music = _music(
        mock,
        playlist=AsyncMock(side_effect=YouTubeMusicError("You have no playlist")),
        find_songs=AsyncMock(),
    )

    with pytest.raises(YouTubeMusicError, match="no playlist"):
        asyncio.run(
            AddToPlaylist().run(
                _context(), AddToPlaylistInput(playlist="Party", song="Queen")
            )
        )

    music.find_songs.assert_not_awaited()


@patch("spanreed.apis.youtube_music_blocks.YouTubeMusic", autospec=True)
def test_add_to_playlist_fails_when_no_song_is_found_or_named(mock: MagicMock) -> None:
    music = _music(
        mock,
        playlist=AsyncMock(return_value=ROAD),
        find_songs=AsyncMock(return_value=[]),
        add=AsyncMock(),
    )

    with pytest.raises(YouTubeMusicError, match="found no song for “zzzz”"):
        asyncio.run(
            AddToPlaylist().run(
                _context(), AddToPlaylistInput(playlist="Road trip", song="zzzz")
            )
        )
    with pytest.raises(ValueError, match="Which song"):
        asyncio.run(
            AddToPlaylist().run(
                _context(), AddToPlaylistInput(playlist="Road trip", song="  ")
            )
        )

    music.add.assert_not_awaited()


@patch("spanreed.apis.youtube_music_blocks.YouTubeMusic", autospec=True)
def test_find_song_gives_the_best_song_and_all_that_was_found(mock: MagicMock) -> None:
    _music(mock, find_songs=AsyncMock(return_value=[SONG, LIVE]))

    output = asyncio.run(FindSong().run(_context(), FindSongInput(song="Queen")))

    assert (output.found, output.label, output.video_id) == (
        True,
        "Queen – Bohemian Rhapsody",
        "fJ9rUzIMcZQ",
    )
    assert output.songs == [SONG, LIVE]


@patch("spanreed.apis.youtube_music_blocks.YouTubeMusic", autospec=True)
def test_find_song_that_finds_nothing_says_so_and_does_not_fail(
    mock: MagicMock,
) -> None:
    _music(mock, find_songs=AsyncMock(return_value=[]))

    output = asyncio.run(FindSong().run(_context(), FindSongInput(song="zzzz")))

    assert (output.found, output.title, output.songs) == (False, "", [])


@patch("spanreed.apis.youtube_music_blocks.YouTubeMusic", autospec=True)
def test_list_playlists_names_them(mock: MagicMock) -> None:
    _music(mock, playlists=AsyncMock(return_value=[ROAD, Playlist("PLgym", "Gym")]))

    output = asyncio.run(ListPlaylists().run(_context(), NoInput()))

    assert (output.playlists, output.count) == (["Road trip", "Gym"], 2)
