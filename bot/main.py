from __future__ import annotations

import logging
import discord
from discord.ext import commands

from bot.config import Settings
from bot.services.llm import ChannelMemory, LLMAgentClient
from bot.services.skills import SkillRegistry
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
            repo_specs=settings.skill_repos,
            cache_dir=settings.skills_cache_dir,
            cache_ttl_seconds=settings.skills_cache_ttl_seconds,
            github_token=settings.github_token,
        )
        self.memory = ChannelMemory(max_messages=settings.memory_window_size)

    async def setup_hook(self) -> None:
        try:
            counts = await self.skills.sync()
            logger.info("Skill GitHub siap (%d total): %s", len(self.skills.all_skills()), counts)
        except Exception as exc:
            logger.warning("Sinkronisasi awal skill gagal (akan dicoba ulang saat dibutuhkan): %s", exc)

        for ext in COGS:
            await self.load_extension(ext)
            logger.info("Cog dimuat: %s", ext)

        music_cog = self.get_cog("MusicCog")
        if music_cog is not None:
            await music_cog.connect_lavalink()  # type: ignore[attr-defined]

        synced = await self.tree.sync()
        logger.info("Slash commands tersinkronisasi: %d perintah", len(synced))

    async def on_ready(self) -> None:
        activity = discord.Activity(
            type=discord.ActivityType.listening,
            name="musik & jaga server | /ask",
        )
        await self.change_presence(status=discord.Status.online, activity=activity)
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
