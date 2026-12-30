from __future__ import annotations

import csv
import io
import os
import re
from dataclasses import dataclass
from pathlib import Path
from fpdf import FPDF

ALLOWED_EXTENSIONS = {".md", ".txt", ".csv", ".pdf"}

MIME_TYPES = {
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".pdf": "application/pdf",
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


def create_file(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    headers: list[str] | None = None,
    rows: list[list[str]] | None = None,
) -> GeneratedFile:
    """Create a validated in-memory file (.md, .txt, .csv, or .pdf)."""
    safe_name = sanitize_filename(filename)
    ext = Path(safe_name).suffix.lower()

    if ext == ".pdf":
        return generate_pdf(safe_name, content, title=title)
    if ext == ".csv":
        return generate_csv(safe_name, content, headers=headers, rows=rows)
    if ext == ".txt":
        return generate_text(safe_name, content)
    return generate_markdown(safe_name, content)
