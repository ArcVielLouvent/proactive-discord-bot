from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiohttp import web

from bot.services.artifact_store import create_any_file_async
from bot.services.doc_reader import ParsedDocument, parse_document_bytes
from bot.services.file_generator import ALLOWED_EXTENSIONS, create_file_async
from bot.services.llm import (
    WHATSAPP_TOOLS,
    build_multimodal_user_message,
    build_system_prompt,
    format_user_friendly_llm_error,
    serialize_assistant_tool_message,
)
from bot.services.media import fetch_image, render_learning_card_png
from bot.services.rag_memory import make_whatsapp_scope
from bot.services.wa_formatter import format_markdown_for_whatsapp
from bot.services.web_search import format_image_results, format_search_results

if TYPE_CHECKING:
    from bot.main import ProactiveBot

logger = logging.getLogger(__name__)


def should_reply_whatsapp(
    *,
    is_group: bool,
    text: str,
    bot_name: str = "Yume",
    is_mentioned: bool = False,
    is_reply_to_bot: bool = False,
    has_attachment: bool = False,
) -> tuple[bool, str]:
    """Determine whether Yume should respond on WhatsApp (proactive chime-in is ALWAYS OFF on WA).

    - Private DM (`is_group=False`): Always replies without needing any tag or wake-word.
    - Group (`is_group=True`): Replies ONLY if called by name (`yume ...` / `@yume ...`),
      replied to, explicitly @mentioned, or invoked with `!ask` / `/ask`. Never chimes in unprompted.
    """
    raw = (text or "").strip()

    cleaned = re.sub(r"^\s*@\d{6,20}\b[,:\s]*", "", raw).strip() if is_mentioned else raw

    name_pattern = re.compile(rf"^\s*@?{re.escape(bot_name)}(?:[,:\s]+|$)", re.IGNORECASE)
    cmd_pattern = re.compile(r"^\s*[!/]ask(?:\s+|$)", re.IGNORECASE)

    if not is_group:
        cleaned = name_pattern.sub("", cleaned, count=1).strip()
        cleaned = cmd_pattern.sub("", cleaned, count=1).strip()
        if not cleaned and has_attachment:
            return True, "Baca dan analisis file/gambar yang aku kirim ini secara menyeluruh dan terstruktur."
        return bool(cleaned), cleaned

    matched_name = bool(name_pattern.match(cleaned))
    matched_cmd = bool(cmd_pattern.match(cleaned))
    if not (matched_name or matched_cmd or is_mentioned or is_reply_to_bot):
        return False, ""

    cleaned = name_pattern.sub("", cleaned, count=1).strip()
    cleaned = cmd_pattern.sub("", cleaned, count=1).strip()
    if not cleaned and has_attachment:
        return True, "Baca dan analisis file/gambar yang aku kirim ini secara menyeluruh dan terstruktur."
    return True, cleaned


