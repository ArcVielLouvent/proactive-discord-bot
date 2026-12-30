from __future__ import annotations

import csv
import gc
import html as html_lib
import io
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import markdown as md_lib
from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Inches, Pt, RGBColor as DocxRGBColor
from fpdf import FPDF
from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, PieChart, Reference
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.util import Inches as PptxInches, Pt as PptxPt

from bot.services.visual_assets import AssetWorkspace, get_theme_palette

logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = {".md", ".txt", ".csv", ".pdf", ".docx", ".xlsx", ".pptx", ".html"}

MIME_TYPES = {
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".html": "text/html; charset=utf-8",
}

_UNICODE_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
)

_LATIN1_REPLACEMENTS = {
    "\u2014": "-",
    "\u2013": "-",
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2022": "-",
    "\u2026": "...",
    "\u00a0": " ",
}

_INLINE_TOKEN_RE = re.compile(r"(\*\*[^*]+\*\*|\*[^*\n]+\*|`[^`]+`)")
_ORDERED_LIST_RE = re.compile(r"^\d+\.\s+(.*)$")
_MD_TABLE_SEP_RE = re.compile(r"^\|?[\s:\-|\+]+\|?$")
_MD_IMAGE_RE = re.compile(r"^!\[([^\]]*)\]\(([^)]+)\)$")
_ASSET_URI_RE = re.compile(r"asset://([a-zA-Z0-9_.-]+)")


@dataclass(frozen=True)
class GeneratedFile:
    filename: str
    content_bytes: bytes
    mime_type: str
    engine: str = "standard"


def sanitize_filename(filename: str, default_ext: str = ".md") -> str:
    """Prevent path traversal and guarantee an allowed file extension."""
    raw_name = os.path.basename((filename or "").strip())
    if not raw_name:
        raw_name = f"dokumen{default_ext}"

    stem = Path(raw_name).stem
    ext = Path(raw_name).suffix.lower()

    if ext not in ALLOWED_EXTENSIONS:
        ext = default_ext if default_ext in ALLOWED_EXTENSIONS else ".txt"

    clean_stem = re.sub(r"[^a-zA-Z0-9_\-.]+", "_", stem).strip("._-")
    if not clean_stem:
        clean_stem = "dokumen"

    return f"{clean_stem[:80]}{ext}"


def _hex_to_rgb_tuple(hex_color: str) -> tuple[int, int, int]:
    cleaned = (hex_color or "#0F172A").lstrip("#")
    if len(cleaned) != 6:
        return (15, 23, 42)
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


def _to_latin1_safe(text: str) -> str:
    for src, dst in _LATIN1_REPLACEMENTS.items():
        text = text.replace(src, dst)
    return text.encode("latin-1", errors="replace").decode("latin-1")


def _find_unicode_font() -> str | None:
    for path in _UNICODE_FONT_CANDIDATES:
        if os.path.isfile(path):
            return path
    return None


def _strip_inline_markdown(text: str) -> str:
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", text)
    text = re.sub(r"(?<!_)_([^_\n]+)_(?!_)", r"\1", text)
    text = re.sub(r"`(.+?)`", r"\1", text)
    return text


def _inline_asset_uris(text: str, workspace: AssetWorkspace | None) -> str:
    """Replace asset://<filename> references with self-contained base64 data URIs."""
    if not workspace or "asset://" not in text:
        return text

    def _replace(match: re.Match[str]) -> str:
        ref = match.group(0)
        data_uri = workspace.to_data_uri(ref)
        return data_uri if data_uri else ref

    return _ASSET_URI_RE.sub(_replace, text)


def _add_formatted_runs(paragraph: Any, text: str) -> None:
    pos = 0
    for match in _INLINE_TOKEN_RE.finditer(text):
        if match.start() > pos:
            paragraph.add_run(text[pos : match.start()])
        token = match.group(0)
        if token.startswith("**") and token.endswith("**"):
            run = paragraph.add_run(token[2:-2])
            run.bold = True
        elif token.startswith("*") and token.endswith("*"):
            run = paragraph.add_run(token[1:-1])
            run.italic = True
        elif token.startswith("`") and token.endswith("`"):
            run = paragraph.add_run(token[1:-1])
            run.font.name = "Consolas"
        pos = match.end()
    if pos < len(text):
        paragraph.add_run(text[pos:])


def _parse_markdown_table_block(lines: list[str]) -> list[list[str]]:
    parsed_rows: list[list[str]] = []
    for raw in lines:
        stripped = raw.strip()
        if _MD_TABLE_SEP_RE.match(stripped) and "-" in stripped:
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if cells:
            parsed_rows.append(cells)
    return parsed_rows


