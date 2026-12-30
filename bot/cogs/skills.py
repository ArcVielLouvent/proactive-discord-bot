from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

if TYPE_CHECKING:
    from bot.main import ProactiveBot


class SkillsCog(
    commands.GroupCog,
    group_name="skills",
    group_description="Kelola dan lihat daftar skill Yume dari repo GitHub publik.",
):
    """Slash commands to inspect, search, sync, and add public GitHub skill repositories."""

    def __init__(self, bot: ProactiveBot) -> None:
        super().__init__()
        self.bot = bot

    @app_commands.command(name="list", description="Lihat atau cari skill yang tersedia dari repo GitHub publik.")
    @app_commands.describe(query="Kata kunci opsional (mis. docx, pdf, design, debugging)")
    async def skills_list(self, interaction: discord.Interaction, query: str = "") -> None:
        await interaction.response.defer()
        if not self.bot.skills.all_skills():
            await self.bot.skills.sync()

        matched = self.bot.skills.search_skills(query, limit=25)
        if not matched:
            await interaction.followup.send(f"Aku nggak nemu skill yang cocok dengan kata kunci `{query}`.")
            return

        total = len(self.bot.skills.all_skills())
        header = (
            f"**Skill cocok untuk `{query}`** ({len(matched)} hasil dari {total} total skill):"
            if query.strip()
            else f"**Daftar Skill Yume** (menampilkan {len(matched)} dari {total} skill tersinkronisasi):"
        )
        lines = [f"- **`{s.name}`** (`{s.repo}`): {s.description[:110]}" for s in matched]
        body = f"{header}\n" + "\n".join(lines)
        await interaction.followup.send(body[:1950])

    @app_commands.command(name="info", description="Lihat detail sebuah skill dan tautan sumber GitHub-nya.")
    @app_commands.describe(skill_name="Nama skill (mis. docx, xlsx, pptx, brainstorming)")
    async def skills_info(self, interaction: discord.Interaction, skill_name: str) -> None:
        await interaction.response.defer()
        if not self.bot.skills.all_skills():
            await self.bot.skills.sync()

        entry = self.bot.skills.get_skill(skill_name)
        if not entry:
            await interaction.followup.send(
                f"Skill `{skill_name}` belum ditemukan. Coba cek pakai `/skills list` ya."
            )
            return

        resources = ", ".join(f"`{r}`" for r in entry.resource_files[:10]) or "-"
        preview = entry.instructions[:500].strip()
        if len(entry.instructions) > 500:
            preview += "..."

        embed = discord.Embed(
            title=f"Skill: {entry.name}",
            description=entry.description[:400],
            url=entry.github_url,
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Sumber Repo", value=f"`{entry.repo}` (branch `{entry.branch}`)", inline=True)
        embed.add_field(name="File Referensi", value=resources[:1000], inline=False)
        embed.add_field(name="Cuplikan Instruksi", value=f"```\n{preview[:900]}\n```", inline=False)
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="sync", description="Sinkronkan ulang semua skill terbaru dari repo GitHub publik.")
    async def skills_sync(self, interaction: discord.Interaction) -> None:
        if isinstance(interaction.user, discord.Member) and not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                "Hanya admin dengan izin `Manage Server` yang bisa memicu sinkronisasi paksa ya.",
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        counts = await self.bot.skills.sync(force=True)
        lines = [f"- `{repo}`: **{count} skill**" for repo, count in counts.items()]
        total = len(self.bot.skills.all_skills())
        await interaction.followup.send(
            f"Sinkronisasi selesai! Total **{total} skill** siap aku pakai:\n" + "\n".join(lines)
        )

    @app_commands.command(
        name="add_repo",
        description="Tambahkan repositori skill GitHub publik baru secara langsung.",
    )
    @app_commands.describe(repo_spec="Format: owner/repo:branch:subdir (contoh: anthropics/skills:main:skills)")
    async def skills_add_repo(self, interaction: discord.Interaction, repo_spec: str) -> None:
        if isinstance(interaction.user, discord.Member) and not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                "Hanya admin dengan izin `Manage Server` yang bisa menambahkan repo skill baru ya.",
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        try:
            spec, count = await self.bot.skills.add_repo(repo_spec)
        except ValueError as exc:
            await interaction.followup.send(f"Format repo tidak valid: {exc}")
            return

        await interaction.followup.send(
            f"Sip! Repo publik `{spec.full_name}` (path `{spec.subdir or '/'}`) berhasil dihubungkan "
            f"dengan **{count} skill**."
        )


async def setup(bot: ProactiveBot) -> None:
    await bot.add_cog(SkillsCog(bot))
