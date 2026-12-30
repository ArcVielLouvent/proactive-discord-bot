from __future__ import annotations

import logging
import discord
from discord.ext import commands

from bot.config import Settings
from bot.services.llm import ChannelMemory, LLMAgentClient
from bot.services.skill_registry import SkillRegistry
from bot.services.web_search import WebSearchService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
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
        self._guilds_synced = False
        self.llm = LLMAgentClient(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            model=settings.llm_model,
            reasoning_effort=settings.llm_reasoning_effort,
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
        self.memory = ChannelMemory(max_messages=settings.memory_window_size)

    async def _sync_guild_commands(self, guild: discord.Guild) -> None:
        try:
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            logger.info("Slash commands tersinkronisasi instan ke server %s: %d perintah", guild.name, len(synced))
        except discord.Forbidden:
            logger.warning(
                "Gagal sync slash commands ke server %s (403 Forbidden). "
                "Undang ulang bot dengan mencentang scope 'bot' DAN 'applications.commands'.",
                guild.name,
            )
        except Exception as exc:
            logger.warning("Gagal sync slash commands ke server %s: %s", guild.name, exc)

    async def setup_hook(self) -> None:
        for ext in COGS:
            await self.load_extension(ext)
            logger.info("Cog dimuat: %s", ext)

        # Load cached/local skills and sync from public GitHub repos if cache is empty or stale
        self.skills.load_from_disk()
        sync_status = await self.skills.sync(force=False)
        logger.info("Skill Registry siap: %d skill aktif (%s)", self.skills.count, sync_status)

        # Sync global commands as fallback
        synced = await self.tree.sync()
        logger.info("Slash commands global tersinkronisasi: %d perintah", len(synced))

        # Connect Lavalink in background so wavelink retries never block Discord gateway login
        music_cog = self.get_cog("MusicCog")
        if music_cog is not None:
            music_cog.start_lavalink_background()  # type: ignore[attr-defined]

    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self._sync_guild_commands(guild)

    async def on_ready(self) -> None:
        activity = discord.Activity(
            type=discord.ActivityType.listening,
            name="musik & jaga server | /ask",
        )
        await self.change_presence(status=discord.Status.online, activity=activity)
        if not self._guilds_synced:
            self._guilds_synced = True
            for guild in self.guilds:
                await self._sync_guild_commands(guild)
        if self.user:
            logger.info(
                "Yume aktif sebagai %s (ID: %s) di %d server",
                self.user,
                self.user.id,
                len(self.guilds),
            )


def main() -> None:
    settings = Settings.from_env()
    settings.validate_runtime()
    bot = ProactiveBot(settings)
    bot.run(settings.discord_token)


if __name__ == "__main__":
    main()
