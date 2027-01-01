import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import discord
import pytest
import wavelink

from bot.cogs.agent import detect_direct_music_shortcut
from bot.cogs.music import MusicCog, build_direct_url_candidates, count_human_members


def _make_member(member_id: int, *, is_bot: bool = False):
    return SimpleNamespace(id=member_id, bot=is_bot)


def test_direct_music_shortcut_and_youtube_mix_fallback() -> None:
    yt_mix = "https://youtube.com/playlist?list=RDYIz1dR15HYQ&playnext=1&si=eQcy8OVsuvNgwcVk"
    assert detect_direct_music_shortcut(f"mainkan {yt_mix}") == ("play_url", yt_mix)
    assert detect_direct_music_shortcut(yt_mix) == ("play_url", yt_mix)
    # Must NOT hijack non-playback URL requests
    assert detect_direct_music_shortcut(f"rangkum isi video ini {yt_mix}") is None

    # Control shortcuts only active when connected to voice
    assert detect_direct_music_shortcut("berhenti", in_voice=False) is None
    assert detect_direct_music_shortcut("berhenti dong", in_voice=True) == ("control", "stop")
    assert detect_direct_music_shortcut("skip", in_voice=True) == ("control", "skip")
    assert detect_direct_music_shortcut("pause", in_voice=True) == ("control", "pause")

    # Direct title play shortcuts when user is already inside VC
    assert detect_direct_music_shortcut("mainkan servant of evil", user_in_voice=True) == (
        "play_query",
        "servant of evil",
    )
    assert detect_direct_music_shortcut(
        "mainkan servant of evil di youtube, berikan opsi feat len dan rin, aku mau pilih",
        user_in_voice=True,
    ) == ("play_query_choice", "servant of evil feat len dan rin")
    assert detect_direct_music_shortcut("mainkan peran sebagai guru", user_in_voice=True) is None
    assert detect_direct_music_shortcut("mainkan servant of evil", user_in_voice=False) is None

    # YouTube Mix URL expands to watch?v=...&list=RD... + single video fallback
    cands = build_direct_url_candidates(yt_mix)
    assert cands[0] == yt_mix
    assert "https://www.youtube.com/watch?v=YIz1dR15HYQ&list=RDYIz1dR15HYQ" in cands
    assert "https://www.youtube.com/watch?v=YIz1dR15HYQ" in cands


@pytest.mark.asyncio
async def test_ensure_player_retries_after_lavalink_session_reset_on_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = SimpleNamespace(user=_make_member(999, is_bot=True), guilds=[])
    cog = MusicCog(bot, state_path=tmp_path / "music_state.json")  # type: ignore[arg-type]

    reconnected = AsyncMock(return_value=True)
    monkeypatch.setattr(cog, "_reconnect_lavalink_node", reconnected)

    fake_player = SimpleNamespace(autoplay=None)
    connect_mock = AsyncMock(
        side_effect=[
            wavelink.exceptions.ChannelTimeoutException("timeout 15s"),
            fake_player,
        ]
    )
    voice_ch = SimpleNamespace(name="General", connect=connect_mock)
    guild = SimpleNamespace(id=1, me=None, voice_client=None)

    result = await cog._ensure_player(guild, voice_ch)  # type: ignore[arg-type]
    assert result is fake_player
    assert connect_mock.await_count == 2
    reconnected.assert_awaited_once()


def test_count_human_members_excludes_bots() -> None:
    ch = SimpleNamespace(members=[_make_member(1, is_bot=True), _make_member(2), _make_member(3)])
    assert count_human_members(ch) == 2
    assert count_human_members(SimpleNamespace(members=[_make_member(1, is_bot=True)])) == 0
    assert count_human_members(None) == 0


