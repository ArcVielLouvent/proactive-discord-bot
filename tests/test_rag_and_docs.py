import io
import time
import zipfile
from pathlib import Path
from PIL import Image

from bot.services.doc_reader import parse_document_bytes
from bot.services.file_generator import create_file
from bot.services.rag_memory import RAGMemoryStore, make_discord_scope, make_whatsapp_scope
from bot.services.wa_server import should_reply_whatsapp


def test_rag_memory_strict_isolation_between_discord_and_whatsapp(tmp_path: Path) -> None:
    store = RAGMemoryStore(db_path=tmp_path / "rag.db", tz_offset_hours=7)
    try:
        dc_scope = make_discord_scope(111, 222)
        wa_group_a = make_whatsapp_scope("1203630001@g.us")
        wa_group_b = make_whatsapp_scope("1203630002@g.us")

        now = time.time()
        store.add_message(
            platform="discord",
            scope_id=dc_scope,
            channel_name="general",
            author_name="Armand",
            author_id="1",
            content="Deadline proyek KPL Asesmen 3 hari Jumat malam jam 23:59",
            timestamp=now - 3600,
        )
        store.add_message(
            platform="whatsapp",
            scope_id=wa_group_a,
            channel_name="Grup Kampus",
            author_name="Budi",
            author_id="628111",
            content="Besok kumpul praktikum di lab gedung D jam 09:00",
            timestamp=now - 1800,
        )
        store.add_message(
            platform="whatsapp",
            scope_id=wa_group_b,
            channel_name="Grup Lain",
            author_name="Citra",
            author_id="628222",
            content="Praktikum lab dibatalkan karena hujan deras",
            timestamp=now - 1200,
        )

        # Discord cannot see WhatsApp memories
        dc_hits = store.search_messages(dc_scope, "praktikum lab")
        assert dc_hits == []
        dc_kpl = store.search_messages(dc_scope, "deadline KPL")
        assert len(dc_kpl) == 1
        assert "Jumat" in dc_kpl[0].content

        # WhatsApp Group A cannot see Group B or Discord
        wa_a_hits = store.search_messages(wa_group_a, "praktikum lab")
        assert len(wa_a_hits) == 1
        assert "gedung D" in wa_a_hits[0].content
        assert store.search_messages(wa_group_a, "deadline KPL") == []

        # Timeframe filter: today_only vs days
        old_ts = now - (5 * 86400)
        store.add_message(
            platform="whatsapp",
            scope_id=wa_group_a,
            channel_name="Grup Kampus",
            author_name="Budi",
            author_id="628111",
            content="Pesan 5 hari lalu",
            timestamp=old_ts,
        )
        today_msgs = store.get_messages_by_timeframe(wa_group_a, today_only=True, now=now)
        assert all("5 hari lalu" not in m.content for m in today_msgs)
        week_msgs = store.get_messages_by_timeframe(wa_group_a, days=7, now=now)
        assert any("5 hari lalu" in m.content for m in week_msgs)
    finally:
        store.close()


