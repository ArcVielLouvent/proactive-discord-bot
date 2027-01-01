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
    build_fallback_query,
    classify_track_exception,
    clean_fallback_title,
    count_human_members,
    extract_exception_text,
    score_fallback_candidate,
)


def _make_member(member_id: int, *, is_bot: bool = False):
    return SimpleNamespace(id=member_id, bot=is_bot)


def test_classify_track_exception_cause_extraction_and_japanese_fallback_query() -> None:
    full_txt, display = extract_exception_text(
        {
            "message": "Something broke when playing the track.",
            "cause": "dev.lavalink.youtube.cipher.ScriptExtractionException: Must find sig function",
        }
    )
    assert classify_track_exception(full_txt) == "cipher_error"
    assert "ScriptExtractionException" in display

    assert (
        classify_track_exception(
            "(yts.version: 2.0.0-rc.1) All clients failed. Client [ANDROID_VR] failed: "
            "The uploader has not made this video available in your country"
        )
        == "geo_blocked"
    )
    assert classify_track_exception("Sign in to confirm you're not a bot") == "bot_check"
    assert classify_track_exception("This video is age-restricted") == "age_or_private"

    # VEVO suffix must be stripped and never appended back when artist is already in title
    assert clean_fallback_title("back number - 花束 (full)") == "back number - 花束"
    clean_t, clean_q = build_fallback_query("back number - 花束 (full)", "BackNumberVEVO")
    assert clean_t == "back number - 花束"
    assert clean_q == "back number 花束"
    assert "vevo" not in clean_q.lower()

    # Unicode/Japanese scorer matches Japanese lyrics upload & penalizes blocked VEVO channel
    s_mirror = score_fallback_candidate(
        cand_title="【歌詞】花束 / back number (full audio)",
        cand_author="J-Pop Lyrics",
        cand_length_ms=286_000,
        target_title="back number - 花束",
        target_author="BackNumberVEVO",
        target_length_ms=288_000,
        blocked_author_raw="BackNumberVEVO",
        avoid_official_label=True,
    )
    s_vevo = score_fallback_candidate(
        cand_title="back number - 花束 (short ver.)",
        cand_author="BackNumberVEVO",
        cand_length_ms=140_000,
        target_title="back number - 花束",
        target_author="BackNumberVEVO",
        target_length_ms=288_000,
        blocked_author_raw="BackNumberVEVO",
        avoid_official_label=True,
    )
    assert s_mirror >= 0.70
    assert s_mirror > s_vevo


@pytest.mark.asyncio
async def test_geoblocked_japanese_vevo_track_falls_back_to_non_vevo_mirror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = SimpleNamespace(user=_make_member(999, is_bot=True), guilds=[])
    cog = MusicCog(bot, state_path=tmp_path / "music_state.json")  # type: ignore[arg-type]

    vc_channel = SimpleNamespace(members=[_make_member(999, is_bot=True), _make_member(1, is_bot=False)])
    guild = SimpleNamespace(id=55)
    player = SimpleNamespace(guild=guild, channel=vc_channel, play=AsyncMock())

    blocked = SimpleNamespace(
        identifier="vevo_blocked_1",
        title="back number - 花束 (full)",
        author="BackNumberVEVO",
        uri="https://www.youtube.com/watch?v=vevo_blocked_1",
        source="youtube",
        length=288_000,
    )
    mirror = SimpleNamespace(
        identifier="yt_mirror_99",
        title="花束 / back number 歌詞付き",
        author="Music Archive",
        uri="https://www.youtube.com/watch?v=yt_mirror_99",
        source="youtube",
        length=287_000,
    )

    async def _fake_search(queries, *, exclude_ids, min_length_ms=0):
        assert all("vevo" not in q.lower() for q in queries)
        if any(q.startswith("scsearch:") for q in queries):
            return []  # Simulate SoundCloud having only 30s Go+ previews filtered out
        return [mirror]

    monkeypatch.setattr(cog, "_search_fallback_candidates", _fake_search)

    chosen, label = await cog._try_track_fallback(player, blocked, err_kind="geo_blocked")  # type: ignore[arg-type]
    assert chosen is mirror
    assert label == "YouTube alternatif"
    player.play.assert_awaited_once_with(mirror, replace=True)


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
