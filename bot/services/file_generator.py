from __future__ import annotations

import csv
import io
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from docx import Document
from docx.shared import Cm, Pt
from fpdf import FPDF
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.util import Inches, Pt as PptxPt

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

_INLINE_TOKEN_RE = re.compile(r"(\*\*[^*]+\*\*|\*[^*]+\*|`[^`]+`)")
_ORDERED_LIST_RE = re.compile(r"^\d+\.\s+(.*)$")
_MD_TABLE_SEP_RE = re.compile(r"^\|?[\s:\-|\+]+\|?$")


@dataclass(frozen=True)
class GeneratedFile:
    filename: str
    content_bytes: bytes
    mime_type: str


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
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"`(.+?)`", r"\1", text)
    return text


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


def generate_markdown(filename: str, content: str) -> GeneratedFile:
    safe_name = sanitize_filename(filename, default_ext=".md")
    if not safe_name.endswith(".md"):
        safe_name = f"{Path(safe_name).stem}.md"
    return GeneratedFile(
        filename=safe_name,
        content_bytes=content.encode("utf-8"),
        mime_type=MIME_TYPES[".md"],
    )


def generate_text(filename: str, content: str) -> GeneratedFile:
    safe_name = sanitize_filename(filename, default_ext=".txt")
    if not safe_name.endswith(".txt"):
        safe_name = f"{Path(safe_name).stem}.txt"
    return GeneratedFile(
        filename=safe_name,
        content_bytes=content.encode("utf-8"),
        mime_type=MIME_TYPES[".txt"],
    )


