from __future__ import annotations

import re

_FENCED_CODE_RE = re.compile(r"```[a-zA-Z0-9_+-]*[ \t]*\r?\n(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_BULLET_RE = re.compile(r"^(\s*)[*+-]\s+(.*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:\-|+]+\|?\s*$")
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_ANGLE_URL_RE = re.compile(r"<(https?://[^>\s]+)>")

_BOLD_ITALIC_STAR_RE = re.compile(r"\*\*\*(?!\s)(.+?)(?<!\s)\*\*\*")
_BOLD_ITALIC_UNDER_RE = re.compile(r"(?<!\w)___(?!\s)(.+?)(?<!\s)___(?!\w)")
_BOLD_STAR_RE = re.compile(r"\*\*(.+?)\*\*")
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__(?!\s)(.+?)(?<!\s)__(?!\w)")
_STRIKE_RE = re.compile(r"~~(?!\s)(.+?)(?<!\s)~~")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)")


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_table_separator(line: str) -> bool:
    stripped = line.strip()
    if "-" not in stripped or "|" not in stripped:
        return False
    return bool(_TABLE_SEP_RE.match(stripped))


def _strip_outer_emphasis(text: str) -> str:
    cleaned = text.strip()
    for wrapper in ("***", "**", "__", "*"):
        if cleaned.startswith(wrapper) and cleaned.endswith(wrapper) and len(cleaned) > len(wrapper) * 2:
            cleaned = cleaned[len(wrapper) : -len(wrapper)].strip()
    return cleaned


def _convert_markdown_tables(lines: list[str]) -> list[str]:
    """Convert Markdown pipe tables into mobile-friendly WhatsApp bullet lists."""
    output: list[str] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]
        if (
            "|" in line
            and idx + 1 < total
            and _is_table_separator(lines[idx + 1])
        ):
            headers = [_strip_outer_emphasis(h) for h in _split_table_row(line)]
            idx += 2
            data_rows: list[list[str]] = []
            while idx < total and "|" in lines[idx] and lines[idx].strip():
                if not _is_table_separator(lines[idx]):
                    data_rows.append(_split_table_row(lines[idx]))
                idx += 1

            for row in data_rows:
                padded = row + [""] * max(0, len(headers) - len(row))
                if len(headers) == 2:
                    key = _strip_outer_emphasis(padded[0])
                    val = padded[1].strip()
                    if key and val:
                        output.append(f"• **{key}**: {val}")
                    elif key:
                        output.append(f"• **{key}**")
                    elif val:
                        output.append(f"• {val}")
                else:
                    lead = _strip_outer_emphasis(padded[0]) if padded else ""
                    if lead:
                        output.append(f"• **{lead}**")
                    for h_idx in range(1, len(headers)):
                        val = padded[h_idx].strip() if h_idx < len(padded) else ""
                        if not val:
                            continue
                        hdr = headers[h_idx] or f"Kolom {h_idx + 1}"
                        output.append(f"  - {hdr}: {val}")
            if data_rows:
                output.append("")
            continue

        output.append(line)
        idx += 1

    return output


