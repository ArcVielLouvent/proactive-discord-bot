import io
from docx import Document
from openpyxl import load_workbook
from pptx import Presentation

from bot.services.file_generator import create_file, sanitize_filename


def test_sanitize_filename_blocks_traversal_and_bad_ext() -> None:
    assert sanitize_filename("../../etc/passwd") == "passwd.md"
    assert sanitize_filename("laporan/q4 2026!.pdf") == "q4_2026.pdf"
    assert sanitize_filename("deck/pitch.pptx") == "pitch.pptx"
    assert sanitize_filename("budget.xlsx") == "budget.xlsx"
    assert sanitize_filename("proposal.docx") == "proposal.docx"
    assert sanitize_filename("script.exe", default_ext=".txt") == "script.txt"
    assert sanitize_filename("") == "dokumen.md"


def test_generate_markdown_text_and_html() -> None:
    md = create_file("catatan.md", "# Halo\n- Poin 1")
    assert md.filename == "catatan.md"
    assert md.content_bytes.decode("utf-8").startswith("# Halo")

    txt = create_file("notes.txt", "Isi teks biasa")
    assert txt.filename == "notes.txt"
    assert txt.content_bytes == b"Isi teks biasa"

    html = create_file("landing.html", "<h1>Halo Yume</h1>", title="Yume Page")
    decoded_html = html.content_bytes.decode("utf-8")
    assert "<!DOCTYPE html>" in decoded_html
    assert "<title>Yume Page</title>" in decoded_html
    assert "<h1>Halo Yume</h1>" in decoded_html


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


def test_generate_docx_with_headings_bullets_and_table() -> None:
    md_content = (
        "# Ringkasan Proyek\n\n"
        "Ini adalah **proposal resmi** untuk bot Yume.\n\n"
        "- Fitur musik multi-platform\n"
        "- Sistem skill GitHub\n\n"
        "| Modul | Status |\n"
        "| :--- | :--- |\n"
        "| Skills | Aktif |\n"
        "| Docs | Aktif |\n"
    )
    docx_file = create_file("proposal.docx", md_content, title="Proposal Yume")
    assert docx_file.filename == "proposal.docx"
    assert docx_file.content_bytes.startswith(b"PK\x03\x04")

    parsed = Document(io.BytesIO(docx_file.content_bytes))
    all_text = "\n".join(p.text for p in parsed.paragraphs)
    assert "Proposal Yume" in all_text
    assert "Ringkasan Proyek" in all_text
    assert len(parsed.tables) == 1
    assert parsed.tables[0].cell(1, 0).text == "Skills"


def test_generate_xlsx_multisheet_and_formulas() -> None:
    xlsx_file = create_file(
        "anggaran.xlsx",
        sheets=[
            {
                "name": "Budget",
                "headers": ["Item", "Biaya"],
                "rows": [["Server GCP", "0"], ["Domain", "150000"], ["Total", "=SUM(B2:B3)"]],
            },
            {
                "name": "Notes",
                "headers": ["Catatan"],
                "rows": [["Always Free e2-micro"]],
            },
        ],
    )
    assert xlsx_file.filename == "anggaran.xlsx"
    assert xlsx_file.content_bytes.startswith(b"PK\x03\x04")

    wb = load_workbook(io.BytesIO(xlsx_file.content_bytes), data_only=False)
    assert wb.sheetnames == ["Budget", "Notes"]
    ws = wb["Budget"]
    assert ws["A1"].value == "Item"
    assert ws["B3"].value == 150000
    assert ws["B4"].value == "=SUM(B2:B3)"


def test_generate_pptx_structured_and_markdown() -> None:
    pptx_file = create_file(
        "deck.pptx",
        title="Presentasi Yume",
        slides=[
            {"title": "Latar Belakang", "bullets": ["Bot proaktif", "Skill-driven"], "notes": "Jelaskan 30 detik"},
            {"title": "Arsitektur", "bullets": ["Discord.py", "Lavalink v4", "GitHub Skills"]},
        ],
    )
    assert pptx_file.filename == "deck.pptx"
    assert pptx_file.content_bytes.startswith(b"PK\x03\x04")

    prs = Presentation(io.BytesIO(pptx_file.content_bytes))
    assert len(prs.slides) == 3  # 1 cover + 2 content slides
    assert prs.slides[1].notes_slide.notes_text_frame.text == "Jelaskan 30 detik"
