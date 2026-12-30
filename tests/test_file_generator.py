import io

from docx import Document
from openpyxl import load_workbook
from pptx import Presentation

from bot.services.file_generator import create_file, sanitize_filename


def test_sanitize_filename_blocks_traversal_and_bad_ext() -> None:
    assert sanitize_filename("../../etc/passwd") == "passwd.md"
    assert sanitize_filename("laporan/q4 2026!.pdf") == "q4_2026.pdf"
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

    html = create_file("landing.html", "<h1>Halo Dunia</h1>", title="Landing Page")
    decoded_html = html.content_bytes.decode("utf-8")
    assert "<!DOCTYPE html>" in decoded_html
    assert "<title>Landing Page</title>" in decoded_html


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


def test_generate_docx_with_headings_lists_and_table() -> None:
    md_content = (
        "## Ringkasan Eksekutif\n"
        "Proyek **Yume** siap diluncurkan dengan *skill system*.\n\n"
        "- Mendukung `.docx`, `.xlsx`, `.pptx`\n"
        "- Sinkron langsung dari GitHub\n\n"
        "| Format | Engine |\n"
        "| --- | --- |\n"
        "| Word | python-docx |\n"
        "| Excel | openpyxl |\n"
    )
    out = create_file("proposal.docx", md_content, title="Proposal Proyek Yume")
    assert out.filename == "proposal.docx"
    assert out.content_bytes.startswith(b"PK")

    doc = Document(io.BytesIO(out.content_bytes))
    all_text = "\n".join(p.text for p in doc.paragraphs)
    assert "Proposal Proyek Yume" in all_text
    assert "Ringkasan Eksekutif" in all_text
    assert len(doc.tables) == 1
    assert doc.tables[0].rows[0].cells[0].text == "Format"
    assert doc.tables[0].rows[1].cells[1].text == "python-docx"


def test_generate_xlsx_multi_sheet_with_formulas() -> None:
    out = create_file(
        "anggaran.xlsx",
        sheets=[
            {
                "name": "Biaya Server",
                "headers": ["Item", "Biaya USD"],
                "rows": [
                    ["GCP e2-micro", "0"],
                    ["Domain", "12.5"],
                    ["Total", "=SUM(B2:B3)"],
                ],
            },
            {
                "name": "Catatan",
                "headers": ["Keterangan"],
                "rows": [["Free tier aktif"]],
            },
        ],
    )
    assert out.filename == "anggaran.xlsx"
    assert out.content_bytes.startswith(b"PK")

    wb = load_workbook(io.BytesIO(out.content_bytes))
    assert wb.sheetnames == ["Biaya Server", "Catatan"]
    ws = wb["Biaya Server"]
    assert ws["B2"].value == 0
    assert ws["B3"].value == 12.5
    assert ws["B4"].value == "=SUM(B2:B3)"


def test_generate_pptx_structured_and_markdown() -> None:
    out = create_file(
        "pitch_deck.pptx",
        title="Yume Bot Pitch",
        theme="dark",
        slides=[
            {"title": "Yume AI", "subtitle": "Proactive Discord Assistant"},
            {
                "title": "Fitur Utama",
                "bullets": ["Skill GitHub publik", "Musik anti-salah", "Moderasi RBAC"],
                "notes": "Jelaskan integrasi anthropics/skills",
            },
        ],
    )
    assert out.filename == "pitch_deck.pptx"
    assert out.content_bytes.startswith(b"PK")

    prs = Presentation(io.BytesIO(out.content_bytes))
    assert len(prs.slides) == 2
    assert prs.slides[1].notes_slide.notes_text_frame.text == "Jelaskan integrasi anthropics/skills"

    # Markdown fallback slides
    md_deck = create_file("auto.pptx", "## Slide A\n- Poin 1\n\n---\n\n## Slide B\n- Poin 2")
    prs2 = Presentation(io.BytesIO(md_deck.content_bytes))
    assert len(prs2.slides) == 2
