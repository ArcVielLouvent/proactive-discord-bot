import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import discord
import pytest

from bot.cogs.agent import detect_direct_music_shortcut
from bot.cogs.music import (
    MusicCog,
    build_direct_url_candidates,
    classify_track_exception,
    clean_fallback_title,
    count_human_members,
    extract_artist_and_track_from_title,
    extract_exception_details,
    score_fallback_candidate,
)


def _make_member(member_id: int, *, is_bot: bool = False):
    return SimpleNamespace(id=member_id, bot=is_bot)


def test_classify_track_exception_cause_and_cjk_fallback_scoring() -> None:
    short, combined = extract_exception_details(
        {
            "message": "Something broke when playing the track.",
            "cause": "dev.lavalink.youtube.cipher.ScriptExtractionException: Must find sig function",
        }
    )
    assert "ScriptExtractionException" in short
    assert classify_track_exception(combined) == "cipher_error"

    assert (
        classify_track_exception(
            "(yts.version: 2.0.0-rc.1) All clients failed. Client [ANDROID_VR] failed: "
            "The uploader has not made this video available in your country"
        )
        == "geo_blocked"
    )
    assert classify_track_exception("Sign in to confirm you're not a bot") == "bot_check"
    assert classify_track_exception("This video is age-restricted") == "age_or_private"
    assert clean_fallback_title("back number - 花束 (full)") == "back number - 花束"

    # Must NOT pollute artist with 'BackNumberVEVO' when title already has 'back number - 花束'
    artist, song = extract_artist_and_track_from_title("back number - 花束 (full)", "BackNumberVEVO")
    assert artist == "back number"
    assert song == "花束"

    # Fan lyrics upload on YouTube or SoundCloud must score high despite different channel name
    fan_mirror = SimpleNamespace(
        title="back number - 花束 (歌詞付き)",
        author="JPOP Lyrics Channel",
        length=286_000,
    )
    sc_preview = SimpleNamespace(
        title="back number - 花束",
        author="back number",
        length=30_000,
    )
    score_fan = score_fallback_candidate(
        fan_mirror,
        artist=artist,
        track=song,
        orig_title="back number - 花束 (full)",
        orig_length_ms=288_000,
        prefer_different_author="backnumbervevo",
    )
    score_prev = score_fallback_candidate(
        sc_preview,
        artist=artist,
        track=song,
        orig_title="back number - 花束 (full)",
        orig_length_ms=288_000,
    )
    assert score_fan >= 0.85
    assert score_prev < score_fan


@pytest.mark.asyncio
async def test_geo_blocked_vevo_track_falls_back_to_non_vevo_youtube_mirror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = SimpleNamespace(user=_make_member(999, is_bot=True), guilds=[])
    cog = MusicCog(bot, state_path=tmp_path / "music_state.json")  # type: ignore[arg-type]

    vc_channel = SimpleNamespace(members=[_make_member(999, is_bot=True), _make_member(1, is_bot=False)])
    guild = SimpleNamespace(id=55)
    player = SimpleNamespace(guild=guild, channel=vc_channel, play=AsyncMock())

    blocked_vevo = SimpleNamespace(
        identifier="vevoBlocked1",
        title="back number - 花束 (full)",
        author="BackNumberVEVO",
        uri="https://www.youtube.com/watch?v=vevoBlocked1",
        source="youtube",
        length=288_000,
    )
    fan_upload = SimpleNamespace(
        identifier="fanMirror99",
        title="back number - 花束 歌詞",
        author="Neko Music",
        uri="https://www.youtube.com/watch?v=fanMirror99",
        source="youtube",
        length=287_000,
    )

    async def _fake_search(queries, *, exclude_ids, min_length_ms=0, exclude_author_lower="", max_pool=16):
        if any(q.startswith("scsearch:") for q in queries):
            return []
        assert exclude_author_lower == "backnumbervevo"
        assert all("vevo" not in q.lower() for q in queries)
        return [fan_upload]

    monkeypatch.setattr(cog, "_search_fallback_candidates", _fake_search)

    chosen, label = await cog._try_track_fallback(player, blocked_vevo, err_kind="geo_blocked")  # type: ignore[arg-type]
    assert chosen is fan_upload
    assert label == "YouTube alternatif"
    player.play.assert_awaited_once_with(fan_upload, replace=True)


def test_direct_music_shortcut_and_youtube_mix_fallback() -> None:
    yt_mix = "https://youtube.com/playlist?list=RDYIz1dR15HYQ&playnext=1&si=eQcy8OVsuvNgwcVk"
    assert detect_direct_music_shortcut(f"mainkan {yt_mix}") == ("play_url", yt_mix)
    assert detect_direct_music_shortcut(yt_mix) == ("play_url", yt_mix)
    assert detect_direct_music_shortcut(f"rangkum isi video ini {yt_mix}") is None

    assert detect_direct_music_shortcut("berhenti", in_voice=False) is None
    assert detect_direct_music_shortcut("berhenti dong", in_voice=True) == ("control", "stop")
    assert detect_direct_music_shortcut("skip", in_voice=True) == ("control", "skip")
    assert detect_direct_music_shortcut("pause", in_voice=True) == ("control", "pause")

    assert detect_direct_music_shortcut("mainkan servant of evil", user_in_voice=False) is None
    assert detect_direct_music_shortcut("mainkan servant of evil", user_in_voice=True) == (
        "play_query",
        "servant of evil",
    )
    assert detect_direct_music_shortcut("putar lagu dokuzu, berikan opsi biar aku mau pilih", user_in_voice=True) == (
        "play_query_pick",
        "dokuzu, berikan opsi biar aku mau pilih",
    )
    assert detect_direct_music_shortcut("mainkan peran sebagai guru jepang", user_in_voice=True) is None

    cands = build_direct_url_candidates(yt_mix)
    assert cands[0] == yt_mix
    assert "https://www.youtube.com/watch?v=YIz1dR15HYQ&list=RDYIz1dR15HYQ" in cands
    assert "https://www.youtube.com/watch?v=YIz1dR15HYQ" in cands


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
