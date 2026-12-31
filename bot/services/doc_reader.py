from __future__ import annotations

import csv
import io
import json
import logging
import os
import statistics
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup
from docx import Document as DocxDocument
from openpyxl import load_workbook
from pptx import Presentation
from pypdf import PdfReader

from bot.services.media import normalize_image_bytes

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 12 * 1024 * 1024  # 12 MB per uploaded file
MAX_EXTRACTED_CHARS = 180_000
MAX_ZIP_FILES = 10
MAX_ZIP_UNCOMPRESSED_BYTES = 8 * 1024 * 1024

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}

TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".json",
    ".yaml",
    ".yml",
    ".xml",
    ".log",
    ".ini",
    ".cfg",
    ".toml",
    ".env",
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".java",
    ".kt",
    ".c",
    ".cpp",
    ".cc",
    ".h",
    ".hpp",
    ".cs",
    ".go",
    ".rs",
    ".php",
    ".rb",
    ".swift",
    ".sql",
    ".sh",
    ".bash",
    ".ps1",
    ".css",
    ".scss",
    ".less",
    ".vue",
    ".svelte",
    ".r",
    ".tex",
    ".bib",
}

SUPPORTED_DOCUMENT_EXTENSIONS = (
    {".pdf", ".docx", ".xlsx", ".xlsm", ".pptx", ".csv", ".tsv", ".html", ".htm", ".zip"}
    | TEXT_EXTENSIONS
)


@dataclass(frozen=True)
class DocumentSection:
    label: str
    text: str


@dataclass(frozen=True)
class DocumentChunk:
    section_label: str
    chunk_index: int
    content: str


@dataclass(frozen=True)
class ParsedDocument:
    filename: str
    file_type: str
    page_count: int
    char_count: int
    summary: str
    preview_text: str
    chunks: list[DocumentChunk] = field(default_factory=list)
    is_image: bool = False
    image_data_uri: str = ""
    warnings: list[str] = field(default_factory=list)


def is_image_attachment(filename: str, content_type: str = "") -> bool:
    ext = Path(filename or "").suffix.lower()
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ext in IMAGE_EXTENSIONS:
        return True
    return ct.startswith("image/") and ct != "image/svg+xml"


def _decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def chunk_sections(
    sections: list[DocumentSection],
    *,
    chunk_size: int = 1100,
    overlap: int = 150,
) -> list[DocumentChunk]:
    """Split document sections into overlapping chunks while preserving page/sheet/slide labels."""
    chunks: list[DocumentChunk] = []
    idx = 0

    for sec in sections:
        text = (sec.text or "").strip()
        if not text:
            continue
        if len(text) <= chunk_size:
            chunks.append(DocumentChunk(section_label=sec.label, chunk_index=idx, content=text))
            idx += 1
            continue

        start = 0
        text_len = len(text)
        while start < text_len:
            end = min(text_len, start + chunk_size)
            if end < text_len:
                # Prefer splitting at paragraph, newline, or sentence boundary
                for sep in ("\n\n", "\n", ". ", " "):
                    cut = text.rfind(sep, start + int(chunk_size * 0.55), end)
                    if cut > start:
                        end = cut + len(sep)
                        break

            piece = text[start:end].strip()
            if piece:
                chunks.append(DocumentChunk(section_label=sec.label, chunk_index=idx, content=piece))
                idx += 1
            if end >= text_len:
                break
            start = max(start + 1, end - overlap)

    return chunks


def _parse_pdf(raw: bytes) -> tuple[list[DocumentSection], int, list[str]]:
    reader = PdfReader(io.BytesIO(raw))
    warnings: list[str] = []
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:
            warnings.append("PDF terenkripsi dengan password sehingga sebagian/seluruh teks tidak dapat dibaca.")
            return [], len(reader.pages), warnings

    sections: list[DocumentSection] = []
    total_chars = 0
    for page_num, page in enumerate(reader.pages, start=1):
        try:
            txt = (page.extract_text() or "").strip()
        except Exception as exc:
            logger.debug("Gagal ekstrak halaman %d PDF: %s", page_num, exc)
            txt = ""
        if txt:
            remaining = MAX_EXTRACTED_CHARS - total_chars
            if remaining <= 0:
                warnings.append("Sebagian halaman akhir dipotong karena melebihi batas karakter.")
                break
            clipped = txt[:remaining]
            sections.append(DocumentSection(label=f"Halaman {page_num}", text=clipped))
            total_chars += len(clipped)

    if not sections:
        warnings.append(
            "PDF ini tidak memiliki teks yang bisa diekstrak (kemungkinan hasil scan gambar). "
            "Kirim screenshot halaman sebagai gambar jika ingin dibaca dengan Vision."
        )
    return sections, len(reader.pages), warnings