def _render_editorial_html(
    *,
    content: str,
    title: str | None = None,
    subtitle: str | None = None,
    author: str | None = None,
    theme: str = "modern_navy",
    cover_image: str | None = None,
    images: list[dict[str, str]] | None = None,
    workspace: AssetWorkspace | None = None,
) -> str:
    palette = get_theme_palette(theme)
    doc_title = (title or "Dokumen").strip()
    doc_subtitle = (subtitle or "").strip()
    doc_author = (author or "Disusun oleh Yume").strip()

    # Convert Markdown body into clean HTML (tables, code blocks, lists, bold/italic, images)
    md_html = md_lib.markdown(
        content or "",
        extensions=["tables", "fenced_code", "sane_lists", "nl2br"],
    )

    cover_img_html = ""
    if cover_image:
        cover_img_html = (
            f'<div class="cover-media">'
            f'<img src="{html_lib.escape(cover_image, quote=True)}" alt="{html_lib.escape(doc_title, quote=True)}" />'
            f"</div>"
        )

    gallery_html = ""
    if images:
        fig_blocks: list[str] = []
        for item in images:
            src = str(item.get("src") or item.get("asset_ref") or item.get("url") or "").strip()
            if not src:
                continue
            # Avoid duplicating images already referenced inline in the markdown body
            if src in (content or ""):
                continue
            caption = html_lib.escape(str(item.get("caption") or item.get("title") or "").strip())
            cap_tag = f"<figcaption>{caption}</figcaption>" if caption else ""
            fig_blocks.append(
                f'<figure class="visual-card"><img src="{html_lib.escape(src, quote=True)}" alt="{caption}" />'
                f"{cap_tag}</figure>"
            )
        if fig_blocks:
            gallery_html = (
                '<section class="visual-section">'
                "<h2>Lampiran Visual &amp; Grafik</h2>"
                f'<div class="visual-grid">{"".join(fig_blocks)}</div>'
                "</section>"
            )

    safe_title = html_lib.escape(doc_title)
    safe_subtitle = f'<p class="hero-subtitle">{html_lib.escape(doc_subtitle)}</p>' if doc_subtitle else ""
    safe_author = html_lib.escape(doc_author)

    full_html = f"""<!DOCTYPE html>
<html lang="id">
<head>
  <meta charset="utf-8" />
  <title>{safe_title}</title>
  <style>
    @page {{
      size: A4;
      margin: 18mm 16mm 20mm 16mm;
      @bottom-left {{
        content: "{doc_title.replace('"', "'")[:60]}";
        font-family: "DejaVu Sans", "Liberation Sans", sans-serif;
        font-size: 8.5pt;
        color: {palette["muted"]};
      }}
      @bottom-right {{
        content: "Halaman " counter(page) " / " counter(pages);
        font-family: "DejaVu Sans", "Liberation Sans", sans-serif;
        font-size: 8.5pt;
        color: {palette["muted"]};
      }}
    }}
    @page :first {{
      margin-top: 12mm;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      font-family: "DejaVu Sans", "Liberation Sans", sans-serif;
      color: {palette["ink"]};
      background: {palette["surface"]};
      font-size: 10pt;
      line-height: 1.62;
      margin: 0;
    }}
    .hero {{
      background: linear-gradient(135deg, {palette["primary"]} 0%, {palette["accent"]} 100%);
      color: #FFFFFF;
      padding: 26px 28px;
      border-radius: 12px;
      margin-bottom: 22px;
    }}
    .hero-badge {{
      display: inline-block;
      font-size: 8pt;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      background: rgba(255, 255, 255, 0.16);
      padding: 4px 10px;
      border-radius: 999px;
      margin-bottom: 10px;
    }}
    .hero h1 {{
      margin: 0 0 8px 0;
      font-size: 21pt;
      line-height: 1.22;
      color: #FFFFFF;
      border: none;
      padding: 0;
    }}
    .hero-subtitle {{
      margin: 0 0 12px 0;
      font-size: 10.5pt;
      color: rgba(255, 255, 255, 0.9);
    }}
    .hero-meta {{
      font-size: 8.5pt;
      color: rgba(255, 255, 255, 0.8);
      border-top: 1px solid rgba(255, 255, 255, 0.22);
      padding-top: 10px;
      margin-top: 10px;
    }}
    .cover-media {{
      margin: 0 0 22px 0;
      border-radius: 10px;
      overflow: hidden;
      border: 1px solid {palette["border"]};
    }}
    .cover-media img {{
      display: block;
      width: 100%;
      max-height: 240px;
      object-fit: cover;
    }}
    h1 {{
      font-size: 16pt;
      color: {palette["primary"]};
      margin: 22px 0 10px 0;
      padding-bottom: 5px;
      border-bottom: 2px solid {palette["accent"]};
      page-break-after: avoid;
    }}
    h2 {{
      font-size: 13pt;
      color: {palette["primary"]};
      margin: 18px 0 8px 0;
      padding-left: 10px;
      border-left: 4px solid {palette["accent"]};
      page-break-after: avoid;
    }}
    h3 {{
      font-size: 11pt;
      color: {palette["accent"]};
      margin: 14px 0 6px 0;
      page-break-after: avoid;
    }}
    p {{
      margin: 0 0 10px 0;
    }}
    ul, ol {{
      margin: 0 0 12px 0;
      padding-left: 20px;
    }}
    li {{
      margin-bottom: 4px;
    }}
    blockquote {{
      margin: 14px 0;
      padding: 12px 16px;
      background: {palette["tint"]};
      border-left: 4px solid {palette["accent"]};
      border-radius: 0 8px 8px 0;
      color: {palette["ink"]};
    }}
    blockquote p:last-child {{ margin-bottom: 0; }}
    table {{
      width: 100%;
      border-collapse: collapse;
      margin: 14px 0 18px 0;
      font-size: 9.2pt;
      page-break-inside: auto;
    }}
    thead th {{
      background: {palette["primary"]};
      color: #FFFFFF;
      text-align: left;
      padding: 8px 10px;
      font-weight: bold;
    }}
    tbody td {{
      padding: 8px 10px;
      border-bottom: 1px solid {palette["border"]};
      vertical-align: top;
    }}
    tbody tr:nth-child(even) {{
      background: {palette["tint"]};
    }}
    code {{
      font-family: "DejaVu Sans Mono", monospace;
      font-size: 8.8pt;
      background: {palette["tint"]};
      padding: 1px 4px;
      border-radius: 4px;
    }}
    pre {{
      background: #0F172A;
      color: #F8FAFC;
      padding: 12px 14px;
      border-radius: 8px;
      overflow-x: auto;
      font-size: 8.5pt;
      line-height: 1.45;
      margin: 12px 0;
    }}
    pre code {{
      background: transparent;
      color: inherit;
      padding: 0;
    }}
    img {{
      max-width: 100%;
      height: auto;
      border-radius: 8px;
    }}
    .visual-section {{
      margin-top: 22px;
      page-break-inside: avoid;
    }}
    .visual-card {{
      margin: 12px 0 16px 0;
      padding: 10px;
      background: {palette["bg"]};
      border: 1px solid {palette["border"]};
      border-radius: 10px;
      text-align: center;
      page-break-inside: avoid;
    }}
    .visual-card img {{
      display: block;
      margin: 0 auto;
      max-height: 290px;
      object-fit: contain;
    }}
    .visual-card figcaption {{
      margin-top: 8px;
      font-size: 8.8pt;
      color: {palette["muted"]};
      font-style: italic;
    }}
    hr {{
      border: none;
      border-top: 1px solid {palette["border"]};
      margin: 18px 0;
    }}
  </style>
</head>
<body>
  <header class="hero">
    <div class="hero-badge">Dokumen Resmi</div>
    <h1>{safe_title}</h1>
    {safe_subtitle}
    <div class="hero-meta">{safe_author}</div>
  </header>
  {cover_img_html}
  <main class="doc-body">
    {md_html}
  </main>
  {gallery_html}
</body>
</html>
"""
    return _inline_asset_uris(full_html, workspace)


