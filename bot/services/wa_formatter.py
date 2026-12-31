from __future__ import annotations

import re

_FENCED_CODE_RE = re.compile(r"```[a-zA-Z0-9_+-]*[ \t]*\r?\n?(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.+?)\s*#*\s*$")
_BULLET_RE = re.compile(r"^([ \t]*)[*+]\s+(.+)$")
_BLOCKQUOTE_RE = re.compile(r"^\s*>\s?(.*)$")
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_ANGLE_URL_RE = re.compile(r"<(https?://[^>\s]+)>")
_BARE_URL_RE = re.compile(r"https?://[^\s<>()]+")

_BOLD_ITALIC_STAR_RE = re.compile(r"\*\*\*(?!\s)(.+?)(?<!\s)\*\*\*")
_BOLD_STAR_RE = re.compile(r"\*\*(?!\s)(.+?)(?<!\s)\*\*")
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__(?!\s)([^_\n]+?)(?<!\s)__(?!\w)")
_STRIKE_RE = re.compile(r"~~(?!\s)(.+?)(?<!\s)~~")
_ITALIC_STAR_RE = re.compile(r"(?<!\w)\*(?!\s|\*)([^*\n]+?)(?<!\s|\*)\*(?!\w)")

_S_BI_O = "\x00WA_BI_O\x00"
_S_BI_C = "\x00WA_BI_C\x00"
_S_B_O = "\x00WA_B_O\x00"
_S_B_C = "\x00WA_B_C\x00"


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _strip_outer_emphasis(text: str) -> str:
    cleaned = text.strip()
    cleaned = re.sub(r"\*{1,3}(.+?)\*{1,3}", r"\1", cleaned)
    cleaned = re.sub(r"__(.+?)__", r"\1", cleaned)
    return cleaned.strip()


def _convert_markdown_tables(text: str) -> str:
    """Convert Markdown pipe tables into clean WhatsApp-friendly bullet rows."""
    lines = text.split("\n")
    out: list[str] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]
        if (
            "|" in line
            and idx + 1 < total
            and _MD_TABLE_SEP_RE.match(lines[idx + 1])
        ):
            headers = [_strip_outer_emphasis(h) for h in _split_table_row(line)]
            idx += 2  # Skip header + separator row
            data_rows: list[list[str]] = []
            while idx < total and "|" in lines[idx] and lines[idx].strip():
                if _MD_TABLE_SEP_RE.match(lines[idx]):
                    idx += 1
                    continue
                data_rows.append(_split_table_row(lines[idx]))
                idx += 1

            for row in data_rows:
                if not any(cell.strip() for cell in row):
                    continue
                first_cell = _strip_outer_emphasis(row[0]) if row else ""
                rest_cells = row[1:]
                if len(row) == 2:
                    val = rest_cells[0].strip() if rest_cells else ""
                    if first_cell and val:
                        out.append(f"- **{first_cell}**: {val}")
                    elif first_cell:
                        out.append(f"- **{first_cell}**")
                else:
                    details: list[str] = []
                    for col_i, cell in enumerate(rest_cells, start=1):
                        val = cell.strip()
                        if not val:
                            continue
                        col_name = headers[col_i] if col_i < len(headers) and headers[col_i] else ""
                        details.append(f"{col_name}: {val}" if col_name else val)
                    if first_cell and details:
                        out.append(f"- **{first_cell}** — {' | '.join(details)}")
                    elif first_cell:
                        out.append(f"- **{first_cell}**")
                    elif details:
                        out.append(f"- {' | '.join(details)}")
            continue

        out.append(line)
        idx += 1

    return "\n".join(out)