def _parse_docx(raw: bytes) -> tuple[list[DocumentSection], int, list[str]]:
    doc = DocxDocument(io.BytesIO(raw))
    lines: list[str] = []
    for para in doc.paragraphs:
        txt = para.text.strip()
        if not txt:
            continue
        style_name = (para.style.name or "").lower() if para.style else ""
        if "heading 1" in style_name:
            lines.append(f"# {txt}")
        elif "heading 2" in style_name:
            lines.append(f"## {txt}")
        elif "heading 3" in style_name:
            lines.append(f"### {txt}")
        else:
            lines.append(txt)

    sections: list[DocumentSection] = []
    if lines:
        sections.append(DocumentSection(label="Isi Dokumen", text="\n\n".join(lines)[:MAX_EXTRACTED_CHARS]))

    for t_idx, table in enumerate(doc.tables, start=1):
        rows_md: list[str] = []
        for r_idx, row in enumerate(table.rows):
            cells = [" ".join(c.text.split()) for c in row.cells]
            rows_md.append("| " + " | ".join(cells) + " |")
            if r_idx == 0:
                rows_md.append("| " + " | ".join("---" for _ in cells) + " |")
        if rows_md:
            sections.append(DocumentSection(label=f"Tabel {t_idx}", text="\n".join(rows_md)))

    return sections, max(1, len(sections)), []


def _summarize_numeric_columns(headers: list[str], rows: list[list[Any]]) -> list[str]:
    stats_lines: list[str] = []
    if not rows:
        return stats_lines
    col_count = max(len(headers), max((len(r) for r in rows), default=0))
    for c_idx in range(min(col_count, 20)):
        nums: list[float] = []
        for r in rows:
            if c_idx >= len(r):
                continue
            val = r[c_idx]
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                nums.append(float(val))
            elif isinstance(val, str):
                cleaned = val.replace(",", "").replace("Rp", "").replace("%", "").strip()
                try:
                    nums.append(float(cleaned))
                except ValueError:
                    pass
        if len(nums) >= 2:
            col_name = headers[c_idx] if c_idx < len(headers) and headers[c_idx] else f"Kolom {c_idx + 1}"
            stats_lines.append(
                f"- {col_name}: count={len(nums)}, sum={sum(nums):,.2f}, "
                f"avg={statistics.mean(nums):,.2f}, min={min(nums):,.2f}, max={max(nums):,.2f}"
            )
    return stats_lines


def _parse_xlsx(raw: bytes) -> tuple[list[DocumentSection], int, list[str]]:
    wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    sections: list[DocumentSection] = []
    warnings: list[str] = []
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            all_rows: list[list[Any]] = []
            for row in ws.iter_rows(values_only=True):
                if any(cell is not None and str(cell).strip() != "" for cell in row):
                    all_rows.append(list(row))
                if len(all_rows) >= 500:
                    warnings.append(f"Sheet '{sheet_name}' dibaca maksimal 500 baris teratas.")
                    break

            if not all_rows:
                continue

            headers = [str(c).strip() if c is not None else "" for c in all_rows[0]]
            data_rows = all_rows[1:]
            lines = [
                f"Sheet: {sheet_name} ({len(data_rows)} baris data, {len(headers)} kolom)",
                "Header: " + ", ".join(h or f"Col{i + 1}" for i, h in enumerate(headers)),
            ]
            num_stats = _summarize_numeric_columns(headers, data_rows)
            if num_stats:
                lines.append("Ringkasan Numerik:")
                lines.extend(num_stats)

            lines.append("Data:")
            for r in all_rows[:120]:
                formatted = " | ".join("" if c is None else str(c).strip() for c in r[:20])
                lines.append(f"| {formatted} |")

            sections.append(DocumentSection(label=f"Sheet: {sheet_name}", text="\n".join(lines)))
    finally:
        wb.close()

    return sections, max(1, len(sections)), warnings


