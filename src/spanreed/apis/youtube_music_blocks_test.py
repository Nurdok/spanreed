import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from spanreed.apis.claude import Answer, ClaudePlugin
from spanreed.apis.whatsapp import ChatMessage, UserConfig, WhatsAppPlugin
from spanreed.apis.youtube_music import (
    NoSuchSong,
    Playlist,
    Song,
    YouTubeMusicError,
    YouTubeMusicPlugin,
)
from spanreed.apis.youtube_music_blocks import (
    AddToPlaylist,
    AddToPlaylistInput,
    AddToPlaylistOutput,
    FindSong,
    FindSongInput,
    ListPlaylists,
    youtube_music_blocks,
)
from spanreed.plugin import Plugin
from spanreed.plugins.workflows import WorkflowsPlugin
from spanreed.test_utils import (
    async_return_true,
    mock_user_find_by_id,
    patch_user_interaction,
)
from spanreed.workflows.blocks import BlockRegistry, NoInput, RunInfo, StepContext
from spanreed.workflows.engine import WorkflowEngine
from spanreed.workflows.recipes import all_recipes
from spanreed.workflows.testing import fake_plugin, fake_storage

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
def test_find_song_for_a_link_to_a_video_that_is_gone_finds_nothing(
    mock: MagicMock,
) -> None:
    _music(mock, song=AsyncMock(side_effect=NoSuchSong("YouTube has no video")))

    output = asyncio.run(
        FindSong().run(
            _context(),
            FindSongInput(song="https://music.youtube.com/watch?v=fJ9rUzIMcZQ"),
        )
    )

    assert (output.found, output.songs) == (False, [])


@patch("spanreed.apis.youtube_music_blocks.YouTubeMusic", autospec=True)
def test_list_playlists_names_them(mock: MagicMock) -> None:
    _music(mock, playlists=AsyncMock(return_value=[ROAD, Playlist("PLgym", "Gym")]))

    output = asyncio.run(ListPlaylists().run(_context(), NoInput()))

    assert (output.playlists, output.count) == (["Road trip", "Gym"], 2)


# -- the recipe ------------------------------------------------------------------

LINK = "https://music.youtube.com/watch?v=fJ9rUzIMcZQ&si=_aBcDeFgHiJkLmNo&drli=1"


def _add_song(
    mock_bot: AsyncMock, read: dict[str, str], added: bool = True
) -> tuple[MagicMock, dict[str, AsyncMock], dict[str, Any]]:
    """Run "Add song to playlist" for a sentence that Claude reads like this.

    Return Claude's mock, YouTube Music's, and the trace of the run.
    """
    Plugin.reset_registry()
    registry = BlockRegistry.from_plugins(
        [WorkflowsPlugin(), ClaudePlugin(), YouTubeMusicPlugin()]
    )
    mock_bot.request_user_input.return_value = f"add {LINK} to playlist Road trip"
    claude = MagicMock()
    claude.ask = AsyncMock(return_value=Answer(data=read, model="claude-opus-5-5"))
    music = {
        "playlist": AsyncMock(return_value=ROAD),
        "song": AsyncMock(return_value=SONG),
        "find_songs": AsyncMock(return_value=[SONG]),
        "add": AsyncMock(return_value=added),
    }

    async def scenario() -> dict[str, Any]:
        engine = WorkflowEngine(registry)
        user = mock_user_find_by_id(4)
        workflow = await engine.install(user, all_recipes()["youtube-music-add-song"])
        await engine.run_by_hand(workflow.id, user)
        (run,) = await engine.store.recent_runs(workflow.id, 10)
        await engine.stop()
        return run

    with fake_storage(), patch.multiple(
        "spanreed.apis.youtube_music_blocks.YouTubeMusic", **music
    ), patch(
        "spanreed.apis.claude_blocks.ClaudeApi.for_user", AsyncMock(return_value=claude)
    ), patch.object(
        Plugin, "is_registered", async_return_true
    ), patch(
        "spanreed.workflows.blocks.UserInteractionApi", new=mock_bot
    ):
        return claude, music, asyncio.run(scenario())