def _generate_pdf_fpdf_fallback(filename: str, content: str, *, title: str | None = None) -> GeneratedFile:
    """Emergency fallback PDF renderer using fpdf2 if WeasyPrint is unavailable."""
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.set_margins(left=15, top=15, right=15)
    pdf.add_page()

    unicode_font = _find_unicode_font()
    use_unicode = False
    font_family = "Helvetica"

    if unicode_font:
        try:
            pdf.add_font("CustomUnicode", "", unicode_font)
            pdf.add_font("CustomUnicode", "B", unicode_font)
            font_family = "CustomUnicode"
            use_unicode = True
        except Exception:
            use_unicode = False
            font_family = "Helvetica"

    def _prepare(text: str) -> str:
        cleaned = _strip_inline_markdown(text)
        return cleaned if use_unicode else _to_latin1_safe(cleaned)

    if title:
        pdf.set_font(font_family, "B", 16)
        pdf.set_x(pdf.l_margin)
        pdf.multi_cell(pdf.epw, 9, _prepare(title), new_x="LMARGIN", new_y="NEXT")
        pdf.ln(3)

    lines = (content or "").replace("\r\n", "\n").split("\n")
    for raw_line in lines:
        line = raw_line.strip()
        if not line or _MD_IMAGE_RE.match(line):
            pdf.ln(3)
            continue

        pdf.set_x(pdf.l_margin)
        if line.startswith("### "):
            pdf.set_font(font_family, "B", 12)
            pdf.multi_cell(pdf.epw, 7, _prepare(line[4:]), new_x="LMARGIN", new_y="NEXT")
            pdf.ln(1)
        elif line.startswith("## "):
            pdf.set_font(font_family, "B", 13.5)
            pdf.multi_cell(pdf.epw, 8, _prepare(line[3:]), new_x="LMARGIN", new_y="NEXT")
            pdf.ln(1.5)
        elif line.startswith("# "):
            pdf.set_font(font_family, "B", 15)
            pdf.multi_cell(pdf.epw, 9, _prepare(line[2:]), new_x="LMARGIN", new_y="NEXT")
            pdf.ln(2)
        elif line.startswith(("- ", "* ")):
            pdf.set_font(font_family, "", 10.5)
            pdf.set_x(pdf.l_margin + 4)
            pdf.multi_cell(pdf.epw - 4, 6, f"-  {_prepare(line[2:])}", new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.set_font(font_family, "", 10.5)
            pdf.multi_cell(pdf.epw, 6, _prepare(line), new_x="LMARGIN", new_y="NEXT")

    return GeneratedFile(
        filename=filename,
        content_bytes=bytes(pdf.output()),
        mime_type=MIME_TYPES[".pdf"],
        engine="fpdf2-fallback",
    )


def generate_markdown(filename: str, content: str) -> GeneratedFile:
    safe_name = sanitize_filename(filename, default_ext=".md")
    if not safe_name.endswith(".md"):
        safe_name = f"{Path(safe_name).stem}.md"
    return GeneratedFile(
        filename=safe_name,
        content_bytes=content.encode("utf-8"),
        mime_type=MIME_TYPES[".md"],
        engine="markdown",
    )


def generate_text(filename: str, content: str) -> GeneratedFile:
    safe_name = sanitize_filename(filename, default_ext=".txt")
    if not safe_name.endswith(".txt"):
        safe_name = f"{Path(safe_name).stem}.txt"
    return GeneratedFile(
        filename=safe_name,
        content_bytes=content.encode("utf-8"),
        mime_type=MIME_TYPES[".txt"],
        engine="plaintext",
    )


def generate_html(
    filename: str,
    content: str = "",
    *,
    html: str | None = None,
    title: str | None = None,
    workspace: AssetWorkspace | None = None,
) -> GeneratedFile:
    safe_name = sanitize_filename(filename, default_ext=".html")
    if not safe_name.endswith(".html"):
        safe_name = f"{Path(safe_name).stem}.html"

    body = (html if html is not None else content or "").strip()
    if "<html" not in body.lower():
        doc_title = html_lib.escape(title or Path(safe_name).stem)
        body = (
            '<!DOCTYPE html>\n<html lang="id">\n<head>\n'
            '  <meta charset="utf-8" />\n'
            '  <meta name="viewport" content="width=device-width, initial-scale=1.0" />\n'
            f"  <title>{doc_title}</title>\n"
            "</head>\n<body>\n"
            f"{body}\n"
            "</body>\n</html>\n"
        )
    inlined = _inline_asset_uris(body, workspace)
    return GeneratedFile(
        filename=safe_name,
        content_bytes=inlined.encode("utf-8"),
        mime_type=MIME_TYPES[".html"],
        engine="html5-self-contained",
    )


def generate_csv(
    filename: str,
    content: str = "",
    *,
    headers: list[str] | None = None,
    rows: list[list[Any]] | None = None,
) -> GeneratedFile:
    safe_name = sanitize_filename(filename, default_ext=".csv")
    if not safe_name.endswith(".csv"):
        safe_name = f"{Path(safe_name).stem}.csv"

    buffer = io.StringIO()
    if rows is not None or headers is not None:
        writer = csv.writer(buffer)
        if headers:
            writer.writerow([str(h) for h in headers])
        if rows:
            for row in rows:
                writer.writerow([str(cell) for cell in row])
        csv_text = buffer.getvalue()
    else:
        csv_text = content.replace("\r\n", "\n").replace("\r", "\n")

    return GeneratedFile(
        filename=safe_name,
        content_bytes=csv_text.encode("utf-8-sig"),
        mime_type=MIME_TYPES[".csv"],
        engine="csv",
    )


def generate_pdf(
    filename: str,
    content: str = "",
    *,
    html: str | None = None,
    title: str | None = None,
    subtitle: str | None = None,
    author: str | None = None,
    theme: str = "modern_navy",
    cover_image: str | None = None,
    images: list[dict[str, str]] | None = None,
    workspace: AssetWorkspace | None = None,
) -> GeneratedFile:
    """Render a magazine-grade PDF using WeasyPrint (HTML5+CSS3+SVG+Images) with fpdf2 fallback."""
    safe_name = sanitize_filename(filename, default_ext=".pdf")
    if not safe_name.endswith(".pdf"):
        safe_name = f"{Path(safe_name).stem}.pdf"

    if html and html.strip():
        html_doc = html.strip()
        if "<html" not in html_doc.lower():
            doc_title = html_lib.escape(title or Path(safe_name).stem)
            html_doc = f'<!DOCTYPE html><html lang="id"><head><meta charset="utf-8"><title>{doc_title}</title></head><body>{html_doc}</body></html>'
        html_doc = _inline_asset_uris(html_doc, workspace)
        engine_label = "WeasyPrint (Custom HTML/CSS)"
    else:
        html_doc = _render_editorial_html(
            content=content,
            title=title or Path(safe_name).stem.replace("_", " ").title(),
            subtitle=subtitle,
            author=author,
            theme=theme,
            cover_image=cover_image,
            images=images,
            workspace=workspace,
        )
        engine_label = f"WeasyPrint (Editorial Theme: {theme})"

    try:
        from weasyprint import HTML

        base_url = str(workspace.root) if workspace is not None else None
        raw_pdf = HTML(string=html_doc, base_url=base_url).write_pdf()
        gc.collect()
        return GeneratedFile(
            filename=safe_name,
            content_bytes=raw_pdf,
            mime_type=MIME_TYPES[".pdf"],
            engine=engine_label,
        )
    except Exception as exc:
        logger.warning("WeasyPrint gagal merender PDF, jatuh ke fpdf2 fallback: %s", exc)
        fallback_text = content or re.sub(r"<[^>]+>", " ", html_doc)
        return _generate_pdf_fpdf_fallback(safe_name, fallback_text, title=title)


def _set_cell_shading(cell: Any, fill_hex: str) -> None:
    clean_hex = fill_hex.lstrip("#")
    shading = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{clean_hex}"/>')
    cell._tc.get_or_add_tcPr().append(shading)


def _set_cell_margins(cell: Any, top: int = 100, bottom: int = 100, left: int = 140, right: int = 140) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    tc_mar = OxmlElement("w:tcMar")
    for side, val in (("top", top), ("bottom", bottom), ("left", left), ("right", right)):
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), str(val))
        node.set(qn("w:type"), "dxa")
        tc_mar.append(node)
    tc_pr.append(tc_mar)


