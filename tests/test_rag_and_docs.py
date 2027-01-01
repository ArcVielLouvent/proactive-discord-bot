import io
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
import pytest
from PIL import Image
from pypdf import PdfReader

from bot.cogs.agent import resolve_authorized_discord_scope
from bot.services.artifact_store import ScopedArtifactBucket, create_any_file_async
from bot.services.doc_reader import parse_document_bytes
from bot.services.file_generator import create_file
from bot.services.llm import WHATSAPP_TOOLS
from bot.services.rag_memory import RAGMemoryStore, make_discord_scope, make_whatsapp_scope
from bot.services.wa_formatter import format_markdown_for_whatsapp
from bot.services.wa_server import should_reply_whatsapp


@pytest.mark.asyncio
async def test_native_code_file_generation_preserves_py_extension_and_unwraps_fences() -> None:
    gen = await create_any_file_async(
        "cleaner.py",
        "```python\ndef clean(x):\n    return x.strip()\n```",
    )
    assert gen.filename == "cleaner.py"
    assert "python" in gen.mime_type
    text = gen.content_bytes.decode("utf-8")
    assert "```" not in text
    assert "def clean(x):" in text

    gen_json = await create_any_file_async("config.json", '{"enabled": true}')
    assert gen_json.filename == "config.json"
    assert "json" in gen_json.mime_type


def test_scoped_artifact_bucket_links_merge_pdf_zip_and_revoke(tmp_path: Path) -> None:
    store = RAGMemoryStore(db_path=tmp_path / "rag.db", tz_offset_hours=7)
    bucket = ScopedArtifactBucket(rag_store=store, bucket_dir=tmp_path / "artifacts", max_total_mb=50)
    try:
        wa_a = make_whatsapp_scope("1203630001@g.us")
        wa_b = make_whatsapp_scope("1203630002@g.us")

        # 1. Auto-extract Figma links and revoke deleted message
        store.add_message(
            platform="whatsapp",
            scope_id=wa_a,
            channel_name="Grup UXD",
            author_name="Hasha",
            author_id="62811",
            content="https://www.figma.com/design/WBg9RV66/UXD-P09-Ideasi-Bounty-Issue-GitHub?node-id=0-1",
            external_id="msg-figma-9",
        )
        store.add_message(
            platform="whatsapp",
            scope_id=wa_a,
            channel_name="Grup UXD",
            author_name="Armand",
            author_id="62822",
            content="https://www.figma.com/design/DELETED/Wrong-Link",
            external_id="msg-deleted-1",
        )
        assert len(store.list_saved_links(wa_a, query="figma")) == 2
        assert store.list_saved_links(wa_b, query="figma") == []  # strict isolation

        bucket.delete_by_external_id(wa_a, "msg-deleted-1")
        remaining_links = store.list_saved_links(wa_a, query="figma")
        assert len(remaining_links) == 1
        assert "UXD P09 Ideasi" in remaining_links[0].label

        # 2. Save two PDFs into Group A bucket & verify Group B cannot read them
        pdf1 = create_file("P02_Problem_Framing.pdf", "# P02\nProblem framing content.", title="P02")
        pdf2 = create_file("P03_Research_Plan.pdf", "# P03\nResearch plan content.", title="P03")

        art1 = bucket.save_artifact(
            platform="whatsapp",
            scope_id=wa_a,
            filename=pdf1.filename,
            raw_bytes=pdf1.content_bytes,
            mime_type="application/pdf",
            uploaded_by="Armand",
        )
        art2 = bucket.save_artifact(
            platform="whatsapp",
            scope_id=wa_a,
            filename=pdf2.filename,
            raw_bytes=pdf2.content_bytes,
            mime_type="application/pdf",
            uploaded_by="Hasha",
        )
        assert art1 is not None and art2 is not None
        assert len(store.list_artifacts(wa_a)) == 2
        assert store.list_artifacts(wa_b) == []
        assert bucket.read_artifact(wa_b, "P02") is None

        # 3. RAG context immediately includes BOTH artifacts and Figma links
        ctx = store.build_rag_context(wa_a, "ingat semua file dan link di atas")
        assert "P02_Problem_Framing.pdf" in ctx
        assert "P03_Research_Plan.pdf" in ctx
        assert "UXD-P09-Ideasi-Bounty-Issue-GitHub" in ctx

        # 4. Merge PDFs strictly from Group A
        merged, merged_names, skipped = bucket.merge_pdfs(
            platform="whatsapp",
            scope_id=wa_a,
            identifiers=["P02", "P03"],
            output_filename="UXD_Gabungan.pdf",
        )
        assert merged.filename == "UXD_Gabungan.pdf"
        assert merged_names == ["P02_Problem_Framing.pdf", "P03_Research_Plan.pdf"]
        assert skipped == []
        assert len(PdfReader(io.BytesIO(merged.content_bytes)).pages) >= 2

        # 5. Bundle ZIP strictly from Group A
        zfile, included = bucket.zip_artifacts(
            platform="whatsapp",
            scope_id=wa_a,
            identifiers=["P02", "P03"],
            output_filename="UXD_Arsip.zip",
        )
        assert zfile.filename == "UXD_Arsip.zip"
        with zipfile.ZipFile(io.BytesIO(zfile.content_bytes)) as zf:
            assert set(zf.namelist()) == {"P02_Problem_Framing.pdf", "P03_Research_Plan.pdf"}
    finally:
        store.close()


