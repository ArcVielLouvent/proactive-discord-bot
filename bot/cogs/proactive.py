from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import defaultdict, deque
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

if TYPE_CHECKING:
    from bot.main import ProactiveBot

logger = logging.getLogger(__name__)

_SCAM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("scam-nitro", re.compile(r"(free|claim|gift)\s+(discord\s+)?nitro", re.IGNORECASE)),
    ("scam-steam", re.compile(r"(free|claim)\s+steam\s+(gift|card|wallet)", re.IGNORECASE)),
    ("scam-airdrop", re.compile(r"(claim|free)\s+(crypto|usdt|sol|eth)?\s*airdrop", re.IGNORECASE)),
    (
        "phish-domain",
        re.compile(r"https?://[^\s]*(disc0rd|dlscord|discorcl|steamcommunlty|steancommunity)", re.IGNORECASE),
    ),
)

_QUESTION_STARTERS = (
    "bagaimana",
    "gimana",
    "kenapa",
    "mengapa",
    "apa bedanya",
    "apakah",
    "cara ",
    "ada yang tahu",
    "tolong bantu",
    "error ",
    "how to",
    "how do",
    "why does",
    "what is",
    "anyone know",
)


class ProactiveGuard:
    """Zero-token Layer-1 filter for scam detection, flood rate-limiting, and question triggers."""

    def __init__(self, *, flood_limit: int = 5, flood_window_seconds: float = 5.0) -> None:
        self.flood_limit = flood_limit
        self.flood_window_seconds = flood_window_seconds
        self._timestamps: dict[tuple[int, int], deque[float]] = defaultdict(deque)

    def check_scam(self, content: str) -> str | None:
        text = (content or "").strip()
        if not text:
            return None
        for label, pattern in _SCAM_PATTERNS:
            if pattern.search(text):
                return label
        return None

    def record_and_check_flood(self, guild_id: int, user_id: int, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        key = (guild_id, user_id)
        bucket = self._timestamps[key]
        bucket.append(current)

        cutoff = current - self.flood_window_seconds
        while bucket and bucket[0] < cutoff:
            bucket.popleft()

        return len(bucket) > self.flood_limit

    def looks_like_question(self, content: str) -> bool:
        cleaned = (content or "").strip()
        if len(cleaned) < 15:
            return False
        lower = cleaned.lower()
        if "?" in cleaned:
            return True
        return any(lower.startswith(prefix) for prefix in _QUESTION_STARTERS)


class ProactiveCog(commands.Cog):
    """Yume's proactive auto-moderation (cheap Layer 1) and unanswered-question helper."""

    def __init__(self, bot: ProactiveBot) -> None:
        self.bot = bot
        self.guard = ProactiveGuard()
        self._pending_help_tasks: dict[int, asyncio.Task[None]] = {}

    def _cancel_help_task(self, channel_id: int) -> None:
        task = self._pending_help_tasks.pop(channel_id, None)
        if task and not task.done():
            task.cancel()

    async def _delayed_proactive_help(self, message: discord.Message) -> None:
        try:
            await asyncio.sleep(self.bot.settings.proactive_help_delay_seconds)
            agent_cog = self.bot.get_cog("AgentCog")
            if agent_cog is not None:
                await agent_cog.answer_proactively(message)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Proactive helper gagal merespons: %s", exc)
        finally:
            self._pending_help_tasks.pop(message.channel.id, None)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild or not isinstance(message.author, discord.Member):
            return

        bot_name = self.bot.settings.bot_name

        # 1. Layer-1 Auto-Moderation (zero LLM tokens)
        if self.bot.settings.proactive_automod_enabled and not message.author.guild_permissions.manage_messages:
            scam_reason = self.guard.check_scam(message.content)
            if scam_reason:
                try:
                    await message.delete()
                    await message.channel.send(
                        f"Maaf ya {message.author.mention}, pesan tadi terpaksa {bot_name} hapus otomatis "
                        f"karena terdeteksi indikasi spam/scam (`{scam_reason}`).",
                        delete_after=12,
                    )
                except discord.HTTPException:
                    pass
                return

            if self.guard.record_and_check_flood(message.guild.id, message.author.id):
                try:
                    await message.channel.send(
                        f"Pelan-pelan ya {message.author.mention}, chat-nya terlalu cepat (deteksi flood).",
                        delete_after=8,
                    )
                except discord.HTTPException:
                    pass
                return

        # 2. Unanswered Question Helper for configured #help channels
        if message.channel.id in self.bot.settings.proactive_help_channel_ids:
            self._cancel_help_task(message.channel.id)
            if self.guard.looks_like_question(message.content) and (
                not self.bot.user or self.bot.user not in message.mentions
            ):
                task = asyncio.create_task(self._delayed_proactive_help(message))
                self._pending_help_tasks[message.channel.id] = task


async def setup(bot: ProactiveBot) -> None:
    await bot.add_cog(ProactiveCog(bot))