def _embed_docx_image(doc: Any, ref: str, caption: str, workspace: AssetWorkspace | None) -> bool:
    img_path = workspace.resolve(ref) if workspace else None
    if img_path is None:
        return False
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(8)
    p.paragraph_format.space_after = Pt(4)
    p.add_run().add_picture(str(img_path), width=Inches(5.6))

    if caption:
        cap_p = doc.add_paragraph()
        cap_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        cap_p.paragraph_format.space_after = Pt(10)
        run = cap_p.add_run(caption)
        run.italic = True
        run.font.size = Pt(9)
        run.font.color.rgb = DocxRGBColor(0x64, 0x74, 0x8B)
    return True


def generate_docx(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    subtitle: str | None = None,
    author: str | None = None,
    theme: str = "modern_navy",
    cover_image: str | None = None,
    images: list[dict[str, str]] | None = None,
    workspace: AssetWorkspace | None = None,
) -> GeneratedFile:
    """Create a richly styled Word (.docx) document with theme banner, tables, callouts, and embedded images."""
    safe_name = sanitize_filename(filename, default_ext=".docx")
    if not safe_name.endswith(".docx"):
        safe_name = f"{Path(safe_name).stem}.docx"

    palette = get_theme_palette(theme)
    primary_rgb = DocxRGBColor(*_hex_to_rgb_tuple(palette["primary"]))
    accent_rgb = DocxRGBColor(*_hex_to_rgb_tuple(palette["accent"]))
    ink_rgb = DocxRGBColor(*_hex_to_rgb_tuple(palette["ink"]))

    doc = Document()
    for section in doc.sections:
        section.top_margin = Cm(1.8)
        section.bottom_margin = Cm(1.8)
        section.left_margin = Cm(2.0)
        section.right_margin = Cm(2.0)
        if title:
            footer_p = section.footer.paragraphs[0]
            footer_p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            fr = footer_p.add_run(f"{title}  |  {author or 'Yume Agent'}")
            fr.font.size = Pt(8.5)
            fr.font.color.rgb = DocxRGBColor(0x64, 0x74, 0x8B)

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(10.5)
    normal_style.font.color.rgb = ink_rgb

    # Styled Hero Banner Header Table
    doc_title = (title or "").strip()
    if doc_title:
        banner = doc.add_table(rows=1, cols=1)
        banner.alignment = WD_TABLE_ALIGNMENT.CENTER
        cell = banner.cell(0, 0)
        _set_cell_shading(cell, palette["primary"])
        _set_cell_margins(cell, top=220, bottom=220, left=260, right=260)

        tp = cell.paragraphs[0]
        tp.paragraph_format.space_after = Pt(4)
        tr = tp.add_run(doc_title)
        tr.bold = True
        tr.font.size = Pt(20)
        tr.font.color.rgb = DocxRGBColor(0xFF, 0xFF, 0xFF)

        if subtitle:
            sp = cell.add_paragraph()
            sp.paragraph_format.space_after = Pt(4)
            sr = sp.add_run(subtitle.strip())
            sr.font.size = Pt(11)
            sr.font.color.rgb = DocxRGBColor(0xE2, 0xE8, 0xF0)

        if author:
            ap = cell.add_paragraph()
            ap.paragraph_format.space_after = Pt(0)
            ar = ap.add_run(author.strip())
            ar.font.size = Pt(9)
            ar.font.color.rgb = DocxRGBColor(0xCB, 0xD5, 0xE1)

        doc.add_paragraph().paragraph_format.space_after = Pt(4)

    embedded_refs: set[str] = set()
    if cover_image and _embed_docx_image(doc, cover_image, "", workspace):
        embedded_refs.add(cover_image)

    lines = (content or "").replace("\r\n", "\n").split("\n")
    idx = 0
    while idx < len(lines):
        line = lines[idx].strip()
        if not line:
            idx += 1
            continue

        # Markdown image: ![caption](asset://foo.png)
        img_match = _MD_IMAGE_RE.match(line)
        if img_match:
            cap, ref = img_match.group(1).strip(), img_match.group(2).strip()
            if _embed_docx_image(doc, ref, cap, workspace):
                embedded_refs.add(ref)
            idx += 1
            continue

        # Callout blockquote (> ...)
        if line.startswith(">"):
            quote_lines: list[str] = []
            while idx < len(lines) and lines[idx].strip().startswith(">"):
                quote_lines.append(lines[idx].strip().lstrip(">").strip())
                idx += 1
            callout = doc.add_table(rows=1, cols=1)
            callout.alignment = WD_TABLE_ALIGNMENT.CENTER
            c_cell = callout.cell(0, 0)
            _set_cell_shading(c_cell, palette["tint"])
            _set_cell_margins(c_cell, top=140, bottom=140, left=200, right=180)
            cp = c_cell.paragraphs[0]
            _add_formatted_runs(cp, " ".join(quote_lines))
            doc.add_paragraph().paragraph_format.space_after = Pt(2)
            continue

        # Styled Markdown table block
        if line.startswith("|") and "|" in line[1:]:
            table_lines: list[str] = []
            while idx < len(lines) and lines[idx].strip().startswith("|"):
                table_lines.append(lines[idx])
                idx += 1
            rows = _parse_markdown_table_block(table_lines)
            if rows:
                col_count = max(len(r) for r in rows)
                table = doc.add_table(rows=len(rows), cols=col_count)
                table.style = "Table Grid"
                table.alignment = WD_TABLE_ALIGNMENT.CENTER
                for r_idx, row_vals in enumerate(rows):
                    for c_idx in range(col_count):
                        val = row_vals[c_idx] if c_idx < len(row_vals) else ""
                        cell = table.cell(r_idx, c_idx)
                        _set_cell_margins(cell, top=85, bottom=85, left=120, right=120)
                        cell_p = cell.paragraphs[0]
                        if r_idx == 0:
                            _set_cell_shading(cell, palette["primary"])
                            run = cell_p.add_run(_strip_inline_markdown(val))
                            run.bold = True
                            run.font.color.rgb = DocxRGBColor(0xFF, 0xFF, 0xFF)
                        else:
                            if r_idx % 2 == 0:
                                _set_cell_shading(cell, palette["tint"])
                            _add_formatted_runs(cell_p, val)
                doc.add_paragraph().paragraph_format.space_after = Pt(4)
            continue

        if line.startswith("### "):
            h = doc.add_heading(_strip_inline_markdown(line[4:]), level=3)
            for run in h.runs:
                run.font.color.rgb = accent_rgb
        elif line.startswith("## "):
            h = doc.add_heading(_strip_inline_markdown(line[3:]), level=2)
            for run in h.runs:
                run.font.color.rgb = primary_rgb
        elif line.startswith("# "):
            h = doc.add_heading(_strip_inline_markdown(line[2:]), level=1)
            for run in h.runs:
                run.font.color.rgb = primary_rgb
        elif line.startswith(("- ", "* ")):
            p = doc.add_paragraph(style="List Bullet")
            _add_formatted_runs(p, line[2:].strip())
        elif _ORDERED_LIST_RE.match(line):
            item_text = _ORDERED_LIST_RE.match(line).group(1).strip()  # type: ignore[union-attr]
            p = doc.add_paragraph(style="List Number")
            _add_formatted_runs(p, item_text)
        else:
            p = doc.add_paragraph()
            p.paragraph_format.space_after = Pt(6)
            _add_formatted_runs(p, line)
        idx += 1

    # Embed any remaining images passed via images=[...]
    if images:
        unembedded = [
            item
            for item in images
            if str(item.get("src") or item.get("asset_ref") or "").strip() not in embedded_refs
        ]
        if unembedded:
            h = doc.add_heading("Lampiran Visual & Grafik", level=2)
            for run in h.runs:
                run.font.color.rgb = primary_rgb
            for item in unembedded:
                ref = str(item.get("src") or item.get("asset_ref") or "").strip()
                cap = str(item.get("caption") or item.get("title") or "").strip()
                _embed_docx_image(doc, ref, cap, workspace)

    buf = io.BytesIO()
    doc.save(buf)
    return GeneratedFile(
        filename=safe_name,
        content_bytes=buf.getvalue(),
        mime_type=MIME_TYPES[".docx"],
        engine=f"python-docx (Styled Theme: {theme})",
    )


