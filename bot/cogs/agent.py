from __future__ import annotations

import asyncio
import io
import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.services.file_generator import ALLOWED_EXTENSIONS, create_file
from bot.services.llm import (
    build_system_prompt,
    serialize_assistant_tool_message,
    split_discord_message,
)
from bot.services.visual_assets import (
    AssetWorkspace,
    create_banner_illustration,
    create_chart_asset,
    search_and_download_images,
)
from bot.services.web_search import format_search_results
from bot.ui.confirm_view import ConfirmActionView
from bot.ui.music_view import TrackDisambiguationView

if TYPE_CHECKING:
    from bot.cogs.moderation import ModerationCog
    from bot.cogs.music import MusicCog
    from bot.cogs.proactive import ProactiveCog
    from bot.main import ProactiveBot

logger = logging.getLogger(__name__)

_EXT_TO_SKILL = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".pptx": "pptx",
    ".xlsx": "xlsx",
    ".html": "frontend-design",
}


def _strip_bot_mention(content: str, bot_id: int | None, bot_name: str = "Yume") -> str:
    cleaned = content or ""
    if bot_id:
        cleaned = re.sub(rf"<@!?{bot_id}>", "", cleaned)
    if bot_name:
        cleaned = re.sub(rf"^\s*@?{re.escape(bot_name)}(?:[,:\s]+|$)", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def _matches_name_call(content: str, bot_name: str) -> bool:
    if not content or not bot_name:
        return False
    return bool(re.match(rf"^\s*@?{re.escape(bot_name)}(?:[,:\s]+|$)", content, flags=re.IGNORECASE))


class AgentCog(commands.Cog):
    """Yume's LLM tool-calling orchestrator for Skills, Visual Docs, Q&A, Search, Music NLP, and Server Mgmt."""

    def __init__(self, bot: ProactiveBot) -> None:
        self.bot = bot

    async def _send_reply(
        self,
        *,
        channel: discord.abc.Messageable,
        reply_to: discord.Message | None,
        content: str,
        file: discord.File | None = None,
        view: discord.ui.View | None = None,
    ) -> discord.Message | None:
        chunks = split_discord_message(content)
        last_msg: discord.Message | None = None

        for idx, chunk in enumerate(chunks):
            is_last = idx == len(chunks) - 1
            kwargs: dict[str, Any] = {"content": chunk}
            if is_last and file is not None:
                kwargs["file"] = file
            if is_last and view is not None:
                kwargs["view"] = view

            if idx == 0 and reply_to is not None:
                try:
                    last_msg = await reply_to.reply(**kwargs)
                except discord.HTTPException:
                    last_msg = await channel.send(**kwargs)
            else:
                last_msg = await channel.send(**kwargs)

        if last_msg is not None and isinstance(view, (ConfirmActionView, TrackDisambiguationView)):
            view.message = last_msg
        return last_msg

    async def _summarize_channel(
        self,
        *,
        channel: discord.abc.Messageable,
        limit: int,
        output_format: str,
        filename: str,
        focus: str,
    ) -> tuple[str, discord.File | None]:
        clamped = max(10, min(100, limit))
        lines: list[str] = []
        async for msg in channel.history(limit=clamped):
            if msg.content.strip():
                ts = msg.created_at.strftime("%Y-%m-%d %H:%M")
                lines.append(f"[{ts}] {msg.author.display_name}: {msg.content.strip()[:400]}")

        if not lines:
            return "Belum ada riwayat pesan teks yang bisa aku rangkum di channel ini.", None

        lines.reverse()
        transcript = "\n".join(lines)[:12000]
        focus_instruction = f" Fokuskan ringkasan pada: {focus}." if focus else ""
        prompt = (
            "Rangkum diskusi Discord berikut secara terstruktur dalam Markdown dengan bagian: "
            "# Ringkasan Diskusi, ## Poin Utama, ## Keputusan / Kesimpulan, dan ## Action Items."
            f"{focus_instruction}\n\nTranskrip:\n{transcript}"
        )
        summary_msg = await self.bot.llm.complete(
            [
                {
                    "role": "system",
                    "content": "Kamu adalah Yume, notulis yang ramah, ringkas, objektif, dan terstruktur.",
                },
                {"role": "user", "content": prompt},
            ],
            use_tools=False,
        )
        summary_text = (summary_msg.content or "Ringkasan belum tersedia.").strip()

        if output_format == "chat":
            return summary_text, None

        ext = f".{output_format}"
        raw_name = filename.strip() if filename else f"ringkasan_channel{ext}"
        if Path(raw_name).suffix.lower() in ALLOWED_EXTENSIONS:
            target_name = f"{Path(raw_name).stem}{ext}"
        else:
            target_name = f"{raw_name}{ext}"

        generated = await asyncio.to_thread(
            create_file,
            target_name,
            summary_text,
            title="Ringkasan Diskusi Channel",
            subtitle=f"Dirangkum dari {len(lines)} pesan terakhir",
            author=f"Notulen otomatis oleh {self.bot.settings.bot_name}",
            theme="modern_navy",
        )
        dfile = discord.File(fp=io.BytesIO(generated.content_bytes), filename=generated.filename)
        return (
            f"Ini ya! Ringkasan dari **{len(lines)} pesan terakhir** sudah aku siapkan (`{generated.filename}`):",
            dfile,
        )

    async def run_agent(
        self,
        *,
        guild: discord.Guild | None,
        channel: discord.abc.Messageable,
        author: discord.abc.User,
        user_text: str,
        reply_to: discord.Message | None = None,
        proactive_prefix: str = "",
    ) -> None:
        channel_id = getattr(channel, "id", 0)
        history = self.bot.memory.get(channel_id)
        system_prompt = build_system_prompt(self.bot.skills.build_catalog_prompt())

        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        messages.extend(history)
        messages.append({"role": "user", "content": f"[{author.display_name}]: {user_text}"})

        music_cog: MusicCog | None = self.bot.get_cog("MusicCog")  # type: ignore[assignment]
        mod_cog: ModerationCog | None = self.bot.get_cog("ModerationCog")  # type: ignore[assignment]

        workspace = AssetWorkspace()
        loaded_skills: list[str] = []
        auto_guided_once = False

        try:
            for iteration in range(self.bot.settings.max_tool_iterations):
                assistant_msg = await self.bot.llm.complete(messages, use_tools=True)

                if not assistant_msg.tool_calls:
                    final_text = (assistant_msg.content or "Maaf ya, aku belum nemu respons yang pas.").strip()
                    if proactive_prefix:
                        final_text = f"{proactive_prefix}\n\n{final_text}"
                    self.bot.memory.add(channel_id, "user", user_text)
                    self.bot.memory.add(channel_id, "assistant", final_text)
                    await self._send_reply(channel=channel, reply_to=reply_to, content=final_text)
                    return

                messages.append(serialize_assistant_tool_message(assistant_msg))

                for tc in assistant_msg.tool_calls:
                    fn_name = tc.function.name
                    try:
                        args = json.loads(tc.function.arguments or "{}")
                    except json.JSONDecodeError:
                        args = {}

                    logger.info("Agent tool call [step %d]: %s", iteration + 1, fn_name)

                    if fn_name == "list_skills":
                        matched = self.bot.skills.list_skills(str(args.get("query", "")))
                        tool_out = (
                            "Tidak ada skill yang cocok."
                            if not matched
                            else "\n".join(f"- {sk.skill_id} [{sk.source_repo}]: {sk.description}" for sk in matched)
                        )
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out})

                    elif fn_name == "load_skill":
                        skill_req = str(args.get("skill_name", ""))
                        sk = self.bot.skills.get_skill(skill_req)
                        if sk and sk.skill_id not in loaded_skills:
                            loaded_skills.append(sk.skill_id)
                        skill_text = self.bot.skills.load_skill_instructions(skill_req)
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": skill_text})

                    elif fn_name == "read_skill_resource":
                        resource_text = self.bot.skills.read_skill_resource(
                            str(args.get("skill_name", "")),
                            str(args.get("relative_path", "")),
                        )
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": resource_text})

                    elif fn_name == "sync_skills":
                        if guild and isinstance(author, discord.Member) and not author.guild_permissions.manage_guild:
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": tc.id,
                                    "content": "Ditolak: hanya admin dengan izin Manage Server yang bisa sync skill.",
                                }
                            )
                        else:
                            sync_res = await self.bot.skills.sync(force=True)
                            summary = ", ".join(f"{repo}={status}" for repo, status in sync_res.items())
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": tc.id,
                                    "content": f"Sync selesai ({self.bot.skills.count} skill aktif): {summary}",
                                }
                            )

                    elif fn_name == "search_images":
                        records = await search_and_download_images(
                            str(args.get("query", "")),
                            workspace,
                            count=int(args.get("count", 2)),
                        )
                        if not records:
                            tool_out = (
                                "Tidak ada gambar web yang berhasil diunduh untuk query tersebut. "
                                "Gunakan `create_banner`, `create_chart`, atau inline `<svg>` sebagai visual."
                            )
                        else:
                            tool_out = "Gambar berhasil diunduh ke workspace (siap disematkan via handle):\n" + "\n".join(
                                f"- `{r.asset_ref}` ({r.width}x{r.height}px) — {r.title}" for r in records
                            )
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out})

                    elif fn_name == "create_chart":
                        try:
                            rec = await asyncio.to_thread(
                                create_chart_asset,
                                workspace,
                                filename=str(args.get("filename", "chart.png")),
                                chart_type=str(args.get("chart_type", "bar")),
                                title=str(args.get("title", "Grafik")),
                                labels=list(args.get("labels") or []),
                                datasets=list(args.get("datasets") or []),
                                theme_name=str(args.get("theme", "modern_navy")),
                                x_label=str(args.get("x_label", "")),
                                y_label=str(args.get("y_label", "")),
                            )
                            tool_out = (
                                f"Grafik berhasil dibuat: `{rec.asset_ref}` ({rec.width}x{rec.height}px). "
                                f"Sematkan dengan `<img src=\"{rec.asset_ref}\">` (PDF/HTML), "
                                f"`![{rec.title}]({rec.asset_ref})` (DOCX), atau `image: \"{rec.asset_ref}\"` (PPTX)."
                            )
                        except Exception as exc:
                            tool_out = f"Gagal membuat grafik: {exc}"
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out})

                    elif fn_name == "create_banner":
                        try:
                            rec = await asyncio.to_thread(
                                create_banner_illustration,
                                workspace,
                                filename=str(args.get("filename", "cover_banner.png")),
                                title=str(args.get("title", "Dokumen")),
                                subtitle=str(args.get("subtitle", "")),
                                theme_name=str(args.get("theme", "modern_navy")),
                            )
                            tool_out = (
                                f"Banner cover berhasil dibuat: `{rec.asset_ref}` ({rec.width}x{rec.height}px). "
                                f"Gunakan pada `cover_image: \"{rec.asset_ref}\"` atau `<img src=\"{rec.asset_ref}\">`."
                            )
                        except Exception as exc:
                            tool_out = f"Gagal membuat banner: {exc}"
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out})

                    elif fn_name == "web_search":
                        results = await self.bot.web_search.search(
                            args.get("query", ""),
                            max_results=int(args.get("max_results", 5)),
                        )
                        messages.append(
                            {"role": "tool", "tool_call_id": tc.id, "content": format_search_results(results)}
                        )

                    elif fn_name == "read_webpage":
                        try:
                            page_text = await self.bot.web_search.read_webpage(args.get("url", ""))
                        except Exception as exc:
                            page_text = f"Gagal membaca halaman web: {exc}"
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": page_text})

                    elif fn_name == "generate_file":
                        target_filename = str(args.get("filename", "dokumen.md"))
                        ext = Path(target_filename).suffix.lower()
                        expected_skill = _EXT_TO_SKILL.get(ext)

                        # Hard Skill-First Guardrail: auto-load matching skill once if skipped on rich documents
                        if (
                            not auto_guided_once
                            and expected_skill
                            and expected_skill not in loaded_skills
                            and self.bot.skills.get_skill(expected_skill) is not None
                            and iteration < self.bot.settings.max_tool_iterations - 2
                        ):
                            auto_guided_once = True
                            loaded_skills.append(expected_skill)
                            skill_guide = self.bot.skills.load_skill_instructions(expected_skill)
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": tc.id,
                                    "content": (
                                        f"HOLD: Kamu belum memuat skill `{expected_skill}` sebelum memanggil "
                                        f"`generate_file`! Skill sudah otomatis dimuat di bawah ini. "
                                        f"SEKARANG: (1) panggil `search_images` / `create_chart` / `create_banner` "
                                        f"jika dokumen perlu gambar/grafik agar tampil menarik, lalu (2) panggil ulang "
                                        f"`generate_file` dengan desain lengkap (untuk PDF sangat disarankan memakai "
                                        f"parameter `html` HTML5+CSS3+SVG+gambar `asset://...`, jangan teks polos!).\n\n"
                                        f"{skill_guide}"
                                    ),
                                }
                            )
                            continue

                        generated = await asyncio.to_thread(
                            create_file,
                            filename=target_filename,
                            content=str(args.get("content", "")),
                            html=args.get("html"),
                            title=args.get("title"),
                            subtitle=args.get("subtitle"),
                            author=args.get("author"),
                            theme=str(args.get("theme", "modern_navy")),
                            cover_image=args.get("cover_image"),
                            images=args.get("images"),
                            headers=args.get("headers"),
                            rows=args.get("rows"),
                            sheets=args.get("sheets"),
                            charts=args.get("charts"),
                            slides=args.get("slides"),
                            workspace=workspace,
                        )
                        dfile = discord.File(fp=io.BytesIO(generated.content_bytes), filename=generated.filename)
                        meta_parts = []
                        if loaded_skills:
                            meta_parts.append("Skill aktif: " + ", ".join(f"`{s}`" for s in loaded_skills))
                        if workspace.assets:
                            meta_parts.append(f"Visual tersemat: {len(workspace.assets)} aset")
                        meta_parts.append(f"Engine: `{generated.engine}`")
                        meta_line = f"\n*({' | '.join(meta_parts)})*"

                        reply_text = f"Sudah jadi ya! Ini file `{generated.filename}` untukmu:{meta_line}"
                        self.bot.memory.add(channel_id, "user", user_text)
                        self.bot.memory.add(channel_id, "assistant", reply_text)
                        await self._send_reply(channel=channel, reply_to=reply_to, content=reply_text, file=dfile)
                        return

                    elif fn_name == "summarize_channel_history":
                        text, dfile = await self._summarize_channel(
                            channel=channel,
                            limit=int(args.get("limit", 50)),
                            output_format=str(args.get("output_format", "chat")),
                            filename=str(args.get("filename", "")),
                            focus=str(args.get("focus", "")),
                        )
                        self.bot.memory.add(channel_id, "user", user_text)
                        self.bot.memory.add(channel_id, "assistant", text[:1500])
                        await self._send_reply(channel=channel, reply_to=reply_to, content=text, file=dfile)
                        return

                    elif fn_name == "play_music":
                        if not guild or not isinstance(author, discord.Member) or not music_cog:
                            await self._send_reply(
                                channel=channel,
                                reply_to=reply_to,
                                content="Fitur musik cuma bisa dipakai di dalam server Discord ya.",
                            )
                            return
                        text, view = await music_cog.resolve_and_play(
                            guild=guild,
                            requester=author,
                            query=str(args.get("query", user_text)),
                            raw_url=args.get("raw_url"),
                            artist=str(args.get("artist", "")),
                            track=str(args.get("track", "")),
                            ambiguous=bool(args.get("ambiguous", False)),
                            text_channel=channel,
                        )
                        await self._send_reply(channel=channel, reply_to=reply_to, content=text, view=view)
                        return

                    elif fn_name == "control_music":
                        if not guild or not music_cog:
                            await self._send_reply(
                                channel=channel,
                                reply_to=reply_to,
                                content="Fitur musik hanya tersedia di dalam server ya.",
                            )
                            return
                        text = await music_cog.control_playback(guild, str(args.get("action", "now_playing")))
                        await self._send_reply(channel=channel, reply_to=reply_to, content=text)
                        return

                    elif fn_name in {
                        "create_channel",
                        "delete_channel",
                        "moderate_member",
                        "purge_messages",
                        "manage_member_role",
                    }:
                        if not guild or not isinstance(author, discord.Member) or not mod_cog:
                            await self._send_reply(
                                channel=channel,
                                reply_to=reply_to,
                                content="Aksi kelola server cuma bisa dijalankan di dalam server ya.",
                            )
                            return

                        if fn_name == "create_channel":
                            text, view = mod_cog.prepare_create_channel(
                                guild=guild,
                                actor=author,
                                name=str(args.get("name", "")),
                                channel_type=str(args.get("channel_type", "text")),
                                category_name=str(args.get("category_name", "")),
                                topic=str(args.get("topic", "")),
                            )
                        elif fn_name == "delete_channel":
                            text, view = mod_cog.prepare_delete_channel(
                                guild=guild,
                                actor=author,
                                channel_name_or_id=str(args.get("channel_name_or_id", "")),
                                reason=str(args.get("reason", "")),
                            )
                        elif fn_name == "moderate_member":
                            text, view = mod_cog.prepare_moderate_member(
                                guild=guild,
                                actor=author,
                                action=str(args.get("action", "timeout")),
                                member_query=str(args.get("member_query", "")),
                                duration_minutes=int(args.get("duration_minutes", 10)),
                                reason=str(args.get("reason", "")),
                            )
                        elif fn_name == "purge_messages":
                            text, view = mod_cog.prepare_purge_messages(
                                guild=guild,
                                channel=channel,
                                actor=author,
                                count=int(args.get("count", 10)),
                                reason=str(args.get("reason", "")),
                            )
                        else:
                            text, view = mod_cog.prepare_manage_role(
                                guild=guild,
                                actor=author,
                                action=str(args.get("action", "add")),
                                member_query=str(args.get("member_query", "")),
                                role_name=str(args.get("role_name", "")),
                            )

                        await self._send_reply(channel=channel, reply_to=reply_to, content=text, view=view)
                        return

                    elif fn_name == "get_server_overview":
                        overview = mod_cog.get_server_overview(guild) if (guild and mod_cog) else "Bukan di server."
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": overview})

                    else:
                        messages.append(
                            {"role": "tool", "tool_call_id": tc.id, "content": f"Tool `{fn_name}` tidak dikenal."}
                        )

            final_msg = await self.bot.llm.complete(messages, use_tools=False)
            final_text = (final_msg.content or "Selesai aku proses ya!").strip()
            self.bot.memory.add(channel_id, "user", user_text)
            self.bot.memory.add(channel_id, "assistant", final_text)
            await self._send_reply(channel=channel, reply_to=reply_to, content=final_text)
        finally:
            workspace.cleanup()

    async def answer_proactively(self, message: discord.Message) -> None:
        async with message.channel.typing():
            await self.run_agent(
                guild=message.guild,
                channel=message.channel,
                author=message.author,
                user_text=message.content,
                reply_to=message,
                proactive_prefix="*(Hai, aku lihat pertanyaan ini belum ada yang jawab—aku bantu carikan jawabannya ya!)*",
            )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not self.bot.user:
            return

        proactive_cog: ProactiveCog | None = self.bot.get_cog("ProactiveCog")  # type: ignore[assignment]
        if (
            self.bot.settings.proactive_automod_enabled
            and proactive_cog is not None
            and isinstance(message.author, discord.Member)
            and not message.author.guild_permissions.manage_messages
            and proactive_cog.guard.check_scam(message.content)
        ):
            return

        bot_name = self.bot.settings.bot_name
        is_mentioned = self.bot.user in message.mentions
        is_reply_to_bot = (
            message.reference is not None
            and isinstance(message.reference.resolved, discord.Message)
            and message.reference.resolved.author.id == self.bot.user.id
        )
        is_called_by_name = _matches_name_call(message.content, bot_name)

        if not (is_mentioned or is_reply_to_bot or is_called_by_name):
            return

        user_text = _strip_bot_mention(message.content, self.bot.user.id, bot_name)
        if not user_text:
            await message.reply(
                f"Hai! Aku {bot_name} ✨ Ada yang bisa aku bantu? Kamu bisa minta aku putar musik, "
                "cari info web, bikinin dokumen berdesain + gambar (.pdf/.docx/.pptx/.xlsx), rangkum chat, "
                "atau pakai skill dari GitHub (`/skills list`)."
            )
            return

        logger.info("Agent dipicu oleh %s di #%s: %s", message.author, getattr(message.channel, "name", "dm"), user_text[:100])
        try:
            async with message.channel.typing():
                await self.run_agent(
                    guild=message.guild,
                    channel=message.channel,
                    author=message.author,
                    user_text=user_text,
                    reply_to=message,
                )
        except Exception as exc:
            logger.exception("Error saat menjalankan agent")
            try:
                await message.reply(f"Maaf ya, ada kendala waktu aku memproses permintaanmu: `{exc}`")
            except discord.HTTPException:
                pass

    @commands.command(name="ask")
    async def prefix_ask(self, ctx: commands.Context, *, prompt: str) -> None:
        try:
            async with ctx.typing():
                await self.run_agent(
                    guild=ctx.guild,
                    channel=ctx.channel,
                    author=ctx.author,
                    user_text=prompt,
                    reply_to=ctx.message,
                )
        except Exception as exc:
            logger.exception("Error pada !ask")
            await ctx.reply(f"Maaf ya, ada kendala: `{exc}`")

    @app_commands.command(
        name="ask",
        description="Ngobrol atau minta bantuan Yume (skills, buat dokumen+gambar, web search, musik, kelola server).",
    )
    @app_commands.describe(prompt="Permintaan kamu untuk Yume dalam bahasa alami")
    async def slash_ask(self, interaction: discord.Interaction, prompt: str) -> None:
        await interaction.response.defer()
        if not interaction.channel:
            await interaction.followup.send("Channel tidak valid ya.")
            return
        try:
            await self.run_agent(
                guild=interaction.guild,
                channel=interaction.channel,
                author=interaction.user,
                user_text=prompt,
                reply_to=None,
            )
            await interaction.followup.send("Selesai ya! Balasan Yume sudah dikirim di channel.", ephemeral=True)
        except Exception as exc:
            logger.exception("Error pada /ask")
            await interaction.followup.send(f"Maaf ya, ada kendala: `{exc}`", ephemeral=True)


async def setup(bot: ProactiveBot) -> None:
    await bot.add_cog(AgentCog(bot))