@patch_user_interaction("spanreed.workflows.engine")
def test_the_recipe_adds_the_song_of_a_link_in_a_sentence(mock_bot: AsyncMock) -> None:
    claude, music, run = _add_song(mock_bot, {"song": LINK, "playlist": "Road trip"})

    assert run["status"] == "finished"
    # Claude gets the sentence as it was written.
    assert claude.ask.await_args_list[0].args[0] == f"add {LINK} to playlist Road trip"
    # The song of the link is taken, whatever else the link carries, and
    # nothing is searched for.
    music["playlist"].assert_awaited_once_with("Road trip")
    music["song"].assert_awaited_once_with("fJ9rUzIMcZQ")
    music["find_songs"].assert_not_awaited()
    music["add"].assert_awaited_once_with(ROAD, SONG)
    mock_bot.send_message.assert_any_await(
        "Added to Road trip: Queen – Bohemian Rhapsody\n"
        "https://music.youtube.com/watch?v=fJ9rUzIMcZQ",
        parse_html=False,
        parse_markdown=False,
    )


@patch_user_interaction("spanreed.workflows.engine")
def test_the_recipe_says_when_the_song_was_in_the_playlist(mock_bot: AsyncMock) -> None:
    _, _, run = _add_song(
        mock_bot, {"song": "Queen Bohemian Rhapsody", "playlist": "Road trip"}, False
    )

    assert run["status"] == "finished"
    said = [call.args[0] for call in mock_bot.send_message.await_args_list]
    assert said[-1].startswith("It was already in Road trip: Queen – Bohemian Rhapsody")


@patch_user_interaction("spanreed.workflows.engine")
def test_the_recipe_adds_nothing_when_the_sentence_names_no_playlist(
    mock_bot: AsyncMock,
) -> None:
    _, music, run = _add_song(mock_bot, {"song": LINK, "playlist": ""})

    assert run["status"] == "stopped"
    music["add"].assert_not_awaited()
    mock_bot.send_message.assert_any_await(
        "That does not say which playlist. Nothing was added.",
        parse_html=False,
        parse_markdown=False,
    )


# -- the recipe that listens to a group --------------------------------------------

T = 1797098400  # 2026-12-12 18:00 UTC
MUSIC = "120363000000000007@g.us"


def _said_in_music(message_id: str, sender: str, text: str, at: int) -> ChatMessage:
    return ChatMessage(
        id=message_id,
        chat_id=MUSIC,
        chat="Music",
        is_group=True,
        sender=sender,
        from_me=False,
        timestamp=at,
        text=text,
    )


def _suggestions(
    mock_bot: AsyncMock,
    read: list[dict[str, str]],
    found: dict[str, Song | None],
    added: bool = True,
) -> tuple[MagicMock, dict[str, AsyncMock], dict[str, Any]]:
    """Run "WhatsApp → playlist" by hand for the group Music.

    Claude reads these suggestions, and YouTube finds these songs for
    them. Return Claude's mock, YouTube Music's, and the trace of the run.
    """
    Plugin.reset_registry()
    registry = BlockRegistry.from_plugins(
        [WorkflowsPlugin(), WhatsAppPlugin(), ClaudePlugin(), YouTubeMusicPlugin()]
    )
    claude = MagicMock()
    claude.ask = AsyncMock(
        return_value=Answer(data={"songs": read}, model="claude-opus-5-5")
    )
    react = AsyncMock(
        return_value=_said_in_music("m1", "Dana Levi", f"listen to this {LINK}", T)
    )

    async def song(video_id: str) -> Song:
        return SONG

    async def find_songs(query: str) -> list[Song]:
        return [s for s in [found.get(query)] if s is not None]

    music = {
        "playlist": AsyncMock(
            return_value=Playlist("PLshared", "WhatsApp suggestions")
        ),
        "song": AsyncMock(side_effect=song),
        "find_songs": AsyncMock(side_effect=find_songs),
        "add": AsyncMock(return_value=added),
        "react": react,
    }
    messages = [
        _said_in_music("m1", "Dana Levi", f"listen to this {LINK}", T),
        _said_in_music("m2", "Noam", "and Zzzz by Nobody", T + 60),
    ]

    async def scenario() -> dict[str, Any]:
        engine = WorkflowEngine(registry)
        user = mock_user_find_by_id(4)
        recipe = all_recipes()["whatsapp-song-suggestions"]
        workflow = await engine.install(user, recipe)
        await engine.run_by_hand(workflow.id, user)
        runs = await engine.store.recent_runs(workflow.id, 10)
        await engine.stop()
        (run,) = [run for run in runs if run["manual"]]
        return run

    with fake_storage(), patch.multiple(
        "spanreed.apis.whatsapp_blocks.WhatsApp",
        sync=AsyncMock(return_value=2),
        messages=AsyncMock(return_value=messages),
        forget_ignored=AsyncMock(),
        known_chats=AsyncMock(return_value=[]),
        react=react,
    ), patch("spanreed.apis.whatsapp_blocks.start_asking", new=MagicMock()), patch(
        "spanreed.apis.whatsapp_blocks.WhatsAppPlugin.get_config",
        new=AsyncMock(return_value=UserConfig(chats=["Music"])),
    ), patch(
        "spanreed.apis.whatsapp_blocks.time.time", return_value=float(T + 600)
    ), patch.multiple(
        "spanreed.apis.youtube_music_blocks.YouTubeMusic",
        **{name: mock for name, mock in music.items() if name != "react"},
    ), patch(
        "spanreed.apis.claude_blocks.ClaudeApi.for_user", AsyncMock(return_value=claude)
    ), patch.object(
        Plugin, "is_registered", async_return_true
    ), patch(
        "spanreed.workflows.blocks.UserInteractionApi", new=mock_bot
    ), patch(
        # The trigger waits for its interval instead of polling too.
        "spanreed.workflows.store.StoredTriggerState.get",
        new=AsyncMock(return_value=None),
    ):
        return claude, music, asyncio.run(scenario())


