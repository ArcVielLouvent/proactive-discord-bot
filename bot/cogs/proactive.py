from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from bot.services.rag_memory import make_discord_scope

if TYPE_CHECKING:
    from bot.cogs.agent import AgentCog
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
    "ada yg tau",
    "menurut kalian",
    "mending ",
    "rekomendasi",
    "tolong bantu",
    "error ",
    "how to",
    "how do",
    "why does",
    "what is",
    "anyone know",
)

_URL_OR_MENTION_RE = re.compile(r"(https?://\S+|<@!?\d+>|<#\d+>|<a?:\w+:\d+>)")

_FILLER_MESSAGES = {
    "p",
    "ok",
    "oke",
    "okey",
    "okay",
    "sip",
    "siap",
    "y",
    "ya",
    "iya",
    "yo",
    "yoi",
    "gak",
    "ga",
    "nggak",
    "enggak",
    "tidak",
    "wkwk",
    "wkwkwk",
    "wkwkwkwk",
    "haha",
    "hahaha",
    "hehe",
    "hihi",
    "lol",
    "lmao",
    "gg",
    "nice",
    "mantap",
    "tes",
    "test",
    "halo",
    "hai",
    "hi",
    "hello",
    "pagi",
    "siang",
    "sore",
    "malam",
    "bro",
    "cuy",
    "bang",
    "min",
    "hmm",
    "hm",
    "oh",
    "ooh",
    "lah",
    "anjir",
    "jir",
    "njir",
    "waduh",
    "bruh",
    "rip",
    "f",
}


@dataclass(frozen=True)
class ChannelMessage:
    author_name: str
    author_id: int
    content: str
    is_bot: bool
    timestamp: float


