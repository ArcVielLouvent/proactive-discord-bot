from __future__ import annotations

import asyncio
import html as html_lib
import io
import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.services.file_generator import ALLOWED_EXTENSIONS, create_file, create_file_async
from bot.services.llm import (
    build_system_prompt,
    format_llm_error,
    serialize_assistant_tool_message,
    split_discord_message,
)
from bot.services.media import fetch_image, fetch_images_map
from bot.services.web_search import ImageResult, format_image_results, format_search_results
from bot.ui.confirm_view import ConfirmActionView
from bot.ui.music_view import TrackDisambiguationView

if TYPE_CHECKING:
    from bot.cogs.moderation import ModerationCog
    from bot.cogs.music import MusicCog
    from bot.cogs.proactive import ChannelMessage, ProactiveCog
    from bot.main import ProactiveBot

logger = logging.getLogger(__name__)

_MD_IMAGE_URL_RE = re.compile(r"!\[[^\]]*\]\((https?://[^)\s]+)\)")
_HTML_IMG_SRC_RE = re.compile(r"""<img\b[^>]*\bsrc=["'](https?://[^"']+)["']""", re.IGNORECASE)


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


def _collect_doc_image_urls(args: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    for spec in args.get("images") or []:
        if isinstance(spec, dict) and spec.get("url"):
            urls.append(html_lib.unescape(str(spec["url"]).strip()))
    for sl in args.get("slides") or []:
        if isinstance(sl, dict) and sl.get("image_url"):
            urls.append(html_lib.unescape(str(sl["image_url"]).strip()))
    for text_key in ("content", "html_content"):
        raw = str(args.get(text_key) or "")
        for match in _MD_IMAGE_URL_RE.finditer(raw):
            urls.append(html_lib.unescape(match.group(1).strip()))
        for match in _HTML_IMG_SRC_RE.finditer(raw):
            urls.append(html_lib.unescape(match.group(1).strip()))
    return urls


class AgentCog(commands.Cog):
    """Yume's LLM tool-calling orchestrator for Skills, Designed Docs, Proactive Chat, Search, Images, Music, and Mod."""

    def __init__(self, bot: ProactiveBot) -> None:
        self.bot = bot

    def is_direct_trigger(self, message: discord.Message) -> bool:
        """Return True if a Discord message directly mentions, replies to, or calls Yume by name."""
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
        return _matches_name_call(message.content, self.bot.settings.bot_name)

    async def _send_reply(
        self,
        *,
        channel: discord.abc.Messageable,
        reply_to: discord.Message | None,
        content: str,
        file: discord.File | None = None,
        files: list[discord.File] | None = None,
        embeds: list[discord.Embed] | None = None,
        view: discord.ui.View | None = None,
    ) -> discord.Message | None:
        chunks = split_discord_message(content)
        last_msg: discord.Message | None = None

        for idx, chunk in enumerate(chunks):
            is_last = idx == len(chunks) - 1
            kwargs: dict[str, Any] = {"content": chunk}
            if is_last:
                if files:
                    kwargs["files"] = files
                elif file is not None:
                    kwargs["file"] = file
                if embeds:
                    kwargs["embeds"] = embeds
                if view is not None:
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

    async def _send_web_images(
        self,
        *,
        channel: discord.abc.Messageable,
        reply_to: discord.Message | None,
        query: str,
        direct_url: str,
        count: int,
        caption: str,
    ) -> tuple[bool, str]:
        """Download verified web images and attach them natively inside Discord Embeds."""
        target_count = max(1, min(4, count))
        candidates: list[ImageResult] = []
        if direct_url.strip():
            candidates.append(
                ImageResult(
                    title=(caption or "Gambar dari Web")[:120],
                    image_url=direct_url.strip(),
                    source_url=direct_url.strip(),
                )
            )
        elif query.strip():
            candidates = await self.bot.web_search.search_images(query.strip(), max_results=max(target_count * 3, 6))
        else:
            return False, "Parameter `query` atau `url` harus diisi untuk menampilkan gambar."

        if not candidates:
            return False, f"Tidak ada gambar publik yang ditemukan untuk `{query or direct_url}`."

        files: list[discord.File] = []
        embeds: list[discord.Embed] = []
        for idx, cand in enumerate(candidates, start=1):
            if len(files) >= target_count:
                break
            fetched = await fetch_image(
                cand.image_url,
                referer=cand.source_url,
                fallback_url=cand.thumbnail_url,
            )
            if fetched is None:
                continue

            fname = f"gambar_{len(files) + 1}{fetched.extension}"
            files.append(discord.File(fp=io.BytesIO(fetched.data), filename=fname))

            embed_title = (cand.title or query or "Gambar")[:250]
            embed_kwargs: dict[str, Any] = {
                "title": embed_title,
                "color": discord.Color.from_rgb(14, 165, 233),
            }
            if caption and len(embeds) == 0:
                embed_kwargs["description"] = caption[:300]
            if cand.source_url.startswith(("http://", "https://")):
                embed_kwargs["url"] = cand.source_url

            embed = discord.Embed(**embed_kwargs)
            embed.set_image(url=f"attachment://{fname}")
            if fetched.width and fetched.height:
                embed.set_footer(text=f"{fetched.width}x{fetched.height}px • Sumber web terverifikasi")
            embeds.append(embed)

        if not files:
            return (
                False,
                f"Ditemukan {len(candidates)} kandidat gambar untuk `{query or direct_url}`, "
                "tetapi semuanya gagal diunduh (host memblokir akses atau bukan gambar valid). "
                "Coba kata kunci lain yang lebih umum.",
            )

        reply_label = (
            f"Ini dia gambar untuk **{query or 'link tersebut'}**:"
            if len(files) == 1
            else f"Ini dia **{len(files)} gambar** untuk **{query or 'link tersebut'}**:"
        )
        try:
            await self._send_reply(
                channel=channel,
                reply_to=reply_to,
                content=reply_label,
                files=files,
                embeds=embeds,
            )
            return True, reply_label
        except discord.Forbidden:
            return (
                False,
                "Gagal mengirim gambar karena aku belum punya izin **`Attach Files`** atau **`Embed Links`** "
                "di channel ini.",
            )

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

        generated = await create_file_async(
            target_name,
            summary_text,
            title="Ringkasan Diskusi Channel",
            subtitle=f"Rangkuman otomatis dari {len(lines)} pesan terakhir",
            theme="ocean",
        )
        dfile = discord.File(fp=io.BytesIO(generated.content_bytes), filename=generated.filename)
        return (
            f"Ini ya! Ringkasan dari **{len(lines)} pesan terakhir** sudah aku siapkan (`{generated.filename}`):",
            dfile,
        )

    async def maybe_chime_in(
        self,
        *,
        channel: discord.abc.Messageable,
        recent_messages: list[ChannelMessage],
        trigger_message: discord.Message,
    ) -> str | None:
        """Evaluate live channel conversation and naturally join in without being tagged, or stay silent ([PASS])."""
        bot_name = self.bot.settings.bot_name
        channel_name = getattr(channel, "name", "general")
        transcript_lines = [
            f"{'[KAMU - ' + bot_name + ']' if m.is_bot else m.author_name}: {m.content}"
            for m in recent_messages[-12:]
        ]
        transcript = "\n".join(transcript_lines)

        chime_system = (
            f"Namamu adalah {bot_name}, anggota sekaligus asisten cewek yang hangat, seru, nyambung, dan ramah di server Discord ini.\n"
            f"Saat ini kamu sedang menyimak obrolan santai di channel #{channel_name} TANPA di-tag.\n\n"
            "Tugasmu:\n"
            "1. Nilai apakah momen ini pas buat kamu ikut nimbrung berdiskusi bersama.\n"
            "2. Jika obrolan sedang seru/relevan (membahas topik menarik, bertukar opini, tanya sesuatu, curhat santai, "
            "atau seseorang merespons/melanjutkan obrolan denganmu), ikut nimbrung secara NATURAL seperti teman satu server:\n"
            "   - Gunakan 'aku' dan bahasa santai-sopan yang cocok dengan vibe chat (Bahasa Indonesia / ikuti bahasa mereka).\n"
            "   - Singkat dan pas (1–3 kalimat saja, jangan ceramah panjang lebar).\n"
            "   - DILARANG keras memulai dengan kalimat kaku seperti 'Halo, aku lihat kalian sedang membahas...' atau 'Sebagai AI...'. "
            "Langsung sambung saja ke topik yang sedang dibicarakan.\n"
            "3. Jika obrolan tidak butuh komentar (misalnya urusan privat antar 2 orang, inside joke yang tidak jelas konteksnya, "
            "hanya basa-basi kosong, atau kamu tidak punya hal berguna/menarik untuk ditambahkan), "
            "WAJIB balas HANYA dengan satu token persis: `[PASS]` (tanpa teks tambahan apa pun)."
        )

        response_msg = await self.bot.llm.complete(
            [
                {"role": "system", "content": chime_system},
                {
                    "role": "user",
                    "content": (
                        f"Percakapan terbaru di #{channel_name}:\n"
                        f"{transcript}\n\n"
                        "Tulis tanggapan nimbrung singkat yang natural, atau balas persis `[PASS]` jika sebaiknya diam:"
                    ),
                },
            ],
            use_tools=False,
        )

        raw_reply = (response_msg.content or "").strip()
        if not raw_reply or "[pass]" in raw_reply.lower():
            logger.info("Yume memilih [PASS] (diam) di #%s", channel_name)
            return None

        cleaned_reply = re.sub(
            rf"^(?:\[?{re.escape(bot_name)}\]?\s*:\s*)",
            "",
            raw_reply,
            flags=re.IGNORECASE,
        ).strip()
        if not cleaned_reply or "[pass]" in cleaned_reply.lower():
            return None

        try:
            async with channel.typing():
                await channel.send(cleaned_reply[:1950])
        except discord.HTTPException as exc:
            logger.warning("Gagal mengirim pesan nimbrung di #%s: %s", channel_name, exc)
            return None

        channel_id = getattr(channel, "id", 0)
        self.bot.memory.add(channel_id, "user", f"[{trigger_message.author.display_name}]: {trigger_message.content}")
        self.bot.memory.add(channel_id, "assistant", cleaned_reply)
        logger.info("Yume ikut nimbrung di #%s: %s", channel_name, cleaned_reply[:90])
        return cleaned_reply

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

        active_skills: list[str] = self.bot.skills.detect_relevant_skills(user_text, max_skills=2)
        preloaded_prompt = self.bot.skills.build_preloaded_skills_prompt(active_skills) if active_skills else ""
        if active_skills:
            logger.info("Skill dimuat otomatis untuk permintaan ini: %s", ", ".join(active_skills))

        system_prompt = build_system_prompt(
            skill_catalog=self.bot.skills.build_catalog_prompt(),
            preloaded_skills=preloaded_prompt,
        )

        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        messages.extend(history)
        messages.append({"role": "user", "content": f"[{author.display_name}]: {user_text}"})

        music_cog: MusicCog | None = self.bot.get_cog("MusicCog")  # type: ignore[assignment]
        mod_cog: ModerationCog | None = self.bot.get_cog("ModerationCog")  # type: ignore[assignment]
        proactive_cog: ProactiveCog | None = self.bot.get_cog("ProactiveCog")  # type: ignore[assignment]

        # Track thumbnail/source hints from search_images so document image downloads succeed reliably
        image_fallbacks: dict[str, str] = {}
        image_referers: dict[str, str] = {}

        for _ in range(self.bot.settings.max_tool_iterations):
            assistant_msg = await self.bot.llm.complete(messages, use_tools=True)

            if not assistant_msg.tool_calls:
                final_text = (assistant_msg.content or "Maaf ya, aku belum nemu respons yang pas.").strip()
                if proactive_prefix:
                    final_text = f"{proactive_prefix}\n\n{final_text}"
                self.bot.memory.add(channel_id, "user", user_text)
                self.bot.memory.add(channel_id, "assistant", final_text)
                await self._send_reply(channel=channel, reply_to=reply_to, content=final_text)
                if proactive_cog is not None:
                    proactive_cog.notify_direct_bot_reply(channel_id, final_text)
                return

            messages.append(serialize_assistant_tool_message(assistant_msg))

            for tc in assistant_msg.tool_calls:
                fn_name = tc.function.name
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}

                if fn_name == "list_skills":
                    matched = self.bot.skills.list_skills(str(args.get("query", "")))
                    if not matched:
                        tool_out = "Tidak ada skill yang cocok."
                    else:
                        tool_out = "\n".join(
                            f"- {sk.skill_id} [{sk.source_repo}]: {sk.description}" for sk in matched
                        )
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out})

                elif fn_name == "load_skill":
                    skill_name = str(args.get("skill_name", ""))
                    if skill_name and skill_name not in active_skills and self.bot.skills.get_skill(skill_name):
                        active_skills.append(skill_name)
                    skill_text = self.bot.skills.load_skill_instructions(skill_name)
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

                elif fn_name == "web_search":
                    results = await self.bot.web_search.search(
                        args.get("query", ""),
                        max_results=int(args.get("max_results", 5)),
                    )
                    messages.append(
                        {"role": "tool", "tool_call_id": tc.id, "content": format_search_results(results)}
                    )

                elif fn_name == "search_images":
                    img_results = await self.bot.web_search.search_images(
                        args.get("query", ""),
                        max_results=int(args.get("max_results", 4)),
                    )
                    for ir in img_results:
                        if ir.thumbnail_url:
                            image_fallbacks[ir.image_url] = ir.thumbnail_url
                        if ir.source_url:
                            image_referers[ir.image_url] = ir.source_url
                    messages.append(
                        {"role": "tool", "tool_call_id": tc.id, "content": format_image_results(img_results)}
                    )

                elif fn_name == "send_web_image":
                    sent_ok, status_msg = await self._send_web_images(
                        channel=channel,
                        reply_to=reply_to,
                        query=str(args.get("query", "")),
                        direct_url=str(args.get("url", "")),
                        count=int(args.get("count", 1)),
                        caption=str(args.get("caption", "")),
                    )
                    if sent_ok:
                        self.bot.memory.add(channel_id, "user", user_text)
                        self.bot.memory.add(channel_id, "assistant", status_msg)
                        if proactive_cog is not None:
                            proactive_cog.notify_direct_bot_reply(channel_id, status_msg)
                        return
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": status_msg})

                elif fn_name == "read_webpage":
                    try:
                        page_text = await self.bot.web_search.read_webpage(args.get("url", ""))
                    except Exception as exc:
                        page_text = f"Gagal membaca halaman web: {exc}"
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": page_text})

                elif fn_name == "generate_file":
                    doc_urls = _collect_doc_image_urls(args)
                    image_map = await fetch_images_map(
                        doc_urls,
                        max_images=8,
                        fallbacks=image_fallbacks,
                        referers=image_referers,
                    )
                    generated = await asyncio.to_thread(
                        create_file,
                        filename=str(args.get("filename", "dokumen.pdf")),
                        content=str(args.get("content", "")),
                        title=args.get("title"),
                        subtitle=args.get("subtitle"),
                        theme=args.get("theme"),
                        html_content=args.get("html_content"),
                        headers=args.get("headers"),
                        rows=args.get("rows"),
                        sheets=args.get("sheets"),
                        slides=args.get("slides"),
                        images=args.get("images"),
                        charts=args.get("charts"),
                        image_map=image_map,
                    )
                    dfile = discord.File(fp=io.BytesIO(generated.content_bytes), filename=generated.filename)

                    meta_parts: list[str] = []
                    if active_skills:
                        meta_parts.append(f"Skill: `{'`, `'.join(active_skills)}`")
                    if generated.theme:
                        meta_parts.append(f"Tema: `{generated.theme}`")
                    if generated.engine:
                        meta_parts.append(f"Engine: `{generated.engine}`")
                    if generated.embedded_images > 0:
                        meta_parts.append(f"Gambar: {generated.embedded_images}")
                    elif doc_urls:
                        meta_parts.append("Gambar: 0 (host sumber gagal diunduh)")
                    if generated.embedded_charts > 0:
                        meta_parts.append(f"Grafik: {generated.embedded_charts}")
                    meta_line = f"\n*({' | '.join(meta_parts)})*" if meta_parts else ""

                    reply_text = f"Sudah jadi ya! Ini file `{generated.filename}` untukmu:{meta_line}"
                    self.bot.memory.add(channel_id, "user", user_text)
                    self.bot.memory.add(channel_id, "assistant", reply_text)
                    await self._send_reply(channel=channel, reply_to=reply_to, content=reply_text, file=dfile)
                    if proactive_cog is not None:
                        proactive_cog.notify_direct_bot_reply(channel_id, reply_text)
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
                    if proactive_cog is not None:
                        proactive_cog.notify_direct_bot_reply(channel_id, text[:300])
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
        if proactive_cog is not None:
            proactive_cog.notify_direct_bot_reply(channel_id, final_text)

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

        if not self.is_direct_trigger(message):
            return

        bot_name = self.bot.settings.bot_name
        user_text = _strip_bot_mention(message.content, self.bot.user.id, bot_name)
        if not user_text:
            await message.reply(
                f"Hai! Aku {bot_name} ✨ Ada yang bisa aku bantu? Kamu bisa minta aku putar musik, "
                "tampilkan gambar dari web, cari info, bikinin dokumen berdesain (.pdf/.docx/.xlsx/.pptx), "
                "rangkum chat, atau pakai skill dari GitHub (`/skills list`)."
            )
            return

        logger.info(
            "Agent dipicu oleh %s di #%s: %s",
            message.author,
            getattr(message.channel, "name", "dm"),
            user_text[:100],
        )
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
                await message.reply(format_llm_error(exc))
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
            await ctx.reply(format_llm_error(exc))

    @app_commands.command(
        name="ask",
        description="Ngobrol atau minta bantuan Yume (gambar web, skills, dokumen, search, musik, kelola server).",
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
            await interaction.followup.send(format_llm_error(exc), ephemeral=True)


async def setup(bot: ProactiveBot) -> None:
    await bot.add_cog(AgentCog(bot))