def test_format_markdown_for_whatsapp_converts_all_syntax_cleanly() -> None:
    md = (
        "## Ringkasan **Hari Ini**\n\n"
        "--- \n\n"
        "* **Poin 1**: belajar *Hiragana* dan ~~Romaji~~ dengan ***semangat***.\n"
        "* **Link**: cek [Repo Yume](https://github.com/ArcVielLouvent/proactive_bot_test)\n"
        "* **Kode**: jalankan `docker_compose_up` atau hitung 2 * 3 * 4\n\n"
        "```python\n"
        "print('**jangan_diubah**')\n"
        "```\n\n"
        "| Modul | Status | Catatan |\n"
        "| :--- | :--- | :--- |\n"
        "| **RAG** | Aktif | Terisolasi |\n"
        "| WA | Aktif | Tanpa proaktif |\n"
    )
    out = format_markdown_for_whatsapp(md)

    assert "##" not in out
    assert "**" not in out
    assert "~~" not in out
    assert "---" not in out
    assert "*Ringkasan Hari Ini*" in out
    assert "- *Poin 1*: belajar _Hiragana_ dan ~Romaji~ dengan *_semangat_*." in out
    assert "Repo Yume (https://github.com/ArcVielLouvent/proactive_bot_test)" in out
    assert "`docker_compose_up`" in out
    assert "2 * 3 * 4" in out
    assert "```\nprint('**jangan_diubah**')\n```" in out
    assert "```python" not in out
    assert "- *RAG* — Status: Aktif | Catatan: Terisolasi" in out
    assert "- *WA* — Status: Aktif | Catatan: Tanpa proaktif" in out


