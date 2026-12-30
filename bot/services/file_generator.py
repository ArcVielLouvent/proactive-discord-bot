from __future__ import annotations

import csv
import io
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from docx import Document
from docx.shared import Pt, RGBColor
from fpdf import FPDF
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pptx import Presentation
from pptx.dml.color import RGBColor as PptxRGBColor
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

_INLINE_TOKEN_RE = re.compile(r"(\*\*.*?\*\*|`[^`]+`|\*[^*]+\*)")
_NUMBER_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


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
    """Render inline **bold**, *italic*, and `code` tokens into python-docx runs."""
    parts = _INLINE_TOKEN_RE.split(text)
    for part in parts:
        if not part:
            continue
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            run = paragraph.add_run(part[2:-2])
            run.bold = True
        elif part.startswith("`") and part.endswith("`") and len(part) > 2:
            run = paragraph.add_run(part[1:-1])
            run.font.name = "Courier New"
            run.font.size = Pt(9.5)
        elif part.startswith("*") and part.endswith("*") and len(part) > 2:
            run = paragraph.add_run(part[1:-1])
            run.italic = True
        else:
            paragraph.add_run(part)


def _is_table_separator(line: str) -> bool:
    stripped = line.strip().strip("|")
    if not stripped:
        return False
    cells = [c.strip() for c in stripped.split("|")]
    return all(bool(re.match(r"^:?-{2,}:?$", c)) for c in cells)


