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

from bot.services.artifact_store import create_any_file_async
from bot.services.doc_reader import MAX_UPLOAD_BYTES, ParsedDocument, parse_document_bytes
from bot.services.file_generator import ALLOWED_EXTENSIONS, create_file_async
from bot.services.llm import (
    AGENT_TOOLS,
    build_multimodal_user_message,
    build_system_prompt,
    format_user_friendly_llm_error,
    serialize_assistant_tool_message,
    split_discord_message,
)
from bot.services.media import fetch_image, render_learning_card_png
from bot.services.music_resolver import extract_url, is_direct_music_url
from bot.services.rag_memory import make_discord_scope
from bot.services.web_search import format_image_results, format_search_results
from bot.ui.confirm_view import ConfirmActionView
from bot.ui.music_view import TrackDisambiguationView

if TYPE_CHECKING:
    from bot.cogs.moderation import ModerationCog
    from bot.cogs.music import MusicCog
    from bot.cogs.proactive import ChannelMessage, ProactiveCog
    from bot.main import ProactiveBot

logger = logging.getLogger(__name__)

_CURRENT_CHANNEL_ALIASES = {"", "current", "this", "ini", "channel ini", "disini", "di sini"}

_MUSIC_PLAY_VERB_RE = re.compile(
    r"\b(mainkan|mainin|putar|putarkan|putarin|play|setel|stel|nyalain|nyalakan|dengerin|dengarkan|queue|antre|antrean|playlist|lagu|musik)\b",
    re.IGNORECASE,
)
_LEADING_PLAY_CMD_RE = re.compile(
    r"^(?:tolong\s+|coba\s+|bisa\s+)?(?:mainkan|mainin|putar|putarkan|putarin|play|setel|stel)\s+(?:lagu\s+|musik\s+|track\s+)?(.+)$",
    re.IGNORECASE,
)
_NON_PLAY_URL_INTENT_RE = re.compile(
    r"\b(rangkum|ringkas|baca|transkrip|jelaskan|analisis|simpan|catat|siapa|apa isi|tentang apa|download|unduh)\b",
    re.IGNORECASE,
)
_NON_MUSIC_IDIOM_RE = re.compile(
    r"\b(peran|roleplay|karakter|otak|balik|arah|pdf|docx|pptx|excel|kode|script|skrip|channel|server)\b",
    re.IGNORECASE,
)
_PLAY_CHOICE_HINT_RE = re.compile(r"\b(opsi|pilihan|pilih|beberapa|kandidat)\b", re.IGNORECASE)

_MUSIC_CONTROL_SHORTCUTS: dict[str, set[str]] = {
    "stop": {
        "stop",
        "berhenti",
        "hentikan",
        "stop musik",
        "stop lagu",
        "berhenti main",
        "hentikan musik",
        "hentikan lagu",
        "matikan musik",
        "matikan lagu",
        "keluar vc",
        "keluar voice",
        "leave",
    },
    "skip": {
        "skip",
        "skip lagu",
        "skip musik",
        "lewat",
        "lewati",
        "lewati lagu",
        "next",
        "next lagu",
        "ganti lagu",
    },
    "pause": {
        "pause",
        "pause lagu",
        "pause musik",
        "jeda",
        "jeda lagu",
        "jeda musik",
    },
    "resume": {
        "resume",
        "unpause",
        "resume lagu",
        "resume musik",
        "lanjut lagu",
        "lanjutkan lagu",
        "lanjut musik",
        "lanjutkan musik",
    },
    "queue": {
        "queue",
        "antrean",
        "antrian",
        "daftar lagu",
        "list lagu",
    },
    "now_playing": {
        "now playing",
        "np",
        "lagu apa ini",
        "sedang putar apa",
        "lagi putar apa",
    },
}