def _coerce_excel_cell(value: Any) -> Any:
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    text = str(value).strip()
    if text.startswith("="):
        return text
    if re.fullmatch(r"-?\d+", text):
        try:
            return int(text)
        except ValueError:
            return text
    if re.fullmatch(r"-?\d+\.\d+", text):
        try:
            return float(text)
        except ValueError:
            return text
    return text


def _populate_worksheet(
    ws: Any,
    headers: list[str],
    rows: list[list[Any]],
    *,
    theme: str = "modern_navy",
    charts: list[dict[str, Any]] | None = None,
) -> None:
    palette = get_theme_palette(theme)
    primary_hex = palette["primary"].lstrip("#")
    tint_hex = palette["tint"].lstrip("#")

    header_fill = PatternFill(start_color=primary_hex, end_color=primary_hex, fill_type="solid")
    zebra_fill = PatternFill(start_color=tint_hex, end_color=tint_hex, fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    body_font = Font(name="Calibri", size=10.5, color="111827")
    thin_side = Side(style="thin", color="D1D5DB")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    start_row = 1
    if headers:
        for col_idx, heading in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=col_idx, value=str(heading))
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
            cell.border = cell_border
        ws.row_dimensions[1].height = 24
        ws.freeze_panes = "A2"
        start_row = 2

    for row_offset, row_data in enumerate(rows):
        excel_row = start_row + row_offset
        for col_idx, raw_val in enumerate(row_data, start=1):
            cell = ws.cell(row=excel_row, column=col_idx, value=_coerce_excel_cell(raw_val))
            cell.font = body_font
            cell.border = cell_border
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            if row_offset % 2 == 1:
                cell.fill = zebra_fill

    max_col = max([len(headers)] + [len(r) for r in rows], default=0)
    last_row = max(1, start_row - 1 + len(rows))
    if headers and max_col > 0:
        last_col = get_column_letter(max_col)
        ws.auto_filter.ref = f"A1:{last_col}{last_row}"

    for col_idx in range(1, max_col + 1):
        col_letter = get_column_letter(col_idx)
        max_len = 12
        for row_cells in ws.iter_rows(min_col=col_idx, max_col=col_idx):
            val = row_cells[0].value
            if val is not None:
                max_len = max(max_len, min(48, len(str(val)) + 4))
        ws.column_dimensions[col_letter].width = max_len

    # Add optional native Excel charts
    if charts and headers and len(rows) >= 1 and max_col >= 2:
        anchor_col = get_column_letter(max_col + 2)
        for c_idx, ch_spec in enumerate(charts[:3]):
            ctype = str(ch_spec.get("type", "bar")).lower()
            chart_obj: Any
            if ctype == "line":
                chart_obj = LineChart()
            elif ctype == "pie":
                chart_obj = PieChart()
            else:
                chart_obj = BarChart()

            chart_obj.title = str(ch_spec.get("title") or "Ringkasan Grafik")
            chart_obj.style = 10
            chart_obj.width = 14
            chart_obj.height = 8.5

            data_col = max(2, min(max_col, int(ch_spec.get("value_col", 2))))
            end_col = max(data_col, min(max_col, int(ch_spec.get("end_col", data_col))))
            data_ref = Reference(ws, min_col=data_col, max_col=end_col, min_row=1, max_row=last_row)
            cats_ref = Reference(ws, min_col=1, min_row=2, max_row=last_row)
            chart_obj.add_data(data_ref, titles_from_data=True)
            chart_obj.set_categories(cats_ref)
            ws.add_chart(chart_obj, f"{anchor_col}{1 + c_idx * 17}")


