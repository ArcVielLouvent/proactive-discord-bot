from __future__ import annotations

import logging
import discord
from discord.ext import commands

from bot.config import Settings
from bot.services.artifact_store import ScopedArtifactBucket
from bot.services.llm import ChannelMemory, LLMAgentClient
from bot.services.rag_memory import RAGMemoryStore
from bot.services.skill_registry import SkillRegistry
from bot.services.wa_server import WhatsAppBridgeServer
from bot.services.web_search import WebSearchService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
# Silence verbose font/PDF library INFO logs so container logs stay readable
for _noisy in ("fontTools", "fontTools.subset", "weasyprint", "PIL", "pypdf"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

COGS = (
    "bot.cogs.music",
    "bot.cogs.moderation",
    "bot.cogs.proactive",
    "bot.cogs.skills",
    "bot.cogs.agent",
)


class ProactiveBot(commands.Bot):
    def __init__(self, settings: Settings) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.guilds = True
        intents.voice_states = True

        super().__init__(command_prefix=settings.command_prefix, intents=intents)
        self.settings = settings
        self._guild_cleanup_done = False
        self.llm = LLMAgentClient(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            model=settings.llm_model,
            fallback_models=settings.llm_fallback_models,
            reasoning_effort=settings.llm_reasoning_effort,
            timeout_seconds=settings.llm_timeout_seconds,
        )
        self.web_search = WebSearchService(
            tavily_api_key=settings.tavily_api_key,
            brave_api_key=settings.brave_api_key,
        )
        self.skills = SkillRegistry(
            sources=settings.skill_repos,
            cache_dir=settings.skills_cache_dir,
            local_dir=settings.skills_local_dir,
            cache_ttl_seconds=settings.skills_cache_ttl_seconds,
            github_token=settings.github_token,
        )
        self.rag_memory = RAGMemoryStore(
            db_path=settings.rag_db_path,
            retention_days=settings.rag_retention_days,
            tz_offset_hours=settings.tz_offset_hours,
        )
        self.artifacts = ScopedArtifactBucket(
            rag_store=self.rag_memory,
            bucket_dir=settings.artifact_bucket_dir,
            max_total_mb=settings.artifact_bucket_max_mb,
        )
        self.memory = ChannelMemory(max_messages=settings.memory_window_size)
        self.wa_server: WhatsAppBridgeServer | None = (
            WhatsAppBridgeServer(self) if settings.wa_enabled else None
        )

    async def _clear_guild_command_duplicates(self, guild: discord.Guild) -> None:
        """Remove legacy guild-scoped command copies so Discord only shows global commands once."""
        try:
            self.tree.clear_commands(guild=guild)
            await self.tree.sync(guild=guild)
            logger.info(
                "Duplikat slash command khusus guild '%s' (%s) dibersihkan; hanya memakai global commands.",
                guild.name,
                guild.id,
            )
        except discord.Forbidden:
            logger.error(
                "Gagal membersihkan guild commands di '%s' (%s): Missing Access (403).",
                guild.name,
                guild.id,
            )
        except Exception as exc:
            logger.warning("Gagal membersihkan guild commands untuk '%s': %s", guild.name, exc)

    async def setup_hook(self) -> None:
        for ext in COGS:
            await self.load_extension(ext)
            logger.info("Cog dimuat: %s", ext)

        self.skills.load_from_disk()
        sync_status = await self.skills.sync(force=False)
        logger.info("Skill Registry siap: %d skill aktif (%s)", self.skills.count, sync_status)

        synced = await self.tree.sync()
        logger.info("Slash commands global tersinkronisasi: %d perintah", len(synced))

        if self.wa_server is not None:
            await self.wa_server.start()

        music_cog = self.get_cog("MusicCog")
        if music_cog is not None:
            music_cog.start_lavalink_background()  # type: ignore[attr-defined]

    async def close(self) -> None:
        music_cog = self.get_cog("MusicCog")
        if music_cog is not None:
            try:
                music_cog.prepare_shutdown_snapshot()  # type: ignore[attr-defined]
            except Exception as exc:
                logger.warning("Gagal menyimpan snapshot musik saat shutdown: %s", exc)

        if self.wa_server is not None:
            await self.wa_server.stop()
        self.rag_memory.close()
        await super().close()

    async def on_ready(self) -> None:
        activity = discord.Activity(
            type=discord.ActivityType.listening,
            name="musik & jaga server | /ask",
        )
        await self.change_presence(status=discord.Status.online, activity=activity)
        if self.user:
            logger.info(
                "%s aktif sebagai %s (ID: %s) di %d server (LLM: %s, fallback: %s, timeout: %.0fs, RAG: %s, Bucket: %dMB, WA: %s)",
                self.settings.bot_name,
                self.user,
                self.user.id,
                len(self.guilds),
                self.settings.llm_model,
                ", ".join(self.settings.llm_fallback_models) or "-",
                self.settings.llm_timeout_seconds,
                self.settings.rag_db_path,
                self.settings.artifact_bucket_max_mb,
                "ON" if self.wa_server else "OFF",
            )
        if not self._guild_cleanup_done:
            self._guild_cleanup_done = True
            for guild in self.guilds:
                await self._clear_guild_command_duplicates(guild)

        music_cog = self.get_cog("MusicCog")
        if music_cog is not None:
            music_cog.schedule_restore_playback()  # type: ignore[attr-defined]


def main() -> None:
    settings = Settings.from_env()
    settings.validate_runtime()
    bot = ProactiveBot(settings)
    bot.run(settings.discord_token)


if __name__ == "__main__":
    main()
