import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

from bot.cogs.music import MusicCog, count_human_members, is_youtube_track


def test_count_human_members_ignores_bots() -> None:
    ch = SimpleNamespace(
        members=[
            SimpleNamespace(bot=True),
            SimpleNamespace(bot=False),
            SimpleNamespace(bot=False),
        ]
    )
    assert count_human_members(ch) == 2
    assert count_human_members(SimpleNamespace(members=[SimpleNamespace(bot=True)])) == 0
    assert count_human_members(None) == 0


def test_is_youtube_track_detection() -> None:
    assert is_youtube_track(SimpleNamespace(source="youtube", uri="https://www.youtube.com/watch?v=abc"))
    assert is_youtube_track(SimpleNamespace(source="http", uri="https://youtu.be/abc"))
    assert not is_youtube_track(SimpleNamespace(source="soundcloud", uri="https://soundcloud.com/a/b"))


@pytest.mark.asyncio
async def test_auto_leave_when_last_human_leaves_voice() -> None:
    bot = SimpleNamespace(user=SimpleNamespace(id=999))
    cog = MusicCog(bot)  # type: ignore[arg-type]

    vc_channel = SimpleNamespace(id=10, members=[SimpleNamespace(id=999, bot=True)])
    vc = SimpleNamespace(channel=vc_channel, disconnect=AsyncMock())
    guild = SimpleNamespace(id=1, voice_client=vc)
    member = SimpleNamespace(id=123, bot=False, guild=guild)

    text_ch = SimpleNamespace(send=AsyncMock())
    cog._text_channels[1] = text_ch

    # Replace leave timer with tiny delay for test speed
    cog._schedule_alone_leave(guild, delay=0.01)  # type: ignore[arg-type]
    await asyncio.sleep(0.05)

    vc.disconnect.assert_awaited_once_with(force=True)
    text_ch.send.assert_awaited_once()

    # Ensure callback won't fire again if someone rejoins before timer ends
    vc.disconnect.reset_mock()
    vc_channel.members.append(SimpleNamespace(id=123, bot=False))
    await cog.on_voice_state_update(
        member,  # type: ignore[arg-type]
        SimpleNamespace(channel=None),  # type: ignore[arg-type]
        SimpleNamespace(channel=vc_channel),  # type: ignore[arg-type]
    )
    assert 1 not in cog._alone_tasks


def test_fallback_attempt_deduped_per_track() -> None:
    cog = MusicCog(SimpleNamespace(user=None))  # type: ignore[arg-type]
    assert cog._mark_fallback_attempted(1, "G55IO9IDhzg") is True
    assert cog._mark_fallback_attempted(1, "G55IO9IDhzg") is False
    cog._clear_guild_fallbacks(1)
    assert cog._mark_fallback_attempted(1, "G55IO9IDhzg") is True