def generate_xlsx(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    theme: str = "modern_navy",
    headers: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    sheets: list[dict[str, Any]] | None = None,
    charts: list[dict[str, Any]] | None = None,
) -> GeneratedFile:
    """Create a styled Excel (.xlsx) workbook supporting multi-sheet layouts, formulas, and native charts."""
    safe_name = sanitize_filename(filename, default_ext=".xlsx")
    if not safe_name.endswith(".xlsx"):
        safe_name = f"{Path(safe_name).stem}.xlsx"

    wb = Workbook()

    if sheets:
        first = True
        for idx, sheet_spec in enumerate(sheets, start=1):
            sheet_name = re.sub(r"[\[\]:*?/\\]", "", str(sheet_spec.get("name", f"Sheet{idx}")))[:31] or f"Sheet{idx}"
            ws = wb.active if first else wb.create_sheet(title=sheet_name)
            ws.title = sheet_name
            first = False
            s_headers = [str(h) for h in (sheet_spec.get("headers") or [])]
            s_rows = sheet_spec.get("rows") or []
            s_charts = sheet_spec.get("charts") or (charts if idx == 1 else None)
            _populate_worksheet(ws, s_headers, s_rows, theme=theme, charts=s_charts)
    else:
        ws = wb.active
        sheet_title = re.sub(r"[\[\]:*?/\\]", "", (title or "Data"))[:31] or "Data"
        ws.title = sheet_title

        resolved_headers = [str(h) for h in headers] if headers else []
        resolved_rows: list[list[Any]] = list(rows) if rows else []

        if not resolved_headers and not resolved_rows and content.strip():
            lines = [ln for ln in content.replace("\r\n", "\n").splitlines() if ln.strip()]
            if lines and lines[0].strip().startswith("|"):
                parsed = _parse_markdown_table_block(lines)
                if parsed:
                    resolved_headers = parsed[0]
                    resolved_rows = parsed[1:]
            else:
                reader = list(csv.reader(io.StringIO(content)))
                if reader:
                    resolved_headers = reader[0]
                    resolved_rows = reader[1:]

        _populate_worksheet(ws, resolved_headers, resolved_rows, theme=theme, charts=charts)

    buf = io.BytesIO()
    wb.save(buf)
    return GeneratedFile(
        filename=safe_name,
        content_bytes=buf.getvalue(),
        mime_type=MIME_TYPES[".xlsx"],
        engine=f"openpyxl (Styled Theme: {theme})",
    )


def _parse_markdown_slides(content: str) -> list[dict[str, Any]]:
    raw = (content or "").replace("\r\n", "\n").strip()
    if not raw:
        return []

    if "\n---" in raw:
        blocks = [b.strip() for b in re.split(r"\n-{3,}\n", raw) if b.strip()]
    else:
        blocks = [b.strip() for b in re.split(r"(?m)(?=^##\s+)", raw) if b.strip()]

    slides: list[dict[str, Any]] = []
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        heading = _strip_inline_markdown(lines[0].lstrip("#").strip())
        bullets: list[str] = []
        slide_img: str | None = None
        for ln in lines[1:]:
            img_m = _MD_IMAGE_RE.match(ln)
            if img_m and not slide_img:
                slide_img = img_m.group(2).strip()
            elif ln.startswith(("- ", "* ")):
                bullets.append(_strip_inline_markdown(ln[2:].strip()))
            elif _ORDERED_LIST_RE.match(ln):
                bullets.append(_strip_inline_markdown(_ORDERED_LIST_RE.match(ln).group(1).strip()))  # type: ignore[union-attr]
            else:
                bullets.append(_strip_inline_markdown(ln))
        slide_dict: dict[str, Any] = {"title": heading, "bullets": bullets}
        if slide_img:
            slide_dict["image"] = slide_img
        slides.append(slide_dict)
    return slides