class WhatsAppBridgeServer:
    """Internal aiohttp server bridging the lightweight Baileys Node.js sidecar to Yume's shared RAG, Artifact Bucket & Agent brain."""

    def __init__(self, bot: ProactiveBot) -> None:
        self.bot = bot
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._chat_locks: dict[str, asyncio.Lock] = {}

    def _get_lock(self, scope_id: str) -> asyncio.Lock:
        lock = self._chat_locks.get(scope_id)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[scope_id] = lock
        return lock

    async def start(self) -> None:
        app = web.Application(client_max_size=24 * 1024 * 1024)
        app.router.add_get("/internal/health", self._handle_health)
        app.router.add_post("/internal/wa/history-sync", self._handle_history_sync)
        app.router.add_post("/internal/wa/revoke", self._handle_revoke)
        app.router.add_post("/internal/wa/message", self._handle_message)

        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, "0.0.0.0", self.bot.settings.wa_bridge_port)
        await self._site.start()
        logger.info("WhatsApp internal bridge API aktif di port %d", self.bot.settings.wa_bridge_port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    def _verify_secret(self, request: web.Request) -> bool:
        expected = self.bot.settings.wa_bridge_secret
        provided = request.headers.get("X-Bridge-Secret", "")
        return bool(expected) and provided == expected

    async def _handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "bot_name": self.bot.settings.bot_name})

    async def _handle_revoke(self, request: web.Request) -> web.Response:
        """Delete revoked WhatsApp messages, links, and artifacts from this chat's scoped store."""
        if not self._verify_secret(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)

        chat_jid = str(payload.get("chat_jid") or "").strip()
        target_id = str(payload.get("message_id") or "").strip()
        if chat_jid and target_id:
            scope_id = make_whatsapp_scope(chat_jid)
            await asyncio.to_thread(self.bot.artifacts.delete_by_external_id, scope_id, target_id)
            logger.info("Pesan/link/artifact WA yang dihapus dibersihkan dari DB (%s, id=%s)", chat_jid, target_id)
        return web.json_response({"ok": True})

    async def _handle_history_sync(self, request: web.Request) -> web.Response:
        if not self._verify_secret(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)

        items = payload.get("messages") or []
        saved = 0
        for item in items[:500]:
            chat_jid = str(item.get("chat_jid") or "").strip()
            text = str(item.get("text") or "").strip()
            if not chat_jid or not text:
                continue
            scope_id = make_whatsapp_scope(chat_jid)
            row_id = await asyncio.to_thread(
                self.bot.rag_memory.add_message,
                platform="whatsapp",
                scope_id=scope_id,
                channel_name=str(item.get("chat_name") or chat_jid),
                author_name=str(item.get("sender_name") or "User"),
                author_id=str(item.get("sender_jid") or ""),
                content=text,
                is_bot=bool(item.get("from_me", False)),
                external_id=str(item.get("message_id") or ""),
                timestamp=float(item.get("timestamp")) if item.get("timestamp") else None,
            )
            if row_id is not None:
                saved += 1

        logger.info("WhatsApp history sync tersimpan ke RAG DB: %d/%d pesan", saved, len(items))
        return web.json_response({"saved": saved})

    async def _handle_message(self, request: web.Request) -> web.Response:
        if not self._verify_secret(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)

        chat_jid = str(payload.get("chat_jid") or "").strip()
        if not chat_jid:
            return web.json_response({"should_reply": False})

        allowed_jids = self.bot.settings.wa_allowed_jids
        if allowed_jids and chat_jid not in allowed_jids:
            return web.json_response({"should_reply": False})

        is_group = bool(payload.get("is_group", chat_jid.endswith("@g.us")))
        chat_name = str(payload.get("chat_name") or chat_jid).strip()
        sender_name = str(payload.get("sender_name") or "User").strip()
        sender_jid = str(payload.get("sender_jid") or chat_jid).strip()
        message_id = str(payload.get("message_id") or "").strip()
        raw_text = str(payload.get("text") or "").strip()
        quoted_text = str(payload.get("quoted_text") or "").strip()
        is_mentioned = bool(payload.get("is_mentioned", False))
        is_reply_to_bot = bool(payload.get("is_reply_to_bot", False))
        attachment = payload.get("attachment")
        has_attachment = isinstance(attachment, dict) and bool(attachment.get("data_b64"))

        scope_id = make_whatsapp_scope(chat_jid)

        # 1. Always persist incoming message text + auto-extract any URLs into this WA chat's isolated store
        stored_text = raw_text
        if has_attachment:
            att_name = str(attachment.get("filename") or "lampiran")
            stored_text = f"{raw_text} [Mengirim file: {att_name}]".strip() if raw_text else f"[Mengirim file: {att_name}]"

        if stored_text:
            await asyncio.to_thread(
                self.bot.rag_memory.add_message,
                platform="whatsapp",
                scope_id=scope_id,
                channel_name=chat_name,
                author_name=sender_name,
                author_id=sender_jid,
                content=stored_text,
                is_bot=False,
                external_id=message_id,
            )

        # 2. Save raw file to scoped Artifact Bucket AND parse/index text into RAG immediately
        parsed_doc: ParsedDocument | None = None
        doc_parse_error = ""
        if has_attachment:
            try:
                raw_bytes = base64.b64decode(str(attachment.get("data_b64") or ""))
                att_filename = str(attachment.get("filename") or "dokumen.bin")
                att_mime = str(attachment.get("mime_type") or "")

                saved_art = await asyncio.to_thread(
                    self.bot.artifacts.save_artifact,
                    platform="whatsapp",
                    scope_id=scope_id,
                    filename=att_filename,
                    raw_bytes=raw_bytes,
                    mime_type=att_mime,
                    source_type="upload",
                    uploaded_by=sender_name,
                    external_id=message_id,
                )

                parsed_doc = await asyncio.to_thread(
                    parse_document_bytes,
                    att_filename,
                    raw_bytes,
                    content_type=att_mime,
                )
                if not parsed_doc.is_image and parsed_doc.chunks:
                    await asyncio.to_thread(
                        self.bot.rag_memory.index_document,
                        platform="whatsapp",
                        scope_id=scope_id,
                        filename=parsed_doc.filename,
                        file_type=parsed_doc.file_type,
                        uploaded_by=sender_name,
                        chunks=parsed_doc.chunks,
                        summary=parsed_doc.summary,
                        page_count=parsed_doc.page_count,
                        char_count=parsed_doc.char_count,
                    )
                logger.info(
                    "File WA tersimpan di bucket & RAG (%s): %s (%d KB, art_id=%s, chunks=%d)",
                    chat_name,
                    att_filename,
                    max(1, len(raw_bytes) // 1024),
                    saved_art.id if saved_art else "-",
                    len(parsed_doc.chunks) if parsed_doc else 0,
                )
            except Exception as exc:
                doc_parse_error = str(exc)
                logger.warning("Gagal parsing lampiran WA di %s: %s", chat_name, exc)

        # 3. Check strict non-proactive trigger rules
        should_reply, user_text = should_reply_whatsapp(
            is_group=is_group,
            text=raw_text,
            bot_name=self.bot.settings.bot_name,
            is_mentioned=is_mentioned,
            is_reply_to_bot=is_reply_to_bot,
            has_attachment=has_attachment,
        )
        if not should_reply:
            return web.json_response({"should_reply": False})

        if not user_text:
            greeting = (
                f"Hai! Aku **{self.bot.settings.bot_name}** ✨ Ada yang bisa aku bantu? "
                "Kamu bisa kirim dokumen apa pun (PDF/DOCX/XLSX/PPTX/CSV/kode/gambar) untuk aku simpan & analisis, "
                "minta daftar link/file tersimpan, gabungkan PDF, ringkas chat grup, belajar terstruktur (termasuk kartu Kanji), "
                "atau bikinin file PDF/Word/PPT/Python."
            )
            return web.json_response(
                {"should_reply": True, "text": format_markdown_for_whatsapp(greeting), "attachments": []}
            )

        async with self._get_lock(scope_id):
            try:
                reply_text, out_attachments = await self._run_whatsapp_agent(
                    scope_id=scope_id,
                    chat_name=chat_name,
                    sender_name=sender_name,
                    user_text=user_text,
                    quoted_text=quoted_text,
                    parsed_doc=parsed_doc,
                    doc_parse_error=doc_parse_error,
                )
            except Exception as exc:
                logger.exception("Error saat menjalankan agent WhatsApp di %s", chat_name)
                reply_text = format_user_friendly_llm_error(exc)
                out_attachments = []

        formatted_reply = format_markdown_for_whatsapp(reply_text)
        for att in out_attachments:
            if att.get("caption"):
                att["caption"] = format_markdown_for_whatsapp(str(att["caption"]))

        if formatted_reply:
            await asyncio.to_thread(
                self.bot.rag_memory.add_message,
                platform="whatsapp",
                scope_id=scope_id,
                channel_name=chat_name,
                author_name=self.bot.settings.bot_name,
                author_id="bot",
                content=formatted_reply[:2500],
                is_bot=True,
            )

        return web.json_response(
            {
                "should_reply": True,
                "text": formatted_reply,
                "attachments": out_attachments,
            }
        )

    async def _summarize_wa_history(
        self,
        *,
        scope_id: str,
        chat_name: str,
        timeframe: str,
        days: int,
        limit: int,
        output_format: str,
        filename: str,
        focus: str,
    ) -> tuple[str, list[dict[str, Any]]]:
        tf = (timeframe or "recent").strip().lower()
        if tf == "today":
            msgs = await asyncio.to_thread(
                self.bot.rag_memory.get_messages_by_timeframe,
                scope_id,
                today_only=True,
                limit=max(20, min(300, limit)),
            )
            period_label = "hari ini"
        elif tf == "days":
            clamped_days = max(1, min(30, days or 3))
            msgs = await asyncio.to_thread(
                self.bot.rag_memory.get_messages_by_timeframe,
                scope_id,
                days=clamped_days,
                limit=max(20, min(350, limit)),
            )
            period_label = f"{clamped_days} hari terakhir"
        else:
            msgs = await asyncio.to_thread(
                self.bot.rag_memory.get_recent_messages,
                scope_id,
                limit=max(10, min(200, limit)),
            )
            period_label = f"{len(msgs)} pesan terakhir"

        if not msgs:
            return (
                f"Belum ada catatan pesan yang tersimpan untuk {period_label} di chat ini. "
                "Catatan mulai terekam sejak aku aktif/bergabung di chat ini ya.",
                [],
            )

        transcript = self.bot.rag_memory.format_messages_transcript(msgs, max_chars=14000)
        focus_instruction = f" Fokuskan ringkasan pada: {focus}." if focus else ""
        prompt = (
            f"Rangkum percakapan WhatsApp '{chat_name}' ({period_label}, {len(msgs)} pesan) secara objektif & terstruktur "
            "dengan bagian: Ringkasan Utama, Poin Diskusi, Keputusan/Kesimpulan, dan Action Items (jika ada). "
            f"Jangan mengarang hal yang tidak ada di transkrip.{focus_instruction}\n\nTranskrip:\n{transcript}"
        )
        summary_msg = await self.bot.llm.complete(
            [
                {
                    "role": "system",
                    "content": "Kamu adalah Yume, notulis yang rapi, akurat, objektif, dan tidak pernah mengarang fakta.",
                },
                {"role": "user", "content": prompt},
            ],
            use_tools=False,
        )
        summary_text = (summary_msg.content or "Ringkasan belum tersedia.").strip()

        if output_format == "chat":
            return summary_text, []

        ext = f".{output_format}"
        raw_name = filename.strip() if filename else f"ringkasan_wa_{tf}{ext}"
        if Path(raw_name).suffix.lower() in ALLOWED_EXTENSIONS:
            target_name = f"{Path(raw_name).stem}{ext}"
        else:
            target_name = f"{raw_name}{ext}"

        generated = await create_file_async(
            target_name,
            summary_text,
            title=f"Ringkasan Chat {chat_name}",
            subtitle=f"Periode: {period_label} ({len(msgs)} pesan)",
            theme="ocean",
        )
        await asyncio.to_thread(
            self.bot.artifacts.save_artifact,
            platform="whatsapp",
            scope_id=scope_id,
            filename=generated.filename,
            raw_bytes=generated.content_bytes,
            mime_type=generated.mime_type,
            source_type="generated",
            uploaded_by=self.bot.settings.bot_name,
        )
        att = {
            "filename": generated.filename,
            "mime_type": generated.mime_type,
            "data_b64": base64.b64encode(generated.content_bytes).decode("ascii"),
            "caption": f"Ringkasan chat {period_label} ({len(msgs)} pesan)",
            "is_image": False,
        }
        return (
            f"Ini ya! Ringkasan chat **{period_label}** ({len(msgs)} pesan) sudah aku siapkan (`{generated.filename}`).",
            [att],
        )

    async def _run_whatsapp_agent(
        self,
        *,
        scope_id: str,
        chat_name: str,
        sender_name: str,
        user_text: str,
        quoted_text: str,
        parsed_doc: ParsedDocument | None,
        doc_parse_error: str,
    ) -> tuple[str, list[dict[str, Any]]]:
        recent_rows = await asyncio.to_thread(
            self.bot.rag_memory.get_recent_messages,
            scope_id,
            limit=self.bot.settings.memory_window_size,
        )
        recent_ids = {m.id for m in recent_rows}

        history_rows = recent_rows[:-1] if recent_rows and not recent_rows[-1].is_bot else recent_rows

        rag_context = await asyncio.to_thread(
            self.bot.rag_memory.build_rag_context,
            scope_id,
            user_text,
            exclude_message_ids=recent_ids,
        )

        active_skills = self.bot.skills.detect_relevant_skills(user_text, max_skills=2)
        preloaded_prompt = self.bot.skills.build_preloaded_skills_prompt(active_skills) if active_skills else ""
        system_prompt = build_system_prompt(
            skill_catalog=self.bot.skills.build_catalog_prompt(),
            preloaded_skills=preloaded_prompt,
            rag_context=rag_context,
            platform="whatsapp",
            tz_offset_hours=self.bot.settings.tz_offset_hours,
        )

        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for row in history_rows[-10:]:
            if row.is_bot:
                messages.append({"role": "assistant", "content": row.content})
            else:
                messages.append({"role": "user", "content": f"[Konteks sebelumnya — {row.author_name}]: {row.content}"})

        turn_parts = [f"[PESAN AKTIF dari {sender_name} — jawab langsung pesan ini]: {user_text}"]
        if quoted_text:
            turn_parts.append(f"[Membalas pesan]: {quoted_text[:600]}")
        image_uris: list[str] = []
        if parsed_doc is not None:
            if parsed_doc.is_image and parsed_doc.image_data_uri:
                image_uris.append(parsed_doc.image_data_uri)
                turn_parts.append(f"[Lampiran Gambar: {parsed_doc.summary}]")
            else:
                warn_txt = f"\nCatatan: {' '.join(parsed_doc.warnings)}" if parsed_doc.warnings else ""
                turn_parts.append(
                    f"[Lampiran Dokumen Baru Tersimpan di Bucket & RAG: {parsed_doc.summary}{warn_txt}]\n\n"
                    f"Isi dokumen:\n{parsed_doc.preview_text}"
                )
        elif doc_parse_error:
            turn_parts.append(f"[Catatan lampiran gagal dibaca: {doc_parse_error}]")

        messages.append(build_multimodal_user_message("\n\n".join(turn_parts), image_uris))

        out_attachments: list[dict[str, Any]] = []

        for _ in range(self.bot.settings.max_tool_iterations):
            assistant_msg = await self.bot.llm.complete(messages, use_tools=True, tools=WHATSAPP_TOOLS)

            if not assistant_msg.tool_calls:
                final_text = (assistant_msg.content or "Maaf ya, aku belum nemu respons yang pas.").strip()
                return final_text, out_attachments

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
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": "Sync skill hanya bisa dilakukan oleh admin dari Discord.",
                        }
                    )

                elif fn_name == "search_chat_memory":
                    hits = await asyncio.to_thread(
                        self.bot.rag_memory.search_messages,
                        scope_id,
                        str(args.get("query", "")),
                        days=int(args["days"]) if args.get("days") else None,
                        limit=int(args.get("limit", 8)),
                    )
                    tool_out = (
                        "Tidak ditemukan pesan yang cocok di riwayat chat ini."
                        if not hits
                        else self.bot.rag_memory.format_messages_transcript(hits, max_chars=6000)
                    )
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out})

                elif fn_name == "search_documents":
                    chunks = await asyncio.to_thread(
                        self.bot.rag_memory.search_documents,
                        scope_id,
                        str(args.get("query", "")),
                        filename=str(args.get("filename", "")),
                        limit=int(args.get("limit", 6)),
                    )
                    tool_out = (
                        "Tidak ditemukan potongan dokumen yang cocok di chat ini."
                        if not chunks
                        else "\n\n".join(f"[{ch.filename} | {ch.section_label}]\n{ch.content}" for ch in chunks)
                    )
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out})

                elif fn_name == "list_documents":
                    docs = await asyncio.to_thread(self.bot.rag_memory.list_documents, scope_id)
                    tool_out = (
                        "Belum ada dokumen yang diunggah di chat ini sejak aku aktif."
                        if not docs
                        else "\n".join(
                            f"- `{d.filename}` ({d.file_type.upper()}, {d.page_count} bagian, oleh {d.uploaded_by})"
                            for d in docs
                        )
                    )
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out})

                elif fn_name == "list_saved_links":
                    links = await asyncio.to_thread(
                        self.bot.rag_memory.list_saved_links,
                        scope_id,
                        query=str(args.get("query", "")),
                        limit=int(args.get("limit", 25)),
                    )
                    tool_out = (
                        "Belum ada link yang tersimpan di chat ini."
                        if not links
                        else "\n".join(
                            f"- {lk.label} (oleh {lk.sender_name}): {lk.url}"
                            for lk in links
                        )
                    )
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out})

                elif fn_name == "list_artifacts":
                    arts = await asyncio.to_thread(
                        self.bot.rag_memory.list_artifacts,
                        scope_id,
                        query=str(args.get("query", "")),
                        limit=30,
                    )
                    tool_out = (
                        "Belum ada file tersimpan di Artifact Bucket chat ini."
                        if not arts
                        else "\n".join(
                            f"- #{a.id} `{a.filename}` ({a.file_type.upper()}, {max(1, a.size_bytes // 1024)} KB, "
                            f"{a.source_type}, oleh {a.uploaded_by or 'Yume'})"
                            for a in arts
                        )
                    )
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out})

                elif fn_name == "send_artifact":
                    requested = [str(x).strip() for x in (args.get("files") or []) if str(x).strip()][:4]
                    sent_names: list[str] = []
                    missing_names: list[str] = []
                    for ident in requested:
                        res = await asyncio.to_thread(self.bot.artifacts.read_artifact, scope_id, ident)
                        if res is None:
                            missing_names.append(ident)
                            continue
                        art, raw_bytes = res
                        out_attachments.append(
                            {
                                "filename": art.filename,
                                "mime_type": art.mime_type,
                                "data_b64": base64.b64encode(raw_bytes).decode("ascii"),
                                "caption": f"Arsip: {art.filename}",
                                "is_image": art.mime_type.startswith("image/"),
                            }
                        )
                        sent_names.append(art.filename)
                    if sent_names:
                        note = f" (tidak ditemukan: {', '.join(missing_names)})" if missing_names else ""
                        return f"Ini ya file dari arsip chat ini: {', '.join(f'`{n}`' for n in sent_names)}{note}", out_attachments
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": f"File tidak ditemukan di bucket chat ini: {', '.join(missing_names or ['(kosong)'])}. Cek daftar dengan `list_artifacts`.",
                        }
                    )

                elif fn_name == "bundle_artifacts":
                    mode = str(args.get("mode", "zip")).strip().lower()
                    req_files = [str(x).strip() for x in (args.get("files") or []) if str(x).strip()] or None
                    out_name = str(args.get("output_filename") or "").strip()
                    try:
                        if mode == "merge_pdf":
                            merged_file, merged_names, skipped = await self.bot.artifacts.merge_pdfs_async(
                                platform="whatsapp",
                                scope_id=scope_id,
                                identifiers=req_files,
                                output_filename=out_name or "gabungan_dokumen.pdf",
                            )
                            out_attachments.append(
                                {
                                    "filename": merged_file.filename,
                                    "mime_type": merged_file.mime_type,
                                    "data_b64": base64.b64encode(merged_file.content_bytes).decode("ascii"),
                                    "caption": f"PDF gabungan ({len(merged_names)} file)",
                                    "is_image": False,
                                }
                            )
                            skip_note = f"\nCatatan dilewati: {', '.join(skipped)}" if skipped else ""
                            return (
                                f"Sudah digabung ya! **{len(merged_names)} file PDF** digabung menjadi **`{merged_file.filename}`**:\n"
                                + "\n".join(f"- {n}" for n in merged_names)
                                + skip_note,
                                out_attachments,
                            )
                        else:
                            zip_file, included = await self.bot.artifacts.zip_artifacts_async(
                                platform="whatsapp",
                                scope_id=scope_id,
                                identifiers=req_files,
                                output_filename=out_name or "arsip_dokumen.zip",
                            )
                            out_attachments.append(
                                {
                                    "filename": zip_file.filename,
                                    "mime_type": zip_file.mime_type,
                                    "data_b64": base64.b64encode(zip_file.content_bytes).decode("ascii"),
                                    "caption": f"Arsip ZIP ({len(included)} file)",
                                    "is_image": False,
                                }
                            )
                            return (
                                f"Sudah dikemas ya! **{len(included)} file** dijadikan **`{zip_file.filename}`**:\n"
                                + "\n".join(f"- {n}" for n in included),
                                out_attachments,
                            )
                    except Exception as exc:
                        messages.append(
                            {"role": "tool", "tool_call_id": tc.id, "content": f"Gagal menggabungkan artifact: {exc}"}
                        )

                elif fn_name == "render_learning_card":
                    try:
                        card_title = str(args.get("title") or "Kartu Belajar").strip()
                        png_bytes = await asyncio.to_thread(
                            render_learning_card_png,
                            title=card_title,
                            level=str(args.get("level") or "").strip(),
                            card_type=str(args.get("card_type") or "script"),
                            items=args.get("items"),
                            summary_points=args.get("summary_points"),
                            example=str(args.get("example") or ""),
                        )
                        out_attachments.append(
                            {
                                "filename": f"kartu_belajar_{len(out_attachments) + 1}.png",
                                "mime_type": "image/png",
                                "data_b64": base64.b64encode(png_bytes).decode("ascii"),
                                "caption": card_title,
                                "is_image": True,
                            }
                        )
                        tool_out = (
                            "Kartu belajar visual berhasil dibuat dan akan dikirim ke WhatsApp bersama balasanmu. "
                            "Sekarang tulis penjelasan terstruktur, panduan penulisan, contoh, dan 2–3 soal latihan."
                        )
                    except Exception as exc:
                        tool_out = f"Gagal membuat kartu belajar ({exc}), lanjutkan penjelasan dalam teks."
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
                    q = str(args.get("query", "")).strip()
                    wdom = str(args.get("wiki_domain", "")).strip()
                    max_img = max(1, min(3, int(args.get("max_results", 2))))
                    candidates: list[tuple[str, str]] = []
                    for item in args.get("image_urls") or []:
                        if isinstance(item, dict) and str(item.get("url") or "").startswith(("http://", "https://")):
                            candidates.append((str(item["url"]), str(item.get("caption") or "Gambar")))
                    if not candidates and q:
                        found = await self.bot.web_search.search_images(q, max_results=max_img * 3, wiki_domain=wdom)
                        candidates = [(f.image_url, f.title) for f in found]

                    sent_imgs = 0
                    for img_url, cap in candidates:
                        if sent_imgs >= max_img:
                            break
                        fetched = await fetch_image(img_url)
                        if fetched is None:
                            continue
                        out_attachments.append(
                            {
                                "filename": f"gambar_{sent_imgs + 1}.{fetched.extension}",
                                "mime_type": fetched.mime_type,
                                "data_b64": base64.b64encode(fetched.data).decode("ascii"),
                                "caption": cap[:200],
                                "is_image": True,
                            }
                        )
                        sent_imgs += 1

                    if sent_imgs > 0:
                        return f"Ini ya, {sent_imgs} gambar untuk **{q or 'permintaanmu'}**:", out_attachments
                    return f"Maaf ya, aku belum nemu gambar web yang bisa diunduh untuk **{q or 'permintaan itu'}**.", []

                elif fn_name == "read_webpage":
                    try:
                        page_text = await self.bot.web_search.read_webpage(args.get("url", ""))
                    except Exception as exc:
                        page_text = f"Gagal membaca halaman web: {exc}"
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": page_text})

                elif fn_name == "generate_file":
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
                        images=args.get("images"),
                        charts=args.get("charts"),
                    )
                    # Archive generated artifact in this chat's bucket so it can be retrieved later too
                    await asyncio.to_thread(
                        self.bot.artifacts.save_artifact,
                        platform="whatsapp",
                        scope_id=scope_id,
                        filename=generated.filename,
                        raw_bytes=generated.content_bytes,
                        mime_type=generated.mime_type,
                        source_type="generated",
                        uploaded_by=self.bot.settings.bot_name,
                    )
                    out_attachments.append(
                        {
                            "filename": generated.filename,
                            "mime_type": generated.mime_type,
                            "data_b64": base64.b64encode(generated.content_bytes).decode("ascii"),
                            "caption": f"Sudah jadi ya! Ini file {generated.filename} untukmu.",
                            "is_image": False,
                        }
                    )
                    return f"Sudah jadi ya! Ini file **{generated.filename}** untukmu:", out_attachments

                elif fn_name == "summarize_channel_history":
                    return await self._summarize_wa_history(
                        scope_id=scope_id,
                        chat_name=chat_name,
                        timeframe=str(args.get("timeframe", "recent")),
                        days=int(args.get("days", 3)),
                        limit=int(args.get("limit", 80)),
                        output_format=str(args.get("output_format", "chat")),
                        filename=str(args.get("filename", "")),
                        focus=str(args.get("focus", "")),
                    )

                else:
                    messages.append(
                        {"role": "tool", "tool_call_id": tc.id, "content": f"Tool `{fn_name}` tidak tersedia di WhatsApp."}
                    )

        final_msg = await self.bot.llm.complete(messages, use_tools=False)
        return (final_msg.content or "Selesai aku proses ya!").strip(), out_attachments