def detect_direct_music_shortcut(
    user_text: str,
    *,
    in_voice: bool = False,
    user_in_voice: bool = False,
) -> tuple[str, str] | None:
    """Fast deterministic music routing so direct URLs, controls, and in-VC play requests never get roleplayed."""
    raw = (user_text or "").strip()
    if not raw:
        return None

    # 1. Direct music URL (YouTube / Spotify / SoundCloud / Apple Music)
    if is_direct_music_url(raw):
        url = extract_url(raw)
        if url:
            without_url = raw.replace(url, " ").strip()
            if not _NON_PLAY_URL_INTENT_RE.search(without_url):
                if _MUSIC_PLAY_VERB_RE.search(without_url) or len(without_url) <= 24:
                    return ("play_url", url)

    # 2. Short unambiguous playback controls when Yume is currently connected to a voice channel
    if in_voice and len(raw) <= 45:
        cleaned = re.sub(r"[^\w\s]", " ", raw.lower())
        cleaned = re.sub(r"\b(dong|ya|yah|pls|please|tolong|coba|deh|nih|nya)\b", " ", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        for action, phrases in _MUSIC_CONTROL_SHORTCUTS.items():
            if cleaned in phrases:
                return ("control", action)

    # 3. Direct natural-language play command when requester is already inside a Voice Channel
    if user_in_voice and len(raw) <= 130 and not _NON_MUSIC_IDIOM_RE.search(raw):
        match = _LEADING_PLAY_CMD_RE.match(raw)
        if match:
            query_body = match.group(1).strip()
            if query_body and not query_body.lower().startswith(("ini ", "itu ")):
                wants_options = bool(_PLAY_CHOICE_HINT_RE.search(query_body))
                # Strip polite/choice phrasing so search query stays clean for YouTube Music / YouTube
                cleaned_q = re.sub(
                    r"\b(di\s+(?:youtube|yotube|yt|spotify|soundcloud)|berikan\s+opsi|kasih\s+opsi|aku\s+mau\s+pilih|mau\s+pilih|dong|ya|yah|pls|please)\b",
                    " ",
                    query_body,
                    flags=re.IGNORECASE,
                )
                cleaned_q = re.sub(r"[,.;]+", " ", cleaned_q)
                cleaned_q = re.sub(r"\s+", " ", cleaned_q).strip()
                if len(cleaned_q) >= 2:
                    return ("play_query_choice" if wants_options else "play_query", cleaned_q)

    return None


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


def _normalize_channel_name(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lstrip("#").lower()).strip("-")


def resolve_authorized_discord_scope(
    *,
    guild: discord.Guild | None,
    current_channel: Any,
    author: Any,
    requested_channel: str = "",
) -> tuple[Any | None, str | None, str | None]:
    """Resolve target Discord channel & RAG scope with strict same-server + user permission enforcement."""
    current_id = getattr(current_channel, "id", 0)
    current_scope = make_discord_scope(guild.id if guild else None, current_id)

    raw_req = (requested_channel or "").strip()
    if raw_req.lower() in _CURRENT_CHANNEL_ALIASES:
        return current_channel, current_scope, None

    current_name = getattr(current_channel, "name", "")
    if current_name and _normalize_channel_name(raw_req) == _normalize_channel_name(current_name):
        return current_channel, current_scope, None

    if guild is None:
        return (
            None,
            None,
            "Demi privasi, di DM aku hanya bisa mengakses memori dan dokumen dari DM ini saja (tidak bisa membaca channel server).",
        )

    target: Any | None = None
    id_match = re.search(r"\d{15,22}", raw_req)
    if id_match:
        cid = int(id_match.group(0))
        getter = getattr(guild, "get_channel_or_thread", None) or getattr(guild, "get_channel", None)
        if callable(getter):
            target = getter(cid)

    if target is None:
        norm_req = _normalize_channel_name(raw_req)
        raw_lower = raw_req.lstrip("#").lower()
        candidates = list(getattr(guild, "text_channels", []) or []) + list(getattr(guild, "threads", []) or [])
        candidates += list(getattr(guild, "voice_channels", []) or [])

        for ch in candidates:
            ch_name = (getattr(ch, "name", "") or "").lower()
            if ch_name == raw_lower or (norm_req and _normalize_channel_name(ch_name) == norm_req):
                target = ch
                break
        if target is None and norm_req:
            for ch in candidates:
                ch_name = getattr(ch, "name", "") or ""
                if norm_req in _normalize_channel_name(ch_name):
                    target = ch
                    break

    target_guild = getattr(target, "guild", None) if target is not None else None
    if target is None or target_guild is None or getattr(target_guild, "id", None) != guild.id:
        return (
            None,
            None,
            f"Channel `{raw_req}` tidak ditemukan di server ini atau kamu tidak memiliki izin untuk membacanya. "
            "Demi privasi, aku tidak bisa mengakses channel dari server lain.",
        )

    perms_for = getattr(target, "permissions_for", None)
    if callable(perms_for):
        try:
            author_perms = perms_for(author)
        except Exception:
            author_perms = None
        if not (
            author_perms is not None
            and getattr(author_perms, "view_channel", False)
            and getattr(author_perms, "read_message_history", False)
        ):
            return (
                None,
                None,
                f"Channel `{raw_req}` tidak ditemukan di server ini atau kamu tidak memiliki izin untuk membacanya.",
            )

        bot_member = getattr(guild, "me", None)
        if bot_member is not None:
            bot_perms = perms_for(bot_member)
            if not (
                getattr(bot_perms, "view_channel", False)
                and getattr(bot_perms, "read_message_history", False)
            ):
                return (
                    None,
                    None,
                    f"Aku tidak punya izin membaca riwayat pesan di channel `#{getattr(target, 'name', raw_req)}`.",
                )

    return target, make_discord_scope(guild.id, target.id), None


class AgentCog(commands.Cog):
    """Yume's LLM tool-calling orchestrator for RAG, Artifact Bucket, Doc Analysis, Skills, Learning, Images, Music & Server Mgmt."""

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

    async def _ingest_discord_attachments(
        self,
        *,
        message: discord.Message,
        scope_id: str,
    ) -> tuple[list[ParsedDocument], list[str]]:
        """Download, archive into Artifact Bucket, parse, and index up to 3 Discord attachments."""
        parsed_docs: list[ParsedDocument] = []
        errors: list[str] = []

        for att in message.attachments[:3]:
            if att.size > MAX_UPLOAD_BYTES:
                errors.append(
                    f"File `{att.filename}` terlalu besar ({att.size / (1024 * 1024):.1f} MB; batas 12 MB)."
                )
                continue
            try:
                raw_bytes = await att.read()
                await asyncio.to_thread(
                    self.bot.artifacts.save_artifact,
                    platform="discord",
                    scope_id=scope_id,
                    filename=att.filename,
                    raw_bytes=raw_bytes,
                    mime_type=att.content_type or "",
                    source_type="upload",
                    uploaded_by=message.author.display_name,
                    external_id=str(message.id),
                )
                parsed = await asyncio.to_thread(
                    parse_document_bytes,
                    att.filename,
                    raw_bytes,
                    content_type=att.content_type or "",
                )
                if not parsed.is_image and parsed.chunks:
                    await asyncio.to_thread(
                        self.bot.rag_memory.index_document,
                        platform="discord",
                        scope_id=scope_id,
                        filename=parsed.filename,
                        file_type=parsed.file_type,
                        uploaded_by=message.author.display_name,
                        chunks=parsed.chunks,
                        summary=parsed.summary,
                        page_count=parsed.page_count,
                        char_count=parsed.char_count,
                    )
                    logger.info(
                        "Dokumen Discord tersimpan di bucket & RAG (%s): %s (%d chunks)",
                        scope_id,
                        parsed.filename,
                        len(parsed.chunks),
                    )
                parsed_docs.append(parsed)
            except Exception as exc:
                errors.append(f"Gagal membaca `{att.filename}`: {exc}")
                logger.warning("Gagal parsing attachment Discord '%s': %s", att.filename, exc)

        return parsed_docs, errors

    async def _display_web_images(
        self,
        *,
        query: str,
        wiki_domain: str,
        image_urls: list[dict[str, Any]] | None,
        max_results: int,
    ) -> tuple[str, list[discord.File], list[discord.Embed]]:
        """Download verified JPEG/PNG images from Fandom/Wiki/Web and package them as Discord attachment Embeds."""
        clamped = max(1, min(4, max_results))
        candidates: list[tuple[str, str, str]] = []

        if image_urls:
            for item in image_urls[:8]:
                u = str(item.get("url") or "").strip()
                if u.startswith(("http://", "https://")):
                    cap = str(item.get("caption") or "").strip()
                    candidates.append((u, cap or "Gambar dari Web", u))

        if not candidates and query.strip():
            found = await self.bot.web_search.search_images(
                query.strip(),
                max_results=max(clamped * 3, 6),
                wiki_domain=wiki_domain.strip(),
            )
            for img in found:
                candidates.append((img.image_url, img.title, img.source_url or img.image_url))

        if not candidates:
            return (
                f"Maaf ya, aku nggak nemu gambar publik dari web untuk `{query or 'permintaan itu'}`.",
                [],
                [],
            )

        files: list[discord.File] = []
        embeds: list[discord.Embed] = []
        for idx, (img_url, title, source_url) in enumerate(candidates, start=1):
            if len(files) >= clamped:
                break
            fetched = await fetch_image(img_url)
            if fetched is None:
                continue
            fname = f"gambar_{len(files) + 1}.{fetched.extension}"
            files.append(discord.File(fp=io.BytesIO(fetched.data), filename=fname))
            embed = discord.Embed(
                title=title[:200],
                url=source_url if source_url.startswith(("http://", "https://")) else None,
                color=discord.Color.from_rgb(14, 165, 233),
            )
            embed.set_image(url=f"attachment://{fname}")
            if source_url.startswith(("http://", "https://")):
                embed.set_footer(text=f"Sumber: {source_url[:100]}")
            embeds.append(embed)

        if not files:
            fallback_links = "\n".join(
                f"• [{t[:60]}](<{s}>)" for _, t, s in candidates[:3] if s.startswith(("http://", "https://"))
            )
            msg = (
                "Maaf ya, gambarnya ketemu tapi situs sumbernya memblokir unduhan otomatis atau formatnya nggak didukung."
            )
            if fallback_links:
                msg += f"\nKamu bisa cek langsung lewat link sumbernya:\n{fallback_links}"
            return msg, [], []

        label = f"untuk `{query.strip()}`" if query.strip() else "dari link yang kamu kasih"
        return f"Ini ya, {len(files)} gambar {label}:", files, embeds

    async def _summarize_channel(
        self,
        *,
        channel: discord.abc.Messageable,
        scope_id: str,
        timeframe: str,
        days: int,
        limit: int,
        output_format: str,
        filename: str,
        focus: str,
    ) -> tuple[str, discord.File | None]:
        tf = (timeframe or "recent").strip().lower()
        target_name_label = f"#{getattr(channel, 'name', 'channel')}"
        transcript = ""
        msg_count = 0
        period_label = ""

        if tf in {"today", "days"}:
            stored = await asyncio.to_thread(
                self.bot.rag_memory.get_messages_by_timeframe,
                scope_id,
                today_only=(tf == "today"),
                days=max(1, min(30, days or 3)) if tf == "days" else 0,
                limit=max(20, min(300, limit)),
            )
            if stored:
                transcript = self.bot.rag_memory.format_messages_transcript(stored, max_chars=14000)
                msg_count = len(stored)
                period_label = "hari ini" if tf == "today" else f"{max(1, min(30, days or 3))} hari terakhir"

        if not transcript:
            clamped = max(10, min(150, limit))
            lines: list[str] = []
            async for msg in channel.history(limit=clamped):
                if msg.content.strip():
                    ts = msg.created_at.strftime("%Y-%m-%d %H:%M")
                    lines.append(f"[{ts}] {msg.author.display_name}: {msg.content.strip()[:400]}")
            if not lines:
                return f"Belum ada riwayat pesan teks yang bisa aku rangkum di {target_name_label}.", None
            lines.reverse()
            transcript = "\n".join(lines)[:14000]
            msg_count = len(lines)
            period_label = f"{msg_count} pesan terakhir"

        focus_instruction = f" Fokuskan ringkasan pada: {focus}." if focus else ""
        prompt = (
            f"Rangkum diskusi Discord di {target_name_label} ({period_label}, {msg_count} pesan) secara terstruktur dalam Markdown dengan bagian: "
            "# Ringkasan Diskusi, ## Poin Utama, ## Keputusan / Kesimpulan, dan ## Action Items. "
            f"Jangan mengarang hal yang tidak ada di transkrip.{focus_instruction}\n\nTranskrip:\n{transcript}"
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
            target_file_name = f"{Path(raw_name).stem}{ext}"
        else:
            target_file_name = f"{raw_name}{ext}"

        generated = await create_file_async(
            target_file_name,
            summary_text,
            title=f"Ringkasan Diskusi {target_name_label}",
            subtitle=f"Rangkuman otomatis ({period_label}, {msg_count} pesan)",
            theme="ocean",
        )
        await asyncio.to_thread(
            self.bot.artifacts.save_artifact,
            platform="discord",
            scope_id=scope_id,
            filename=generated.filename,
            raw_bytes=generated.content_bytes,
            mime_type=generated.mime_type,
            source_type="generated",
            uploaded_by=self.bot.settings.bot_name,
        )
        dfile = discord.File(fp=io.BytesIO(generated.content_bytes), filename=generated.filename)
        return (
            f"Ini ya! Ringkasan dari **{target_name_label}** ({period_label}, {msg_count} pesan) sudah aku siapkan (`{generated.filename}`):",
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
        guild_id = trigger_message.guild.id if trigger_message.guild else None
        scope_id = make_discord_scope(guild_id, channel_id)
        self.bot.memory.add(channel_id, "user", f"[{trigger_message.author.display_name}]: {trigger_message.content}")
        self.bot.memory.add(channel_id, "assistant", cleaned_reply)
        await asyncio.to_thread(
            self.bot.rag_memory.add_message,
            platform="discord",
            scope_id=scope_id,
            channel_name=channel_name,
            author_name=bot_name,
            author_id=str(self.bot.user.id if self.bot.user else "bot"),
            content=cleaned_reply,
            is_bot=True,
        )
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
        parsed_docs: list[ParsedDocument] | None = None,
        doc_errors: list[str] | None = None,
    ) -> None:
        channel_id = getattr(channel, "id", 0)
        channel_name = getattr(channel, "name", "dm")
        scope_id = make_discord_scope(guild.id if guild else None, channel_id)

        music_cog: MusicCog | None = self.bot.get_cog("MusicCog")  # type: ignore[assignment]
        mod_cog: ModerationCog | None = self.bot.get_cog("ModerationCog")  # type: ignore[assignment]
        proactive_cog: ProactiveCog | None = self.bot.get_cog("ProactiveCog")  # type: ignore[assignment]

        # Fast deterministic music shortcut (instant, 0 LLM tokens, prevents LLM from roleplaying playback)
        if guild is not None and isinstance(author, discord.Member) and music_cog is not None and not parsed_docs:
            user_in_vc = bool(author.voice and author.voice.channel)
            shortcut = detect_direct_music_shortcut(
                user_text,
                in_voice=(guild.voice_client is not None),
                user_in_voice=user_in_vc,
            )
            if shortcut is not None:
                kind, value = shortcut
                logger.info("Music shortcut dipicu di #%s: %s -> %s", channel_name, kind, value[:80])
                if kind == "play_url":
                    text, view = await music_cog.resolve_and_play(
                        guild=guild,
                        requester=author,
                        query=user_text,
                        raw_url=value,
                        text_channel=channel,
                    )
                    await self._send_reply(channel=channel, reply_to=reply_to, content=text, view=view)
                    return
                if kind in {"play_query", "play_query_choice"}:
                    text, view = await music_cog.resolve_and_play(
                        guild=guild,
                        requester=author,
                        query=value,
                        ambiguous=(kind == "play_query_choice"),
                        text_channel=channel,
                    )
                    await self._send_reply(channel=channel, reply_to=reply_to, content=text, view=view)
                    return
                if kind == "control":
                    text = await music_cog.control_playback(guild, value)
                    await self._send_reply(channel=channel, reply_to=reply_to, content=text)
                    return

        recent_rows = await asyncio.to_thread(
            self.bot.rag_memory.get_recent_messages,
            scope_id,
            limit=self.bot.settings.memory_window_size,
        )
        recent_ids = {m.id for m in recent_rows}

        rag_context = await asyncio.to_thread(
            self.bot.rag_memory.build_rag_context,
            scope_id,
            user_text,
            exclude_message_ids=recent_ids,
        )

        active_skills: list[str] = self.bot.skills.detect_relevant_skills(user_text, max_skills=2)
        preloaded_prompt = self.bot.skills.build_preloaded_skills_prompt(active_skills) if active_skills else ""
        if active_skills:
            logger.info("Skill dimuat otomatis untuk permintaan ini: %s", ", ".join(active_skills))

        system_prompt = build_system_prompt(
            skill_catalog=self.bot.skills.build_catalog_prompt(),
            preloaded_skills=preloaded_prompt,
            rag_context=rag_context,
            platform="discord",
            tz_offset_hours=self.bot.settings.tz_offset_hours,
        )

        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        if recent_rows:
            hist_slice = (
                recent_rows[:-1]
                if (reply_to and recent_rows and recent_rows[-1].external_id == str(reply_to.id))
                else recent_rows
            )
            for row in hist_slice[-10:]:
                if row.is_bot:
                    messages.append({"role": "assistant", "content": row.content})
                else:
                    messages.append({"role": "user", "content": f"[Konteks sebelumnya — {row.author_name}]: {row.content}"})
        else:
            messages.extend(self.bot.memory.get(channel_id))

        turn_parts = [f"[PESAN AKTIF dari {author.display_name} — jawab langsung pesan ini]: {user_text}"]
        image_uris: list[str] = []
        for pdoc in parsed_docs or []:
            if pdoc.is_image and pdoc.image_data_uri:
                image_uris.append(pdoc.image_data_uri)
                turn_parts.append(f"[Lampiran Gambar: {pdoc.summary}]")
            else:
                warn_txt = f"\nCatatan: {' '.join(pdoc.warnings)}" if pdoc.warnings else ""
                turn_parts.append(
                    f"[Lampiran Dokumen Baru Tersimpan di Bucket & RAG: {pdoc.summary}{warn_txt}]\n\n"
                    f"Isi dokumen:\n{pdoc.preview_text}"
                )
        for derr in doc_errors or []:
            turn_parts.append(f"[Catatan lampiran gagal dibaca: {derr}]")

        messages.append(build_multimodal_user_message("\n\n".join(turn_parts), image_uris))

        pending_files: list[discord.File] = []
        pending_embeds: list[discord.Embed] = []

        async def _save_bot_reply(reply_str: str) -> None:
            self.bot.memory.add(channel_id, "user", user_text)
            self.bot.memory.add(channel_id, "assistant", reply_str[:1500])
            await asyncio.to_thread(
                self.bot.rag_memory.add_message,
                platform="discord",
                scope_id=scope_id,
                channel_name=channel_name,
                author_name=self.bot.settings.bot_name,
                author_id=str(self.bot.user.id if self.bot.user else "bot"),
                content=reply_str[:2500],
                is_bot=True,
            )
            if proactive_cog is not None:
                proactive_cog.notify_direct_bot_reply(channel_id, reply_str[:500])

        for _ in range(self.bot.settings.max_tool_iterations):
            assistant_msg = await self.bot.llm.complete(messages, use_tools=True, tools=AGENT_TOOLS)

            if not assistant_msg.tool_calls:
                final_text = (assistant_msg.content or "Maaf ya, aku belum nemu respons yang pas.").strip()
                if proactive_prefix:
                    final_text = f"{proactive_prefix}\n\n{final_text}"
                await self._send_reply(
                    channel=channel,
                    reply_to=reply_to,
                    content=final_text,
                    files=pending_files or None,
                    embeds=pending_embeds or None,
                )
                await _save_bot_reply(final_text)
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
                    tool_out = (
                        "Tidak ada skill yang cocok."
                        if not matched
                        else "\n".join(f"- {sk.skill_id} [{sk.source_repo}]: {sk.description}" for sk in matched)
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

                elif fn_name == "search_chat_memory":
                    target_ch, target_scope, scope_err = resolve_authorized_discord_scope(
                        guild=guild,
                        current_channel=channel,
                        author=author,
                        requested_channel=str(args.get("channel", "")),
                    )
                    if scope_err or not target_scope:
                        tool_out = scope_err or "Akses ditolak."
                    else:
                        hits = await asyncio.to_thread(
                            self.bot.rag_memory.search_messages,
                            target_scope,
                            str(args.get("query", "")),
                            days=int(args["days"]) if args.get("days") else None,
                            limit=int(args.get("limit", 8)),
                        )
                        ch_label = f"#{getattr(target_ch, 'name', 'channel')}"
                        tool_out = (
                            f"Tidak ditemukan pesan yang cocok di riwayat {ch_label}."
                            if not hits
                            else f"[Sumber: {ch_label}]\n"
                            + self.bot.rag_memory.format_messages_transcript(hits, max_chars=6000)
                        )
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out})

                elif fn_name == "search_documents":
                    target_ch, target_scope, scope_err = resolve_authorized_discord_scope(
                        guild=guild,
                        current_channel=channel,
                        author=author,
                        requested_channel=str(args.get("channel", "")),
                    )
                    if scope_err or not target_scope:
                        tool_out = scope_err or "Akses ditolak."
                    else:
                        chunks = await asyncio.to_thread(
                            self.bot.rag_memory.search_documents,
                            target_scope,
                            str(args.get("query", "")),
                            filename=str(args.get("filename", "")),
                            limit=int(args.get("limit", 6)),
                        )
                        ch_label = f"#{getattr(target_ch, 'name', 'channel')}"
                        tool_out = (
                            f"Tidak ditemukan potongan dokumen yang cocok di {ch_label}."
                            if not chunks
                            else f"[Sumber channel: {ch_label}]\n"
                            + "\n\n".join(f"[{ch.filename} | {ch.section_label}]\n{ch.content}" for ch in chunks)
                        )
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out})

                elif fn_name == "list_documents":
                    target_ch, target_scope, scope_err = resolve_authorized_discord_scope(
                        guild=guild,
                        current_channel=channel,
                        author=author,
                        requested_channel=str(args.get("channel", "")),
                    )
                    if scope_err or not target_scope:
                        tool_out = scope_err or "Akses ditolak."
                    else:
                        docs = await asyncio.to_thread(self.bot.rag_memory.list_documents, target_scope)
                        ch_label = f"#{getattr(target_ch, 'name', 'channel')}"
                        tool_out = (
                            f"Belum ada dokumen yang pernah diunggah di {ch_label}."
                            if not docs
                            else f"[Dokumen di {ch_label}]\n"
                            + "\n".join(
                                f"- `{d.filename}` ({d.file_type.upper()}, {d.page_count} bagian, oleh {d.uploaded_by})"
                                for d in docs
                            )
                        )
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out})

                elif fn_name == "list_saved_links":
                    target_ch, target_scope, scope_err = resolve_authorized_discord_scope(
                        guild=guild,
                        current_channel=channel,
                        author=author,
                        requested_channel=str(args.get("channel", "")),
                    )
                    if scope_err or not target_scope:
                        tool_out = scope_err or "Akses ditolak."
                    else:
                        links = await asyncio.to_thread(
                            self.bot.rag_memory.list_saved_links,
                            target_scope,
                            query=str(args.get("query", "")),
                            limit=int(args.get("limit", 25)),
                        )
                        ch_label = f"#{getattr(target_ch, 'name', 'channel')}"
                        tool_out = (
                            f"Belum ada link yang tersimpan di {ch_label}."
                            if not links
                            else f"[Link tersimpan di {ch_label}]\n"
                            + "\n".join(f"- {lk.label} (oleh {lk.sender_name}): {lk.url}" for lk in links)
                        )
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out})

                elif fn_name == "list_artifacts":
                    target_ch, target_scope, scope_err = resolve_authorized_discord_scope(
                        guild=guild,
                        current_channel=channel,
                        author=author,
                        requested_channel=str(args.get("channel", "")),
                    )
                    if scope_err or not target_scope:
                        tool_out = scope_err or "Akses ditolak."
                    else:
                        arts = await asyncio.to_thread(
                            self.bot.rag_memory.list_artifacts,
                            target_scope,
                            query=str(args.get("query", "")),
                            limit=30,
                        )
                        ch_label = f"#{getattr(target_ch, 'name', 'channel')}"
                        tool_out = (
                            f"Belum ada file di Artifact Bucket {ch_label}."
                            if not arts
                            else f"[Artifact Bucket di {ch_label}]\n"
                            + "\n".join(
                                f"- #{a.id} `{a.filename}` ({a.file_type.upper()}, {max(1, a.size_bytes // 1024)} KB, "
                                f"{a.source_type}, oleh {a.uploaded_by or 'Yume'})"
                                for a in arts
                            )
                        )
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out})

                elif fn_name == "send_artifact":
                    target_ch, target_scope, scope_err = resolve_authorized_discord_scope(
                        guild=guild,
                        current_channel=channel,
                        author=author,
                        requested_channel=str(args.get("channel", "")),
                    )
                    if scope_err or not target_scope:
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": scope_err or "Akses ditolak."})
                        continue
                    requested = [str(x).strip() for x in (args.get("files") or []) if str(x).strip()][:4]
                    dfiles: list[discord.File] = []
                    sent_names: list[str] = []
                    missing_names: list[str] = []
                    for ident in requested:
                        res = await asyncio.to_thread(self.bot.artifacts.read_artifact, target_scope, ident)
                        if res is None:
                            missing_names.append(ident)
                            continue
                        art, raw_bytes = res
                        dfiles.append(discord.File(fp=io.BytesIO(raw_bytes), filename=art.filename))
                        sent_names.append(art.filename)
                    if dfiles:
                        note = f" (tidak ditemukan: {', '.join(missing_names)})" if missing_names else ""
                        reply_text = f"Ini ya file dari arsip: {', '.join(f'`{n}`' for n in sent_names)}{note}"
                        await self._send_reply(channel=channel, reply_to=reply_to, content=reply_text, files=dfiles)
                        await _save_bot_reply(reply_text)
                        return
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": f"File tidak ditemukan di bucket: {', '.join(missing_names or ['(kosong)'])}.",
                        }
                    )

                elif fn_name == "bundle_artifacts":
                    target_ch, target_scope, scope_err = resolve_authorized_discord_scope(
                        guild=guild,
                        current_channel=channel,
                        author=author,
                        requested_channel=str(args.get("channel", "")),
                    )
                    if scope_err or not target_scope:
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": scope_err or "Akses ditolak."})
                        continue
                    mode = str(args.get("mode", "zip")).strip().lower()
                    req_files = [str(x).strip() for x in (args.get("files") or []) if str(x).strip()] or None
                    out_name = str(args.get("output_filename") or "").strip()
                    try:
                        if mode == "merge_pdf":
                            merged_file, merged_names, skipped = await self.bot.artifacts.merge_pdfs_async(
                                platform="discord",
                                scope_id=target_scope,
                                identifiers=req_files,
                                output_filename=out_name or "gabungan_dokumen.pdf",
                            )
                            dfile = discord.File(fp=io.BytesIO(merged_file.content_bytes), filename=merged_file.filename)
                            skip_note = f"\n*(Dilewati: {', '.join(skipped)})*" if skipped else ""
                            reply_text = (
                                f"Sudah digabung ya! **{len(merged_names)} file PDF** digabung menjadi **`{merged_file.filename}`**:\n"
                                + "\n".join(f"- {n}" for n in merged_names)
                                + skip_note
                            )
                        else:
                            zip_file, included = await self.bot.artifacts.zip_artifacts_async(
                                platform="discord",
                                scope_id=target_scope,
                                identifiers=req_files,
                                output_filename=out_name or "arsip_dokumen.zip",
                            )
                            dfile = discord.File(fp=io.BytesIO(zip_file.content_bytes), filename=zip_file.filename)
                            reply_text = (
                                f"Sudah dikemas ya! **{len(included)} file** dijadikan **`{zip_file.filename}`**:\n"
                                + "\n".join(f"- {n}" for n in included)
                            )
                        await self._send_reply(channel=channel, reply_to=reply_to, content=reply_text, file=dfile)
                        await _save_bot_reply(reply_text)
                        return
                    except Exception as exc:
                        messages.append(
                            {"role": "tool", "tool_call_id": tc.id, "content": f"Gagal menggabungkan artifact: {exc}"}
                        )

                elif fn_name == "render_learning_card":
                    try:
                        card_title = str(args.get("title") or "Kartu Belajar").strip()
                        card_level = str(args.get("level") or "").strip()
                        png_bytes = await asyncio.to_thread(
                            render_learning_card_png,
                            title=card_title,
                            level=card_level,
                            card_type=str(args.get("card_type") or "script"),
                            items=args.get("items"),
                            summary_points=args.get("summary_points"),
                            example=str(args.get("example") or ""),
                        )
                        fname = f"kartu_belajar_{len(pending_files) + 1}.png"
                        pending_files.append(discord.File(fp=io.BytesIO(png_bytes), filename=fname))
                        embed = discord.Embed(
                            title=card_title[:200],
                            description=card_level[:200] if card_level else None,
                            color=discord.Color.from_rgb(14, 165, 233),
                        )
                        embed.set_image(url=f"attachment://{fname}")
                        pending_embeds.append(embed)
                        tool_out = (
                            f"Kartu belajar visual `{fname}` berhasil dibuat dan akan dilampirkan otomatis "
                            "di balasan kamu. Sekarang tulis penjelasan terstruktur, panduan penulisan, "
                            "contoh kalimat, dan 2–3 soal latihan singkat."
                        )
                    except Exception as exc:
                        logger.warning("Gagal merender kartu belajar: %s", exc)
                        tool_out = f"Gagal merender kartu visual ({exc}), lanjutkan penjelasan terstruktur dalam teks."
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out})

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
                        wiki_domain=str(args.get("wiki_domain", "")),
                    )
                    messages.append(
                        {"role": "tool", "tool_call_id": tc.id, "content": format_image_results(img_results)}
                    )

                elif fn_name == "display_web_images":
                    reply_text, files, embeds = await self._display_web_images(
                        query=str(args.get("query", "")),
                        wiki_domain=str(args.get("wiki_domain", "")),
                        image_urls=args.get("image_urls"),
                        max_results=int(args.get("max_results", 2)),
                    )
                    await self._send_reply(
                        channel=channel,
                        reply_to=reply_to,
                        content=reply_text,
                        files=files or None,
                        embeds=embeds or None,
                    )
                    await _save_bot_reply(reply_text)
                    return

                elif fn_name == "read_webpage":
                    try:
                        page_text = await self.bot.web_search.read_webpage(args.get("url", ""))
                    except Exception as exc:
                        page_text = f"Gagal membaca halaman web: {exc}"
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": page_text})

                elif fn_name == "generate_file":
                    req_images = args.get("images") or []
                    generated = await create_any_file_async(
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
                        images=req_images,
                        charts=args.get("charts"),
                    )
                    await asyncio.to_thread(
                        self.bot.artifacts.save_artifact,
                        platform="discord",
                        scope_id=scope_id,
                        filename=generated.filename,
                        raw_bytes=generated.content_bytes,
                        mime_type=generated.mime_type,
                        source_type="generated",
                        uploaded_by=self.bot.settings.bot_name,
                    )
                    logger.info(
                        "File dibuat: %s | engine=%s | theme=%s | images=%d | charts=%d",
                        generated.filename,
                        generated.engine,
                        generated.theme,
                        generated.embedded_images,
                        generated.embedded_charts,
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
                    if generated.embedded_charts > 0:
                        meta_parts.append(f"Grafik: {generated.embedded_charts}")
                    meta_line = f"\n*({' | '.join(meta_parts)})*" if meta_parts else ""

                    warn_line = ""
                    if req_images and generated.embedded_images == 0:
                        warn_line = (
                            "\n*(Catatan: URL gambar web yang dipilih gagal diunduh dari sumbernya "
                            "— cek log `bot` untuk detail HTTP/formatnya.)*"
                        )

                    reply_text = f"Sudah jadi ya! Ini file `{generated.filename}` untukmu:{meta_line}{warn_line}"
                    await self._send_reply(channel=channel, reply_to=reply_to, content=reply_text, file=dfile)
                    await _save_bot_reply(reply_text)
                    return

                elif fn_name == "summarize_channel_history":
                    target_ch, target_scope, scope_err = resolve_authorized_discord_scope(
                        guild=guild,
                        current_channel=channel,
                        author=author,
                        requested_channel=str(args.get("channel", "")),
                    )
                    if scope_err or not target_scope or target_ch is None:
                        await self._send_reply(
                            channel=channel,
                            reply_to=reply_to,
                            content=scope_err or "Akses ke channel tersebut ditolak.",
                        )
                        return
                    text, dfile = await self._summarize_channel(
                        channel=target_ch,
                        scope_id=target_scope,
                        timeframe=str(args.get("timeframe", "recent")),
                        days=int(args.get("days", 3)),
                        limit=int(args.get("limit", 80)),
                        output_format=str(args.get("output_format", "chat")),
                        filename=str(args.get("filename", "")),
                        focus=str(args.get("focus", "")),
                    )
                    await self._send_reply(channel=channel, reply_to=reply_to, content=text, file=dfile)
                    await _save_bot_reply(text)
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
                    "edit_channel",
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
                            current_channel=channel,
                        )
                    elif fn_name == "edit_channel":
                        text, view = mod_cog.prepare_edit_channel(
                            guild=guild,
                            actor=author,
                            channel_name_or_id=str(args.get("channel_name_or_id", "")),
                            current_channel=channel,
                            new_name=str(args.get("new_name", "")),
                            new_topic=args.get("new_topic"),
                            category_name=str(args.get("category_name", "")),
                            slowmode_delay=args.get("slowmode_delay"),
                            nsfw=args.get("nsfw"),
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
        await self._send_reply(
            channel=channel,
            reply_to=reply_to,
            content=final_text,
            files=pending_files or None,
            embeds=pending_embeds or None,
        )
        await _save_bot_reply(final_text)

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

        is_dm = message.guild is None
        scope_id = make_discord_scope(message.guild.id if message.guild else None, message.channel.id)

        if not is_dm and not self.is_direct_trigger(message):
            if message.attachments:
                asyncio.create_task(self._ingest_discord_attachments(message=message, scope_id=scope_id))
            return

        bot_name = self.bot.settings.bot_name
        user_text = _strip_bot_mention(message.content, self.bot.user.id, bot_name)

        if is_dm and (message.content.strip() or message.attachments):
            att_note = (
                " " + " ".join(f"[Mengirim file: {a.filename}]" for a in message.attachments[:3])
                if message.attachments
                else ""
            )
            await asyncio.to_thread(
                self.bot.rag_memory.add_message,
                platform="discord",
                scope_id=scope_id,
                channel_name=f"DM-{message.author.display_name}",
                author_name=message.author.display_name,
                author_id=str(message.author.id),
                content=f"{message.content.strip()}{att_note}".strip(),
                is_bot=False,
                external_id=str(message.id),
            )

        if not user_text and not message.attachments:
            await message.reply(
                f"Hai! Aku {bot_name} ✨ Ada yang bisa aku bantu? Kamu bisa kirim dokumen/gambar apa pun untuk aku simpan & analisis, "
                "minta gabungkan PDF, ajarin sesuatu secara terstruktur (termasuk kartu Kanji), cari gambar web/Fandom, putar musik, "
                "bikinin file (.pdf/.docx/.xlsx/.pptx/.py/.js), atau kelola channel server."
            )
            return

        if not user_text and message.attachments:
            user_text = "Baca dan analisis dokumen atau gambar terlampir secara menyeluruh dan terstruktur."

        logger.info(
            "Agent dipicu oleh %s di #%s (attachments=%d): %s",
            message.author,
            getattr(message.channel, "name", "dm"),
            len(message.attachments),
            user_text[:100],
        )
        try:
            async with message.channel.typing():
                parsed_docs, doc_errors = (
                    await self._ingest_discord_attachments(message=message, scope_id=scope_id)
                    if message.attachments
                    else ([], [])
                )
                await self.run_agent(
                    guild=message.guild,
                    channel=message.channel,
                    author=message.author,
                    user_text=user_text,
                    reply_to=message,
                    parsed_docs=parsed_docs,
                    doc_errors=doc_errors,
                )
        except Exception as exc:
            logger.exception("Error saat menjalankan agent")
            try:
                await message.reply(format_user_friendly_llm_error(exc))
            except discord.HTTPException:
                pass

    @commands.command(name="ask")
    async def prefix_ask(self, ctx: commands.Context, *, prompt: str) -> None:
        scope_id = make_discord_scope(ctx.guild.id if ctx.guild else None, ctx.channel.id)
        try:
            async with ctx.typing():
                parsed_docs, doc_errors = (
                    await self._ingest_discord_attachments(message=ctx.message, scope_id=scope_id)
                    if ctx.message.attachments
                    else ([], [])
                )
                await self.run_agent(
                    guild=ctx.guild,
                    channel=ctx.channel,
                    author=ctx.author,
                    user_text=prompt,
                    reply_to=ctx.message,
                    parsed_docs=parsed_docs,
                    doc_errors=doc_errors,
                )
        except Exception as exc:
            logger.exception("Error pada !ask")
            await ctx.reply(format_user_friendly_llm_error(exc))

    @app_commands.command(
        name="ask",
        description="Ngobrol atau minta bantuan Yume (analisis dokumen, arsip/PDF, belajar/Kanji, musik, server).",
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
            await interaction.followup.send(format_user_friendly_llm_error(exc), ephemeral=True)


async def setup(bot: ProactiveBot) -> None:
    await bot.add_cog(AgentCog(bot))