def _split_md_table_row(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _coerce_excel_cell(value: Any) -> Any:
    if isinstance(value, (int, float, bool)):
        return value
    text = str(value).strip()
    if text.startswith("="):
        return text
    if _NUMBER_RE.match(text):
        return float(text) if "." in text else int(text)
    return str(value)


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
            "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />\n"
            f"  <title>{doc_title}</title>\n"
            "  <style>body{font-family:system-ui,-apple-system,sans-serif;max-width:860px;"
            "margin:2rem auto;padding:0 1rem;line-height:1.6;color:#111;}</style>\n"
            f"</head>\n<body>\n{body}\n</body>\n</html>\n"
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
    rows: list[list[str]] | None = None,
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
    """Create a styled Word (.docx) document supporting headings, lists, code blocks, and Markdown tables."""
    safe_name = sanitize_filename(filename, default_ext=".docx")
    if not safe_name.endswith(".docx"):
        safe_name = f"{Path(safe_name).stem}.docx"

    doc = Document()
    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(11)

    if title:
        heading = doc.add_heading(title, level=0)
        for run in heading.runs:
            run.font.color.rgb = RGBColor(0x1F, 0x38, 0x64)

    lines = (content or "").replace("\r\n", "\n").split("\n")
    idx = 0
    in_code_block = False
    code_lines: list[str] = []

    while idx < len(lines):
        raw_line = lines[idx]
        stripped = raw_line.strip()

        if stripped.startswith("```"):
            if in_code_block:
                para = doc.add_paragraph()
                run = para.add_run("\n".join(code_lines))
                run.font.name = "Courier New"
                run.font.size = Pt(9.5)
                code_lines = []
                in_code_block = False
            else:
                in_code_block = True
            idx += 1
            continue

        if in_code_block:
            code_lines.append(raw_line)
            idx += 1
            continue

        if not stripped:
            idx += 1
            continue

        # Detect Markdown table block
        if "|" in stripped and idx + 1 < len(lines) and _is_table_separator(lines[idx + 1]):
            header_cells = _split_md_table_row(stripped)
            idx += 2
            body_rows: list[list[str]] = []
            while idx < len(lines) and "|" in lines[idx].strip():
                body_rows.append(_split_md_table_row(lines[idx]))
                idx += 1

            col_count = max(len(header_cells), max((len(r) for r in body_rows), default=0))
            if col_count > 0:
                table = doc.add_table(rows=1 + len(body_rows), cols=col_count)
                table.style = "Table Grid"
                for c_idx, cell_text in enumerate(header_cells[:col_count]):
                    cell = table.rows[0].cells[c_idx]
                    cell.text = ""
                    run = cell.paragraphs[0].add_run(_strip_inline_markdown(cell_text))
                    run.bold = True
                for r_idx, row_vals in enumerate(body_rows, start=1):
                    for c_idx in range(col_count):
                        val = row_vals[c_idx] if c_idx < len(row_vals) else ""
                        cell = table.rows[r_idx].cells[c_idx]
                        cell.text = ""
                        _add_formatted_runs(cell.paragraphs[0], val)
            continue

        if stripped.startswith("### "):
            doc.add_heading(_strip_inline_markdown(stripped[4:]), level=3)
        elif stripped.startswith("## "):
            doc.add_heading(_strip_inline_markdown(stripped[3:]), level=2)
        elif stripped.startswith("# "):
            doc.add_heading(_strip_inline_markdown(stripped[2:]), level=1)
        elif stripped.startswith(("- ", "* ")):
            para = doc.add_paragraph(style="List Bullet")
            _add_formatted_runs(para, stripped[2:])
        elif re.match(r"^\d+\.\s+", stripped):
            para = doc.add_paragraph(style="List Number")
            _add_formatted_runs(para, re.sub(r"^\d+\.\s+", "", stripped))
        else:
            para = doc.add_paragraph()
            _add_formatted_runs(para, stripped)

        idx += 1

    if code_lines:
        para = doc.add_paragraph()
        run = para.add_run("\n".join(code_lines))
        run.font.name = "Courier New"
        run.font.size = Pt(9.5)

    buffer = io.BytesIO()
    doc.save(buffer)
    return GeneratedFile(
        filename=safe_name,
        content_bytes=buffer.getvalue(),
        mime_type=MIME_TYPES[".docx"],
    )


def _parse_tabular_content(content: str) -> tuple[list[str], list[list[str]]]:
    lines = [ln.strip() for ln in (content or "").replace("\r\n", "\n").splitlines() if ln.strip()]
    if not lines:
        return [], []

    # Markdown table
    if len(lines) >= 2 and "|" in lines[0] and _is_table_separator(lines[1]):
        headers = _split_md_table_row(lines[0])
        rows = [_split_md_table_row(ln) for ln in lines[2:] if "|" in ln]
        return headers, rows

    # CSV fallback
    reader = list(csv.reader(io.StringIO("\n".join(lines))))
    if not reader:
        return [], []
    return reader[0], reader[1:]


def generate_xlsx(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    headers: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    sheets: list[dict[str, Any]] | None = None,
) -> GeneratedFile:
    """Create a styled multi-sheet Excel (.xlsx) workbook preserving numeric types and formulas."""
    safe_name = sanitize_filename(filename, default_ext=".xlsx")
    if not safe_name.endswith(".xlsx"):
        safe_name = f"{Path(safe_name).stem}.xlsx"

    wb = Workbook()
    header_fill = PatternFill(start_color="1F3864", end_color="1F3864", fill_type="solid")
    zebra_fill = PatternFill(start_color="F5F7FA", end_color="F5F7FA", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    body_font = Font(name="Calibri", size=11, color="111111")
    thin_side = Side(style="thin", color="D9E1F2")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    sheet_specs: list[dict[str, Any]] = []
    if sheets:
        sheet_specs = sheets
    elif headers is not None or rows is not None:
        sheet_specs = [{"name": (title or "Data")[:31], "headers": headers or [], "rows": rows or []}]
    else:
        parsed_headers, parsed_rows = _parse_tabular_content(content)
        sheet_specs = [{"name": (title or "Data")[:31], "headers": parsed_headers, "rows": parsed_rows}]

    for idx, spec in enumerate(sheet_specs):
        raw_sheet_name = re.sub(r"[\[\]:*?/\\]", "_", str(spec.get("name") or f"Sheet{idx + 1}")).strip()
        sheet_name = (raw_sheet_name or f"Sheet{idx + 1}")[:31]
        ws = wb.active if idx == 0 else wb.create_sheet(title=sheet_name)
        ws.title = sheet_name

        s_headers = list(spec.get("headers") or [])
        s_rows = list(spec.get("rows") or [])

        start_row = 1
        if s_headers:
            for c_idx, h_val in enumerate(s_headers, start=1):
                cell = ws.cell(row=1, column=c_idx, value=str(h_val))
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = Alignment(horizontal="left", vertical="center")
                cell.border = cell_border
            ws.freeze_panes = "A2"
            start_row = 2

        for r_offset, row_data in enumerate(s_rows):
            r_idx = start_row + r_offset
            for c_idx, val in enumerate(row_data, start=1):
                cell = ws.cell(row=r_idx, column=c_idx, value=_coerce_excel_cell(val))
                cell.font = body_font
                cell.border = cell_border
                if r_offset % 2 == 1:
                    cell.fill = zebra_fill

        # Auto-fit columns cleanly
        for col_idx in range(1, ws.max_column + 1):
            col_letter = get_column_letter(col_idx)
            max_len = 0
            for row_idx in range(1, ws.max_row + 1):
                val = ws.cell(row=row_idx, column=col_idx).value
                if val is not None:
                    max_len = max(max_len, len(str(val)))
            ws.column_dimensions[col_letter].width = max(10, min(48, max_len + 4))

    buffer = io.BytesIO()
    wb.save(buffer)
    return GeneratedFile(
        filename=safe_name,
        content_bytes=buffer.getvalue(),
        mime_type=MIME_TYPES[".xlsx"],
    )


def _parse_markdown_to_slides(content: str, fallback_title: str) -> list[dict[str, Any]]:
    raw = (content or "").replace("\r\n", "\n").strip()
    if not raw:
        return [{"title": fallback_title, "bullets": ["(Konten slide kosong)"]}]

    sections = [sec.strip() for sec in re.split(r"\n-{3,}\n", raw) if sec.strip()]
    if len(sections) == 1 and re.search(r"^##\s+", raw, flags=re.MULTILINE):
        sections = [sec.strip() for sec in re.split(r"(?=^##\s+)", raw, flags=re.MULTILINE) if sec.strip()]

    slides: list[dict[str, Any]] = []
    for idx, sec in enumerate(sections, start=1):
        lines = [ln.strip() for ln in sec.splitlines() if ln.strip()]
        slide_title = fallback_title if idx == 1 else f"Slide {idx}"
        bullets: list[str] = []
        for line in lines:
            if line.startswith("#"):
                slide_title = _strip_inline_markdown(line.lstrip("#").strip())
            elif line.startswith(("- ", "* ")):
                bullets.append(_strip_inline_markdown(line[2:].strip()))
            else:
                bullets.append(_strip_inline_markdown(line))
        slides.append({"title": slide_title, "bullets": bullets})

    return slides


def generate_pptx(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    slides: list[dict[str, Any]] | None = None,
    theme: str = "light",
) -> GeneratedFile:
    """Create a widescreen 16:9 PowerPoint (.pptx) presentation."""
    safe_name = sanitize_filename(filename, default_ext=".pptx")
    if not safe_name.endswith(".pptx"):
        safe_name = f"{Path(safe_name).stem}.pptx"

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)

    is_dark = (theme or "").strip().lower() == "dark"
    bg_color = PptxRGBColor(0x12, 0x14, 0x17) if is_dark else PptxRGBColor(0xFF, 0xFF, 0xFF)
    title_color = PptxRGBColor(0xF8, 0xFA, 0xFC) if is_dark else PptxRGBColor(0x1F, 0x38, 0x64)
    body_color = PptxRGBColor(0xD1, 0xD5, 0xDB) if is_dark else PptxRGBColor(0x22, 0x22, 0x22)

    def _apply_bg(slide: Any) -> None:
        fill = slide.background.fill
        fill.solid()
        fill.fore_color.rgb = bg_color

    slide_specs = slides if slides else _parse_markdown_to_slides(content, title or Path(safe_name).stem)

    # Add dedicated cover slide when title is provided and first slide already has bullets
    if title and slide_specs and slide_specs[0].get("bullets"):
        cover = prs.slides.add_slide(prs.slide_layouts[0])
        _apply_bg(cover)
        if cover.shapes.title:
            cover.shapes.title.text = title
            for p in cover.shapes.title.text_frame.paragraphs:
                p.font.color.rgb = title_color
                p.font.bold = True
        if len(cover.placeholders) > 1:
            cover.placeholders[1].text = "Disiapkan oleh Yume"
            for p in cover.placeholders[1].text_frame.paragraphs:
                p.font.color.rgb = body_color

    for idx, spec in enumerate(slide_specs):
        s_title = str(spec.get("title") or f"Slide {idx + 1}")
        s_subtitle = str(spec.get("subtitle") or "").strip()
        s_bullets = [str(b) for b in (spec.get("bullets") or []) if str(b).strip()]
        s_notes = str(spec.get("notes") or "").strip()

        if idx == 0 and s_subtitle and not s_bullets:
            slide = prs.slides.add_slide(prs.slide_layouts[0])
            _apply_bg(slide)
            if slide.shapes.title:
                slide.shapes.title.text = s_title
                for p in slide.shapes.title.text_frame.paragraphs:
                    p.font.color.rgb = title_color
                    p.font.bold = True
            if len(slide.placeholders) > 1:
                slide.placeholders[1].text = s_subtitle
                for p in slide.placeholders[1].text_frame.paragraphs:
                    p.font.color.rgb = body_color
        else:
            slide = prs.slides.add_slide(prs.slide_layouts[1])
            _apply_bg(slide)
            if slide.shapes.title:
                slide.shapes.title.text = s_title
                for p in slide.shapes.title.text_frame.paragraphs:
                    p.font.size = PptxPt(30)
                    p.font.bold = True
                    p.font.color.rgb = title_color

            tf = slide.placeholders[1].text_frame
            tf.clear()
            items = s_bullets or ([s_subtitle] if s_subtitle else ["(Tidak ada konten)"])
            for b_idx, bullet in enumerate(items):
                p = tf.paragraphs[0] if b_idx == 0 else tf.add_paragraph()
                p.text = _strip_inline_markdown(bullet)
                p.font.size = PptxPt(18)
                p.font.color.rgb = body_color
                p.space_after = PptxPt(10)

        if s_notes:
            slide.notes_slide.notes_text_frame.text = s_notes

    buffer = io.BytesIO()
    prs.save(buffer)
    return GeneratedFile(
        filename=safe_name,
        content_bytes=buffer.getvalue(),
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
    theme: str = "light",
) -> GeneratedFile:
    """Create a validated in-memory file (.docx, .xlsx, .pptx, .pdf, .md, .csv, .txt, or .html)."""
    safe_name = sanitize_filename(filename)
    ext = Path(safe_name).suffix.lower()

    if ext == ".docx":
        return generate_docx(safe_name, content, title=title)
    if ext == ".xlsx":
        return generate_xlsx(safe_name, content, title=title, headers=headers, rows=rows, sheets=sheets)
    if ext == ".pptx":
        return generate_pptx(safe_name, content, title=title, slides=slides, theme=theme)
    if ext == ".pdf":
        return generate_pdf(safe_name, content, title=title)
    if ext == ".csv":
        return generate_csv(safe_name, content, headers=headers, rows=rows)
    if ext == ".html":
        return generate_html(safe_name, content, title=title)
    if ext == ".txt":
        return generate_text(safe_name, content)
    return generate_markdown(safe_name, content)