def _strip_noise_for_check(content: str) -> str:
    cleaned = _URL_OR_MENTION_RE.sub(" ", content or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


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
        if len(cleaned) < 12:
            return False
        lower = cleaned.lower()
        if "?" in cleaned:
            return True
        return any(lower.startswith(prefix) or f" {prefix}" in lower for prefix in _QUESTION_STARTERS)


class ProactiveDiscussionTracker:
    """Tracks live channel activity so Yume joins active discussions naturally and stays silent when quiet."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        allowed_channels: tuple[int, ...] = (),
        ignored_channels: tuple[int, ...] = (),
        cooldown_seconds: int = 45,
        min_messages: int = 3,
        active_window_seconds: int = 600,
        followup_window_seconds: int = 180,
        followup_cooldown_seconds: int = 10,
        max_followup_turns: int = 3,
        pass_cooldown_seconds: int = 18,
        command_prefix: str = "!",
        history_limit: int = 16,
    ) -> None:
        self.enabled = enabled
        self.allowed_channels: set[int] = set(allowed_channels)
        self.ignored_channels: set[int] = set(ignored_channels)
        self.cooldown_seconds = cooldown_seconds
        self.min_messages = min_messages
        self.active_window_seconds = active_window_seconds
        self.followup_window_seconds = followup_window_seconds
        self.followup_cooldown_seconds = followup_cooldown_seconds
        self.max_followup_turns = max_followup_turns
        self.pass_cooldown_seconds = pass_cooldown_seconds
        self.command_prefix = command_prefix
        self.history_limit = history_limit

        self._history: dict[int, deque[ChannelMessage]] = defaultdict(lambda: deque(maxlen=self.history_limit))
        self._last_bot_at: dict[int, float] = {}
        self._last_pass_at: dict[int, float] = {}
        self._proactive_streak: dict[int, int] = defaultdict(int)
        self._guard = ProactiveGuard()

    def is_channel_eligible(self, channel_id: int) -> bool:
        if channel_id in self.ignored_channels:
            return False
        if self.allowed_channels and channel_id not in self.allowed_channels:
            return False
        return True

    def set_channel_mode(self, channel_id: int, mode: str) -> str:
        if mode == "mute":
            self.ignored_channels.add(channel_id)
            self.allowed_channels.discard(channel_id)
            return "muted"
        if mode == "allow":
            self.ignored_channels.discard(channel_id)
            if self.allowed_channels:
                self.allowed_channels.add(channel_id)
            return "allowed"
        self.ignored_channels.discard(channel_id)
        self.allowed_channels.discard(channel_id)
        return "reset"

    def record_message(
        self,
        channel_id: int,
        *,
        author_name: str,
        author_id: int,
        content: str,
        is_bot: bool = False,
        now: float | None = None,
    ) -> None:
        cleaned = (content or "").strip()
        if not cleaned:
            return
        ts = time.monotonic() if now is None else now
        self._history[channel_id].append(
            ChannelMessage(
                author_name=author_name,
                author_id=author_id,
                content=cleaned[:500],
                is_bot=is_bot,
                timestamp=ts,
            )
        )

    def record_bot_message(
        self,
        channel_id: int,
        *,
        bot_name: str,
        content: str,
        is_proactive: bool = True,
        now: float | None = None,
    ) -> None:
        ts = time.monotonic() if now is None else now
        self._last_bot_at[channel_id] = ts
        if is_proactive:
            self._proactive_streak[channel_id] += 1
        else:
            self._proactive_streak[channel_id] = 0
        self.record_message(
            channel_id,
            author_name=bot_name,
            author_id=0,
            content=content,
            is_bot=True,
            now=ts,
        )

    def record_pass(self, channel_id: int, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        self._last_pass_at[channel_id] = ts

    def get_recent_messages(self, channel_id: int, limit: int = 12) -> list[ChannelMessage]:
        items = list(self._history[channel_id])
        return items[-limit:]

    def should_evaluate(
        self,
        channel_id: int,
        *,
        latest_content: str,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Decide cheaply (zero LLM tokens) whether a channel has active discussion worth evaluating."""
        if not self.enabled:
            return False, "disabled"
        if not self.is_channel_eligible(channel_id):
            return False, "channel_muted"

        raw = (latest_content or "").strip()
        if not raw or raw.startswith((self.command_prefix, "/")):
            return False, "command_or_empty"

        ts = time.monotonic() if now is None else now

        last_pass = self._last_pass_at.get(channel_id, 0.0)
        if last_pass > 0 and (ts - last_pass) < self.pass_cooldown_seconds:
            return False, "pass_backoff"

        last_bot = self._last_bot_at.get(channel_id, 0.0)
        cutoff = max(last_bot, ts - self.active_window_seconds)
        recent_human = [
            msg
            for msg in self._history[channel_id]
            if not msg.is_bot and msg.timestamp > cutoff
        ]
        if not recent_human:
            return False, "channel_quiet"

        cleaned = _strip_noise_for_check(raw)
        lower_alpha = re.sub(r"[^a-z0-9\s]", "", cleaned.lower()).strip()
        is_filler = (len(lower_alpha) < 3) or (lower_alpha in _FILLER_MESSAGES)

        in_followup = last_bot > 0 and (ts - last_bot) <= self.followup_window_seconds
        if in_followup and self._proactive_streak[channel_id] < self.max_followup_turns:
            if (ts - last_bot) < self.followup_cooldown_seconds:
                return False, "followup_cooldown"
            if not is_filler and len(cleaned) >= 6:
                return True, "active_followup"
            return False, "filler"

        if last_bot > 0 and (ts - last_bot) < self.cooldown_seconds:
            return False, "cooldown"

        if self._proactive_streak[channel_id] >= self.max_followup_turns:
            self._proactive_streak[channel_id] = 0

        if len(recent_human) >= self.min_messages and not is_filler:
            return True, "active_chat"

        unique_humans = {m.author_id for m in recent_human}
        if len(unique_humans) >= 2 and len(recent_human) >= 2 and not is_filler:
            return True, "multi_user_discussion"

        if not is_filler and len(cleaned) >= 22:
            if self._guard.looks_like_question(raw) or len(cleaned.split()) >= 5:
                return True, "discussion_opener"

        return False, "waiting_for_activity"


class ProactiveCog(commands.Cog):
    """Proactive auto-moderation, ambient RAG logging, natural discussion participation (Discord only), and #help."""

    proactive_group = app_commands.Group(
        name="proactive",
        description="Atur mode proaktif Yume (ikut nimbrung diskusi tanpa di-tag, diam saat sepi).",
    )

    def __init__(self, bot: ProactiveBot) -> None:
        self.bot = bot
        self.guard = ProactiveGuard()
        self.tracker = ProactiveDiscussionTracker(
            enabled=bot.settings.proactive_chat_enabled,
            allowed_channels=bot.settings.proactive_chat_channel_ids,
            ignored_channels=bot.settings.proactive_chat_ignore_channel_ids,
            cooldown_seconds=bot.settings.proactive_chat_cooldown_seconds,
            min_messages=bot.settings.proactive_chat_min_messages,
            active_window_seconds=bot.settings.proactive_chat_active_window_seconds,
            command_prefix=bot.settings.command_prefix,
        )
        self._pending_help_tasks: dict[int, asyncio.Task[None]] = {}
        self._pending_chime_tasks: dict[int, asyncio.Task[None]] = {}
        self._chime_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def cog_unload(self) -> None:
        for task in list(self._pending_help_tasks.values()) + list(self._pending_chime_tasks.values()):
            if not task.done():
                task.cancel()
        self._pending_help_tasks.clear()
        self._pending_chime_tasks.clear()

    def _cancel_help_task(self, channel_id: int) -> None:
        task = self._pending_help_tasks.pop(channel_id, None)
        if task and not task.done():
            task.cancel()

    def cancel_chime_task(self, channel_id: int) -> None:
        task = self._pending_chime_tasks.pop(channel_id, None)
        if task and not task.done():
            task.cancel()

    def notify_direct_bot_reply(self, channel_id: int, reply_text: str) -> None:
        """Called by AgentCog when Yume answers a direct mention/reply so ambient tracking stays in sync."""
        self.cancel_chime_task(channel_id)
        self.tracker.record_bot_message(
            channel_id,
            bot_name=self.bot.settings.bot_name,
            content=reply_text,
            is_proactive=False,
        )

    async def _delayed_proactive_help(self, message: discord.Message) -> None:
        try:
            await asyncio.sleep(self.bot.settings.proactive_help_delay_seconds)
            agent_cog: AgentCog | None = self.bot.get_cog("AgentCog")  # type: ignore[assignment]
            if agent_cog is not None:
                await agent_cog.answer_proactively(message)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Proactive helper gagal merespons: %s", exc)
        finally:
            self._pending_help_tasks.pop(message.channel.id, None)

    async def _debounced_chime_in(self, message: discord.Message, reason: str) -> None:
        channel_id = message.channel.id
        try:
            await asyncio.sleep(self.bot.settings.proactive_chat_debounce_seconds)

            async with self._chime_locks[channel_id]:
                recent = self.tracker.get_recent_messages(channel_id, limit=12)
                if not recent or recent[-1].is_bot:
                    return

                agent_cog: AgentCog | None = self.bot.get_cog("AgentCog")  # type: ignore[assignment]
                if agent_cog is None:
                    return

                logger.info(
                    "Evaluasi nimbrung proaktif di #%s (alasan=%s, pesan_terakhir=%s)",
                    getattr(message.channel, "name", channel_id),
                    reason,
                    recent[-1].content[:70],
                )
                reply_text = await agent_cog.maybe_chime_in(
                    channel=message.channel,
                    recent_messages=recent,
                    trigger_message=message,
                )
                if reply_text:
                    self.tracker.record_bot_message(
                        channel_id,
                        bot_name=self.bot.settings.bot_name,
                        content=reply_text,
                        is_proactive=True,
                    )
                else:
                    self.tracker.record_pass(channel_id)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Proactive chime-in gagal di #%s: %s", getattr(message.channel, "name", channel_id), exc)
        finally:
            if self._pending_chime_tasks.get(channel_id) is asyncio.current_task():
                self._pending_chime_tasks.pop(channel_id, None)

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

        # Persist ambient guild message to this channel's isolated SQLite RAG memory
        att_note = (
            " " + " ".join(f"[Mengirim file: {a.filename}]" for a in message.attachments[:3])
            if message.attachments
            else ""
        )
        stored_body = f"{message.content.strip()}{att_note}".strip()
        if stored_body:
            scope_id = make_discord_scope(message.guild.id, message.channel.id)
            await asyncio.to_thread(
                self.bot.rag_memory.add_message,
                platform="discord",
                scope_id=scope_id,
                channel_name=getattr(message.channel, "name", str(message.channel.id)),
                author_name=message.author.display_name,
                author_id=str(message.author.id),
                content=stored_body,
                is_bot=False,
                external_id=str(message.id),
            )

        # Record ambient channel message into rolling conversation context
        self.tracker.record_message(
            message.channel.id,
            author_name=message.author.display_name,
            author_id=message.author.id,
            content=message.content,
            is_bot=False,
        )

        # If this message directly invokes Yume (@Yume / reply / "yume ..."), let AgentCog handle it
        agent_cog: AgentCog | None = self.bot.get_cog("AgentCog")  # type: ignore[assignment]
        if agent_cog is not None and agent_cog.is_direct_trigger(message):
            self.cancel_chime_task(message.channel.id)
            return

        # 2. Unanswered Question Helper for configured #help channels
        if message.channel.id in self.bot.settings.proactive_help_channel_ids:
            self._cancel_help_task(message.channel.id)
            if self.guard.looks_like_question(message.content):
                task = asyncio.create_task(self._delayed_proactive_help(message))
                self._pending_help_tasks[message.channel.id] = task

        # 3. Real Proactive Discussion Participation (active channels only; silent when quiet)
        should_eval, reason = self.tracker.should_evaluate(
            message.channel.id,
            latest_content=message.content,
        )
        if should_eval:
            self.cancel_chime_task(message.channel.id)
            self._pending_chime_tasks[message.channel.id] = asyncio.create_task(
                self._debounced_chime_in(message, reason)
            )

    @proactive_group.command(name="status", description="Lihat status mode proaktif nimbrung Yume saat ini.")
    async def slash_status(self, interaction: discord.Interaction) -> None:
        ch_id = interaction.channel_id or 0
        ch_state = "Aktif boleh nimbrung" if self.tracker.is_channel_eligible(ch_id) else "Dibisukan (diam)"
        global_state = "ON" if self.tracker.enabled else "OFF"
        text = (
            f"**Status Mode Proaktif {self.bot.settings.bot_name}:**\n"
            f"• Status Global (Discord): **`{global_state}`**\n"
            f"• Channel ini: **{ch_state}**\n"
            f"• Cooldown nimbrung: `{self.tracker.cooldown_seconds} detik` "
            f"(follow-up: `{self.tracker.followup_cooldown_seconds} detik`)\n"
            f"• Min. pesan aktif: `{self.tracker.min_messages} pesan` (atau pertanyaan/opini terbuka)\n"
            f"• Channel sepi / WhatsApp: **Otomatis diam 100%**"
        )
        await interaction.response.send_message(text)

    @proactive_group.command(name="toggle", description="Nyalakan atau matikan mode nimbrung proaktif secara global.")
    @app_commands.describe(enabled="True untuk aktif, False untuk matikan mode nimbrung otomatis")
    async def slash_toggle(self, interaction: discord.Interaction, enabled: bool) -> None:
        if interaction.guild and isinstance(interaction.user, discord.Member):
            if not interaction.user.guild_permissions.manage_channels:
                await interaction.response.send_message(
                    "Maaf ya, hanya moderator/admin dengan izin `Manage Channels` yang bisa mengubah pengaturan ini.",
                    ephemeral=True,
                )
                return
        self.tracker.enabled = enabled
        state_txt = (
            "dinyalakan! Aku bakal ikut nimbrung kalau obrolan lagi seru, dan tetap diam kalau sepi."
            if enabled
            else "dimatikan. Aku hanya akan menjawab saat kamu tag/reply atau pakai `/ask`."
        )
        await interaction.response.send_message(f"Oke, mode proaktif nimbrung sudah **{state_txt}**")

    @proactive_group.command(name="channel", description="Atur apakah Yume boleh ikut nimbrung di channel ini.")
    @app_commands.describe(mode="Pilih allow (boleh nimbrung), mute (diam di channel ini), atau reset")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="allow (boleh nimbrung)", value="allow"),
            app_commands.Choice(name="mute (diam di channel ini)", value="mute"),
            app_commands.Choice(name="reset (ikuti default)", value="reset"),
        ]
    )
    async def slash_channel(self, interaction: discord.Interaction, mode: app_commands.Choice[str]) -> None:
        if interaction.guild and isinstance(interaction.user, discord.Member):
            if not interaction.user.guild_permissions.manage_channels:
                await interaction.response.send_message(
                    "Maaf ya, hanya moderator/admin dengan izin `Manage Channels` yang bisa mengatur channel proaktif.",
                    ephemeral=True,
                )
                return
        if not interaction.channel_id:
            await interaction.response.send_message("Channel tidak valid.", ephemeral=True)
            return

        result = self.tracker.set_channel_mode(interaction.channel_id, mode.value)
        if result == "muted":
            self.cancel_chime_task(interaction.channel_id)
            msg = "Sip, di channel ini aku bakal **diam** kecuali kalau kamu tag atau pakai `/ask` ya."
        elif result == "allowed":
            msg = "Oke! Di channel ini aku **boleh ikut nimbrung** kalau lagi ada obrolan seru."
        else:
            msg = "Pengaturan proaktif channel ini dikembalikan ke **default** ya."
        await interaction.response.send_message(msg)


async def setup(bot: ProactiveBot) -> None:
    await bot.add_cog(ProactiveCog(bot))