def test_rag_memory_strict_isolation_between_discord_servers_channels_and_whatsapp(tmp_path: Path) -> None:
    store = RAGMemoryStore(db_path=tmp_path / "rag.db", tz_offset_hours=7)
    try:
        dc_server1_ch1 = make_discord_scope(111, 222)
        dc_server1_ch2 = make_discord_scope(111, 223)
        dc_server2_ch1 = make_discord_scope(999, 888)
        wa_group_a = make_whatsapp_scope("1203630001@g.us")
        wa_group_b = make_whatsapp_scope("1203630002@g.us")
        wa_dm = make_whatsapp_scope("62812345@s.whatsapp.net")

        now = time.time()
        store.add_message(
            platform="discord",
            scope_id=dc_server1_ch1,
            channel_name="general",
            author_name="Armand",
            author_id="1",
            content="Deadline proyek KPL Asesmen 3 hari Jumat malam jam 23:59",
            timestamp=now - 3600,
        )
        store.add_message(
            platform="discord",
            scope_id=dc_server1_ch2,
            channel_name="pengumuman",
            author_name="Admin",
            author_id="2",
            content="Jadwal rapat sprint server 1 hari Senin jam 19:00",
            timestamp=now - 3000,
        )
        store.add_message(
            platform="discord",
            scope_id=dc_server2_ch1,
            channel_name="general",
            author_name="OrangLain",
            author_id="3",
            content="Rahasia internal server 2 tentang jadwal rapat",
            timestamp=now - 2400,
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
        store.add_message(
            platform="whatsapp",
            scope_id=wa_dm,
            channel_name="DM Pribadi",
            author_name="Armand",
            author_id="62812345",
            content="Catatan pribadi jadwal praktikum",
            timestamp=now - 600,
        )

        with pytest.raises(ValueError):
            store.add_message(
                platform="whatsapp",
                scope_id=dc_server1_ch1,
                channel_name="x",
                author_name="x",
                author_id="x",
                content="cross-platform injection",
            )

        assert store.search_messages(dc_server1_ch1, "jadwal rapat") == []
        assert store.search_messages(dc_server1_ch1, "praktikum lab") == []
        assert len(store.search_messages(dc_server1_ch1, "deadline KPL")) == 1

        s2_hits = store.search_messages(dc_server2_ch1, "jadwal rapat")
        assert len(s2_hits) == 1
        assert "server 2" in s2_hits[0].content

        wa_a_hits = store.search_messages(wa_group_a, "praktikum")
        assert len(wa_a_hits) == 1
        assert "gedung D" in wa_a_hits[0].content
        assert store.search_messages(wa_group_a, "deadline KPL") == []

        wa_dm_hits = store.search_messages(wa_dm, "praktikum")
        assert len(wa_dm_hits) == 1
        assert "Catatan pribadi" in wa_dm_hits[0].content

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


def test_discord_cross_channel_same_server_rbac_and_cross_server_block() -> None:
    member_user = SimpleNamespace(id=10)
    bot_user = SimpleNamespace(id=999)

    guild1 = SimpleNamespace(id=1001, me=bot_user, text_channels=[], threads=[], voice_channels=[])
    guild2 = SimpleNamespace(id=2002, me=bot_user, text_channels=[], threads=[], voice_channels=[])

    def _perms(view: bool, read_hist: bool):
        return SimpleNamespace(view_channel=view, read_message_history=read_hist)

    ch1 = SimpleNamespace(
        id=11,
        name="general",
        guild=guild1,
        permissions_for=lambda m: _perms(True, True),
    )
    ch2_public = SimpleNamespace(
        id=12,
        name="pengumuman",
        guild=guild1,
        permissions_for=lambda m: _perms(True, True),
    )
    ch3_admin_secret = SimpleNamespace(
        id=13,
        name="admin-rahasia",
        guild=guild1,
        permissions_for=lambda m: _perms(False, False) if m.id == member_user.id else _perms(True, True),
    )
    ch_other_server = SimpleNamespace(
        id=21,
        name="general-server-2",
        guild=guild2,
        permissions_for=lambda m: _perms(True, True),
    )

    guild1.text_channels = [ch1, ch2_public, ch3_admin_secret]
    guild1.get_channel_or_thread = lambda cid: {11: ch1, 12: ch2_public, 13: ch3_admin_secret}.get(cid)

    target, scope, err = resolve_authorized_discord_scope(
        guild=guild1, current_channel=ch1, author=member_user, requested_channel=""
    )
    assert err is None and target is ch1 and scope == "discord:1001:11"

    target, scope, err = resolve_authorized_discord_scope(
        guild=guild1, current_channel=ch1, author=member_user, requested_channel="#pengumuman"
    )
    assert err is None and target is ch2_public and scope == "discord:1001:12"

    target, scope, err = resolve_authorized_discord_scope(
        guild=guild1, current_channel=ch1, author=member_user, requested_channel="#admin-rahasia"
    )
    assert target is None and scope is None and err is not None

    target, scope, err = resolve_authorized_discord_scope(
        guild=guild1, current_channel=ch1, author=member_user, requested_channel=f"<#{ch_other_server.id}>"
    )
    assert target is None and scope is None and err is not None

    dm_ch = SimpleNamespace(id=555, name="dm")
    target, scope, err = resolve_authorized_discord_scope(
        guild=None, current_channel=dm_ch, author=member_user, requested_channel="#pengumuman"
    )
    assert target is None and scope is None and err is not None


def test_whatsapp_tools_have_zero_cross_channel_parameters() -> None:
    for tool in WHATSAPP_TOOLS:
        props = tool["function"]["parameters"].get("properties", {})
        assert "channel" not in props, f"WA tool {tool['function']['name']} must not expose 'channel' param!"


def test_universal_doc_reader_and_rag_indexing(tmp_path: Path) -> None:
    store = RAGMemoryStore(db_path=tmp_path / "docs.db")
    try:
        scope = make_whatsapp_scope("628123456@s.whatsapp.net")

        docx_gen = create_file(
            "laporan.docx",
            "# Evaluasi Q4\n\nPendapatan naik 35% berkat otomatisasi cloud.\n\n| Bulan | Omzet |\n|---|---|\n| Okt | 120 |\n| Nov | 180 |",
            title="Laporan Keuangan",
        )
        parsed_docx = parse_document_bytes(docx_gen.filename, docx_gen.content_bytes)
        assert parsed_docx.file_type == "docx"
        assert "35%" in parsed_docx.preview_text
        assert len(parsed_docx.chunks) >= 1

        xlsx_gen = create_file(
            "budget.xlsx",
            sheets=[{"name": "Biaya", "headers": ["Item", "Harga"], "rows": [["VPS", "100"], ["Domain", "200"]]}],
        )
        parsed_xlsx = parse_document_bytes(xlsx_gen.filename, xlsx_gen.content_bytes)
        assert parsed_xlsx.file_type == "xlsx"
        assert "Ringkasan Numerik" in parsed_xlsx.preview_text

        pptx_gen = create_file(
            "deck.pptx",
            title="Pitch Deck",
            slides=[{"title": "Strategi", "bullets": ["Ekspansi B2B", "Optimasi latency"]}],
        )
        parsed_pptx = parse_document_bytes(pptx_gen.filename, pptx_gen.content_bytes)
        assert parsed_pptx.file_type == "pptx"
        assert "Ekspansi B2B" in parsed_pptx.preview_text

        parsed_csv = parse_document_bytes("data.csv", b"Kota,Jumlah\nBandung,120\nJakarta,240\n")
        assert parsed_csv.file_type == "csv"
        assert "sum=360.00" in parsed_csv.preview_text

        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as zf:
            zf.writestr("catatan.md", "# Arsitektur\nMenggunakan SQLite FTS5 untuk RAG ringan.")
        parsed_zip = parse_document_bytes("bundle.zip", zbuf.getvalue())
        assert parsed_zip.file_type == "zip"
        assert "SQLite FTS5" in parsed_zip.preview_text

        img_buf = io.BytesIO()
        Image.new("RGB", (200, 120), (14, 165, 233)).save(img_buf, format="PNG")
        parsed_img = parse_document_bytes("struk.png", img_buf.getvalue(), content_type="image/png")
        assert parsed_img.is_image is True
        assert parsed_img.image_data_uri.startswith("data:image/png;base64,")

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
        assert store.search_documents(make_discord_scope(1, 2), "otomatisasi cloud") == []
    finally:
        store.close()


def test_whatsapp_trigger_rules_non_proactive_no_manual_tag_needed() -> None:
    ok, cleaned = should_reply_whatsapp(is_group=False, text="ringkas chat hari ini")
    assert ok and cleaned == "ringkas chat hari ini"

    ok, cleaned = should_reply_whatsapp(is_group=False, text="", has_attachment=True)
    assert ok and "analisis" in cleaned.lower()

    ok, _ = should_reply_whatsapp(is_group=True, text="eh besok kuliah jam berapa ya?")
    assert not ok

    ok, cleaned = should_reply_whatsapp(is_group=True, text="Yume, ringkas chat grup 3 hari terakhir dong")
    assert ok and cleaned == "ringkas chat grup 3 hari terakhir dong"

    ok, cleaned = should_reply_whatsapp(is_group=True, text="bikin jadi PDF dong", is_reply_to_bot=True)
    assert ok and cleaned == "bikin jadi PDF dong"