def test_universal_doc_reader_and_rag_indexing(tmp_path: Path) -> None:
    store = RAGMemoryStore(db_path=tmp_path / "docs.db")
    try:
        scope = make_whatsapp_scope("628123456@s.whatsapp.net")

        # 1. DOCX
        docx_gen = create_file(
            "laporan.docx",
            "# Evaluasi Q4\n\nPendapatan naik 35% berkat otomatisasi cloud.\n\n| Bulan | Omzet |\n|---|---|\n| Okt | 120 |\n| Nov | 180 |",
            title="Laporan Keuangan",
        )
        parsed_docx = parse_document_bytes(docx_gen.filename, docx_gen.content_bytes)
        assert parsed_docx.file_type == "docx"
        assert "35%" in parsed_docx.preview_text
        assert len(parsed_docx.chunks) >= 1

        # 2. XLSX
        xlsx_gen = create_file(
            "budget.xlsx",
            sheets=[{"name": "Biaya", "headers": ["Item", "Harga"], "rows": [["VPS", "100"], ["Domain", "200"]]}],
        )
        parsed_xlsx = parse_document_bytes(xlsx_gen.filename, xlsx_gen.content_bytes)
        assert parsed_xlsx.file_type == "xlsx"
        assert "Ringkasan Numerik" in parsed_xlsx.preview_text

        # 3. PPTX
        pptx_gen = create_file(
            "deck.pptx",
            title="Pitch Deck",
            slides=[{"title": "Strategi", "bullets": ["Ekspansi B2B", "Optimasi latency"]}],
        )
        parsed_pptx = parse_document_bytes(pptx_gen.filename, pptx_gen.content_bytes)
        assert parsed_pptx.file_type == "pptx"
        assert "Ekspansi B2B" in parsed_pptx.preview_text

        # 4. CSV
        parsed_csv = parse_document_bytes("data.csv", b"Kota,Jumlah\nBandung,120\nJakarta,240\n")
        assert parsed_csv.file_type == "csv"
        assert "sum=360.00" in parsed_csv.preview_text

        # 5. ZIP containing a markdown file
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as zf:
            zf.writestr("catatan.md", "# Arsitektur\nMenggunakan SQLite FTS5 untuk RAG ringan.")
        parsed_zip = parse_document_bytes("bundle.zip", zbuf.getvalue())
        assert parsed_zip.file_type == "zip"
        assert "SQLite FTS5" in parsed_zip.preview_text

        # 6. Image -> multimodal data URI
        img_buf = io.BytesIO()
        Image.new("RGB", (200, 120), (14, 165, 233)).save(img_buf, format="PNG")
        parsed_img = parse_document_bytes("struk.png", img_buf.getvalue(), content_type="image/png")
        assert parsed_img.is_image is True
        assert parsed_img.image_data_uri.startswith("data:image/png;base64,")

        # Index DOCX into WA scope and verify isolated RAG retrieval
        store.index_document(
            platform="whatsapp",
            scope_id=scope,
            filename=parsed_docx.filename,
            file_type=parsed_docx.file_type,
            uploaded_by="Armand",
            chunks=parsed_docx.chunks,
            summary=parsed_docx.summary,
            page_count=parsed_docx.page_count,
            char_count=parsed_docx.char_count,
        )
        found = store.search_documents(scope, "otomatisasi cloud")
        assert len(found) >= 1
        assert found[0].filename == "laporan.docx"
        # Different scope cannot see this document
        assert store.search_documents(make_discord_scope(1, 2), "otomatisasi cloud") == []
    finally:
        store.close()


def test_whatsapp_trigger_rules_non_proactive_no_manual_tag_needed() -> None:
    # Private DM: always replies without tag or wake word
    ok, cleaned = should_reply_whatsapp(is_group=False, text="ringkas chat hari ini")
    assert ok and cleaned == "ringkas chat hari ini"

    # Private DM with attachment only
    ok, cleaned = should_reply_whatsapp(is_group=False, text="", has_attachment=True)
    assert ok and "analisis" in cleaned.lower()

    # Group: normal chatter -> silent (proactive OFF on WA!)
    ok, _ = should_reply_whatsapp(is_group=True, text="eh besok kuliah jam berapa ya?")
    assert not ok

    # Group: call by name "yume ..." without needing @tag -> replies!
    ok, cleaned = should_reply_whatsapp(is_group=True, text="Yume, ringkas chat grup 3 hari terakhir dong")
    assert ok and cleaned == "ringkas chat grup 3 hari terakhir dong"

    # Group: reply to Yume's message -> replies without needing name or tag
    ok, cleaned = should_reply_whatsapp(is_group=True, text="bikin jadi PDF dong", is_reply_to_bot=True)
    assert ok and cleaned == "bikin jadi PDF dong"