def _add_picture_fitted(slide: Any, img_path: Path, left: float, top: float, max_w: float, max_h: float) -> None:
    from PIL import Image

    with Image.open(img_path) as im:
        iw, ih = im.size
    if iw <= 0 or ih <= 0:
        return
    ratio = min(max_w / iw, max_h / ih)
    final_w = iw * ratio
    final_h = ih * ratio
    offset_x = left + (max_w - final_w) / 2
    offset_y = top + (max_h - final_h) / 2
    slide.shapes.add_picture(
        str(img_path),
        PptxInches(offset_x),
        PptxInches(offset_y),
        width=PptxInches(final_w),
        height=PptxInches(final_h),
    )


def generate_pptx(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    subtitle: str | None = None,
    author: str | None = None,
    theme: str = "modern_navy",
    cover_image: str | None = None,
    slides: list[dict[str, Any]] | None = None,
    workspace: AssetWorkspace | None = None,
) -> GeneratedFile:
    """Create a designed 16:9 PowerPoint (.pptx) deck with themed cover, KPI cards, and split image layouts."""
    safe_name = sanitize_filename(filename, default_ext=".pptx")
    if not safe_name.endswith(".pptx"):
        safe_name = f"{Path(safe_name).stem}.pptx"

    palette = get_theme_palette(theme)
    primary_rgb = RGBColor(*_hex_to_rgb_tuple(palette["primary"]))
    accent_rgb = RGBColor(*_hex_to_rgb_tuple(palette["accent"]))
    bg_rgb = RGBColor(*_hex_to_rgb_tuple(palette["bg"]))
    surface_rgb = RGBColor(*_hex_to_rgb_tuple(palette["surface"]))
    ink_rgb = RGBColor(*_hex_to_rgb_tuple(palette["ink"]))
    muted_rgb = RGBColor(*_hex_to_rgb_tuple(palette["muted"]))

    prs = Presentation()
    prs.slide_width = PptxInches(13.333)
    prs.slide_height = PptxInches(7.5)
    blank_layout = prs.slide_layouts[6]

    parsed_slides = slides if slides else _parse_markdown_slides(content)

    # 1. Designed Cover Slide
    cover_title = (title or "").strip()
    if cover_title or not parsed_slides:
        cover = prs.slides.add_slide(blank_layout)
        fill = cover.background.fill
        fill.solid()
        fill.fore_color.rgb = primary_rgb

        # Left vertical accent bar
        accent_bar = cover.shapes.add_shape(1, PptxInches(0), PptxInches(0), PptxInches(0.32), PptxInches(7.5))
        accent_bar.fill.solid()
        accent_bar.fill.fore_color.rgb = accent_rgb
        accent_bar.line.fill.background()

        cover_img_path = workspace.resolve(cover_image) if (cover_image and workspace) else None
        text_width = 6.8 if cover_img_path else 11.2

        title_box = cover.shapes.add_textbox(PptxInches(0.95), PptxInches(2.0), PptxInches(text_width), PptxInches(2.2))
        tf = title_box.text_frame
        tf.word_wrap = True
        p = tf.paragraphs[0]
        p.text = cover_title or Path(safe_name).stem.replace("_", " ").title()
        p.font.size = PptxPt(38 if cover_img_path else 42)
        p.font.bold = True
        p.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)

        sub_box = cover.shapes.add_textbox(PptxInches(0.95), PptxInches(4.4), PptxInches(text_width), PptxInches(1.2))
        stf = sub_box.text_frame
        stf.word_wrap = True
        sp = stf.paragraphs[0]
        sp.text = (subtitle or author or "Disusun oleh Yume Agent").strip()
        sp.font.size = PptxPt(18)
        sp.font.color.rgb = RGBColor(0xCB, 0xD5, 0xE1)

        if cover_img_path is not None:
            _add_picture_fitted(cover, cover_img_path, left=8.1, top=1.1, max_w=4.6, max_h=5.3)

    # 2. Content Slides (Split Image / KPI Cards / Standard)
    for idx, slide_data in enumerate(parsed_slides, start=1):
        slide = prs.slides.add_slide(blank_layout)
        fill = slide.background.fill
        fill.solid()
        fill.fore_color.rgb = bg_rgb

        # Top accent stripe
        bar = slide.shapes.add_shape(1, PptxInches(0), PptxInches(0), PptxInches(13.333), PptxInches(0.16))
        bar.fill.solid()
        bar.fill.fore_color.rgb = accent_rgb
        bar.line.fill.background()

        # Slide title
        t_box = slide.shapes.add_textbox(PptxInches(0.75), PptxInches(0.45), PptxInches(11.8), PptxInches(0.95))
        ttf = t_box.text_frame
        ttf.word_wrap = True
        tp = ttf.paragraphs[0]
        tp.text = str(slide_data.get("title") or f"Slide {idx}")
        tp.font.size = PptxPt(28)
        tp.font.bold = True
        tp.font.color.rgb = primary_rgb if theme != "dark_tech" else ink_rgb

        # Subtle title underline
        rule = slide.shapes.add_shape(1, PptxInches(0.75), PptxInches(1.38), PptxInches(1.4), PptxInches(0.06))
        rule.fill.solid()
        rule.fill.fore_color.rgb = accent_rgb
        rule.line.fill.background()

        cards = slide_data.get("cards") or []
        img_ref = slide_data.get("image")
        slide_img_path = workspace.resolve(str(img_ref)) if (img_ref and workspace) else None

        bullets = [str(b) for b in (slide_data.get("bullets") or []) if str(b).strip()]
        body_text = str(slide_data.get("body") or "").strip()
        if body_text and not bullets:
            bullets = [ln.strip() for ln in body_text.splitlines() if ln.strip()]

        if cards:
            # KPI / Feature Card Grid Layout
            card_count = min(4, len(cards))
            gap = 0.3
            total_w = 11.8
            card_w = (total_w - gap * (card_count - 1)) / card_count
            for c_idx, card in enumerate(cards[:card_count]):
                x = 0.75 + c_idx * (card_w + gap)
                box = slide.shapes.add_shape(1, PptxInches(x), PptxInches(1.85), PptxInches(card_w), PptxInches(4.3))
                box.fill.solid()
                box.fill.fore_color.rgb = surface_rgb
                box.line.color.rgb = accent_rgb
                box.line.width = PptxPt(1)

                top_strip = slide.shapes.add_shape(1, PptxInches(x), PptxInches(1.85), PptxInches(card_w), PptxInches(0.12))
                top_strip.fill.solid()
                top_strip.fill.fore_color.rgb = accent_rgb
                top_strip.line.fill.background()

                ctb = slide.shapes.add_textbox(
                    PptxInches(x + 0.22),
                    PptxInches(2.15),
                    PptxInches(card_w - 0.44),
                    PptxInches(3.75),
                )
                ctf = ctb.text_frame
                ctf.word_wrap = True
                p1 = ctf.paragraphs[0]
                p1.text = str(card.get("value") or card.get("title") or "")
                p1.font.size = PptxPt(24)
                p1.font.bold = True
                p1.font.color.rgb = accent_rgb
                p1.space_after = PptxPt(8)

                if card.get("value") and card.get("title"):
                    p2 = ctf.add_paragraph()
                    p2.text = str(card["title"])
                    p2.font.size = PptxPt(15)
                    p2.font.bold = True
                    p2.font.color.rgb = ink_rgb
                    p2.space_after = PptxPt(6)

                desc = str(card.get("desc") or card.get("detail") or "").strip()
                if desc:
                    p3 = ctf.add_paragraph()
                    p3.text = desc
                    p3.font.size = PptxPt(13.5)
                    p3.font.color.rgb = muted_rgb

        elif slide_img_path is not None:
            # 2-Column Split Layout: Text left + Image/Chart right
            b_box = slide.shapes.add_textbox(PptxInches(0.75), PptxInches(1.75), PptxInches(5.8), PptxInches(4.9))
            btf = b_box.text_frame
            btf.word_wrap = True
            for b_idx, item in enumerate(bullets[:8]):
                bp = btf.paragraphs[0] if b_idx == 0 else btf.add_paragraph()
                bp.text = f"•  {item}"
                bp.font.size = PptxPt(16.5)
                bp.font.color.rgb = ink_rgb
                bp.space_after = PptxPt(10)

            frame = slide.shapes.add_shape(1, PptxInches(6.8), PptxInches(1.7), PptxInches(5.75), PptxInches(4.9))
            frame.fill.solid()
            frame.fill.fore_color.rgb = surface_rgb
            frame.line.color.rgb = muted_rgb
            frame.line.width = PptxPt(0.5)
            _add_picture_fitted(slide, slide_img_path, left=6.95, top=1.85, max_w=5.45, max_h=4.6)

        else:
            # Clean Content Card Layout
            panel = slide.shapes.add_shape(1, PptxInches(0.75), PptxInches(1.7), PptxInches(11.8), PptxInches(4.95))
            panel.fill.solid()
            panel.fill.fore_color.rgb = surface_rgb
            panel.line.color.rgb = muted_rgb
            panel.line.width = PptxPt(0.5)

            b_box = slide.shapes.add_textbox(PptxInches(1.05), PptxInches(1.95), PptxInches(11.2), PptxInches(4.45))
            btf = b_box.text_frame
            btf.word_wrap = True
            for b_idx, item in enumerate(bullets[:9]):
                bp = btf.paragraphs[0] if b_idx == 0 else btf.add_paragraph()
                bp.text = f"•  {item}"
                bp.font.size = PptxPt(17.5)
                bp.font.color.rgb = ink_rgb
                bp.space_after = PptxPt(11)

        # Slide footer
        f_box = slide.shapes.add_textbox(PptxInches(0.75), PptxInches(6.95), PptxInches(11.8), PptxInches(0.35))
        fp = f_box.text_frame.paragraphs[0]
        fp.text = f"{cover_title or Path(safe_name).stem}   |   {idx}"
        fp.font.size = PptxPt(10.5)
        fp.font.color.rgb = muted_rgb

        notes = str(slide_data.get("notes") or "").strip()
        if notes:
            slide.notes_slide.notes_text_frame.text = notes

    buf = io.BytesIO()
    prs.save(buf)
    return GeneratedFile(
        filename=safe_name,
        content_bytes=buf.getvalue(),
        mime_type=MIME_TYPES[".pptx"],
        engine=f"python-pptx (Styled Theme: {theme})",
    )