def _parse_pptx(raw: bytes) -> tuple[list[DocumentSection], int, list[str]]:
    prs = Presentation(io.BytesIO(raw))
    sections: list[DocumentSection] = []
    for s_idx, slide in enumerate(prs.slides, start=1):
        parts: list[str] = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                txt = shape.text_frame.text.strip()
                if txt:
                    parts.append(txt)
            elif shape.has_table:
                for row in shape.table.rows:
                    cells = [" ".join(c.text.split()) for c in row.cells]
                    parts.append("| " + " | ".join(cells) + " |")
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                parts.append(f"[Catatan Pembicara]: {notes}")
        if parts:
            sections.append(DocumentSection(label=f"Slide {s_idx}", text="\n".join(parts)))
    return sections, len(prs.slides), []


def _parse_csv(raw: bytes, *, delimiter: str | None = None) -> tuple[list[DocumentSection], int, list[str]]:
    text = _decode_bytes(raw)
    warnings: list[str] = []
    if delimiter is None:
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
            delimiter = dialect.delimiter
        except csv.Error:
            delimiter = ","

    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    all_rows: list[list[str]] = []
    for row in reader:
        if any(cell.strip() for cell in row):
            all_rows.append(row)
        if len(all_rows) >= 600:
            warnings.append("CSV dibaca maksimal 600 baris pertama untuk efisiensi memori.")
            break

    if not all_rows:
        return [], 1, ["File CSV kosong."]

    headers = [c.strip() for c in all_rows[0]]
    data_rows = all_rows[1:]
    lines = [
        f"Total baris terbaca: {len(data_rows)} baris, {len(headers)} kolom",
        "Header: " + ", ".join(headers),
    ]
    num_stats = _summarize_numeric_columns(headers, data_rows)
    if num_stats:
        lines.append("Ringkasan Numerik:")
        lines.extend(num_stats)
    lines.append("Sampel & Isi Data:")
    for row in all_rows[:150]:
        lines.append("| " + " | ".join(c.strip() for c in row[:20]) + " |")

    return [DocumentSection(label="Tabel CSV", text="\n".join(lines))], 1, warnings


def _parse_html(raw: bytes) -> tuple[list[DocumentSection], int, list[str]]:
    soup = BeautifulSoup(_decode_bytes(raw), "html.parser")
    title = soup.title.string.strip() if soup.title and soup.title.string else ""
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    lines = [ln.strip() for ln in soup.get_text(separator="\n").splitlines() if ln.strip()]
    body = "\n".join(lines)[:MAX_EXTRACTED_CHARS]
    if title:
        body = f"# {title}\n\n{body}"
    return [DocumentSection(label="Konten HTML", text=body)], 1, []


def _parse_zip(raw: bytes) -> tuple[list[DocumentSection], int, list[str]]:
    sections: list[DocumentSection] = []
    warnings: list[str] = []
    total_uncompressed = 0
    processed = 0

    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        names = [info.filename for info in zf.infolist() if not info.is_dir()]
        sections.append(
            DocumentSection(
                label="Daftar Isi Arsip ZIP",
                text=f"Total file dalam ZIP: {len(names)}\n" + "\n".join(f"- {n}" for n in names[:50]),
            )
        )
        for info in zf.infolist():
            if info.is_dir() or processed >= MAX_ZIP_FILES:
                continue
            if info.file_size > 2 * 1024 * 1024 or (total_uncompressed + info.file_size) > MAX_ZIP_UNCOMPRESSED_BYTES:
                continue
            inner_ext = Path(info.filename).suffix.lower()
            if inner_ext == ".zip" or inner_ext not in SUPPORTED_DOCUMENT_EXTENSIONS:
                continue
            try:
                inner_bytes = zf.read(info)
                total_uncompressed += len(inner_bytes)
                parsed_inner = parse_document_bytes(os.path.basename(info.filename), inner_bytes)
                if parsed_inner.preview_text:
                    sections.append(
                        DocumentSection(
                            label=f"ZIP/{info.filename}",
                            text="\n\n".join(ch.content for ch in parsed_inner.chunks[:4])[:6000],
                        )
                    )
                    processed += 1
            except Exception as exc:
                warnings.append(f"Gagal membaca `{info.filename}` di dalam ZIP: {exc}")

    return sections, max(1, processed), warnings


