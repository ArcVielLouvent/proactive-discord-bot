from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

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
    "mending ",
    "enaknya ",
    "cara ",
    "ada yang tahu",
    "ada yang tau",
    "tolong bantu",
    "error ",
    "how to",
    "how do",
    "why does",
    "what is",
    "anyone know",
)

_FILLER_MESSAGES = {
    "p",
    "pp",
    "ok",
    "oke",
    "okei",
    "okay",
    "sip",
    "siap",
    "gas",
    "gass",
    "y",
    "ya",
    "iya",
    "yo",
    "yoi",
    "oh",
    "ohh",
    "lah",
    "kok",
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
    "wkwk",
    "wkwkwk",
    "haha",
    "hahaha",
    "hehe",
    "lol",
    "lmao",
    "njir",
    "jir",
    "anjir",
    "bruh",
    "nice",
    "mantap",
    "makasih",
    "thanks",
    "ty",
    "thx",
}

_URL_ONLY_RE = re.compile(r"^https?://\S+$", re.IGNORECASE)
_CUSTOM_EMOJI_RE = re.compile(r"<a?:\w+:\d+>")
_COMMAND_PREFIXES = ("!", "/", "$", ".", "?", "-")

# Presets for /proactive mode
PROACTIVE_MODES: dict[str, dict[str, float | int]] = {
    "aktif": {
        "cooldown_seconds": 30,
        "min_messages": 2,
        "active_window_seconds": 360,
        "follow_up_window_seconds": 120,
        "follow_up_cooldown_seconds": 10,
        "max_consecutive_chimes": 3,
    },
    "santuy": {
        "cooldown_seconds": 60,
        "min_messages": 3,
        "active_window_seconds": 300,
        "follow_up_window_seconds": 90,
        "follow_up_cooldown_seconds": 14,
        "max_consecutive_chimes": 2,
    },
    "senyap": {
        "cooldown_seconds": 999999,
        "min_messages": 999,
        "active_window_seconds": 60,
        "follow_up_window_seconds": 0,
        "follow_up_cooldown_seconds": 999999,
        "max_consecutive_chimes": 0,
    },
}


@dataclass(frozen=True)
class AmbientMessage:
    timestamp: float
    author_id: int
    author_name: str
    content: str
    is_bot: bool = False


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

    def is_filler_message(self, content: str) -> bool:
        """Return True for ultra-short reactions, emoji-only, command strings, or bare links."""
        raw = (content or "").strip()
        if not raw:
            return True
        if raw.startswith(_COMMAND_PREFIXES) and not raw.startswith("?"):
            return True
        if _URL_ONLY_RE.fullmatch(raw):
            return True

        stripped = _CUSTOM_EMOJI_RE.sub("", raw).strip()
        alnum_only = re.sub(r"[^a-zA-Z0-9\s]", "", stripped).strip().lower()
        if not alnum_only or len(alnum_only) < 6:
            return True
        if alnum_only in _FILLER_MESSAGES:
            return True
        # Repetitive laughter like "wkwkwkwkwk" / "hahahahaha"
        if re.fullmatch(r"(wk|ha|he|hi|ho|kw|aw)+", alnum_only):
            return True
        return False