@patch_user_interaction("spanreed.workflows.engine")
def test_the_group_recipe_adds_what_is_suggested_and_says_what_it_did_not_find(
    mock_bot: AsyncMock,
) -> None:
    claude, music, run = _suggestions(
        mock_bot,
        [
            {"song": LINK, "by": "Dana Levi", "message": "m1"},
            {"song": "Nobody Zzzz", "by": "Noam", "message": "m2"},
        ],
        found={},
    )

    assert run["status"] == "finished"
    # Claude gets the new messages of the group.
    prompt = claude.ask.await_args_list[0].args[0]
    assert "The group is “Music”." in prompt
    assert f"m1 | [2026-12-12 18:00] Dana Levi: listen to this {LINK}" in prompt
    # The song of the link is added, by its own link, to the playlist.
    music["playlist"].assert_awaited_once_with("WhatsApp suggestions")
    music["add"].assert_awaited_once()
    assert music["add"].await_args_list[0].args[1] == SONG
    said = [call.args[0] for call in mock_bot.send_message.await_args_list]
    assert said == [
        "Added to WhatsApp suggestions: Queen – Bohemian Rhapsody, from Dana Levi "
        "in Music\nhttps://music.youtube.com/watch?v=fJ9rUzIMcZQ",
        # A song that is not found does not stop the others.
        "Noam suggested “Nobody Zzzz” in Music, but YouTube found no song for it.",
    ]
    # Only the message whose song was added gets the reaction.
    assert [call.args[1:] for call in music["react"].await_args_list] == [("m1", "✅")]


@patch_user_interaction("spanreed.workflows.engine")
def test_the_group_recipe_adds_a_song_that_is_named(mock_bot: AsyncMock) -> None:
    _, music, run = _suggestions(
        mock_bot,
        [{"song": "Queen Bohemian Rhapsody", "by": "Noam", "message": "m2"}],
        found={"Queen Bohemian Rhapsody": SONG},
    )

    assert run["status"] == "finished"
    music["find_songs"].assert_awaited_once_with("Queen Bohemian Rhapsody")
    music["add"].assert_awaited_once()
    (said,) = [call.args[0] for call in mock_bot.send_message.await_args_list]
    assert said.startswith("Added to WhatsApp suggestions: Queen – Bohemian Rhapsody")


@patch_user_interaction("spanreed.workflows.engine")
def test_the_group_recipe_is_quiet_about_a_song_that_was_in_the_playlist(
    mock_bot: AsyncMock,
) -> None:
    _, music, run = _suggestions(
        mock_bot,
        [{"song": LINK, "by": "Dana Levi", "message": "m1"}],
        found={},
        added=False,
    )

    assert run["status"] == "finished"
    music["add"].assert_awaited_once()
    music["react"].assert_not_awaited()
    # A run by hand that said nothing ends by saying that it finished.
    said = [call.args[0] for call in mock_bot.send_message.await_args_list]
    assert said == ["WhatsApp → playlist: finished."]
