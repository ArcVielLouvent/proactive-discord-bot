import io
from PIL import Image
from docx import Document
from openpyxl import load_workbook
from pptx import Presentation

from bot.services.file_generator import _inline_remote_images_in_html, create_file, sanitize_filename
from bot.services.media import FetchedImage, _build_header_profiles, normalize_image_bytes, render_chart_png


def _sample_fetched_image(url: str = "https://example.com/hero.png?a=1&b=2") -> FetchedImage:
    raw_buf = io.BytesIO()
    Image.new("RGB", (320, 180), (37, 99, 235)).save(raw_buf, format="PNG")
    data, mime, w, h = normalize_image_bytes(raw_buf.getvalue())
    return FetchedImage(url=url, data=data, mime_type=mime, width=w, height=h)


def test_sanitize_filename_blocks_traversal_and_bad_ext() -> None:
    assert sanitize_filename("../../etc/passwd") == "passwd.md"
    assert sanitize_filename("laporan/q4 2026!.pdf") == "q4_2026.pdf"
    assert sanitize_filename("deck/pitch.pptx") == "pitch.pptx"
    assert sanitize_filename("budget.xlsx") == "budget.xlsx"
    assert sanitize_filename("proposal.docx") == "proposal.docx"
    assert sanitize_filename("script.exe", default_ext=".txt") == "script.txt"
    assert sanitize_filename("") == "dokumen.md"


def test_media_header_profiles_avoid_avif_and_support_wikimedia() -> None:
    wiki_profiles = _build_header_profiles("https://upload.wikimedia.org/wikipedia/commons/a/ab/Test.jpg")
    assert "YumeDiscordBot" in wiki_profiles[0]["User-Agent"]
    assert "image/avif" not in wiki_profiles[0]["Accept"]

    web_profiles = _build_header_profiles("https://example.com/photo.jpg")
    assert "Referer" in web_profiles[0]
    assert "image/avif" not in web_profiles[0]["Accept"]


def test_inline_html_unescapes_entities_and_drops_unreachable_imgs() -> None:
    img = _sample_fetched_image("https://example.com/hero.png?a=1&b=2")
    raw_html = (
        '<img src="https://example.com/hero.png?a=1&amp;b=2" alt="ok" />'
        '<img src="https://broken.example.invalid/missing.png" alt="bad" />'
    )
    out, count = _inline_remote_images_in_html(raw_html, {img.url: img})
    assert count == 1
    assert "data:image/png;base64," in out
    assert "broken.example.invalid" not in out


def test_render_chart_png_all_types() -> None:
    for chart_type in ("bar", "horizontal_bar", "pie", "line"):
        png = render_chart_png(
            {
                "type": chart_type,
                "title": f"Test {chart_type}",
                "labels": ["Q1", "Q2", "Q3"],
                "values": [12, 28, 41],
                "unit": "%",
            }
        )
        assert png.startswith(b"\x89PNG")
        with Image.open(io.BytesIO(png)) as img:
            assert img.size == (800, 460)


def test_generate_markdown_text_and_html() -> None:
    md = create_file("catatan.md", "# Halo\n- Poin 1")
    assert md.filename == "catatan.md"
    assert md.content_bytes.decode("utf-8").startswith("# Halo")

    txt = create_file("notes.txt", "Isi teks biasa")
    assert txt.filename == "notes.txt"
    assert txt.content_bytes == b"Isi teks biasa"

    img = _sample_fetched_image()
    html = create_file(
        "landing.html",
        "# Halo Yume\n\nParagraf utama.",
        title="Yume Page",
        theme="emerald",
        images=[{"url": img.url, "caption": "Ilustrasi Cover", "placement": "cover"}],
        image_map={img.url: img},
    )
    decoded_html = html.content_bytes.decode("utf-8")
    assert "<!DOCTYPE html>" in decoded_html
    assert "data:image/png;base64," in decoded_html
    assert html.embedded_images == 1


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


