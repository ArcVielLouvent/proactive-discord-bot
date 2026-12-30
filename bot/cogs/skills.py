from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from bot.services.llm import split_discord_message

if TYPE_CHECKING:
    from bot.main import ProactiveBot


class SkillsCog(commands.Cog):
    """Slash commands to inspect and sync Yume's public GitHub Agent Skills."""

    skills_group = app_commands.Group(
        name="skills",
        description="Lihat, cek detail, atau sinkronkan skill Yume dari repo GitHub publik.",
    )

    def __init__(self, bot: ProactiveBot) -> None:
        self.bot = bot

    @skills_group.command(name="list", description="Lihat daftar skill yang terintegrasi di Yume.")
    @app_commands.describe(query="Kata kunci filter opsional (mis. docx, pdf, design)")
    async def slash_list(self, interaction: discord.Interaction, query: str = "") -> None:
        matched = self.bot.skills.list_skills(query)
        if not matched:
            msg = (
                f"Belum ada skill yang cocok dengan `{query}`."
                if query
                else "Belum ada skill yang termuat. Jalankan `/skills sync` untuk menarik dari GitHub."
            )
            await interaction.response.send_message(msg, ephemeral=True)
            return

        grouped: dict[str, list[str]] = defaultdict(list)
        for sk in matched:
            short = sk.description[:95] + ("..." if len(sk.description) > 95 else "")
            grouped[sk.source_repo].append(f"• **`{sk.skill_id}`** — {short}")

        sections = [f"**Daftar Skill Yume ({len(matched)} skill):**"]
        for repo, items in grouped.items():
            sections.append(f"\n**__{repo}__**\n" + "\n".join(items))

        chunks = split_discord_message("\n".join(sections))
        await interaction.response.send_message(chunks[0])
        for extra in chunks[1:]:
            await interaction.followup.send(extra)

    @skills_group.command(name="info", description="Lihat detail & file pendukung dari sebuah skill.")
    @app_commands.describe(skill_name="Nama atau ID skill (mis. docx, pptx, xlsx, pdf)")
    async def slash_info(self, interaction: discord.Interaction, skill_name: str) -> None:
        sk = self.bot.skills.get_skill(skill_name)
        if sk is None:
            await interaction.response.send_message(
                f"Aku nggak nemu skill `{skill_name}`. Cek daftarnya pakai `/skills list` ya.",
                ephemeral=True,
            )
            return

        resources = ", ".join(f"`{r}`" for r in sk.resources[:15]) if sk.resources else "*(tidak ada)*"
        text = (
            f"**Skill:** `{sk.skill_id}` ({sk.name})\n"
            f"**Sumber:** `{sk.source_repo}` (<{sk.source_url}>)\n"
            f"**Deskripsi:** {sk.description}\n"
            f"**File Pendukung:** {resources}"
        )
        await interaction.response.send_message(text)

    @skills_group.command(name="sync", description="Sinkronkan ulang skill terbaru dari repo GitHub publik.")
    async def slash_sync(self, interaction: discord.Interaction) -> None:
        if interaction.guild and isinstance(interaction.user, discord.Member):
            if not interaction.user.guild_permissions.manage_guild:
                await interaction.response.send_message(
                    "Maaf ya, hanya admin dengan izin `Manage Server` yang bisa sinkronisasi ulang skill.",
                    ephemeral=True,
                )
                return

        await interaction.response.defer()
        results = await self.bot.skills.sync(force=True)
        lines = [f"• `{repo}`: {status}" for repo, status in results.items()]
        summary = (
            f"Sinkronisasi skill selesai! Total **{self.bot.skills.count} skill** aktif:\n"
            + ("\n".join(lines) if lines else "*(tidak ada sumber repo dikonfigurasi)*")
        )
        await interaction.followup.send(summary)


async def setup(bot: ProactiveBot) -> None:
    await bot.add_cog(SkillsCog(bot))