def parse_document_bytes(
    filename: str,
    raw_bytes: bytes,
    *,
    content_type: str = "",
) -> ParsedDocument:
    """Parse almost any document or image into structured chunks (for RAG) or a Vision data URI."""
    safe_name = os.path.basename((filename or "dokumen.txt").strip()) or "dokumen.txt"
    ext = Path(safe_name).suffix.lower()

    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise ValueError(
            f"Ukuran file `{safe_name}` ({len(raw_bytes) / (1024 * 1024):.1f} MB) melebihi batas 12 MB."
        )

    # 1. Image attachment -> normalize for Gemini Multimodal Vision
    if is_image_attachment(safe_name, content_type):
        norm_bytes, norm_mime, width, height = normalize_image_bytes(raw_bytes, max_dim=1400)
        import base64

        b64 = base64.b64encode(norm_bytes).decode("ascii")
        data_uri = f"data:{norm_mime};base64,{b64}"
        summary = f"Gambar `{safe_name}` ({width}x{height}px, {norm_mime}) siap dianalisis dengan Vision."
        return ParsedDocument(
            filename=safe_name,
            file_type=ext.lstrip(".") or "image",
            page_count=1,
            char_count=0,
            summary=summary,
            preview_text=summary,
            chunks=[],
            is_image=True,
            image_data_uri=data_uri,
        )

    # 2. Structured & Binary Document Formats
    warnings: list[str] = []
    if ext == ".pdf":
        sections, page_count, warnings = _parse_pdf(raw_bytes)
        file_type = "pdf"
    elif ext == ".docx":
        sections, page_count, warnings = _parse_docx(raw_bytes)
        file_type = "docx"
    elif ext in {".xlsx", ".xlsm"}:
        sections, page_count, warnings = _parse_xlsx(raw_bytes)
        file_type = "xlsx"
    elif ext == ".pptx":
        sections, page_count, warnings = _parse_pptx(raw_bytes)
        file_type = "pptx"
    elif ext in {".csv", ".tsv"}:
        sections, page_count, warnings = _parse_csv(raw_bytes, delimiter="\t" if ext == ".tsv" else None)
        file_type = ext.lstrip(".")
    elif ext in {".html", ".htm"}:
        sections, page_count, warnings = _parse_html(raw_bytes)
        file_type = "html"
    elif ext == ".zip":
        sections, page_count, warnings = _parse_zip(raw_bytes)
        file_type = "zip"
    elif ext == ".json":
        raw_txt = _decode_bytes(raw_bytes)
        try:
            pretty = json.dumps(json.loads(raw_txt), indent=2, ensure_ascii=False)
        except Exception:
            pretty = raw_txt
        sections = [DocumentSection(label="JSON", text=pretty[:MAX_EXTRACTED_CHARS])]
        page_count = 1
        file_type = "json"
    else:
        # Generic text / code / markdown / unknown plain-text fallback
        # Reject clearly binary blobs (many null bytes)
        sample = raw_bytes[:2048]
        if b"\x00" in sample and ext not in TEXT_EXTENSIONS:
            raise ValueError(
                f"Format file `{safe_name}` ({ext or 'tanpa ekstensi'}) adalah file biner yang belum didukung. "
                "Format yang didukung: PDF, DOCX, XLSX, PPTX, CSV/TSV, HTML, ZIP, kode/teks, dan gambar (PNG/JPG/WEBP)."
            )
        decoded = _decode_bytes(raw_bytes)[:MAX_EXTRACTED_CHARS]
        sections = [DocumentSection(label=f"Teks ({ext.lstrip('.') or 'plain'})", text=decoded)]
        page_count = 1
        file_type = ext.lstrip(".") or "txt"

    chunks = chunk_sections(sections, chunk_size=1100, overlap=150)
    total_chars = sum(len(s.text) for s in sections)
    preview_parts: list[str] = []
    preview_budget = 6500
    for ch in chunks:
        entry = f"[{ch.section_label}]\n{ch.content}"
        if sum(len(p) for p in preview_parts) + len(entry) > preview_budget:
            break
        preview_parts.append(entry)

    preview_text = "\n\n".join(preview_parts)
    if len(chunks) > len(preview_parts):
        preview_text += (
            f"\n\n...({len(chunks) - len(preview_parts)} bagian lainnya tersimpan di RAG; "
            f"gunakan tool `search_documents` dengan `filename='{safe_name}'` untuk mencari bagian spesifik)"
        )

    summary = (
        f"Dokumen `{safe_name}` ({file_type.upper()}, {page_count} bagian/halaman, "
        f"{total_chars:,} karakter, {len(chunks)} potongan RAG)."
    )
    return ParsedDocument(
        filename=safe_name,
        file_type=file_type,
        page_count=page_count,
        char_count=total_chars,
        summary=summary,
        preview_text=preview_text,
        chunks=chunks,
        is_image=False,
        warnings=warnings,
    )