class ConversationActivityTracker:
    """Tracks per-channel live discussion activity so Yume chimes in when lively and stays silent when quiet."""

    def __init__(
        self,
        *,
        default_cooldown_seconds: int = 60,
        default_min_messages: int = 3,
        default_active_window_seconds: int = 300,
        max_buffer_messages: int = 16,
    ) -> None:
        self.default_cooldown_seconds = default_cooldown_seconds
        self.default_min_messages = default_min_messages
        self.default_active_window_seconds = default_active_window_seconds
        self.max_buffer_messages = max_buffer_messages

        self._buffers: dict[int, deque[AmbientMessage]] = defaultdict(
            lambda: deque(maxlen=self.max_buffer_messages)
        )
        self._last_bot_spoke_at: dict[int, float] = {}
        self._human_msgs_since_bot: dict[int, int] = defaultdict(int)
        self._consecutive_proactive_chimes: dict[int, int] = defaultdict(int)

    def record_human_message(
        self,
        channel_id: int,
        author_id: int,
        author_name: str,
        content: str,
        *,
        now: float | None = None,
    ) -> None:
        ts = time.monotonic() if now is None else now
        cleaned = (content or "").strip()
        if not cleaned:
            return
        self._buffers[channel_id].append(
            AmbientMessage(
                timestamp=ts,
                author_id=author_id,
                author_name=author_name,
                content=cleaned[:500],
                is_bot=False,
            )
        )
        self._human_msgs_since_bot[channel_id] += 1

    def mark_bot_spoke(
        self,
        channel_id: int,
        *,
        bot_name: str = "Yume",
        content: str = "",
        proactive: bool = False,
        now: float | None = None,
    ) -> None:
        ts = time.monotonic() if now is None else now
        self._last_bot_spoke_at[channel_id] = ts
        self._human_msgs_since_bot[channel_id] = 0
        if proactive:
            self._consecutive_proactive_chimes[channel_id] += 1
        else:
            # Explicit human mention/reply resets proactive streak
            self._consecutive_proactive_chimes[channel_id] = 0

        if content.strip():
            self._buffers[channel_id].append(
                AmbientMessage(
                    timestamp=ts,
                    author_id=0,
                    author_name=bot_name,
                    content=content.strip()[:500],
                    is_bot=True,
                )
            )

    def get_recent_context(self, channel_id: int, *, limit: int = 12, max_age_seconds: int = 900, now: float | None = None) -> list[str]:
        ts = time.monotonic() if now is None else now
        cutoff = ts - max_age_seconds
        items = [m for m in self._buffers.get(channel_id, ()) if m.timestamp >= cutoff]
        return [f"[{m.author_name}]: {m.content}" for m in items[-limit:]]

    def get_channel_stats(self, channel_id: int, *, window_seconds: int | None = None, now: float | None = None) -> dict[str, Any]:
        ts = time.monotonic() if now is None else now
        win = window_seconds or self.default_active_window_seconds
        cutoff = ts - win
        recent_humans = [m for m in self._buffers.get(channel_id, ()) if not m.is_bot and m.timestamp >= cutoff]
        distinct_authors = len({m.author_id for m in recent_humans})
        last_spoke = self._last_bot_spoke_at.get(channel_id)
        seconds_since_bot = None if last_spoke is None else max(0.0, ts - last_spoke)
        return {
            "recent_human_messages": len(recent_humans),
            "distinct_authors": distinct_authors,
            "human_msgs_since_bot": self._human_msgs_since_bot.get(channel_id, 0),
            "consecutive_proactive": self._consecutive_proactive_chimes.get(channel_id, 0),
            "seconds_since_bot": seconds_since_bot,
        }

    def should_consider_chime_in(
        self,
        channel_id: int,
        latest_content: str,
        *,
        guard: ProactiveGuard,
        mode: str = "santuy",
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Zero-token gate: allow chime-in only during active discussion or open questions, silent when quiet."""
        if mode == "senyap":
            return False, "mode-senyap"

        if guard.is_filler_message(latest_content):
            return False, "filler-message"

        ts = time.monotonic() if now is None else now
        preset = PROACTIVE_MODES.get(mode, PROACTIVE_MODES["santuy"])

        if mode == "santuy":
            cooldown = self.default_cooldown_seconds
            min_msgs = self.default_min_messages
            active_window = self.default_active_window_seconds
        else:
            cooldown = int(preset["cooldown_seconds"])
            min_msgs = int(preset["min_messages"])
            active_window = int(preset["active_window_seconds"])

        follow_up_window = int(preset["follow_up_window_seconds"])
        follow_up_cooldown = int(preset["follow_up_cooldown_seconds"])
        max_consecutive = int(preset["max_consecutive_chimes"])

        stats = self.get_channel_stats(channel_id, window_seconds=active_window, now=ts)
        recent_count = int(stats["recent_human_messages"])
        distinct_authors = int(stats["distinct_authors"])
        msgs_since_bot = int(stats["human_msgs_since_bot"])
        consec = int(stats["consecutive_proactive"])
        secs_since_bot = stats["seconds_since_bot"]

        # If nobody has been talking at all -> stay silent
        if recent_count == 0:
            return False, "channel-quiet"

        # Path 1: Natural conversational follow-up right after Yume just spoke (so chat feels fluid)
        if (
            secs_since_bot is not None
            and secs_since_bot <= follow_up_window
            and consec < max_consecutive
            and msgs_since_bot >= 1
        ):
            if secs_since_bot < follow_up_cooldown:
                return False, "followup-cooldown"
            if len(latest_content.strip()) >= 12:
                return True, "conversation-followup"

        # Enforce normal cooldown between proactive interventions
        if secs_since_bot is not None and secs_since_bot < cooldown:
            return False, "cooldown-active"

        # Once cooldown passes and humans have talked again, reset consecutive chime cap
        if msgs_since_bot >= min_msgs:
            self._consecutive_proactive_chimes[channel_id] = 0

        # Path 2: Lively active discussion (multiple recent messages or 2+ people talking)
        if recent_count >= min_msgs and msgs_since_bot >= min_msgs:
            if distinct_authors >= 2:
                return True, "active-group-discussion"
            return True, "active-discussion"

        # Path 3: Clear substantive open question in an active room (not just 1 word)
        if guard.looks_like_question(latest_content) and len(latest_content.strip()) >= 22 and msgs_since_bot >= 1:
            if recent_count >= 2 or mode == "aktif":
                return True, "open-question"

        return False, "channel-quiet-or-waiting"


class ProactiveCog(commands.Cog):
    """Proactive Auto-Moderation + Lively Discussion Participation ('Nimbrung') + #help Helper."""

    proactive_group = app_commands.Group(
        name="proactive",
        description="Atur mode nimbrung proaktif Yume di channel ini (on/off/mode/status).",
    )

    def __init__(self, bot: ProactiveBot) -> None:
        self.bot = bot
        self.guard = ProactiveGuard()
        self.tracker = ConversationActivityTracker(
            default_cooldown_seconds=bot.settings.proactive_chat_cooldown_seconds,
            default_min_messages=bot.settings.proactive_chat_min_messages,
            default_active_window_seconds=bot.settings.proactive_chat_active_window_seconds,
        )
        self._pending_help_tasks: dict[int, asyncio.Task[None]] = {}
        self._pending_chime_tasks: dict[int, asyncio.Task[None]] = {}
        self._chime_inflight: set[int] = set()

        # Runtime overrides persisted in Docker volume so /proactive settings survive restarts
        self._state_path = Path(bot.settings.skills_cache_dir) / ".proactive_state.json"
        self._muted_channels: set[int] = set(bot.settings.proactive_chat_ignore_channel_ids)
        self._enabled_channels: set[int] = set(bot.settings.proactive_chat_channel_ids)
        self._guild_modes: dict[int, str] = {}
        self._load_state()

    def _load_state(self) -> None:
        if not self._state_path.is_file():
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            for cid in data.get("muted_channels", []):
                self._muted_channels.add(int(cid))
            for cid in data.get("enabled_channels", []):
                self._enabled_channels.add(int(cid))
            for gid_str, mode in (data.get("guild_modes") or {}).items():
                if mode in PROACTIVE_MODES:
                    self._guild_modes[int(gid_str)] = mode
        except Exception as exc:
            logger.debug("Gagal membaca state proactive (%s): %s", self._state_path, exc)

    def _save_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "muted_channels": sorted(self._muted_channels),
                "enabled_channels": sorted(self._enabled_channels),
                "guild_modes": {str(k): v for k, v in self._guild_modes.items()},
            }
            self._state_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except OSError as exc:
            logger.debug("Gagal menyimpan state proactive: %s", exc)

    def get_guild_mode(self, guild_id: int) -> str:
        if not self.bot.settings.proactive_chat_enabled and guild_id not in self._guild_modes:
            return "senyap"
        return self._guild_modes.get(guild_id, "santuy")

    def is_channel_allowed_for_proactive_chat(self, guild_id: int, channel_id: int) -> bool:
        if self.get_guild_mode(guild_id) == "senyap":
            return False
        if channel_id in self._muted_channels:
            return False
        if self.bot.settings.proactive_chat_channel_ids:
            return channel_id in self._enabled_channels
        return True

    def mark_bot_spoke(self, channel_id: int, *, content: str = "", proactive: bool = False) -> None:
        self._cancel_chime_task(channel_id)
        self.tracker.mark_bot_spoke(
            channel_id,
            bot_name=self.bot.settings.bot_name,
            content=content,
            proactive=proactive,
        )

    def _cancel_help_task(self, channel_id: int) -> None:
        task = self._pending_help_tasks.pop(channel_id, None)
        if task and not task.done():
            task.cancel()

    def _cancel_chime_task(self, channel_id: int) -> None:
        task = self._pending_chime_tasks.pop(channel_id, None)
        if task and not task.done():
            task.cancel()

    def _is_direct_call_to_bot(self, message: discord.Message) -> bool:
        if not self.bot.user:
            return False
        if self.bot.user in message.mentions:
            return True
        if (
            message.reference is not None
            and isinstance(message.reference.resolved, discord.Message)
            and message.reference.resolved.author.id == self.bot.user.id
        ):
            return True
        bot_name = self.bot.settings.bot_name
        if bot_name and re.match(rf"^\s*@?{re.escape(bot_name)}(?:[,:\s]+|$)", message.content or "", flags=re.IGNORECASE):
            return True
        prefix = self.bot.settings.command_prefix
        if prefix and (message.content or "").startswith(prefix):
            return True
        return False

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
            if channel_id in self._chime_inflight:
                return
            agent_cog: AgentCog | None = self.bot.get_cog("AgentCog")  # type: ignore[assignment]
            if agent_cog is None or message.guild is None:
                return

            self._chime_inflight.add(channel_id)
            recent_context = self.tracker.get_recent_context(channel_id, limit=12)
            if not recent_context:
                return

            await agent_cog.maybe_chime_in(
                guild=message.guild,
                channel=message.channel,
                recent_context=recent_context,
                trigger_message=message,
                reason=reason,
            )
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Proactive chime-in gagal di channel %s: %s", channel_id, exc)
        finally:
            self._chime_inflight.discard(channel_id)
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

        # 2. Record ambient human conversation so Yume understands live room context
        self.tracker.record_human_message(
            channel_id=message.channel.id,
            author_id=message.author.id,
            author_name=message.author.display_name,
            content=message.content,
        )

        # If user directly tagged/replied/called Yume, AgentCog handles it (avoid double-reply)
        if self._is_direct_call_to_bot(message):
            self._cancel_chime_task(message.channel.id)
            self._cancel_help_task(message.channel.id)
            return

        # 3. Unanswered Question Helper for explicitly configured #help channels
        if message.channel.id in self.bot.settings.proactive_help_channel_ids:
            self._cancel_help_task(message.channel.id)
            if self.guard.looks_like_question(message.content):
                task = asyncio.create_task(self._delayed_proactive_help(message))
                self._pending_help_tasks[message.channel.id] = task

        # 4. Proactive Social Chime-In ("Nimbrung") when the channel has lively discussion
        if not self.is_channel_allowed_for_proactive_chat(message.guild.id, message.channel.id):
            return

        mode = self.get_guild_mode(message.guild.id)
        should_chime, reason = self.tracker.should_consider_chime_in(
            message.channel.id,
            message.content,
            guard=self.guard,
            mode=mode,
        )
        if should_chime:
            # Debounce so rapid multi-line thoughts settle before Yume reads & chimes in
            self._cancel_chime_task(message.channel.id)
            self._pending_chime_tasks[message.channel.id] = asyncio.create_task(
                self._debounced_chime_in(message, reason)
            )

    # --- Slash Commands: /proactive ---
    def _has_config_permission(self, interaction: discord.Interaction) -> bool:
        if not isinstance(interaction.user, discord.Member):
            return False
        perms = interaction.user.guild_permissions
        return perms.manage_channels or perms.manage_messages or perms.manage_guild or perms.administrator

    @proactive_group.command(name="status", description="Lihat status mode nimbrung proaktif Yume di channel ini.")
    async def slash_status(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not interaction.channel:
            await interaction.response.send_message("Perintah ini hanya tersedia di server.", ephemeral=True)
            return
        mode = self.get_guild_mode(interaction.guild.id)
        allowed = self.is_channel_allowed_for_proactive_chat(interaction.guild.id, interaction.channel.id)
        stats = self.tracker.get_channel_stats(interaction.channel.id)
        status_label = "Aktif ikut nimbrung saat ramai" if allowed else "Dimute (hanya jawab jika di-tag)"
        await interaction.response.send_message(
            f"**Status Proaktif Yume di <#{interaction.channel.id}>**\n"
            f"• Status: **{status_label}**\n"
            f"• Mode server: **`{mode}`** (`aktif` / `santuy` / `senyap`)\n"
            f"• Aktivitas 5 menit terakhir: **{stats['recent_human_messages']} pesan** dari **{stats['distinct_authors']} orang**\n"
            f"• Pesan manusia sejak Yume terakhir bicara: **{stats['human_msgs_since_bot']}**\n"
            f"*(Kalau channel sepi, Yume selalu otomatis diam dan tidak akan spam.)*"
        )

    @proactive_group.command(name="on", description="Aktifkan Yume ikut nimbrung diskusi di channel ini.")
    async def slash_on(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not interaction.channel:
            return
        if not self._has_config_permission(interaction):
            await interaction.response.send_message(
                "Maaf ya, butuh izin `Manage Channels` atau `Manage Messages` untuk ubah pengaturan ini.",
                ephemeral=True,
            )
            return
        self._muted_channels.discard(interaction.channel.id)
        self._enabled_channels.add(interaction.channel.id)
        if self.get_guild_mode(interaction.guild.id) == "senyap":
            self._guild_modes[interaction.guild.id] = "santuy"
        self._save_state()
        await interaction.response.send_message(
            f"Sip! Mulai sekarang aku bakal ikut nimbrung ngobrol di <#{interaction.channel.id}> kalau lagi ramai (dan tetap diam kalau sepi) ✨"
        )

    @proactive_group.command(name="off", description="Diamkan Yume di channel ini (hanya jawab kalau di-tag).")
    async def slash_off(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not interaction.channel:
            return
        if not self._has_config_permission(interaction):
            await interaction.response.send_message(
                "Maaf ya, butuh izin `Manage Channels` atau `Manage Messages` untuk ubah pengaturan ini.",
                ephemeral=True,
            )
            return
        self._muted_channels.add(interaction.channel.id)
        self._cancel_chime_task(interaction.channel.id)
        self._save_state()
        await interaction.response.send_message(
            f"Oke, aku mute mode nimbrung di <#{interaction.channel.id}> ya. Panggil `@Yume` kapan aja kalau butuh aku!"
        )

    @proactive_group.command(name="mode", description="Atur tingkat keaktifan nimbrung Yume di server ini.")
    @app_commands.describe(level="Pilih seberapa aktif Yume ikut nimbrung: aktif, santuy, atau senyap")
    @app_commands.choices(
        level=[
            app_commands.Choice(name="aktif (cepat nimbrung, cooldown 30 dtk, min 2 chat)", value="aktif"),
            app_commands.Choice(name="santuy (seimbang, cooldown 60 dtk, min 3 chat)", value="santuy"),
            app_commands.Choice(name="senyap (hanya jawab kalau di-tag)", value="senyap"),
        ]
    )
    async def slash_mode(self, interaction: discord.Interaction, level: app_commands.Choice[str]) -> None:
        if not interaction.guild:
            return
        if not self._has_config_permission(interaction):
            await interaction.response.send_message(
                "Maaf ya, butuh izin `Manage Channels` atau `Manage Messages` untuk ubah mode proaktif.",
                ephemeral=True,
            )
            return
        self._guild_modes[interaction.guild.id] = level.value
        self._save_state()
        desc = {
            "aktif": "Mode **aktif** dipilih! Aku bakal lebih sigap nimbrung kalau obrolan mulai hidup.",
            "santuy": "Mode **santuy** dipilih! Aku bakal nimbrung secukupnya di momen yang pas.",
            "senyap": "Mode **senyap** dipilih! Aku nggak bakal nimbrung duluan, cuma jawab kalau dipanggil.",
        }[level.value]
        await interaction.response.send_message(desc)


async def setup(bot: ProactiveBot) -> None:
    await bot.add_cog(ProactiveCog(bot))