@pytest.mark.asyncio
async def test_auto_leave_when_last_human_leaves_and_cancels_on_rejoin(tmp_path: Path) -> None:
    bot = SimpleNamespace(user=_make_member(999, is_bot=True), guilds=[])
    cog = MusicCog(
        bot,  # type: ignore[arg-type]
        alone_timeout_seconds=0.05,
        idle_timeout_seconds=1.0,
        state_path=tmp_path / "music_state.json",
    )

    vc = SimpleNamespace(
        channel=None,
        disconnect=AsyncMock(),
        stop=AsyncMock(),
        queue=SimpleNamespace(clear=lambda: None),
    )
    guild = SimpleNamespace(id=10, voice_client=vc)
    channel = SimpleNamespace(members=[_make_member(999, is_bot=True)])
    vc.channel = channel

    human = SimpleNamespace(id=1, bot=False, guild=guild)
    before = SimpleNamespace(channel=channel)
    after = SimpleNamespace(channel=None)

    await cog.on_voice_state_update(human, before, after)  # type: ignore[arg-type]
    await asyncio.sleep(0.12)
    vc.disconnect.assert_awaited_once_with(force=True)

    vc2 = SimpleNamespace(
        channel=channel,
        disconnect=AsyncMock(),
        stop=AsyncMock(),
        queue=SimpleNamespace(clear=lambda: None),
    )
    guild2 = SimpleNamespace(id=11, voice_client=vc2)
    human2 = SimpleNamespace(id=2, bot=False, guild=guild2)

    await cog.on_voice_state_update(human2, SimpleNamespace(channel=channel), SimpleNamespace(channel=None))  # type: ignore[arg-type]
    await asyncio.sleep(0.01)
    channel_with_human = SimpleNamespace(members=[_make_member(999, is_bot=True), _make_member(2)])
    vc2.channel = channel_with_human
    await cog.on_voice_state_update(human2, SimpleNamespace(channel=None), SimpleNamespace(channel=channel_with_human))  # type: ignore[arg-type]
    await asyncio.sleep(0.08)
    vc2.disconnect.assert_not_called()


@pytest.mark.asyncio
async def test_playback_state_saved_on_shutdown_and_resumed_at_exact_position(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_file = tmp_path / "music_state.json"

    class _FakeVC(discord.VoiceChannel):
        def __init__(self, cid: int, name: str, members: list) -> None:
            self.id = cid
            self.name = name
            self._members = members

        @property
        def members(self):
            return self._members

    vc_channel = _FakeVC(501, "General", [_make_member(999, is_bot=True), _make_member(1, is_bot=False)])
    text_channel = SimpleNamespace(id=601, send=AsyncMock())

    current_track = SimpleNamespace(
        uri="https://www.youtube.com/watch?v=abc123",
        title="Servant of Evil",
        author="Kagamine Len",
        identifier="abc123",
        source="youtube",
        length=280_000,
    )
    next_track = SimpleNamespace(
        uri="https://www.youtube.com/watch?v=xyz789",
        title="Daughter of Evil",
        author="Kagamine Rin",
        identifier="xyz789",
        source="youtube",
        length=260_000,
    )

    active_player = SimpleNamespace(
        channel=vc_channel,
        current=current_track,
        position=142_500,
        paused=False,
        volume=90,
        queue=[next_track],
    )
    guild = SimpleNamespace(
        id=77,
        voice_client=active_player,
        get_channel=lambda cid: {501: vc_channel, 601: text_channel}.get(cid),
    )

    bot1 = SimpleNamespace(user=_make_member(999, is_bot=True), guilds=[guild])
    cog1 = MusicCog(bot1, state_path=state_file)  # type: ignore[arg-type]
    cog1._text_channels[77] = text_channel

    cog1.prepare_shutdown_snapshot()
    assert state_file.is_file()

    resumed_player = SimpleNamespace(
        connected=True,
        play=AsyncMock(),
        queue=SimpleNamespace(put_wait=AsyncMock()),
    )
    guild_after_boot = SimpleNamespace(
        id=77,
        voice_client=None,
        get_channel=lambda cid: {501: vc_channel, 601: text_channel}.get(cid),
    )
    bot2 = SimpleNamespace(
        user=_make_member(999, is_bot=True),
        guilds=[guild_after_boot],
        get_guild=lambda gid: guild_after_boot if gid == 77 else None,
        wait_until_ready=AsyncMock(),
    )
    cog2 = MusicCog(bot2, state_path=state_file)  # type: ignore[arg-type]
    monkeypatch.setattr(cog2, "is_lavalink_connected", lambda: True)
    monkeypatch.setattr(cog2, "_ensure_player", AsyncMock(return_value=resumed_player))
    monkeypatch.setattr(
        cog2,
        "_resolve_saved_track",
        AsyncMock(side_effect=[current_track, next_track]),
    )

    await cog2._restore_saved_players()
    await asyncio.sleep(0.05)

    resumed_player.play.assert_awaited_once_with(
        current_track,
        replace=True,
        start=142_500,
        volume=90,
        paused=False,
    )
    resumed_player.queue.put_wait.assert_awaited_once_with(next_track)
    text_channel.send.assert_awaited_once()
    assert "2:22" in text_channel.send.call_args.args[0]
