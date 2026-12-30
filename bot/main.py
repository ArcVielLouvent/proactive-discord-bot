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
# Silence verbose font/PDF library INFO logs so container logs stay readable
for _noisy in ("fontTools", "fontTools.subset", "weasyprint", "PIL"):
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
        self._guild_synced = False
        self.llm = LLMAgentClient(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            model=settings.llm_model,
            reasoning_effort=settings.llm_reasoning_effort,
            fallback_models=settings.llm_fallback_models,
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
            synced_guild = await self.tree.sync(guild=guild)
            logger.info(
                "Slash commands guild '%s' (%s) aktif instan: %d perintah",
                guild.name,
                guild.id,
                len(synced_guild),
            )
        except discord.Forbidden:
            logger.error(
                "Gagal sync slash commands di server '%s' (%s): Missing Access (403). "
                "Undang ulang bot via OAuth2 dengan scope 'bot' DAN 'applications.commands' dicentang!",
                guild.name,
                guild.id,
            )
        except Exception as exc:
            logger.warning("Gagal sync slash commands untuk server '%s': %s", guild.name, exc)

    async def setup_hook(self) -> None:
        for ext in COGS:
            await self.load_extension(ext)
            logger.info("Cog dimuat: %s", ext)

        self.skills.load_from_disk()
        sync_status = await self.skills.sync(force=False)
        logger.info("Skill Registry siap: %d skill aktif (%s)", self.skills.count, sync_status)

        synced = await self.tree.sync()
        logger.info("Slash commands global tersinkronisasi: %d perintah", len(synced))

        music_cog = self.get_cog("MusicCog")
        if music_cog is not None:
            music_cog.start_lavalink_background()  # type: ignore[attr-defined]

    async def on_ready(self) -> None:
        activity = discord.Activity(
            type=discord.ActivityType.listening,
            name="musik & jaga server | /ask",
        )
        await self.change_presence(status=discord.Status.online, activity=activity)
        if self.user:
            logger.info(
                "%s aktif sebagai %s (ID: %s) di %d server (LLM: %s, fallback: %s)",
                self.settings.bot_name,
                self.user,
                self.user.id,
                len(self.guilds),
                self.settings.llm_model,
                ", ".join(self.settings.llm_fallback_models) or "-",
            )
        if not self._guild_synced:
            self._guild_synced = True
            for guild in self.guilds:
                await self._sync_guild_commands(guild)

    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self._sync_guild_commands(guild)


def main() -> None:
    settings = Settings.from_env()
    settings.validate_runtime()
    bot = ProactiveBot(settings)
    bot.run(settings.discord_token)


if __name__ == "__main__":
    main()
