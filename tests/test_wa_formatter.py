from bot.services.wa_formatter import markdown_to_whatsapp


def test_markdown_bold_italic_strike_and_headings() -> None:
    src = (
        "# Ringkasan Materi\n"
        "## **Sub Judul**\n\n"
        "Ini adalah **teks tebal**, *teks miring*, ***tebal miring***, dan ~~dicoret~~.\n"
        "Juga ada __bold underscore__ dan `kode **jangan** diubah`.\n"
        "---\n"
        "- Poin pertama\n"
        "* Poin kedua\n"
        "  - Sub poin\n"
    )
    out = markdown_to_whatsapp(src)
    assert "*Ringkasan Materi*" in out
    assert "*Sub Judul*" in out
    assert "**" not in out
    assert "~~" not in out
    assert "*teks tebal*" in out
    assert "_teks miring_" in out
    assert "*_tebal miring_*" in out
    assert "~dicoret~" in out
    assert "*bold underscore*" in out
    assert "`kode **jangan** diubah`" in out
    assert "• Poin pertama" in out
    assert "• Poin kedua" in out
    assert "  - Sub poin" in out
    assert "──────────" in out


def test_preserves_native_whatsapp_bold_when_no_double_asterisks() -> None:
    src = "Halo! Ini *tebal WA*, _miring WA_, dan ~coret WA~."
    out = markdown_to_whatsapp(src)
    assert out == "Halo! Ini *tebal WA*, _miring WA_, dan ~coret WA~."


def test_converts_fenced_code_blocks_and_protects_contents() -> None:
    src = (
        "Contoh Python:\n"
        "```python\n"
        "# komentar jangan jadi heading\n"
        "hasil = 2 ** 8\n"
        "```\n"
        "Selesai **ya**!"
    )
    out = markdown_to_whatsapp(src)
    assert "```python" not in out
    assert "```\n# komentar jangan jadi heading\nhasil = 2 ** 8\n```" in out
    assert "Selesai *ya*!" in out


def test_converts_markdown_tables_and_links() -> None:
    src = (
        "Lihat [Dokumentasi Resmi](https://example.com/docs) atau <https://example.com/raw>.\n\n"
        "| Fitur | Status | Catatan |\n"
        "| :--- | :--- | :--- |\n"
        "| **RAG** | Aktif | Terisolasi |\n"
        "| WA Bridge | Aktif | Baileys v7 |\n"
    )
    out = markdown_to_whatsapp(src)
    assert "Dokumentasi Resmi (https://example.com/docs)" in out
    assert "https://example.com/raw" in out
    assert "<https://" not in out
    assert "| :--- |" not in out
    assert "• *RAG*" in out
    assert "  - Status: Aktif" in out
    assert "  - Catatan: Terisolasi" in out
    assert "• *WA Bridge*" in out
