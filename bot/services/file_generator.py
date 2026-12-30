from __future__ import annotations

import asyncio
import base64
import csv
import datetime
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
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls
from docx.shared import Cm, Inches, Pt, RGBColor as DocxRGBColor
from fpdf import FPDF
from openpyxl import Workbook
from openpyxl.chart import BarChart, PieChart, Reference
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pptx import Presentation
from pptx.dml.color import RGBColor as PptxRGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.util import Inches as PptxInches, Pt as PptxPt

from bot.services.media import FetchedImage, fetch_images_map, render_chart_png

logger = logging.getLogger(__name__)

try:
    import weasyprint  # type: ignore[import-untyped]

    WEASYPRINT_AVAILABLE = True
except Exception:
    weasyprint = None  # type: ignore[assignment]
    WEASYPRINT_AVAILABLE = False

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
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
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

_INLINE_TOKEN_RE = re.compile(
    r"(\*\*\*[^*]+\*\*\*|\*\*[^*]+\*\*|__[^_]+__|\*[^*\n]+\*|`[^`]+`|\[[^\]]+\]\([^)]+\))"
)
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)")
_HTML_IMG_SRC_RE = re.compile(r"""(<img\b[^>]*\bsrc=["'])(https?://[^"']+)(["'])""", re.IGNORECASE)
_ORDERED_LIST_RE = re.compile(r"^\d+\.\s+(.*)$")
_MD_TABLE_SEP_RE = re.compile(r"^\|?[\s:\-|\+]+\|?$")


@dataclass(frozen=True)
class ThemePalette:
    name: str
    primary: str      # Dark hero/header color
    secondary: str    # Gradient / sub-accent
    accent: str       # Bright highlight
    surface: str      # Soft tinted card/callout bg
    page_bg: str      # Slide/page background
    ink: str          # Main text
    muted: str        # Secondary text
    border: str       # Subtle divider
    dark_slides: bool = False

    @property
    def chart_palette(self) -> tuple[str, ...]:
        return (self.accent, self.secondary, self.primary, "#F59E0B", "#10B981", "#8B5CF6")


THEMES: dict[str, ThemePalette] = {
    "ocean": ThemePalette(
        name="ocean",
        primary="#0F2942",
        secondary="#1D4ED8",
        accent="#0EA5E9",
        surface="#EFF6FF",
        page_bg="#F8FAFC",
        ink="#0F172A",
        muted="#475569",
        border="#CBD5E1",
    ),
    "midnight": ThemePalette(
        name="midnight",
        primary="#0F172A",
        secondary="#312E81",
        accent="#38BDF8",
        surface="#EEF2FF",
        page_bg="#0B1120",
        ink="#1E293B",
        muted="#64748B",
        border="#CBD5E1",
        dark_slides=True,
    ),
    "emerald": ThemePalette(
        name="emerald",
        primary="#064E3B",
        secondary="#047857",
        accent="#10B981",
        surface="#ECFDF5",
        page_bg="#F8FAFC",
        ink="#0F172A",
        muted="#475569",
        border="#A7F3D0",
    ),
    "editorial": ThemePalette(
        name="editorial",
        primary="#1C1917",
        secondary="#7C2D12",
        accent="#D97706",
        surface="#FFFBEB",
        page_bg="#FAF8F5",
        ink="#1C1917",
        muted="#57534E",
        border="#E7E5E4",
    ),
    "rose": ThemePalette(
        name="rose",
        primary="#4C0519",
        secondary="#9F1239",
        accent="#F43F5E",
        surface="#FFF1F2",
        page_bg="#FFFDFD",
        ink="#1F2937",
        muted="#6B7280",
        border="#FECDD3",
    ),
    "minimal": ThemePalette(
        name="minimal",
        primary="#18181B",
        secondary="#3F3F46",
        accent="#52525B",
        surface="#F4F4F5",
        page_bg="#FFFFFF",
        ink="#18181B",
        muted="#71717A",
        border="#E4E4E7",
    ),
}


def get_theme(theme_name: str | None) -> ThemePalette:
    key = (theme_name or "ocean").strip().lower()
    return THEMES.get(key, THEMES["ocean"])


def _hex_rgb(hex_color: str) -> tuple[int, int, int]:
    cleaned = hex_color.lstrip("#")
    if len(cleaned) != 6:
        return (15, 41, 66)
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


@dataclass(frozen=True)
class GeneratedFile:
    filename: str
    content_bytes: bytes
    mime_type: str
    engine: str = ""
    theme: str = ""
    embedded_images: int = 0
    embedded_charts: int = 0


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
    text = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"\*\*\*(.+?)\*\*\*", r"\1", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"\1", text)
    text = re.sub(r"`(.+?)`", r"\1", text)
    return text


def _add_formatted_runs(paragraph: Any, text: str, *, base_color: DocxRGBColor | None = None) -> None:
    pos = 0
    for match in _INLINE_TOKEN_RE.finditer(text):
        if match.start() > pos:
            run = paragraph.add_run(text[pos : match.start()])
            if base_color:
                run.font.color.rgb = base_color
        token = match.group(0)
        if token.startswith("***") and token.endswith("***"):
            run = paragraph.add_run(token[3:-3])
            run.bold = True
            run.italic = True
        elif (token.startswith("**") and token.endswith("**")) or (token.startswith("__") and token.endswith("__")):
            run = paragraph.add_run(token[2:-2])
            run.bold = True
        elif token.startswith("*") and token.endswith("*"):
            run = paragraph.add_run(token[1:-1])
            run.italic = True
        elif token.startswith("`") and token.endswith("`"):
            run = paragraph.add_run(token[1:-1])
            run.font.name = "Consolas"
            run.font.size = Pt(9.5)
        elif token.startswith("[") and "](" in token:
            label = token[1 : token.index("](")]
            run = paragraph.add_run(label)
            run.underline = True
        else:
            run = paragraph.add_run(token)
        if base_color and not run.font.color.rgb:
            run.font.color.rgb = base_color
        pos = match.end()

    if pos < len(text):
        run = paragraph.add_run(text[pos:])
        if base_color:
            run.font.color.rgb = base_color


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


def _inline_remote_images_in_html(html_str: str, image_map: dict[str, FetchedImage]) -> tuple[str, int]:
    """Replace remote http(s) <img src> with inlined base64 data URIs so WeasyPrint renders reliably."""
    inlined_count = 0

    def _repl(match: re.Match[str]) -> str:
        nonlocal inlined_count
        prefix, url, suffix = match.group(1), match.group(2), match.group(3)
        fetched = image_map.get(url)
        if fetched is not None:
            inlined_count += 1
            return f"{prefix}{fetched.to_data_uri()}{suffix}"
        return match.group(0)

    updated = _HTML_IMG_SRC_RE.sub(_repl, html_str)
    return updated, inlined_count


