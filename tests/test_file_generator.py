from bot.services.file_generator import create_file, sanitize_filename


def test_sanitize_filename_blocks_traversal_and_bad_ext() -> None:
    assert sanitize_filename("../../etc/passwd") == "passwd.md"
    assert sanitize_filename("laporan/q4 2026!.pdf") == "q4_2026.pdf"
    assert sanitize_filename("script.exe", default_ext=".txt") == "script.txt"
    assert sanitize_filename("") == "dokumen.md"


def test_generate_markdown_and_text() -> None:
    md = create_file("catatan.md", "# Halo\n- Poin 1")
    assert md.filename == "catatan.md"
    assert md.content_bytes.decode("utf-8").startswith("# Halo")

    txt = create_file("notes.txt", "Isi teks biasa")
    assert txt.filename == "notes.txt"
    assert txt.content_bytes == b"Isi teks biasa"


def test_generate_csv_structured_and_raw() -> None:
    structured = create_file(
        "riset.csv",
        headers=["Nama", "Skor"],
        rows=[["Lavalink", "95"], ["yt-dlp", "60"]],
    )
    decoded = structured.content_bytes.decode("utf-8-sig")
    assert "Nama,Skor" in decoded
    assert "Lavalink,95" in decoded

    raw = create_file("raw.csv", content="a,b\n1,2\n")
    assert "a,b" in raw.content_bytes.decode("utf-8-sig")


def test_generate_pdf_handles_markdown_and_unicode_safely() -> None:
    content = (
        "# Ringkasan Rapat — 2026\n\n"
        "## Poin Utama\n"
        "- Menjalankan bot dengan **Lavalink v4** dan “LavaSrc”\n"
        "- Validasi emoji 🚀 dan tanda baca … tanpa crash\n\n"
        "### Catatan\n"
        "Paragraf penutup yang cukup panjang untuk memastikan wrapping bekerja di halaman A4."
    )
    pdf_file = create_file("ringkasan.pdf", content, title="Laporan Server Discord")
    assert pdf_file.filename == "ringkasan.pdf"
    assert pdf_file.content_bytes.startswith(b"%PDF-")
    assert len(pdf_file.content_bytes) > 500