def create_file(
    filename: str,
    content: str = "",
    *,
    html: str | None = None,
    title: str | None = None,
    subtitle: str | None = None,
    author: str | None = None,
    theme: str = "modern_navy",
    cover_image: str | None = None,
    images: list[dict[str, str]] | None = None,
    headers: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    sheets: list[dict[str, Any]] | None = None,
    charts: list[dict[str, Any]] | None = None,
    slides: list[dict[str, Any]] | None = None,
    workspace: AssetWorkspace | None = None,
) -> GeneratedFile:
    """Create a richly styled in-memory document (.pdf, .docx, .pptx, .xlsx, .html, .md, .csv, .txt)."""
    safe_name = sanitize_filename(filename)
    ext = Path(safe_name).suffix.lower()

    if ext == ".pdf":
        return generate_pdf(
            safe_name,
            content,
            html=html,
            title=title,
            subtitle=subtitle,
            author=author,
            theme=theme,
            cover_image=cover_image,
            images=images,
            workspace=workspace,
        )
    if ext == ".docx":
        return generate_docx(
            safe_name,
            content,
            title=title,
            subtitle=subtitle,
            author=author,
            theme=theme,
            cover_image=cover_image,
            images=images,
            workspace=workspace,
        )
    if ext == ".xlsx":
        return generate_xlsx(
            safe_name,
            content,
            title=title,
            theme=theme,
            headers=headers,
            rows=rows,
            sheets=sheets,
            charts=charts,
        )
    if ext == ".pptx":
        return generate_pptx(
            safe_name,
            content,
            title=title,
            subtitle=subtitle,
            author=author,
            theme=theme,
            cover_image=cover_image,
            slides=slides,
            workspace=workspace,
        )
    if ext == ".csv":
        return generate_csv(safe_name, content, headers=headers, rows=rows)
    if ext == ".html":
        return generate_html(safe_name, content, html=html, title=title, workspace=workspace)
    if ext == ".txt":
        return generate_text(safe_name, content)
    return generate_markdown(safe_name, content)