def _build_designed_html(
    *,
    content: str,
    title: str | None,
    subtitle: str | None,
    theme: ThemePalette,
    images: list[dict[str, Any]] | None,
    image_map: dict[str, FetchedImage],
    chart_pngs: list[tuple[str, bytes]],
    html_content: str | None = None,
) -> tuple[str, int]:
    """Build a publication-grade HTML+CSS document for WeasyPrint PDF or standalone .html."""
    date_label = datetime.date.today().strftime("%d %B %Y")
    doc_title = (title or "Dokumen Yume").strip()
    doc_subtitle = (subtitle or "").strip()

    # Mode 1: Custom full HTML/CSS crafted by the LLM using loaded skills
    if html_content and html_content.strip():
        custom = html_content.strip()
        custom, inlined = _inline_remote_images_in_html(custom, image_map)

        # Append any explicitly provided charts if the HTML didn't already embed them
        extra_blocks: list[str] = []
        for chart_title, png_bytes in chart_pngs:
            b64 = base64.b64encode(png_bytes).decode("ascii")
            extra_blocks.append(
                f'<figure style="margin:20px 0;text-align:center;page-break-inside:avoid;">'
                f'<img src="data:image/png;base64,{b64}" style="max-width:100%;border-radius:10px;'
                f'border:1px solid {theme.border};" />'
                f'<figcaption style="font-size:9pt;color:{theme.muted};margin-top:6px;">'
                f'{html_lib.escape(chart_title)}</figcaption></figure>'
            )

        # Append any explicitly supplied images not yet referenced in custom HTML
        for img_spec in images or []:
            u = str(img_spec.get("url") or "").strip()
            fetched = image_map.get(u)
            if fetched and fetched.to_data_uri() not in custom and u not in custom:
                cap = html_lib.escape(str(img_spec.get("caption") or ""))
                inlined += 1
                extra_blocks.append(
                    f'<figure style="margin:18px 0;text-align:center;page-break-inside:avoid;">'
                    f'<img src="{fetched.to_data_uri()}" style="max-width:100%;max-height:340px;'
                    f'object-fit:cover;border-radius:10px;border:1px solid {theme.border};" />'
                    + (
                        f'<figcaption style="font-size:9pt;color:{theme.muted};margin-top:6px;">{cap}</figcaption>'
                        if cap
                        else ""
                    )
                    + "</figure>"
                )

        if extra_blocks:
            extra_html = "\n".join(extra_blocks)
            if "</body>" in custom.lower():
                custom = re.sub(r"</body>", f"{extra_html}\n</body>", custom, count=1, flags=re.IGNORECASE)
            else:
                custom = f"{custom}\n{extra_html}"

        if "@page" not in custom:
            page_css = (
                f"<style>@page {{ size: A4; margin: 18mm 16mm 20mm 16mm; "
                f"@bottom-right {{ content: 'Halaman ' counter(page) ' / ' counter(pages); "
                f"font-family: 'Liberation Sans', 'DejaVu Sans', sans-serif; font-size: 8.5pt; color: {theme.muted}; }} "
                f"@bottom-left {{ content: '{html_lib.escape(doc_title[:55])}'; "
                f"font-family: 'Liberation Sans', 'DejaVu Sans', sans-serif; font-size: 8.5pt; color: {theme.muted}; }} "
                f"}}</style>"
            )
            if "</head>" in custom.lower():
                custom = re.sub(r"</head>", f"{page_css}\n</head>", custom, count=1, flags=re.IGNORECASE)
            else:
                custom = f"<!DOCTYPE html><html lang=\"id\"><head><meta charset=\"utf-8\" />{page_css}</head><body>{custom}</body></html>"

        return custom, inlined

    # Mode 2: Rich Designed Publication Template from Markdown + Images + Charts
    body_html = md_lib.markdown(
        content or "",
        extensions=["tables", "fenced_code", "sane_lists", "nl2br"],
    )
    body_html, inlined_in_md = _inline_remote_images_in_html(body_html, image_map)

    # Separate cover image vs gallery/inline images
    hero_img_html = ""
    extra_figures: list[str] = []
    used_image_count = inlined_in_md

    for idx, img_spec in enumerate(images or []):
        url = str(img_spec.get("url") or "").strip()
        caption = str(img_spec.get("caption") or "").strip()
        placement = str(img_spec.get("placement") or "").strip().lower()
        fetched = image_map.get(url)
        if fetched is None:
            continue

        # Skip if already embedded inline in markdown
        if fetched.to_data_uri() in body_html:
            continue

        used_image_count += 1
        data_uri = fetched.to_data_uri()
        if (placement == "cover" or (idx == 0 and not hero_img_html)) and not hero_img_html:
            hero_img_html = (
                f'<div class="hero-media">'
                f'<img src="{data_uri}" alt="{html_lib.escape(caption or doc_title)}" />'
                + (f'<div class="hero-caption">{html_lib.escape(caption)}</div>' if caption else "")
                + "</div>"
            )
        else:
            extra_figures.append(
                f'<figure class="doc-figure">'
                f'<img src="{data_uri}" alt="{html_lib.escape(caption)}" />'
                + (f'<figcaption>{html_lib.escape(caption)}</figcaption>' if caption else "")
                + "</figure>"
            )

    for chart_title, png_bytes in chart_pngs:
        b64 = base64.b64encode(png_bytes).decode("ascii")
        extra_figures.append(
            f'<figure class="doc-figure chart-figure">'
            f'<img src="data:image/png;base64,{b64}" alt="{html_lib.escape(chart_title)}" />'
            f'<figcaption>{html_lib.escape(chart_title)}</figcaption>'
            f"</figure>"
        )

    figures_section = ""
    if extra_figures:
        figures_section = (
            '<section class="visual-gallery">'
            '<h2>Visual &amp; Ilustrasi Pendukung</h2>'
            '<div class="gallery-grid">'
            + "\n".join(extra_figures)
            + "</div></section>"
        )

    safe_title = html_lib.escape(doc_title)
    safe_sub = html_lib.escape(doc_subtitle)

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
        content: "{safe_title[:55]}";
        font-family: "Liberation Sans", "DejaVu Sans", sans-serif;
        font-size: 8.5pt;
        color: {theme.muted};
      }}
      @bottom-right {{
        content: "Halaman " counter(page) " / " counter(pages);
        font-family: "Liberation Sans", "DejaVu Sans", sans-serif;
        font-size: 8.5pt;
        color: {theme.muted};
      }}
    }}
    @page :first {{
      margin-top: 0;
      margin-left: 0;
      margin-right: 0;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      font-family: "Liberation Sans", "DejaVu Sans", sans-serif;
      font-size: 10.3pt;
      line-height: 1.62;
      color: {theme.ink};
      margin: 0;
      padding: 0;
      background: #ffffff;
    }}
    .cover-banner {{
      background: linear-gradient(135deg, {theme.primary} 0%, {theme.secondary} 100%);
      color: #ffffff;
      padding: 34px 44px 30px 44px;
      position: relative;
      border-bottom: 5px solid {theme.accent};
    }}
    .badge {{
      display: inline-block;
      background: rgba(255,255,255,0.16);
      border: 1px solid rgba(255,255,255,0.28);
      color: #ffffff;
      font-size: 8pt;
      font-weight: 700;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      padding: 4px 11px;
      border-radius: 999px;
      margin-bottom: 12px;
    }}
    .cover-title {{
      font-size: 24pt;
      font-weight: 700;
      line-height: 1.2;
      margin: 0 0 8px 0;
      color: #ffffff;
    }}
    .cover-subtitle {{
      font-size: 11.5pt;
      line-height: 1.45;
      margin: 0 0 14px 0;
      color: rgba(255,255,255,0.88);
    }}
    .cover-meta {{
      font-size: 8.8pt;
      color: rgba(255,255,255,0.78);
    }}
    .content-wrap {{
      padding: 22px 44px 10px 44px;
    }}
    .hero-media {{
      margin: 0 0 22px 0;
      border-radius: 12px;
      overflow: hidden;
      border: 1px solid {theme.border};
      background: {theme.surface};
      page-break-inside: avoid;
    }}
    .hero-media img {{
      display: block;
      width: 100%;
      max-height: 270px;
      object-fit: cover;
    }}
    .hero-caption {{
      padding: 8px 14px;
      font-size: 8.8pt;
      color: {theme.muted};
      font-style: italic;
    }}
    h1 {{
      font-size: 17pt;
      color: {theme.primary};
      border-bottom: 2.5px solid {theme.accent};
      padding-bottom: 5px;
      margin: 22px 0 10px 0;
      page-break-after: avoid;
    }}
    h2 {{
      font-size: 13.5pt;
      color: {theme.secondary};
      margin: 18px 0 8px 0;
      padding-left: 10px;
      border-left: 4px solid {theme.accent};
      page-break-after: avoid;
    }}
    h3 {{
      font-size: 11.5pt;
      color: {theme.primary};
      margin: 14px 0 6px 0;
      page-break-after: avoid;
    }}
    p {{
      margin: 0 0 10px 0;
      text-align: left;
    }}
    ul, ol {{
      margin: 6px 0 12px 0;
      padding-left: 22px;
    }}
    li {{
      margin-bottom: 5px;
    }}
    blockquote {{
      margin: 14px 0;
      padding: 12px 16px;
      background: {theme.surface};
      border-left: 4px solid {theme.accent};
      border-radius: 0 8px 8px 0;
      color: {theme.ink};
      page-break-inside: avoid;
    }}
    blockquote p:last-child {{
      margin-bottom: 0;
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      margin: 14px 0 18px 0;
      font-size: 9.5pt;
      page-break-inside: auto;
    }}
    thead {{
      display: table-header-group;
    }}
    tr {{
      page-break-inside: avoid;
    }}
    th {{
      background: {theme.primary};
      color: #ffffff;
      font-weight: 700;
      text-align: left;
      padding: 9px 11px;
      border: 1px solid {theme.primary};
    }}
    td {{
      padding: 8px 11px;
      border: 1px solid {theme.border};
      vertical-align: top;
    }}
    tbody tr:nth-child(even) {{
      background: {theme.surface};
    }}
    code {{
      background: {theme.surface};
      color: {theme.secondary};
      padding: 1px 5px;
      border-radius: 4px;
      font-family: "DejaVu Sans Mono", monospace;
      font-size: 9pt;
    }}
    pre {{
      background: #0F172A;
      color: #E2E8F0;
      padding: 12px 14px;
      border-radius: 8px;
      overflow-x: auto;
      font-size: 8.6pt;
      line-height: 1.45;
      page-break-inside: avoid;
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
    .visual-gallery {{
      margin-top: 22px;
    }}
    .doc-figure {{
      margin: 14px 0;
      padding: 10px;
      background: #ffffff;
      border: 1px solid {theme.border};
      border-radius: 10px;
      text-align: center;
      page-break-inside: avoid;
    }}
    .doc-figure img {{
      max-width: 100%;
      max-height: 310px;
      object-fit: contain;
      border-radius: 6px;
    }}
    .doc-figure figcaption {{
      margin-top: 7px;
      font-size: 8.8pt;
      color: {theme.muted};
      font-style: italic;
    }}
    hr {{
      border: none;
      border-top: 1px solid {theme.border};
      margin: 18px 0;
    }}
  </style>
</head>
<body>
  <header class="cover-banner">
    <div class="badge">Disusun oleh Yume</div>
    <h1 class="cover-title" style="border:none;margin:0 0 8px 0;padding:0;color:#ffffff;">{safe_title}</h1>
    {f'<p class="cover-subtitle">{safe_sub}</p>' if safe_sub else ''}
    <div class="cover-meta">Tanggal: {date_label}</div>
  </header>
  <main class="content-wrap">
    {hero_img_html}
    {body_html}
    {figures_section}
  </main>
</body>
</html>
"""
    return full_html, used_image_count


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
        engine="text",
    )


def generate_html(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    subtitle: str | None = None,
    theme: str | None = None,
    html_content: str | None = None,
    images: list[dict[str, Any]] | None = None,
    image_map: dict[str, FetchedImage] | None = None,
    chart_pngs: list[tuple[str, bytes]] | None = None,
) -> GeneratedFile:
    safe_name = sanitize_filename(filename, default_ext=".html")
    if not safe_name.endswith(".html"):
        safe_name = f"{Path(safe_name).stem}.html"

    palette = get_theme(theme)
    raw_html = html_content if html_content else (content if "<html" in (content or "").lower() else None)
    rendered, img_count = _build_designed_html(
        content=content,
        title=title or Path(safe_name).stem.replace("_", " ").title(),
        subtitle=subtitle,
        theme=palette,
        images=images,
        image_map=image_map or {},
        chart_pngs=chart_pngs or [],
        html_content=raw_html,
    )
    return GeneratedFile(
        filename=safe_name,
        content_bytes=rendered.encode("utf-8"),
        mime_type=MIME_TYPES[".html"],
        engine="html-css",
        theme=palette.name,
        embedded_images=img_count,
        embedded_charts=len(chart_pngs or []),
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


def _generate_pdf_fpdf_fallback(
    safe_name: str,
    content: str,
    *,
    title: str | None,
    subtitle: str | None,
    palette: ThemePalette,
    images: list[dict[str, Any]] | None,
    image_map: dict[str, FetchedImage],
    chart_pngs: list[tuple[str, bytes]],
) -> GeneratedFile:
    """Styled fpdf2 fallback when WeasyPrint native libs are unavailable (e.g., local Windows dev)."""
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
            font_family = "Helvetica"

    def _prep(text: str) -> str:
        cleaned = _strip_inline_markdown(text)
        return cleaned if use_unicode else _to_latin1_safe(cleaned)

    pr, pg, pb = _hex_rgb(palette.primary)
    ar, ag, ab = _hex_rgb(palette.accent)

    # Colored top banner
    pdf.set_fill_color(pr, pg, pb)
    pdf.rect(0, 0, 210, 34, style="F")
    pdf.set_fill_color(ar, ag, ab)
    pdf.rect(0, 34, 210, 2, style="F")
    pdf.set_text_color(255, 255, 255)
    pdf.set_xy(15, 9)
    pdf.set_font(font_family, "B", 16)
    pdf.multi_cell(180, 8, _prep(title or Path(safe_name).stem), new_x="LMARGIN", new_y="NEXT")
    if subtitle:
        pdf.set_x(15)
        pdf.set_font(font_family, "", 10)
        pdf.multi_cell(180, 5.5, _prep(subtitle), new_x="LMARGIN", new_y="NEXT")

    pdf.set_y(42)
    pdf.set_text_color(15, 23, 42)

    embedded_imgs = 0
    for img_spec in (images or [])[:4]:
        u = str(img_spec.get("url") or "").strip()
        fetched = image_map.get(u)
        if fetched:
            try:
                pdf.image(io.BytesIO(fetched.data), x=25, w=160)
                embedded_imgs += 1
                cap = str(img_spec.get("caption") or "").strip()
                if cap:
                    pdf.set_font(font_family, "", 9)
                    pdf.set_text_color(100, 116, 139)
                    pdf.multi_cell(pdf.epw, 5, _prep(cap), align="C", new_x="LMARGIN", new_y="NEXT")
                    pdf.set_text_color(15, 23, 42)
                pdf.ln(4)
            except Exception:
                pass

    for raw_line in (content or "").replace("\r\n", "\n").split("\n"):
        line = raw_line.strip()
        if not line:
            pdf.ln(3)
            continue
        pdf.set_x(pdf.l_margin)
        if line.startswith("### "):
            pdf.set_text_color(pr, pg, pb)
            pdf.set_font(font_family, "B", 12)
            pdf.multi_cell(pdf.epw, 7, _prep(line[4:]), new_x="LMARGIN", new_y="NEXT")
            pdf.set_text_color(15, 23, 42)
        elif line.startswith("## "):
            pdf.set_text_color(pr, pg, pb)
            pdf.set_font(font_family, "B", 13.5)
            pdf.multi_cell(pdf.epw, 8, _prep(line[3:]), new_x="LMARGIN", new_y="NEXT")
            pdf.set_text_color(15, 23, 42)
        elif line.startswith("# "):
            pdf.set_text_color(pr, pg, pb)
            pdf.set_font(font_family, "B", 15)
            pdf.multi_cell(pdf.epw, 9, _prep(line[2:]), new_x="LMARGIN", new_y="NEXT")
            pdf.set_text_color(15, 23, 42)
        elif line.startswith(("- ", "* ")):
            pdf.set_font(font_family, "", 10.5)
            pdf.set_x(pdf.l_margin + 4)
            pdf.multi_cell(pdf.epw - 4, 6, f"-  {_prep(line[2:])}", new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.set_font(font_family, "", 10.5)
            pdf.multi_cell(pdf.epw, 6, _prep(line), new_x="LMARGIN", new_y="NEXT")

    for chart_title, png_bytes in chart_pngs:
        try:
            pdf.ln(4)
            pdf.image(io.BytesIO(png_bytes), x=20, w=170)
            pdf.set_font(font_family, "", 9)
            pdf.multi_cell(pdf.epw, 5, _prep(chart_title), align="C", new_x="LMARGIN", new_y="NEXT")
        except Exception:
            pass

    return GeneratedFile(
        filename=safe_name,
        content_bytes=bytes(pdf.output()),
        mime_type=MIME_TYPES[".pdf"],
        engine="fpdf2-fallback",
        theme=palette.name,
        embedded_images=embedded_imgs,
        embedded_charts=len(chart_pngs),
    )


def generate_pdf(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    subtitle: str | None = None,
    theme: str | None = None,
    html_content: str | None = None,
    images: list[dict[str, Any]] | None = None,
    image_map: dict[str, FetchedImage] | None = None,
    chart_pngs: list[tuple[str, bytes]] | None = None,
) -> GeneratedFile:
    """Create a publication-grade designed PDF using WeasyPrint (HTML+CSS -> PDF)."""
    safe_name = sanitize_filename(filename, default_ext=".pdf")
    if not safe_name.endswith(".pdf"):
        safe_name = f"{Path(safe_name).stem}.pdf"

    palette = get_theme(theme)
    img_dict = image_map or {}
    charts_list = chart_pngs or []

    # Detect if LLM passed full HTML directly inside `content`
    resolved_html = html_content
    if not resolved_html and content and any(tag in content.lower() for tag in ("<html", "<style", "<div class=")):
        resolved_html = content

    if WEASYPRINT_AVAILABLE and weasyprint is not None:
        try:
            final_html, embedded_imgs = _build_designed_html(
                content=content,
                title=title or Path(safe_name).stem.replace("_", " ").title(),
                subtitle=subtitle,
                theme=palette,
                images=images,
                image_map=img_dict,
                chart_pngs=charts_list,
                html_content=resolved_html,
            )
            pdf_bytes = weasyprint.HTML(string=final_html).write_pdf()
            return GeneratedFile(
                filename=safe_name,
                content_bytes=pdf_bytes,
                mime_type=MIME_TYPES[".pdf"],
                engine="weasyprint",
                theme=palette.name,
                embedded_images=embedded_imgs,
                embedded_charts=len(charts_list),
            )
        except Exception as exc:
            logger.warning("WeasyPrint gagal merender PDF, beralih ke fallback fpdf2: %s", exc)

    return _generate_pdf_fpdf_fallback(
        safe_name,
        content,
        title=title,
        subtitle=subtitle,
        palette=palette,
        images=images,
        image_map=img_dict,
        chart_pngs=charts_list,
    )


def _docx_set_cell_shading(cell: Any, hex_color: str) -> None:
    clean = hex_color.lstrip("#")
    shading = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{clean}"/>')
    cell._tc.get_or_add_tcPr().append(shading)


def _docx_set_cell_margins(cell: Any, top: int = 100, bottom: int = 100, left: int = 140, right: int = 140) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    tcMar = parse_xml(
        f'<w:tcMar {nsdecls("w")}>'
        f'<w:top w:w="{top}" w:type="dxa"/>'
        f'<w:bottom w:w="{bottom}" w:type="dxa"/>'
        f'<w:left w:w="{left}" w:type="dxa"/>'
        f'<w:right w:w="{right}" w:type="dxa"/>'
        "</w:tcMar>"
    )
    tcPr.append(tcMar)


def _docx_add_callout(doc: Document, text: str, palette: ThemePalette) -> None:
    tbl = doc.add_table(rows=1, cols=1)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    cell = tbl.cell(0, 0)
    _docx_set_cell_shading(cell, palette.surface)
    _docx_set_cell_margins(cell, top=120, bottom=120, left=200, right=180)
    accent_hex = palette.accent.lstrip("#")
    borders = parse_xml(
        f'<w:tcBorders {nsdecls("w")}>'
        f'<w:left w:val="single" w:sz="24" w:space="0" w:color="{accent_hex}"/>'
        '<w:top w:val="none"/><w:right w:val="none"/><w:bottom w:val="none"/>'
        "</w:tcBorders>"
    )
    cell._tc.get_or_add_tcPr().append(borders)
    p = cell.paragraphs[0]
    p.paragraph_format.space_before = Pt(2)
    p.paragraph_format.space_after = Pt(2)
    _add_formatted_runs(p, text, base_color=DocxRGBColor(*_hex_rgb(palette.ink)))
    spacer = doc.add_paragraph()
    spacer.paragraph_format.space_after = Pt(4)


def _docx_embed_image(doc: Document, img_bytes: bytes, caption: str, palette: ThemePalette) -> bool:
    try:
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_before = Pt(8)
        p.paragraph_format.space_after = Pt(3)
        run = p.add_run()
        run.add_picture(io.BytesIO(img_bytes), width=Inches(5.6))
        if caption:
            cp = doc.add_paragraph()
            cp.alignment = WD_ALIGN_PARAGRAPH.CENTER
            cp.paragraph_format.space_after = Pt(10)
            crun = cp.add_run(caption)
            crun.italic = True
            crun.font.size = Pt(9)
            crun.font.color.rgb = DocxRGBColor(*_hex_rgb(palette.muted))
        return True
    except Exception as exc:
        logger.debug("Gagal menyisipkan gambar ke DOCX: %s", exc)
        return False


def generate_docx(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    subtitle: str | None = None,
    theme: str | None = None,
    images: list[dict[str, Any]] | None = None,
    image_map: dict[str, FetchedImage] | None = None,
    chart_pngs: list[tuple[str, bytes]] | None = None,
) -> GeneratedFile:
    """Create a richly styled Word (.docx) document with theme banner, tables, callouts, images & charts."""
    safe_name = sanitize_filename(filename, default_ext=".docx")
    if not safe_name.endswith(".docx"):
        safe_name = f"{Path(safe_name).stem}.docx"

    palette = get_theme(theme)
    img_dict = image_map or {}
    charts_list = chart_pngs or []

    primary_rgb = DocxRGBColor(*_hex_rgb(palette.primary))
    secondary_rgb = DocxRGBColor(*_hex_rgb(palette.secondary))
    ink_rgb = DocxRGBColor(*_hex_rgb(palette.ink))
    muted_rgb = DocxRGBColor(*_hex_rgb(palette.muted))

    doc = Document()
    for section in doc.sections:
        section.top_margin = Cm(1.8)
        section.bottom_margin = Cm(1.8)
        section.left_margin = Cm(2.0)
        section.right_margin = Cm(2.0)
        # Running footer
        footer_p = section.footer.paragraphs[0]
        footer_p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        frun = footer_p.add_run(f"{(title or Path(safe_name).stem)}  •  Disusun oleh Yume")
        frun.font.size = Pt(8.5)
        frun.font.color.rgb = muted_rgb

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(10.5)
    normal_style.font.color.rgb = ink_rgb

    # Styled Cover Banner Box
    doc_title = (title or Path(safe_name).stem.replace("_", " ").title()).strip()
    banner = doc.add_table(rows=1, cols=1)
    banner.alignment = WD_TABLE_ALIGNMENT.CENTER
    bcell = banner.cell(0, 0)
    _docx_set_cell_shading(bcell, palette.primary)
    _docx_set_cell_margins(bcell, top=220, bottom=220, left=260, right=260)
    accent_hex = palette.accent.lstrip("#")
    bcell._tc.get_or_add_tcPr().append(
        parse_xml(
            f'<w:tcBorders {nsdecls("w")}>'
            f'<w:bottom w:val="single" w:sz="24" w:space="0" w:color="{accent_hex}"/>'
            '<w:top w:val="none"/><w:left w:val="none"/><w:right w:val="none"/>'
            "</w:tcBorders>"
        )
    )
    bp = bcell.paragraphs[0]
    bp.paragraph_format.space_after = Pt(4)
    trun = bp.add_run(doc_title)
    trun.bold = True
    trun.font.size = Pt(20)
    trun.font.color.rgb = DocxRGBColor(255, 255, 255)

    if subtitle:
        sp = bcell.add_paragraph()
        sp.paragraph_format.space_after = Pt(4)
        srun = sp.add_run(subtitle.strip())
        srun.font.size = Pt(11)
        srun.font.color.rgb = DocxRGBColor(226, 232, 240)

    mp = bcell.add_paragraph()
    mp.paragraph_format.space_after = Pt(0)
    mrun = mp.add_run(f"Tanggal: {datetime.date.today().strftime('%d %B %Y')}  |  Disusun oleh Yume")
    mrun.font.size = Pt(9)
    mrun.font.color.rgb = DocxRGBColor(203, 213, 225)

    doc.add_paragraph().paragraph_format.space_after = Pt(4)

    embedded_imgs = 0
    used_urls: set[str] = set()

    # Hero / cover image if provided
    if images:
        first_spec = images[0]
        first_url = str(first_spec.get("url") or "").strip()
        if first_url in img_dict:
            if _docx_embed_image(doc, img_dict[first_url].data, str(first_spec.get("caption") or ""), palette):
                embedded_imgs += 1
                used_urls.add(first_url)

    lines = (content or "").replace("\r\n", "\n").split("\n")
    idx = 0
    while idx < len(lines):
        line = lines[idx].strip()
        if not line:
            idx += 1
            continue

        # Inline Markdown image ![caption](url)
        img_match = _MD_IMAGE_RE.fullmatch(line)
        if img_match:
            cap, url = img_match.group(1).strip(), img_match.group(2).strip()
            if url in img_dict:
                if _docx_embed_image(doc, img_dict[url].data, cap, palette):
                    embedded_imgs += 1
                    used_urls.add(url)
            idx += 1
            continue

        # Markdown table block
        if line.startswith("|") and "|" in line[1:]:
            table_lines: list[str] = []
            while idx < len(lines) and lines[idx].strip().startswith("|"):
                table_lines.append(lines[idx])
                idx += 1
            rows = _parse_markdown_table_block(table_lines)
            if rows:
                col_count = max(len(r) for r in rows)
                table = doc.add_table(rows=len(rows), cols=col_count)
                table.alignment = WD_TABLE_ALIGNMENT.CENTER
                table.style = "Table Grid"
                for r_idx, row_vals in enumerate(rows):
                    for c_idx in range(col_count):
                        val = row_vals[c_idx] if c_idx < len(row_vals) else ""
                        cell = table.cell(r_idx, c_idx)
                        _docx_set_cell_margins(cell, top=80, bottom=80, left=110, right=110)
                        cell_p = cell.paragraphs[0]
                        cell_p.paragraph_format.space_before = Pt(1)
                        cell_p.paragraph_format.space_after = Pt(1)
                        if r_idx == 0:
                            _docx_set_cell_shading(cell, palette.primary)
                            run = cell_p.add_run(_strip_inline_markdown(val))
                            run.bold = True
                            run.font.size = Pt(10)
                            run.font.color.rgb = DocxRGBColor(255, 255, 255)
                        else:
                            if r_idx % 2 == 0:
                                _docx_set_cell_shading(cell, palette.surface)
                            _add_formatted_runs(cell_p, val, base_color=ink_rgb)
                doc.add_paragraph().paragraph_format.space_after = Pt(4)
            continue

        # Blockquote -> styled callout box
        if line.startswith(">"):
            quote_lines: list[str] = []
            while idx < len(lines) and lines[idx].strip().startswith(">"):
                quote_lines.append(lines[idx].strip().lstrip(">").strip())
                idx += 1
            _docx_add_callout(doc, " ".join(quote_lines), palette)
            continue

        if line.startswith("### "):
            h = doc.add_heading(_strip_inline_markdown(line[4:]), level=3)
            for r in h.runs:
                r.font.color.rgb = primary_rgb
        elif line.startswith("## "):
            h = doc.add_heading(_strip_inline_markdown(line[3:]), level=2)
            for r in h.runs:
                r.font.color.rgb = secondary_rgb
        elif line.startswith("# "):
            h = doc.add_heading(_strip_inline_markdown(line[2:]), level=1)
            for r in h.runs:
                r.font.color.rgb = primary_rgb
        elif line.startswith(("- ", "* ")):
            p = doc.add_paragraph(style="List Bullet")
            p.paragraph_format.space_after = Pt(3)
            _add_formatted_runs(p, line[2:].strip(), base_color=ink_rgb)
        elif _ORDERED_LIST_RE.match(line):
            item_text = _ORDERED_LIST_RE.match(line).group(1).strip()  # type: ignore[union-attr]
            p = doc.add_paragraph(style="List Number")
            p.paragraph_format.space_after = Pt(3)
            _add_formatted_runs(p, item_text, base_color=ink_rgb)
        elif line in {"---", "***", "___"}:
            pass
        else:
            p = doc.add_paragraph()
            p.paragraph_format.space_after = Pt(6)
            _add_formatted_runs(p, line, base_color=ink_rgb)
        idx += 1

    # Remaining images & charts gallery
    remaining_imgs = [
        spec
        for spec in (images or [])
        if str(spec.get("url") or "").strip() in img_dict
        and str(spec.get("url") or "").strip() not in used_urls
    ]
    if remaining_imgs or charts_list:
        vh = doc.add_heading("Visual & Grafik Pendukung", level=2)
        for r in vh.runs:
            r.font.color.rgb = secondary_rgb
        for spec in remaining_imgs:
            u = str(spec.get("url") or "").strip()
            if _docx_embed_image(doc, img_dict[u].data, str(spec.get("caption") or ""), palette):
                embedded_imgs += 1
        for chart_title, png_bytes in charts_list:
            _docx_embed_image(doc, png_bytes, chart_title, palette)

    buf = io.BytesIO()
    doc.save(buf)
    return GeneratedFile(
        filename=safe_name,
        content_bytes=buf.getvalue(),
        mime_type=MIME_TYPES[".docx"],
        engine="python-docx-themed",
        theme=palette.name,
        embedded_images=embedded_imgs,
        embedded_charts=len(charts_list),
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


def _populate_worksheet(ws: Any, headers: list[str], rows: list[list[Any]], palette: ThemePalette) -> None:
    header_fill = PatternFill(start_color=palette.primary.lstrip("#"), end_color=palette.primary.lstrip("#"), fill_type="solid")
    zebra_fill = PatternFill(start_color=palette.surface.lstrip("#"), end_color=palette.surface.lstrip("#"), fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    body_font = Font(name="Calibri", size=10.5, color="111827")
    bold_font = Font(name="Calibri", size=10.5, bold=True, color="111827")
    thin_side = Side(style="thin", color="D1D5DB")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    start_row = 1
    if headers:
        ws.row_dimensions[1].height = 24
        for col_idx, heading in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=col_idx, value=str(heading))
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
            cell.border = cell_border
        ws.freeze_panes = "A2"
        start_row = 2

    for row_offset, row_data in enumerate(rows):
        excel_row = start_row + row_offset
        is_total_row = bool(row_data and str(row_data[0]).strip().lower().startswith(("total", "jumlah", "rata-rata")))
        for col_idx, raw_val in enumerate(row_data, start=1):
            cell = ws.cell(row=excel_row, column=col_idx, value=_coerce_excel_cell(raw_val))
            cell.font = bold_font if is_total_row else body_font
            if is_total_row or row_offset % 2 == 1:
                cell.fill = zebra_fill
            cell.border = cell_border
            cell.alignment = Alignment(vertical="center", wrap_text=True)

    max_col = max([len(headers)] + [len(r) for r in rows], default=0)
    if headers and max_col > 0:
        last_col = get_column_letter(max_col)
        ws.auto_filter.ref = f"A1:{last_col}{max(1, start_row - 1 + len(rows))}"

    for col_idx in range(1, max_col + 1):
        col_letter = get_column_letter(col_idx)
        max_len = 12
        for row_cells in ws.iter_rows(min_col=col_idx, max_col=col_idx):
            val = row_cells[0].value
            if val is not None:
                max_len = max(max_len, min(48, len(str(val)) + 4))
        ws.column_dimensions[col_letter].width = max_len


def generate_xlsx(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    theme: str | None = None,
    headers: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    sheets: list[dict[str, Any]] | None = None,
    charts: list[dict[str, Any]] | None = None,
) -> GeneratedFile:
    """Create a styled Excel (.xlsx) workbook supporting multi-sheet layouts, formulas & native charts."""
    safe_name = sanitize_filename(filename, default_ext=".xlsx")
    if not safe_name.endswith(".xlsx"):
        safe_name = f"{Path(safe_name).stem}.xlsx"

    palette = get_theme(theme)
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
            _populate_worksheet(ws, s_headers, s_rows, palette)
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

        _populate_worksheet(ws, resolved_headers, resolved_rows, palette)

    # Add native Excel charts sheet if charts specs were supplied
    charts_added = 0
    if charts:
        chart_ws = wb.create_sheet(title="Charts")
        row_cursor = 1
        for c_idx, spec in enumerate(charts[:4], start=1):
            c_title = str(spec.get("title") or f"Chart {c_idx}")
            c_labels = spec.get("labels") or []
            c_values = spec.get("values") or []
            if not c_labels or not c_values:
                continue
            start_r = row_cursor
            chart_ws.cell(row=start_r, column=1, value="Label").font = Font(bold=True)
            chart_ws.cell(row=start_r, column=2, value=c_title).font = Font(bold=True)
            count = min(len(c_labels), len(c_values))
            for i in range(count):
                chart_ws.cell(row=start_r + 1 + i, column=1, value=str(c_labels[i]))
                chart_ws.cell(row=start_r + 1 + i, column=2, value=_coerce_excel_cell(c_values[i]))

            c_type = str(spec.get("type") or "bar").lower()
            chart_obj = PieChart() if c_type == "pie" else BarChart()
            chart_obj.title = c_title
            data_ref = Reference(chart_ws, min_col=2, min_row=start_r, max_row=start_r + count)
            cats_ref = Reference(chart_ws, min_col=1, min_row=start_r + 1, max_row=start_r + count)
            chart_obj.add_data(data_ref, titles_from_data=True)
            chart_obj.set_categories(cats_ref)
            chart_obj.width = 16
            chart_obj.height = 10
            chart_ws.add_chart(chart_obj, f"D{start_r}")
            charts_added += 1
            row_cursor = start_r + max(count + 4, 20)

    buf = io.BytesIO()
    wb.save(buf)
    return GeneratedFile(
        filename=safe_name,
        content_bytes=buf.getvalue(),
        mime_type=MIME_TYPES[".xlsx"],
        engine="openpyxl-themed",
        theme=palette.name,
        embedded_charts=charts_added,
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
        image_url = ""
        for ln in lines[1:]:
            im = _MD_IMAGE_RE.search(ln)
            if im and not image_url:
                image_url = im.group(2).strip()
                continue
            if ln.startswith(("- ", "* ")):
                bullets.append(_strip_inline_markdown(ln[2:].strip()))
            elif _ORDERED_LIST_RE.match(ln):
                bullets.append(_strip_inline_markdown(_ORDERED_LIST_RE.match(ln).group(1).strip()))  # type: ignore[union-attr]
            else:
                bullets.append(_strip_inline_markdown(ln))
        slide_entry: dict[str, Any] = {"title": heading, "bullets": bullets}
        if image_url:
            slide_entry["image_url"] = image_url
        slides.append(slide_entry)
    return slides


def _add_fitted_pptx_picture(
    slide: Any,
    img_bytes: bytes,
    img_w: int,
    img_h: int,
    *,
    box_left: float,
    box_top: float,
    box_w: float,
    box_h: float,
) -> None:
    """Insert an image into a PPTX bounding box while preserving its natural aspect ratio."""
    aspect = (img_w / img_h) if (img_w > 0 and img_h > 0) else (16.0 / 9.0)
    box_aspect = box_w / box_h
    if aspect >= box_aspect:
        target_w = box_w
        target_h = box_w / aspect
    else:
        target_h = box_h
        target_w = box_h * aspect

    offset_x = box_left + (box_w - target_w) / 2.0
    offset_y = box_top + (box_h - target_h) / 2.0
    slide.shapes.add_picture(
        io.BytesIO(img_bytes),
        PptxInches(offset_x),
        PptxInches(offset_y),
        width=PptxInches(target_w),
        height=PptxInches(target_h),
    )


def generate_pptx(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    subtitle: str | None = None,
    theme: str | None = None,
    slides: list[dict[str, Any]] | None = None,
    images: list[dict[str, Any]] | None = None,
    image_map: dict[str, FetchedImage] | None = None,
    chart_pngs: list[tuple[str, bytes]] | None = None,
) -> GeneratedFile:
    """Create a designed 16:9 PowerPoint (.pptx) with themes, images, KPI cards & charts."""
    safe_name = sanitize_filename(filename, default_ext=".pptx")
    if not safe_name.endswith(".pptx"):
        safe_name = f"{Path(safe_name).stem}.pptx"

    palette = get_theme(theme)
    img_dict = image_map or {}
    charts_list = chart_pngs or []

    prs = Presentation()
    prs.slide_width = PptxInches(13.333)
    prs.slide_height = PptxInches(7.5)
    blank_layout = prs.slide_layouts[6]

    primary_c = PptxRGBColor(*_hex_rgb(palette.primary))
    secondary_c = PptxRGBColor(*_hex_rgb(palette.secondary))
    accent_c = PptxRGBColor(*_hex_rgb(palette.accent))
    surface_c = PptxRGBColor(*_hex_rgb(palette.surface))
    bg_c = PptxRGBColor(*_hex_rgb("#0F172A" if palette.dark_slides else palette.page_bg))
    title_c = PptxRGBColor(248, 250, 252) if palette.dark_slides else primary_c
    body_c = PptxRGBColor(226, 232, 240) if palette.dark_slides else PptxRGBColor(*_hex_rgb(palette.ink))
    muted_c = PptxRGBColor(148, 163, 184) if palette.dark_slides else PptxRGBColor(*_hex_rgb(palette.muted))
    card_bg_c = PptxRGBColor(30, 41, 59) if palette.dark_slides else surface_c

    parsed_slides = list(slides) if slides else _parse_markdown_slides(content)
    embedded_imgs = 0
    used_urls: set[str] = set()

    # Optional cover image
    cover_img: FetchedImage | None = None
    for spec in images or []:
        u = str(spec.get("url") or "").strip()
        if u in img_dict:
            cover_img = img_dict[u]
            used_urls.add(u)
            break

    # 1. Cover Slide
    cover_title = (title or Path(safe_name).stem.replace("_", " ").title()).strip()
    cover = prs.slides.add_slide(blank_layout)
    cfill = cover.background.fill
    cfill.solid()
    cfill.fore_color.rgb = primary_c

    # Left vertical accent bar
    vbar = cover.shapes.add_shape(MSO_SHAPE.RECTANGLE, PptxInches(0), PptxInches(0), PptxInches(0.28), PptxInches(7.5))
    vbar.fill.solid()
    vbar.fill.fore_color.rgb = accent_c
    vbar.line.fill.background()

    text_w = 6.9 if cover_img else 11.2
    tbox = cover.shapes.add_textbox(PptxInches(0.95), PptxInches(2.1), PptxInches(text_w), PptxInches(2.2))
    ttf = tbox.text_frame
    ttf.word_wrap = True
    tp = ttf.paragraphs[0]
    tp.text = cover_title
    tp.font.size = PptxPt(38 if cover_img else 44)
    tp.font.bold = True
    tp.font.color.rgb = PptxRGBColor(255, 255, 255)

    sbox = cover.shapes.add_textbox(PptxInches(0.95), PptxInches(4.35), PptxInches(text_w), PptxInches(1.1))
    stf = sbox.text_frame
    stf.word_wrap = True
    sp = stf.paragraphs[0]
    sp.text = (subtitle or f"Disusun oleh Yume  •  {datetime.date.today().strftime('%d %B %Y')}").strip()
    sp.font.size = PptxPt(18)
    sp.font.color.rgb = PptxRGBColor(203, 213, 225)

    if cover_img is not None:
        frame = cover.shapes.add_shape(
            MSO_SHAPE.ROUNDED_RECTANGLE, PptxInches(8.2), PptxInches(1.25), PptxInches(4.5), PptxInches(5.0)
        )
        frame.fill.solid()
        frame.fill.fore_color.rgb = secondary_c
        frame.line.color.rgb = accent_c
        _add_fitted_pptx_picture(
            cover,
            cover_img.data,
            cover_img.width,
            cover_img.height,
            box_left=8.35,
            box_top=1.4,
            box_w=4.2,
            box_h=4.7,
        )
        embedded_imgs += 1

    # Pool of unused images for slides that didn't explicitly specify image_url
    unused_pool = [
        img_dict[str(spec.get("url") or "").strip()]
        for spec in (images or [])
        if str(spec.get("url") or "").strip() in img_dict
        and str(spec.get("url") or "").strip() not in used_urls
    ]
    pool_idx = 0

    # 2. Content Slides
    for idx, slide_data in enumerate(parsed_slides, start=1):
        slide = prs.slides.add_slide(blank_layout)
        layout_mode = str(slide_data.get("layout") or "").strip().lower()

        if layout_mode == "section":
            sfill = slide.background.fill
            sfill.solid()
            sfill.fore_color.rgb = secondary_c
            sec_box = slide.shapes.add_textbox(PptxInches(1.1), PptxInches(2.8), PptxInches(11.1), PptxInches(1.8))
            sec_tf = sec_box.text_frame
            sec_tf.word_wrap = True
            sec_p = sec_tf.paragraphs[0]
            sec_p.text = str(slide_data.get("title") or f"Bagian {idx}")
            sec_p.font.size = PptxPt(40)
            sec_p.font.bold = True
            sec_p.font.color.rgb = PptxRGBColor(255, 255, 255)
            continue

        fill = slide.background.fill
        fill.solid()
        fill.fore_color.rgb = bg_c

        # Top accent stripe
        bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, PptxInches(0), PptxInches(0), PptxInches(13.333), PptxInches(0.14))
        bar.fill.solid()
        bar.fill.fore_color.rgb = accent_c
        bar.line.fill.background()

        # Slide title
        t_box = slide.shapes.add_textbox(PptxInches(0.75), PptxInches(0.45), PptxInches(11.8), PptxInches(0.95))
        ttf = t_box.text_frame
        ttf.word_wrap = True
        tp = ttf.paragraphs[0]
        tp.text = _strip_inline_markdown(str(slide_data.get("title") or f"Slide {idx}"))
        tp.font.size = PptxPt(28)
        tp.font.bold = True
        tp.font.color.rgb = title_c

        # Subtle divider line under title
        divider = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, PptxInches(0.75), PptxInches(1.38), PptxInches(2.2), PptxInches(0.05))
        divider.fill.solid()
        divider.fill.fore_color.rgb = accent_c
        divider.line.fill.background()

        # Resolve slide image (explicit or from unused gallery pool)
        slide_img: FetchedImage | None = None
        explicit_url = str(slide_data.get("image_url") or "").strip()
        if explicit_url and explicit_url in img_dict:
            slide_img = img_dict[explicit_url]
        elif pool_idx < len(unused_pool):
            slide_img = unused_pool[pool_idx]
            pool_idx += 1

        # Optional KPI stat cards
        stats = slide_data.get("stats") or []
        content_top = 1.65
        if isinstance(stats, list) and stats:
            card_count = min(4, len(stats))
            gap = 0.28
            total_w = 11.8
            card_w = (total_w - gap * (card_count - 1)) / card_count
            for s_idx, stat in enumerate(stats[:card_count]):
                cx = 0.75 + s_idx * (card_w + gap)
                card = slide.shapes.add_shape(
                    MSO_SHAPE.ROUNDED_RECTANGLE, PptxInches(cx), PptxInches(1.62), PptxInches(card_w), PptxInches(1.25)
                )
                card.fill.solid()
                card.fill.fore_color.rgb = card_bg_c
                card.line.color.rgb = accent_c
                ctf = card.text_frame
                ctf.word_wrap = True
                vp = ctf.paragraphs[0]
                vp.text = str(stat.get("value") or "-")
                vp.font.size = PptxPt(24)
                vp.font.bold = True
                vp.font.color.rgb = accent_c
                lp = ctf.add_paragraph()
                lp.text = str(stat.get("label") or "")
                lp.font.size = PptxPt(12)
                lp.font.color.rgb = muted_c
            content_top = 3.1

        # Body / bullets (two-column if slide_img is present)
        bullets = [_strip_inline_markdown(str(b)) for b in (slide_data.get("bullets") or []) if str(b).strip()]
        body_text = _strip_inline_markdown(str(slide_data.get("body") or "").strip())
        if body_text and not bullets:
            bullets = [ln.strip() for ln in body_text.splitlines() if ln.strip()]

        body_w = 6.5 if slide_img else 11.8
        b_box = slide.shapes.add_textbox(
            PptxInches(0.75), PptxInches(content_top), PptxInches(body_w), PptxInches(6.6 - content_top)
        )
        btf = b_box.text_frame
        btf.word_wrap = True
        for b_idx, item in enumerate(bullets[:8]):
            bp = btf.paragraphs[0] if b_idx == 0 else btf.add_paragraph()
            bp.text = f"▸  {item}"
            bp.font.size = PptxPt(17 if slide_img else 19)
            bp.font.color.rgb = body_c
            bp.space_after = PptxPt(11)

        if slide_img is not None:
            img_frame = slide.shapes.add_shape(
                MSO_SHAPE.ROUNDED_RECTANGLE,
                PptxInches(7.65),
                PptxInches(content_top),
                PptxInches(4.95),
                PptxInches(6.55 - content_top),
            )
            img_frame.fill.solid()
            img_frame.fill.fore_color.rgb = card_bg_c
            img_frame.line.color.rgb = accent_c
            _add_fitted_pptx_picture(
                slide,
                slide_img.data,
                slide_img.width,
                slide_img.height,
                box_left=7.8,
                box_top=content_top + 0.15,
                box_w=4.65,
                box_h=max(1.5, 6.25 - content_top),
            )
            embedded_imgs += 1

        # Footer & slide number
        fl_box = slide.shapes.add_textbox(PptxInches(0.75), PptxInches(6.95), PptxInches(8.5), PptxInches(0.35))
        flp = fl_box.text_frame.paragraphs[0]
        flp.text = cover_title[:65]
        flp.font.size = PptxPt(10.5)
        flp.font.color.rgb = muted_c

        fn_box = slide.shapes.add_textbox(PptxInches(11.6), PptxInches(6.95), PptxInches(1.0), PptxInches(0.35))
        fnp = fn_box.text_frame.paragraphs[0]
        fnp.text = f"{idx}"
        fnp.font.size = PptxPt(11)
        fnp.font.bold = True
        fnp.font.color.rgb = accent_c

        notes = str(slide_data.get("notes") or "").strip()
        if notes:
            slide.notes_slide.notes_text_frame.text = notes

    # 3. Dedicated Chart Slides for any generated visual charts
    for chart_title, png_bytes in charts_list:
        cslide = prs.slides.add_slide(blank_layout)
        cslide.background.fill.solid()
        cslide.background.fill.fore_color.rgb = bg_c

        bar = cslide.shapes.add_shape(MSO_SHAPE.RECTANGLE, PptxInches(0), PptxInches(0), PptxInches(13.333), PptxInches(0.14))
        bar.fill.solid()
        bar.fill.fore_color.rgb = accent_c
        bar.line.fill.background()

        ct_box = cslide.shapes.add_textbox(PptxInches(0.75), PptxInches(0.45), PptxInches(11.8), PptxInches(0.85))
        ctp = ct_box.text_frame.paragraphs[0]
        ctp.text = chart_title
        ctp.font.size = PptxPt(26)
        ctp.font.bold = True
        ctp.font.color.rgb = title_c

        _add_fitted_pptx_picture(
            cslide,
            png_bytes,
            800,
            460,
            box_left=0.95,
            box_top=1.45,
            box_w=11.4,
            box_h=5.35,
        )

    buf = io.BytesIO()
    prs.save(buf)
    return GeneratedFile(
        filename=safe_name,
        content_bytes=buf.getvalue(),
        mime_type=MIME_TYPES[".pptx"],
        engine="python-pptx-themed",
        theme=palette.name,
        embedded_images=embedded_imgs,
        embedded_charts=len(charts_list),
    )


def _collect_all_image_urls(
    *,
    content: str,
    html_content: str | None,
    images: list[dict[str, Any]] | None,
    slides: list[dict[str, Any]] | None,
) -> list[str]:
    urls: list[str] = []
    for spec in images or []:
        u = str(spec.get("url") or "").strip()
        if u:
            urls.append(u)
    for sl in slides or []:
        u = str(sl.get("image_url") or "").strip()
        if u:
            urls.append(u)
    for match in _MD_IMAGE_RE.finditer(content or ""):
        urls.append(match.group(2).strip())
    for match in _HTML_IMG_SRC_RE.finditer(html_content or ""):
        urls.append(match.group(2).strip())
    for match in _HTML_IMG_SRC_RE.finditer(content or ""):
        urls.append(match.group(2).strip())
    return urls


def create_file(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    subtitle: str | None = None,
    theme: str | None = None,
    html_content: str | None = None,
    headers: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    sheets: list[dict[str, Any]] | None = None,
    slides: list[dict[str, Any]] | None = None,
    images: list[dict[str, Any]] | None = None,
    charts: list[dict[str, Any]] | None = None,
    image_map: dict[str, FetchedImage] | None = None,
) -> GeneratedFile:
    """Synchronously create a validated in-memory file with themes, charts, and embedded images."""
    safe_name = sanitize_filename(filename)
    ext = Path(safe_name).suffix.lower()
    palette = get_theme(theme)

    chart_pngs: list[tuple[str, bytes]] = []
    if charts and ext in {".pdf", ".docx", ".pptx", ".html"}:
        for spec in charts[:4]:
            try:
                png = render_chart_png(spec, palette=palette.chart_palette)
                chart_pngs.append((str(spec.get("title") or "Grafik"), png))
            except Exception as exc:
                logger.warning("Gagal merender chart: %s", exc)

    if ext == ".docx":
        return generate_docx(
            safe_name,
            content,
            title=title,
            subtitle=subtitle,
            theme=theme,
            images=images,
            image_map=image_map,
            chart_pngs=chart_pngs,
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
            theme=theme,
            slides=slides,
            images=images,
            image_map=image_map,
            chart_pngs=chart_pngs,
        )
    if ext == ".pdf":
        return generate_pdf(
            safe_name,
            content,
            title=title,
            subtitle=subtitle,
            theme=theme,
            html_content=html_content,
            images=images,
            image_map=image_map,
            chart_pngs=chart_pngs,
        )
    if ext == ".csv":
        return generate_csv(safe_name, content, headers=headers, rows=rows)
    if ext == ".html":
        return generate_html(
            safe_name,
            content,
            title=title,
            subtitle=subtitle,
            theme=theme,
            html_content=html_content,
            images=images,
            image_map=image_map,
            chart_pngs=chart_pngs,
        )
    if ext == ".txt":
        return generate_text(safe_name, content)
    return generate_markdown(safe_name, content)


async def create_file_async(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    subtitle: str | None = None,
    theme: str | None = None,
    html_content: str | None = None,
    headers: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    sheets: list[dict[str, Any]] | None = None,
    slides: list[dict[str, Any]] | None = None,
    images: list[dict[str, Any]] | None = None,
    charts: list[dict[str, Any]] | None = None,
) -> GeneratedFile:
    """Async entrypoint: downloads referenced images concurrently and builds document off the event loop."""
    urls = _collect_all_image_urls(
        content=content,
        html_content=html_content,
        images=images,
        slides=slides,
    )
    image_map = await fetch_images_map(urls, max_images=8)
    return await asyncio.to_thread(
        create_file,
        filename,
        content,
        title=title,
        subtitle=subtitle,
        theme=theme,
        html_content=html_content,
        headers=headers,
        rows=rows,
        sheets=sheets,
        slides=slides,
        images=images,
        charts=charts,
        image_map=image_map,
    )