def format_markdown_for_whatsapp(text: str) -> str:
    """Convert standard Markdown output into clean, native WhatsApp formatting.

    Conversions performed safely (without mangling URLs or code blocks):
    - Fenced code blocks: strips language tag (```python -> ```) so WA renders clean monospace blocks
    - Tables (`| a | b |`): converts into readable bullet items
    - Headings (`#`, `##`, `###`): converts into bold `*Judul*`
    - Horizontal rules (`---`, `***`): removed cleanly
    - Links (`[label](url)` / `<url>`): converts into `label (url)` / `url`
    - Bold (`**text**`, `__text__`): converts into `*text*`
    - Bold+Italic (`***text***`): converts into `*_text_*`
    - Italic (`*text*`): converts into `_text_`
    - Strikethrough (`~~text~~`): converts into `~text~`
    - Asterisk/plus bullet lists (`* item`, `+ item`): normalized to `- item`
    """
    if not text or not text.strip():
        return ""

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")

    # 1. Protect fenced code blocks (and strip language identifier which WA displays literally)
    code_blocks: list[str] = []

    def _stash_code_block(match: re.Match[str]) -> str:
        inner = match.group(1).strip("\n")
        token = f"\x00WACB_{len(code_blocks)}\x00"
        code_blocks.append(f"```\n{inner}\n```")
        return token

    normalized = _FENCED_CODE_RE.sub(_stash_code_block, normalized)

    # 2. Protect inline code spans
    inline_codes: list[str] = []

    def _stash_inline_code(match: re.Match[str]) -> str:
        token = f"\x00WAIC_{len(inline_codes)}\x00"
        inline_codes.append(match.group(0))
        return token

    normalized = _INLINE_CODE_RE.sub(_stash_inline_code, normalized)

    # 3. Convert Markdown tables into WhatsApp-friendly bullet rows
    normalized = _convert_markdown_tables(normalized)

    # 4. Line-level structural transforms (headings, horizontal rules, bullets, blockquotes)
    processed_lines: list[str] = []
    for raw_line in normalized.split("\n"):
        if _HR_RE.match(raw_line):
            processed_lines.append("")
            continue

        h_match = _HEADING_RE.match(raw_line)
        if h_match:
            heading_txt = _strip_outer_emphasis(h_match.group(1))
            if heading_txt:
                processed_lines.append(f"**{heading_txt}**")
            continue

        b_match = _BULLET_RE.match(raw_line)
        if b_match:
            indent = "  " if len(b_match.group(1).replace("\t", "  ")) >= 2 else ""
            processed_lines.append(f"{indent}- {b_match.group(2)}")
            continue

        q_match = _BLOCKQUOTE_RE.match(raw_line)
        if q_match:
            q_body = q_match.group(1).strip()
            processed_lines.append(f"> {q_body}" if q_body else ">")
            continue

        processed_lines.append(raw_line)

    normalized = "\n".join(processed_lines)

    # 5. Convert Markdown images/links & Discord <url> wrappers
    def _repl_image(match: re.Match[str]) -> str:
        alt, url = match.group(1).strip(), match.group(2).strip()
        return f"{alt} ({url})" if alt else url

    def _repl_link(match: re.Match[str]) -> str:
        label, url = match.group(1).strip(), match.group(2).strip()
        if not label or label == url:
            return url
        return f"{label} ({url})"

    normalized = _MD_IMAGE_RE.sub(_repl_image, normalized)
    normalized = _MD_LINK_RE.sub(_repl_link, normalized)
    normalized = _ANGLE_URL_RE.sub(r"\1", normalized)

    # 6. Protect bare URLs so underscores/asterisks inside URLs aren't altered
    urls: list[str] = []

    def _stash_url(match: re.Match[str]) -> str:
        token = f"\x00WAURL_{len(urls)}\x00"
        urls.append(match.group(0))
        return token

    normalized = _BARE_URL_RE.sub(_stash_url, normalized)

    # 7. Convert inline Markdown emphasis -> WhatsApp native syntax via non-colliding sentinels
    normalized = _BOLD_ITALIC_STAR_RE.sub(
        lambda m: f"{_S_BI_O}{m.group(1).strip()}{_S_BI_C}",
        normalized,
    )
    normalized = _BOLD_STAR_RE.sub(
        lambda m: f"{_S_B_O}{m.group(1).strip()}{_S_B_C}",
        normalized,
    )
    normalized = _BOLD_UNDER_RE.sub(
        lambda m: f"{_S_B_O}{m.group(1).strip()}{_S_B_C}",
        normalized,
    )
    normalized = _STRIKE_RE.sub(lambda m: f"~{m.group(1).strip()}~", normalized)
    normalized = _ITALIC_STAR_RE.sub(lambda m: f"_{m.group(1).strip()}_", normalized)

    # Finalize bold / bold-italic markers
    normalized = normalized.replace(_S_BI_O, "*_").replace(_S_BI_C, "_*")
    normalized = normalized.replace(_S_B_O, "*").replace(_S_B_C, "*")

    # 8. Restore stashed URLs, inline code, and fenced code blocks
    for idx, url in enumerate(urls):
        normalized = normalized.replace(f"\x00WAURL_{idx}\x00", url)
    for idx, code in enumerate(inline_codes):
        normalized = normalized.replace(f"\x00WAIC_{idx}\x00", code)
    for idx, block in enumerate(code_blocks):
        normalized = normalized.replace(f"\x00WACB_{idx}\x00", block)

    # 9. Clean excessive whitespace
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return normalized.strip()