def test_generate_pdf_designed_with_image_and_chart() -> None:
    img = _sample_fetched_image()
    content = (
        "# Ringkasan Rapat — 2026\n\n"
        "> Catatan penting dalam callout box dengan *teks miring* dan **teks tebal**.\n\n"
        "## Poin Utama\n"
        "- Menjalankan bot dengan **Lavalink v4** dan “LavaSrc”\n\n"
        "| Modul | Skor |\n"
        "| :--- | :--- |\n"
        "| PDF | 98 |\n"
    )
    pdf_file = create_file(
        "ringkasan.pdf",
        content,
        title="Laporan Server Discord",
        subtitle="Edisi Visual & Analitik",
        theme="ocean",
        images=[{"url": img.url, "caption": "Cover Visual", "placement": "cover"}],
        charts=[{"type": "bar", "title": "Metrik Adopsi", "labels": ["Jan", "Feb"], "values": [40, 85]}],
        image_map={img.url: img},
    )
    assert pdf_file.filename == "ringkasan.pdf"
    assert pdf_file.content_bytes.startswith(b"%PDF-")
    assert pdf_file.embedded_images == 1
    assert pdf_file.embedded_charts == 1


def test_generate_docx_with_banner_callout_table_image_and_chart() -> None:
    img = _sample_fetched_image()
    md_content = (
        "# Ringkasan Proyek\n\n"
        "Ini adalah **proposal resmi** dengan *penekanan* untuk bot Yume.\n\n"
        "> Highlight penting dalam kotak callout.\n\n"
        "- Fitur musik multi-platform\n"
        "- Sistem skill GitHub\n\n"
        "| Modul | Status |\n"
        "| :--- | :--- |\n"
        "| Skills | Aktif |\n"
        "| Docs | Aktif |\n"
    )
    docx_file = create_file(
        "proposal.docx",
        md_content,
        title="Proposal Yume",
        subtitle="Dokumen Desain Terintegrasi",
        theme="editorial",
        images=[{"url": img.url, "caption": "Banner Proyek"}],
        charts=[{"type": "pie", "title": "Distribusi Tugas", "labels": ["AI", "Docs"], "values": [60, 40]}],
        image_map={img.url: img},
    )
    assert docx_file.filename == "proposal.docx"
    assert docx_file.content_bytes.startswith(b"PK\x03\x04")
    assert docx_file.embedded_images == 1
    assert docx_file.embedded_charts == 1

    parsed = Document(io.BytesIO(docx_file.content_bytes))
    assert len(parsed.tables) >= 3
    assert len(parsed.inline_shapes) == 2


def test_generate_xlsx_multisheet_formulas_and_chart() -> None:
    xlsx_file = create_file(
        "anggaran.xlsx",
        theme="emerald",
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
        charts=[{"type": "bar", "title": "Perbandingan Biaya", "labels": ["GCP", "Domain"], "values": [0, 150000]}],
    )
    assert xlsx_file.filename == "anggaran.xlsx"
    assert xlsx_file.content_bytes.startswith(b"PK\x03\x04")
    assert xlsx_file.embedded_charts == 1

    wb = load_workbook(io.BytesIO(xlsx_file.content_bytes), data_only=False)
    assert wb.sheetnames == ["Budget", "Notes", "Charts"]
    ws = wb["Budget"]
    assert ws["B3"].value == 150000
    assert ws["B4"].value == "=SUM(B2:B3)"


def test_generate_pptx_themed_with_image_stats_and_chart() -> None:
    img = _sample_fetched_image()
    pptx_file = create_file(
        "deck.pptx",
        title="Presentasi Yume",
        subtitle="Arsitektur Modern",
        theme="midnight",
        images=[{"url": img.url, "caption": "Cover"}],
        charts=[{"type": "line", "title": "Pertumbuhan", "labels": ["W1", "W2"], "values": [10, 45]}],
        slides=[
            {
                "title": "Latar Belakang",
                "bullets": ["Bot proaktif", "Skill-driven"],
                "stats": [{"label": "Skills", "value": "34+"}, {"label": "Format", "value": "8"}],
                "image_url": img.url,
                "notes": "Jelaskan 30 detik",
            },
            {"title": "Arsitektur", "layout": "section"},
        ],
        image_map={img.url: img},
    )
    assert pptx_file.filename == "deck.pptx"
    assert pptx_file.content_bytes.startswith(b"PK\x03\x04")
    assert pptx_file.embedded_images == 2
    assert pptx_file.embedded_charts == 1

    prs = Presentation(io.BytesIO(pptx_file.content_bytes))
    assert len(prs.slides) == 4
    assert prs.slides[1].notes_slide.notes_text_frame.text == "Jelaskan 30 detik"
