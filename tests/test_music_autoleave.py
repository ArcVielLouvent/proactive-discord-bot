import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

from bot.cogs import music as music_mod
from bot.cogs.music import MusicCog, count_human_members


def _make_member(member_id: int, *, is_bot: bool = False):
    return SimpleNamespace(id=member_id, bot=is_bot)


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

    # Now test cancel when human rejoins before timeout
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
async def test_music_state_persists_before_shutdown_and_resumes_from_position(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_file = tmp_path / "music_state.json"

    track1 = SimpleNamespace(
        title="Servant of Evil",
        author="mothy",
        uri="https://youtu.be/example1",
        length=280_000,
        is_stream=False,
        raw_data={"encoded": "ENC_1", "info": {"title": "Servant of Evil"}},
    )
    track2 = SimpleNamespace(
        title="Daughter of Evil",
        author="mothy",
        uri="https://youtu.be/example2",
        length=260_000,
        is_stream=False,
        raw_data={"encoded": "ENC_2", "info": {"title": "Daughter of Evil"}},
    )

    vc_channel = SimpleNamespace(
        id=501,
        name="General",
        members=[_make_member(999, is_bot=True), _make_member(42, is_bot=False)],
        connect=AsyncMock(),
    )
    text_channel = SimpleNamespace(id=601, send=AsyncMock())

    active_player = SimpleNamespace(
        channel=vc_channel,
        current=track1,
        position=94_500,
        paused=False,
        queue=[track2],
    )
    guild = SimpleNamespace(
        id=100,
        voice_client=active_player,
        get_channel=lambda cid: {501: vc_channel, 601: text_channel}.get(cid),
    )

    bot1 = SimpleNamespace(user=_make_member(999, is_bot=True), guilds=[guild])
    cog1 = MusicCog(bot1, state_path=state_file)  # type: ignore[arg-type]
    cog1._text_channels[100] = text_channel

    # Simulate graceful shutdown (docker compose up -d --build bot)
    cog1.prepare_shutdown()
    assert state_file.is_file()

    # Disconnect events fired during shutdown MUST NOT erase the saved snapshot
    await cog1.on_voice_state_update(
        SimpleNamespace(id=999, bot=True, guild=guild),  # type: ignore[arg-type]
        SimpleNamespace(channel=vc_channel),  # type: ignore[arg-type]
        SimpleNamespace(channel=None),  # type: ignore[arg-type]
    )
    assert state_file.is_file()

    # Now simulate fresh bot instance starting up after rebuild
    restored_queue: list[object] = []

    async def _put_wait(item):
        restored_queue.append(item)

    new_player = SimpleNamespace(
        channel=vc_channel,
        play=AsyncMock(),
        queue=SimpleNamespace(put_wait=_put_wait),
    )

    async def _fake_deserialize(entry):
        return track1 if entry.get("title") == "Servant of Evil" else track2

    monkeypatch.setattr(music_mod, "deserialize_track", _fake_deserialize)

    guild_after = SimpleNamespace(
        id=100,
        voice_client=None,
        get_channel=lambda cid: {501: vc_channel, 601: text_channel}.get(cid),
    )
    bot2 = SimpleNamespace(
        user=_make_member(999, is_bot=True),
        guilds=[guild_after],
        get_guild=lambda gid: guild_after if gid == 100 else None,
        wait_until_ready=AsyncMock(),
    )
    cog2 = MusicCog(bot2, state_path=state_file)  # type: ignore[arg-type]
    cog2._ensure_player = AsyncMock(return_value=new_player)  # type: ignore[method-assign]

    restored = await cog2.restore_saved_sessions()
    assert restored == 1
    new_player.play.assert_awaited_once_with(track1, start=94_500, paused=False)
    assert restored_queue == [track2]
    text_channel.send.assert_awaited_once()
    sent_text = text_channel.send.call_args.args[0]
    assert "Servant of Evil" in sent_text
    assert "1:34" in sent_text