def generate_html(filename: str, content: str, *, title: str | None = None) -> GeneratedFile:
    safe_name = sanitize_filename(filename, default_ext=".html")
    if not safe_name.endswith(".html"):
        safe_name = f"{Path(safe_name).stem}.html"

    body = (content or "").strip()
    if "<html" not in body.lower():
        doc_title = title or Path(safe_name).stem
        body = (
            "<!DOCTYPE html>\n<html lang=\"id\">\n<head>\n"
            "  <meta charset=\"utf-8\" />\n"
            "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\" />\n"
            f"  <title>{doc_title}</title>\n"
            "</head>\n<body>\n"
            f"{body}\n"
            "</body>\n</html>\n"
        )
    return GeneratedFile(
        filename=safe_name,
        content_bytes=body.encode("utf-8"),
        mime_type=MIME_TYPES[".html"],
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

    # UTF-8 with BOM so Microsoft Excel renders UTF-8 characters properly
    return GeneratedFile(
        filename=safe_name,
        content_bytes=csv_text.encode("utf-8-sig"),
        mime_type=MIME_TYPES[".csv"],
    )


def generate_pdf(filename: str, content: str, *, title: str | None = None) -> GeneratedFile:
    safe_name = sanitize_filename(filename, default_ext=".pdf")
    if not safe_name.endswith(".pdf"):
        safe_name = f"{Path(safe_name).stem}.pdf"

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
        if not line:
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
            bullet_text = f"-  {_prepare(line[2:])}"
            pdf.set_x(pdf.l_margin + 4)
            pdf.multi_cell(pdf.epw - 4, 6, bullet_text, new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.set_font(font_family, "", 10.5)
            pdf.multi_cell(pdf.epw, 6, _prepare(line), new_x="LMARGIN", new_y="NEXT")

    raw_pdf = bytes(pdf.output())
    return GeneratedFile(
        filename=safe_name,
        content_bytes=raw_pdf,
        mime_type=MIME_TYPES[".pdf"],
    )


def generate_docx(filename: str, content: str, *, title: str | None = None) -> GeneratedFile:
    """Create a cleanly formatted Word (.docx) document from Markdown-structured content."""
    safe_name = sanitize_filename(filename, default_ext=".docx")
    if not safe_name.endswith(".docx"):
        safe_name = f"{Path(safe_name).stem}.docx"

    doc = Document()
    for section in doc.sections:
        section.top_margin = Cm(2.0)
        section.bottom_margin = Cm(2.0)
        section.left_margin = Cm(2.2)
        section.right_margin = Cm(2.2)

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(10.5)

    if title:
        doc.add_heading(title.strip(), level=0)

    lines = (content or "").replace("\r\n", "\n").split("\n")
    idx = 0
    while idx < len(lines):
        line = lines[idx].strip()
        if not line:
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
                table.style = "Table Grid"
                for r_idx, row_vals in enumerate(rows):
                    for c_idx in range(col_count):
                        val = row_vals[c_idx] if c_idx < len(row_vals) else ""
                        cell_p = table.cell(r_idx, c_idx).paragraphs[0]
                        if r_idx == 0:
                            run = cell_p.add_run(_strip_inline_markdown(val))
                            run.bold = True
                        else:
                            _add_formatted_runs(cell_p, val)
            continue

        if line.startswith("### "):
            doc.add_heading(_strip_inline_markdown(line[4:]), level=3)
        elif line.startswith("## "):
            doc.add_heading(_strip_inline_markdown(line[3:]), level=2)
        elif line.startswith("# "):
            doc.add_heading(_strip_inline_markdown(line[2:]), level=1)
        elif line.startswith(("- ", "* ")):
            p = doc.add_paragraph(style="List Bullet")
            _add_formatted_runs(p, line[2:].strip())
        elif _ORDERED_LIST_RE.match(line):
            item_text = _ORDERED_LIST_RE.match(line).group(1).strip()  # type: ignore[union-attr]
            p = doc.add_paragraph(style="List Number")
            _add_formatted_runs(p, item_text)
        else:
            p = doc.add_paragraph()
            _add_formatted_runs(p, line)
        idx += 1

    buf = io.BytesIO()
    doc.save(buf)
    return GeneratedFile(
        filename=safe_name,
        content_bytes=buf.getvalue(),
        mime_type=MIME_TYPES[".docx"],
    )


def _coerce_excel_cell(value: Any) -> Any:
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    text = str(value).strip()
    if text.startswith("="):
        return text  # Preserve Excel formulas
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


def _populate_worksheet(ws: Any, headers: list[str], rows: list[list[Any]]) -> None:
    header_fill = PatternFill(start_color="1F2937", end_color="1F2937", fill_type="solid")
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
        ws.freeze_panes = "A2"
        start_row = 2

    for row_offset, row_data in enumerate(rows):
        excel_row = start_row + row_offset
        for col_idx, raw_val in enumerate(row_data, start=1):
            cell = ws.cell(row=excel_row, column=col_idx, value=_coerce_excel_cell(raw_val))
            cell.font = body_font
            cell.border = cell_border
            cell.alignment = Alignment(vertical="center", wrap_text=True)

    max_col = max([len(headers)] + [len(r) for r in rows], default=0)
    if headers and max_col > 0:
        last_col = get_column_letter(max_col)
        ws.auto_filter.ref = f"A1:{last_col}{max(1, start_row - 1 + len(rows))}"

    for col_idx in range(1, max_col + 1):
        col_letter = get_column_letter(col_idx)
        max_len = 10
        for row_cells in ws.iter_rows(min_col=col_idx, max_col=col_idx):
            val = row_cells[0].value
            if val is not None:
                max_len = max(max_len, min(48, len(str(val)) + 3))
        ws.column_dimensions[col_letter].width = max_len


def generate_xlsx(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    headers: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    sheets: list[dict[str, Any]] | None = None,
) -> GeneratedFile:
    """Create a styled Excel (.xlsx) workbook supporting multi-sheet layouts and formulas."""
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
            _populate_worksheet(ws, s_headers, s_rows)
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

        _populate_worksheet(ws, resolved_headers, resolved_rows)

    buf = io.BytesIO()
    wb.save(buf)
    return GeneratedFile(
        filename=safe_name,
        content_bytes=buf.getvalue(),
        mime_type=MIME_TYPES[".xlsx"],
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
        for ln in lines[1:]:
            if ln.startswith(("- ", "* ")):
                bullets.append(_strip_inline_markdown(ln[2:].strip()))
            elif _ORDERED_LIST_RE.match(ln):
                bullets.append(_strip_inline_markdown(_ORDERED_LIST_RE.match(ln).group(1).strip()))  # type: ignore[union-attr]
            else:
                bullets.append(_strip_inline_markdown(ln))
        slides.append({"title": heading, "bullets": bullets})
    return slides


def generate_pptx(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    slides: list[dict[str, Any]] | None = None,
) -> GeneratedFile:
    """Create a clean 16:9 PowerPoint (.pptx) presentation from structured slides or Markdown."""
    safe_name = sanitize_filename(filename, default_ext=".pptx")
    if not safe_name.endswith(".pptx"):
        safe_name = f"{Path(safe_name).stem}.pptx"

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank_layout = prs.slide_layouts[6]

    bg_color = RGBColor(0xF8, 0xFA, 0xFC)
    accent_color = RGBColor(0x0F, 0x17, 0x2A)
    body_color = RGBColor(0x33, 0x41, 0x55)
    muted_color = RGBColor(0x64, 0x74, 0x8B)

    parsed_slides = slides if slides else _parse_markdown_slides(content)

    # Cover / Title slide
    cover_title = (title or "").strip()
    if cover_title or not parsed_slides:
        cover = prs.slides.add_slide(blank_layout)
        fill = cover.background.fill
        fill.solid()
        fill.fore_color.rgb = accent_color

        title_box = cover.shapes.add_textbox(Inches(1.0), Inches(2.4), Inches(11.3), Inches(1.8))
        tf = title_box.text_frame
        tf.word_wrap = True
        p = tf.paragraphs[0]
        p.text = cover_title or Path(safe_name).stem.replace("_", " ").title()
        p.font.size = PptxPt(40)
        p.font.bold = True
        p.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)

        sub_box = cover.shapes.add_textbox(Inches(1.0), Inches(4.4), Inches(11.3), Inches(0.8))
        stf = sub_box.text_frame
        sp = stf.paragraphs[0]
        sp.text = "Disusun oleh Yume Agent"
        sp.font.size = PptxPt(18)
        sp.font.color.rgb = RGBColor(0xCB, 0xD5, 0xE1)

    for idx, slide_data in enumerate(parsed_slides, start=1):
        slide = prs.slides.add_slide(blank_layout)
        fill = slide.background.fill
        fill.solid()
        fill.fore_color.rgb = bg_color

        # Top accent stripe
        bar = slide.shapes.add_shape(1, Inches(0), Inches(0), Inches(13.333), Inches(0.14))  # 1 = rectangle
        bar.fill.solid()
        bar.fill.fore_color.rgb = accent_color
        bar.line.fill.background()

        # Slide title
        t_box = slide.shapes.add_textbox(Inches(0.8), Inches(0.55), Inches(11.7), Inches(1.0))
        ttf = t_box.text_frame
        ttf.word_wrap = True
        tp = ttf.paragraphs[0]
        tp.text = str(slide_data.get("title") or f"Slide {idx}")
        tp.font.size = PptxPt(28)
        tp.font.bold = True
        tp.font.color.rgb = accent_color

        # Body / bullets
        bullets = [str(b) for b in (slide_data.get("bullets") or []) if str(b).strip()]
        body_text = str(slide_data.get("body") or "").strip()
        if body_text and not bullets:
            bullets = [ln.strip() for ln in body_text.splitlines() if ln.strip()]

        b_box = slide.shapes.add_textbox(Inches(0.9), Inches(1.75), Inches(11.5), Inches(4.9))
        btf = b_box.text_frame
        btf.word_wrap = True
        for b_idx, item in enumerate(bullets[:10]):
            bp = btf.paragraphs[0] if b_idx == 0 else btf.add_paragraph()
            bp.text = f"•  {item}"
            bp.font.size = PptxPt(18)
            bp.font.color.rgb = body_color
            bp.space_after = PptxPt(10)

        # Slide number footer
        f_box = slide.shapes.add_textbox(Inches(11.5), Inches(6.9), Inches(1.2), Inches(0.4))
        fp = f_box.text_frame.paragraphs[0]
        fp.text = f"{idx}"
        fp.font.size = PptxPt(11)
        fp.font.color.rgb = muted_color

        notes = str(slide_data.get("notes") or "").strip()
        if notes:
            slide.notes_slide.notes_text_frame.text = notes

    buf = io.BytesIO()
    prs.save(buf)
    return GeneratedFile(
        filename=safe_name,
        content_bytes=buf.getvalue(),
        mime_type=MIME_TYPES[".pptx"],
    )


def create_file(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    headers: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    sheets: list[dict[str, Any]] | None = None,
    slides: list[dict[str, Any]] | None = None,
) -> GeneratedFile:
    """Create a validated in-memory file (.docx, .xlsx, .pptx, .pdf, .md, .csv, .txt, or .html)."""
    safe_name = sanitize_filename(filename)
    ext = Path(safe_name).suffix.lower()

    if ext == ".docx":
        return generate_docx(safe_name, content, title=title)
    if ext == ".xlsx":
        return generate_xlsx(safe_name, content, title=title, headers=headers, rows=rows, sheets=sheets)
    if ext == ".pptx":
        return generate_pptx(safe_name, content, title=title, slides=slides)
    if ext == ".pdf":
        return generate_pdf(safe_name, content, title=title)
    if ext == ".csv":
        return generate_csv(safe_name, content, headers=headers, rows=rows)
    if ext == ".html":
        return generate_html(safe_name, content, title=title)
    if ext == ".txt":
        return generate_text(safe_name, content)
    return generate_markdown(safe_name, content)