def markdown_to_whatsapp(text: str) -> str:
    """Convert standard Markdown output into clean, native WhatsApp formatting.

    Handles:
    - Fenced code blocks (strips language hint and protects inner code)
    - Inline code (protects inner symbols)
    - Markdown tables -> compact mobile-friendly bullet lists
    - Headings (#, ##, ###) -> *Bold Heading*
    - Horizontal rules (---) -> subtle divider
    - Links [text](url) & <url> -> clean clickable URLs
    - ***bold italic*** -> *_bold italic_*
    - **bold** / __bold__ -> *bold*
    - ~~strike~~ -> ~strike~
    - *italic* -> _italic_ (when message uses standard Markdown **bold**, while keeping native WA *bold* intact)
    - Bullet points (* / - / +) -> •
    """
    if not text or not text.strip():
        return ""

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")

    placeholders: dict[str, str] = {}

    def _stash(prefix: str, value: str) -> str:
        token = f"\x00{prefix}_{len(placeholders)}\x00"
        placeholders[token] = value
        return token

    # 1. Protect fenced code blocks (strip language identifier since WA renders it literally)
    def _stash_code_block(match: re.Match[str]) -> str:
        body = match.group(1).rstrip("\n")
        return _stash("CB", f"```\n{body}\n```")

    work = _FENCED_CODE_RE.sub(_stash_code_block, normalized)

    # 2. Protect inline code spans
    work = _INLINE_CODE_RE.sub(lambda m: _stash("IC", m.group(0)), work)

    # 3. Convert Markdown tables line-by-line before inline transforms
    lines = _convert_markdown_tables(work.split("\n"))

    # 4. Line-level transforms: headings, horizontal rules, bullet markers
    processed_lines: list[str] = []
    for line in lines:
        if "\x00CB_" in line and line.strip().startswith("\x00CB_"):
            processed_lines.append(line)
            continue

        h_match = _HEADING_RE.match(line)
        if h_match:
            heading_text = _strip_outer_emphasis(h_match.group(1))
            if heading_text:
                processed_lines.append(_stash("HD", f"*{heading_text}*"))
            continue

        if _HR_RE.match(line):
            processed_lines.append("──────────")
            continue

        b_match = _BULLET_RE.match(line)
        if b_match:
            indent, item_body = b_match.group(1), b_match.group(2)
            # Keep nested indentation compact for narrow phone screens
            wa_indent = "  " if len(indent) >= 2 else ""
            bullet = "-" if wa_indent else "•"
            processed_lines.append(f"{wa_indent}{bullet} {item_body}")
            continue

        processed_lines.append(line)

    work = "\n".join(processed_lines)

    # 5. Links & angle-bracket URLs
    def _repl_image(match: re.Match[str]) -> str:
        alt, url = match.group(1).strip(), match.group(2).strip()
        return f"{alt}: {url}" if alt else url

    def _repl_link(match: re.Match[str]) -> str:
        label, url = match.group(1).strip(), match.group(2).strip()
        if not label or label == url:
            return url
        return f"{label} ({url})"

    work = _MD_IMAGE_RE.sub(_repl_image, work)
    work = _MD_LINK_RE.sub(_repl_link, work)
    work = _ANGLE_URL_RE.sub(r"\1", work)

    # 6. Inline emphasis (detect whether standard Markdown bold ** / __ is present)
    uses_standard_md = bool(
        _BOLD_ITALIC_STAR_RE.search(work)
        or _BOLD_ITALIC_UNDER_RE.search(work)
        or _BOLD_STAR_RE.search(work)
        or _BOLD_UNDER_RE.search(work)
    )

    def _format_bold_italic(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        return _stash("BI", f"*_{inner}_*") if inner else ""

    def _format_bold(match: re.Match[str]) -> str:
        raw_inner = match.group(1)
        lead_sp = " " if raw_inner.startswith(" ") else ""
        trail_sp = " " if raw_inner.endswith(" ") else ""
        inner = raw_inner.strip()
        if not inner:
            return ""
        return f"{lead_sp}{_stash('BD', f'*{inner}*')}{trail_sp}"

    work = _BOLD_ITALIC_STAR_RE.sub(_format_bold_italic, work)
    work = _BOLD_ITALIC_UNDER_RE.sub(_format_bold_italic, work)
    work = _BOLD_STAR_RE.sub(_format_bold, work)
    work = _BOLD_UNDER_RE.sub(_format_bold, work)
    work = _STRIKE_RE.sub(r"~\1~", work)

    # Only convert remaining single *text* to _text_ when the source used standard Markdown bold
    # so native WhatsApp *bold* written directly by the LLM is never accidentally demoted to italic.
    if uses_standard_md:
        work = _ITALIC_STAR_RE.sub(r"_\1_", work)

    # 7. Restore stashed tokens in reverse insertion order (handles nested inline code inside headings/bold)
    for token in reversed(list(placeholders.keys())):
        work = work.replace(token, placeholders[token])

    # 8. Tidy up whitespace & collapse excessive blank lines
    cleaned_lines = [ln.rstrip() for ln in work.split("\n")]
    result = "\n".join(cleaned_lines)
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result.strip()
