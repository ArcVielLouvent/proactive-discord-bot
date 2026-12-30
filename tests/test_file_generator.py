import io
from pathlib import Path
from docx import Document
from openpyxl import load_workbook
from pptx import Presentation

from bot.services.file_generator import create_file, sanitize_filename
from bot.services.visual_assets import (
    AssetWorkspace,
    create_banner_illustration,
    create_chart_asset,
)


def test_sanitize_filename_blocks_traversal_and_bad_ext() -> None:
    assert sanitize_filename("../../etc/passwd") == "passwd.md"
    assert sanitize_filename("laporan/q4 2026!.pdf") == "q4_2026.pdf"
    assert sanitize_filename("deck/pitch.pptx") == "pitch.pptx"
    assert sanitize_filename("budget.xlsx") == "budget.xlsx"
    assert sanitize_filename("proposal.docx") == "proposal.docx"
    assert sanitize_filename("script.exe", default_ext=".txt") == "script.txt"
    assert sanitize_filename("") == "dokumen.md"


def test_generate_markdown_text_and_self_contained_html(tmp_path: Path) -> None:
    md = create_file("catatan.md", "# Halo\n- Poin 1")
    assert md.filename == "catatan.md"
    assert md.content_bytes.decode("utf-8").startswith("# Halo")

    txt = create_file("notes.txt", "Isi teks biasa")
    assert txt.filename == "notes.txt"
    assert txt.content_bytes == b"Isi teks biasa"

    ws = AssetWorkspace(tmp_path)
    banner = create_banner_illustration(ws, filename="hero.png", title="Yume Hero")
    html = create_file(
        "landing.html",
        html=f'<h1>Halo Yume</h1><img src="{banner.asset_ref}" />',
        title="Yume Page",
        workspace=ws,
    )
    decoded_html = html.content_bytes.decode("utf-8")
    assert "<!DOCTYPE html>" in decoded_html
    assert "data:image/png;base64," in decoded_html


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


def test_generate_styled_pdf_with_visual_assets_and_custom_html(tmp_path: Path) -> None:
    ws = AssetWorkspace(tmp_path)
    chart = create_chart_asset(
        ws,
        filename="growth.png",
        chart_type="bar",
        title="Pertumbuhan Pengguna",
        labels=["Q1", "Q2", "Q3"],
        datasets=[{"label": "Users", "values": [120, 260, 410]}],
        theme_name="modern_navy",
    )
    assert ws.resolve(chart.asset_ref) is not None
    assert ws.resolve("../../etc/passwd") is None

    # 1. Editorial Markdown -> Styled HTML -> PDF with chart
    md_pdf = create_file(
        "laporan.pdf",
        content="# Ringkasan\n\n> Insight penting dengan *italic* dan **bold**.\n\n| Q | Users |\n|---|---|\n| Q1 | 120 |",
        title="Laporan Kinerja 2026",
        subtitle="Analisis Kuartalan",
        theme="emerald_exec",
        images=[{"src": chart.asset_ref, "caption": "Grafik Pertumbuhan"}],
        workspace=ws,
    )
    assert md_pdf.filename == "laporan.pdf"
    assert md_pdf.content_bytes.startswith(b"%PDF-")
    assert len(md_pdf.content_bytes) > 1000

    # 2. Custom HTML+CSS+SVG+Embedded Image -> PDF
    custom_pdf = create_file(
        "desain_kustom.pdf",
        html=(
            "<html><head><style>body{font-family:sans-serif;}</style></head>"
            f"<body><h1>Custom Report</h1><img src='{chart.asset_ref}' /></body></html>"
        ),
        workspace=ws,
    )
    assert custom_pdf.content_bytes.startswith(b"%PDF-")


def test_generate_styled_docx_with_banner_table_callout_and_image(tmp_path: Path) -> None:
    ws = AssetWorkspace(tmp_path)
    banner = create_banner_illustration(ws, filename="cover.png", title="Proposal Yume", subtitle="2026")
    md_content = (
        "# Ringkasan Proyek\n\n"
        "> Highlight utama untuk stakeholder.\n\n"
        "Ini adalah **proposal resmi** dengan *penekanan*.\n\n"
        f"![Visual Utama]({banner.asset_ref})\n\n"
        "| Modul | Status |\n"
        "| :--- | :--- |\n"
        "| Skills | Aktif |\n"
        "| Docs | Aktif |\n"
    )
    docx_file = create_file(
        "proposal.docx",
        md_content,
        title="Proposal Yume",
        subtitle="Bot Proaktif Berbasis Skill",
        author="Tim Yume",
        theme="pastel_yume",
        workspace=ws,
    )
    assert docx_file.filename == "proposal.docx"
    assert docx_file.content_bytes.startswith(b"PK\x03\x04")

    parsed = Document(io.BytesIO(docx_file.content_bytes))
    assert len(parsed.tables) >= 3  # banner + callout + data table
    assert len(parsed.inline_shapes) == 1


def test_generate_xlsx_multisheet_formulas_and_native_chart() -> None:
    xlsx_file = create_file(
        "anggaran.xlsx",
        theme="emerald_exec",
        sheets=[
            {
                "name": "Budget",
                "headers": ["Item", "Biaya"],
                "rows": [["Server GCP", "0"], ["Domain", "150000"], ["Total", "=SUM(B2:B3)"]],
                "charts": [{"type": "bar", "title": "Alokasi Biaya", "value_col": 2}],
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
    assert ws["B3"].value == 150000
    assert ws["B4"].value == "=SUM(B2:B3)"
    assert len(ws._charts) == 1


def test_generate_pptx_with_cover_cards_and_split_image(tmp_path: Path) -> None:
    ws = AssetWorkspace(tmp_path)
    chart = create_chart_asset(
        ws,
        filename="pie.png",
        chart_type="donut",
        title="Distribusi Fitur",
        labels=["Docs", "Music", "Mod"],
        datasets=[{"label": "Share", "values": [50, 30, 20]}],
    )
    pptx_file = create_file(
        "deck.pptx",
        title="Presentasi Yume",
        subtitle="AI Agent Discord",
        theme="editorial_warm",
        cover_image=chart.asset_ref,
        slides=[
            {
                "title": "Metrik Utama",
                "cards": [
                    {"value": "34+", "title": "Agent Skills", "desc": "Langsung dari GitHub publik"},
                    {"value": "8", "title": "Format Dokumen", "desc": "PDF, DOCX, PPTX, XLSX, HTML"},
                ],
                "notes": "Jelaskan 30 detik",
            },
            {
                "title": "Distribusi Penggunaan",
                "bullets": ["Dokumen berdesain visual", "Musik multi-platform", "Moderasi aman RBAC"],
                "image": chart.asset_ref,
            },
        ],
        workspace=ws,
    )
    assert pptx_file.filename == "deck.pptx"
    assert pptx_file.content_bytes.startswith(b"PK\x03\x04")

    prs = Presentation(io.BytesIO(pptx_file.content_bytes))
    assert len(prs.slides) == 3
    assert prs.slides[1].notes_slide.notes_text_frame.text == "Jelaskan 30 detik"
