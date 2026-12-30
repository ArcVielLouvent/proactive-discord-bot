from __future__ import annotations

import asyncio
import base64
import html as html_lib
import io
import logging
import math
import os
import textwrap
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from PIL import Image, ImageDraw, ImageFont

from bot.services.web_search import WIKIMEDIA_USER_AGENT, validate_public_url

logger = logging.getLogger(__name__)

_MAX_IMAGE_BYTES = 8 * 1024 * 1024  # 8 MB download cap (resized immediately after decode)
_MAX_IMAGE_DIM = 1400
_BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
# Do NOT advertise image/avif: Pillow builds on python:3.12-slim often lack libavif codecs
_IMAGE_ACCEPT = "image/jpeg,image/png,image/webp,image/gif;q=0.8,*/*;q=0.5"

_REGULAR_FONTS = (
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
)

_BOLD_FONTS = (
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
)

_CJK_FONTS = (
    "/usr/share/fonts/opentype/ipafont-gothic/ipag.ttf",
    "/usr/share/fonts/truetype/ipafont-gothic/ipag.ttf",
    "/usr/share/fonts/opentype/ipafont-gothic/ipagp.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "C:/Windows/Fonts/meiryo.ttc",
    "C:/Windows/Fonts/msgothic.ttc",
    "C:/Windows/Fonts/YuGothM.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
)


@dataclass(frozen=True)
class FetchedImage:
    url: str
    data: bytes
    mime_type: str
    width: int
    height: int

    @property
    def extension(self) -> str:
        return "png" if self.mime_type == "image/png" else "jpg"

    def to_data_uri(self) -> str:
        encoded = base64.b64encode(self.data).decode("ascii")
        return f"data:{self.mime_type};base64,{encoded}"


def _load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = _BOLD_FONTS if bold else _REGULAR_FONTS
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _load_cjk_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a Japanese/CJK-capable font (IPA Gothic / Noto CJK) for crisp Kanji & Kana cards."""
    for path in _CJK_FONTS:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return _load_font(size, bold=False)


def normalize_image_bytes(raw_bytes: bytes, max_dim: int = _MAX_IMAGE_DIM) -> tuple[bytes, str, int, int]:
    """Validate and normalize downloaded images (handles WEBP/CMYK/RGBA/GIF cleanly for Discord/PDF/DOCX/PPTX)."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.load()
        orig_format = (img.format or "").upper()
        has_alpha = img.mode in {"RGBA", "LA"} or (img.mode == "P" and "transparency" in img.info)

        if has_alpha:
            img = img.convert("RGBA")
        else:
            img = img.convert("RGB")

        if max(img.width, img.height) > max_dim:
            img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

        out = io.BytesIO()
        if has_alpha or orig_format == "PNG":
            img.save(out, format="PNG", optimize=True)
            return out.getvalue(), "image/png", img.width, img.height

        img.save(out, format="JPEG", quality=88, optimize=True)
        return out.getvalue(), "image/jpeg", img.width, img.height


def _is_wikimedia_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host.endswith(("wikimedia.org", "wikipedia.org"))


def _build_header_profiles(url: str) -> list[dict[str, str]]:
    parsed = urlparse(url)
    origin_referer = f"{parsed.scheme}://{parsed.netloc}/" if parsed.netloc else ""
    wiki_headers = {"User-Agent": WIKIMEDIA_USER_AGENT, "Accept": _IMAGE_ACCEPT}
    browser_headers = {"User-Agent": _BROWSER_UA, "Accept": _IMAGE_ACCEPT}
    if origin_referer:
        browser_headers["Referer"] = origin_referer
    plain_browser = {"User-Agent": _BROWSER_UA, "Accept": _IMAGE_ACCEPT}

    if _is_wikimedia_url(url):
        return [wiki_headers, plain_browser]
    return [browser_headers, plain_browser, wiki_headers]


async def _get_with_safe_redirects(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
    max_redirects: int = 4,
) -> httpx.Response:
    """Follow redirects manually while enforcing SSRF protection on every hop."""
    current = validate_public_url(url, resolve_dns=True)
    for _ in range(max_redirects + 1):
        resp = await client.get(current, headers=headers, follow_redirects=False)
        if resp.status_code in {301, 302, 303, 307, 308}:
            location = resp.headers.get("location")
            if not location:
                return resp
            next_url = urljoin(current, location)
            current = validate_public_url(next_url, resolve_dns=True)
            continue
        return resp
    raise ValueError("Terlalu banyak redirect saat mengunduh gambar.")


async def fetch_image(url: str, *, timeout: float = 12.0) -> FetchedImage | None:
    """Safely download and normalize a public web image (SSRF-protected, Wikimedia, Fandom & hotlink resilient)."""
    clean_url = html_lib.unescape((url or "").strip())
    if not clean_url:
        return None

    try:
        safe_url = validate_public_url(clean_url, resolve_dns=True)
    except ValueError as exc:
        logger.warning("URL gambar diblokir (%s): %s", clean_url[:100], exc)
        return None

    profiles = _build_header_profiles(safe_url)
    last_reason = ""

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            for idx, headers in enumerate(profiles):
                resp = await _get_with_safe_redirects(client, safe_url, headers=headers)
                if resp.status_code in {403, 406, 415, 429} and idx + 1 < len(profiles):
                    last_reason = f"HTTP {resp.status_code}"
                    continue
                if resp.status_code >= 400:
                    logger.warning("Gagal mengunduh gambar (HTTP %d): %s", resp.status_code, clean_url[:120])
                    return None

                content_type = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                if content_type and (
                    content_type.startswith(("text/", "application/")) or content_type == "image/svg+xml"
                ):
                    logger.warning(
                        "URL bukan gambar raster yang didukung (%s): %s", content_type, clean_url[:120]
                    )
                    return None

                if len(resp.content) > _MAX_IMAGE_BYTES:
                    logger.warning(
                        "Ukuran gambar terlalu besar (%d bytes): %s", len(resp.content), clean_url[:120]
                    )
                    return None

                data, mime_type, width, height = await asyncio.to_thread(normalize_image_bytes, resp.content)
                return FetchedImage(url=clean_url, data=data, mime_type=mime_type, width=width, height=height)
    except Exception as exc:
        logger.warning("Gagal memproses gambar %s (%s): %s", clean_url[:120], last_reason or "fetch", exc)
        return None

    logger.warning("Gagal mengunduh gambar setelah retry (%s): %s", last_reason, clean_url[:120])
    return None


async def fetch_images_map(urls: list[str], *, max_images: int = 10) -> dict[str, FetchedImage]:
    """Download multiple unique image URLs concurrently, keyed by unescaped URL."""
    unique_urls: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        cleaned = html_lib.unescape((raw or "").strip())
        if cleaned and cleaned not in seen and cleaned.startswith(("http://", "https://")):
            seen.add(cleaned)
            unique_urls.append(cleaned)
        if len(unique_urls) >= max_images:
            break

    if not unique_urls:
        return {}

    fetched = await asyncio.gather(*(fetch_image(u) for u in unique_urls))
    return {img.url: img for img in fetched if img is not None}


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    cleaned = hex_color.lstrip("#")
    if len(cleaned) != 6:
        return (37, 99, 235)
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


def _coerce_float(val: Any) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    text = str(val or "0").replace(",", "").replace("%", "").strip()
    try:
        return float(text)
    except ValueError:
        return 0.0


def _draw_dashed_line(
    draw: ImageDraw.ImageDraw,
    start: tuple[int, int],
    end: tuple[int, int],
    *,
    fill: tuple[int, int, int],
    width: int = 2,
    dash: int = 12,
    gap: int = 10,
) -> None:
    x0, y0 = start
    x1, y1 = end
    dx, dy = x1 - x0, y1 - y0
    dist = math.hypot(dx, dy)
    if dist <= 0:
        return
    ux, uy = dx / dist, dy / dist
    pos = 0.0
    while pos < dist:
        seg_end = min(pos + dash, dist)
        draw.line(
            [(int(x0 + ux * pos), int(y0 + uy * pos)), (int(x0 + ux * seg_end), int(y0 + uy * seg_end))],
            fill=fill,
            width=width,
        )
        pos += dash + gap


def render_learning_card_png(
    *,
    title: str,
    level: str = "",
    card_type: str = "script",
    items: list[dict[str, Any]] | None = None,
    summary_points: list[str] | None = None,
    example: str = "",
) -> bytes:
    """Render a crisp, high-DPI study/script flashcard (Kanji/Kana with 4-quadrant practice box or concept sheet)."""
    mode = (card_type or "script").strip().lower()
    clean_items = [it for it in (items or []) if isinstance(it, dict)][:4]

    # Colors (clean dark-ink Japanese-minimalist card palette)
    bg = (248, 250, 252)
    card_bg = (255, 255, 255)
    header_bg = (15, 23, 42)
    accent = (14, 165, 233)
    ink = (15, 23, 42)
    muted = (71, 85, 105)
    border = (203, 213, 225)
    grid_line = (226, 232, 240)
    pill_bg = (224, 242, 254)
    pill_fg = (3, 105, 161)

    if mode == "script" and clean_items:
        row_h = 380
        header_h = 150
        pad = 44
        w = 1500
        h = header_h + pad + len(clean_items) * (row_h + 28) + 32

        img = Image.new("RGB", (w, h), bg)
        draw = ImageDraw.Draw(img)

        # Top header banner
        draw.rectangle([0, 0, w, header_h], fill=header_bg)
        draw.rectangle([0, header_h - 8, w, header_h], fill=accent)

        title_font = _load_cjk_font(46)
        badge_font = _load_font(24, bold=True)
        glyph_font = _load_cjk_font(190)
        label_font = _load_font(22, bold=True)
        body_font = _load_cjk_font(27)
        small_font = _load_cjk_font(23)

        draw.text((52, 34), (title or "Kartu Belajar Aksara")[:56], fill=(255, 255, 255), font=title_font)
        badge_text = (level or "Panduan Penulisan & Bacaan").strip()[:48]
        draw.text((54, 96), badge_text, fill=(186, 230, 253), font=badge_font)

        y = header_h + pad
        for item in clean_items:
            char = str(item.get("character") or item.get("char") or "?").strip()[:4]
            reading = str(item.get("reading") or "").strip()
            meaning = str(item.get("meaning") or "").strip()
            strokes = str(item.get("strokes") or "").strip()
            radical = str(item.get("radical") or "").strip()
            stroke_tips = str(item.get("stroke_tips") or item.get("writing_tips") or "").strip()
            vocab = str(item.get("example") or item.get("vocab") or "").strip()

            # Card container
            draw.rounded_rectangle([pad, y, w - pad, y + row_h], radius=22, fill=card_bg, outline=border, width=3)

            # Left 4-quadrant Japanese writing practice box (genkouyoushi)
            box_size = 290
            bx0 = pad + 38
            by0 = y + (row_h - box_size) // 2
            bx1 = bx0 + box_size
            by1 = by0 + box_size
            draw.rounded_rectangle([bx0, by0, bx1, by1], radius=14, fill=(252, 253, 255), outline=(148, 163, 184), width=3)
            _draw_dashed_line(draw, ((bx0 + bx1) // 2, by0 + 6), ((bx0 + bx1) // 2, by1 - 6), fill=grid_line, width=3)
            _draw_dashed_line(draw, (bx0 + 6, (by0 + by1) // 2), (bx1 - 6, (by0 + by1) // 2), fill=grid_line, width=3)

            # Center the glyph inside the practice box
            use_glyph_font = glyph_font if len(char) <= 1 else _load_cjk_font(120 if len(char) == 2 else 84)
            bbox = draw.textbbox((0, 0), char, font=use_glyph_font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            gx = bx0 + (box_size - tw) // 2 - bbox[0]
            gy = by0 + (box_size - th) // 2 - bbox[1]
            draw.text((gx, gy), char, fill=ink, font=use_glyph_font)

            # Right details panel
            rx = bx1 + 44
            ry = y + 28
            meta_badges: list[str] = []
            if strokes:
                meta_badges.append(f"{strokes} guratan" if strokes.isdigit() else strokes)
            if radical:
                meta_badges.append(f"Radikal: {radical}")

            if meaning:
                draw.text((rx, ry), meaning[:48], fill=ink, font=_load_cjk_font(34))
                ry += 50

            if reading:
                draw.text((rx, ry), f"Bacaan: {reading[:65]}", fill=pill_fg, font=body_font)
                ry += 44

            if meta_badges:
                badge_line = "   |   ".join(meta_badges)[:75]
                draw.rounded_rectangle([rx, ry, min(w - pad - 30, rx + len(badge_line) * 14 + 34), ry + 40], radius=10, fill=pill_bg)
                draw.text((rx + 14, ry + 7), badge_line, fill=pill_fg, font=label_font)
                ry += 54

            if stroke_tips:
                wrapped_tips = textwrap.wrap(f"Cara tulis: {stroke_tips}", width=58)[:2]
                for ln in wrapped_tips:
                    draw.text((rx, ry), ln, fill=muted, font=small_font)
                    ry += 34

            if vocab:
                wrapped_vocab = textwrap.wrap(f"Contoh: {vocab}", width=58)[:2]
                for ln in wrapped_vocab:
                    draw.text((rx, ry), ln, fill=ink, font=small_font)
                    ry += 34

            y += row_h + 28

        final_w = 900
        final_h = int(h * (final_w / w))
        final = img.resize((final_w, final_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        final.save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    # General Concept / Study Cheat-Sheet Card
    points = [str(p).strip() for p in (summary_points or []) if str(p).strip()][:6]
    if not points and clean_items:
        for it in clean_items:
            parts = [str(it.get(k) or "").strip() for k in ("character", "reading", "meaning") if it.get(k)]
            if parts:
                points.append(" — ".join(parts))
    if not points:
        points = ["Ikuti langkah belajar bertahap dan praktikkan setiap contoh."]

    w = 1500
    header_h = 155
    body_lines: list[str] = []
    for p in points:
        body_lines.extend(textwrap.wrap(f"• {p}", width=66)[:2])
    ex_lines = textwrap.wrap(example.strip(), width=64)[:3] if example.strip() else []
    h = header_h + 70 + len(body_lines) * 44 + (len(ex_lines) * 40 + 70 if ex_lines else 0) + 50

    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, w, header_h], fill=header_bg)
    draw.rectangle([0, header_h - 8, w, header_h], fill=accent)

    draw.text((52, 34), (title or "Ringkasan Materi")[:56], fill=(255, 255, 255), font=_load_cjk_font(44))
    draw.text((54, 98), (level or "Panduan Belajar Terstruktur")[:56], fill=(186, 230, 253), font=_load_font(24, bold=True))

    y = header_h + 44
    body_font = _load_cjk_font(28)
    for ln in body_lines:
        draw.text((56, y), ln, fill=ink, font=body_font)
        y += 44

    if ex_lines:
        y += 18
        box_h = len(ex_lines) * 40 + 44
        draw.rounded_rectangle([48, y, w - 48, y + box_h], radius=16, fill=pill_bg, outline=accent, width=3)
        ey = y + 20
        for ln in ex_lines:
            draw.text((74, ey), ln, fill=ink, font=_load_cjk_font(26))
            ey += 40

    final_w = 900
    final_h = int(h * (final_w / w))
    final = img.resize((final_w, final_h), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    final.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_chart_png(
    chart_spec: dict[str, Any],
    *,
    palette: tuple[str, ...] = ("#2563EB", "#0EA5E9", "#10B981", "#F59E0B", "#EC4899", "#8B5CF6"),
) -> bytes:
    """Render a clean, high-DPI publication-style chart (bar, horizontal_bar, pie, line) using Pillow."""
    chart_type = str(chart_spec.get("type", "bar")).strip().lower()
    title = str(chart_spec.get("title", "Grafik Data")).strip()
    raw_labels = chart_spec.get("labels") or []
    raw_values = chart_spec.get("values") or []
    unit = str(chart_spec.get("unit", "")).strip()

    pairs = [
        (str(lbl)[:28], _coerce_float(val))
        for lbl, val in zip(raw_labels, raw_values)
    ]
    if not pairs:
        pairs = [("Data", 1.0)]

    w, h = 1600, 920
    img = Image.new("RGB", (w, h), (255, 255, 255))
    draw = ImageDraw.Draw(img)

    title_font = _load_font(44, bold=True)
    label_font = _load_font(26, bold=False)
    value_font = _load_font(26, bold=True)
    axis_font = _load_font(22, bold=False)

    ink = (15, 23, 42)
    muted = (100, 116, 139)
    grid = (226, 232, 240)
    colors = [_hex_to_rgb(c) for c in palette]

    draw.rounded_rectangle([18, 18, w - 18, h - 18], radius=24, outline=(226, 232, 240), width=3, fill=(255, 255, 255))
    draw.text((70, 52), title[:62], fill=ink, font=title_font)

    def _fmt_val(v: float) -> str:
        num = f"{int(v):,}" if float(v).is_integer() else f"{v:,.1f}"
        return f"{num} {unit}".strip() if unit else num

    if chart_type == "pie":
        total = sum(max(0.0, v) for _, v in pairs) or 1.0
        cx, cy, r = 470, 500, 290
        bbox = [cx - r, cy - r, cx + r, cy + r]
        start_angle = -90.0
        for idx, (_, val) in enumerate(pairs):
            sweep = (max(0.0, val) / total) * 360.0
            color = colors[idx % len(colors)]
            draw.pieslice(bbox, start=start_angle, end=start_angle + sweep, fill=color, outline=(255, 255, 255), width=4)
            start_angle += sweep
        inner_r = int(r * 0.52)
        draw.ellipse([cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r], fill=(255, 255, 255))

        lx, ly = 860, 220
        for idx, (lbl, val) in enumerate(pairs[:10]):
            pct = (max(0.0, val) / total) * 100.0
            color = colors[idx % len(colors)]
            draw.rounded_rectangle([lx, ly + 4, lx + 28, ly + 32], radius=6, fill=color)
            draw.text((lx + 46, ly), f"{lbl} — {_fmt_val(val)} ({pct:.1f}%)", fill=ink, font=label_font)
            ly += 58

    elif chart_type in {"horizontal_bar", "hbar"}:
        left, right, top, bottom = 360, 1420, 170, 820
        max_val = max((abs(v) for _, v in pairs), default=1.0) or 1.0
        count = len(pairs[:10])
        slot = (bottom - top) / max(1, count)
        bar_h = min(64, int(slot * 0.62))

        for step in range(5):
            gx = left + int((right - left) * (step / 4))
            draw.line([(gx, top), (gx, bottom)], fill=grid, width=2)
            tick = max_val * (step / 4)
            draw.text((gx - 20, bottom + 14), _fmt_val(tick), fill=muted, font=axis_font)

        for idx, (lbl, val) in enumerate(pairs[:10]):
            cy = int(top + idx * slot + slot / 2)
            y0, y1 = cy - bar_h // 2, cy + bar_h // 2
            bw = int((max(0.0, val) / max_val) * (right - left))
            color = colors[idx % len(colors)]
            draw.text((70, cy - 15), lbl[:24], fill=ink, font=label_font)
            if bw > 4:
                draw.rounded_rectangle([left, y0, left + bw, y1], radius=10, fill=color)
            draw.text((left + bw + 16, cy - 15), _fmt_val(val), fill=ink, font=value_font)

    elif chart_type == "line":
        left, right, top, bottom = 140, 1480, 180, 760
        max_val = max((v for _, v in pairs), default=1.0) or 1.0
        min_val = min(0.0, min((v for _, v in pairs), default=0.0))
        span = (max_val - min_val) or 1.0

        for step in range(5):
            gy = bottom - int((bottom - top) * (step / 4))
            draw.line([(left, gy), (right, gy)], fill=grid, width=2)
            tick = min_val + span * (step / 4)
            draw.text((48, gy - 14), _fmt_val(tick)[:10], fill=muted, font=axis_font)

        pts: list[tuple[int, int]] = []
        n = len(pairs)
        for idx, (lbl, val) in enumerate(pairs):
            px = left + int((right - left) * (idx / max(1, n - 1))) if n > 1 else (left + right) // 2
            py = bottom - int(((val - min_val) / span) * (bottom - top))
            pts.append((px, py))
            draw.text((px - 40, bottom + 22), lbl[:12], fill=muted, font=axis_font)

        line_color = colors[0]
        if len(pts) >= 2:
            draw.line(pts, fill=line_color, width=8, joint="curve")
        for (px, py), (_, val) in zip(pts, pairs):
            draw.ellipse([px - 11, py - 11, px + 11, py + 11], fill=line_color, outline=(255, 255, 255), width=4)
            draw.text((px - 28, py - 42), _fmt_val(val), fill=ink, font=value_font)

    else:
        left, right, top, bottom = 140, 1490, 180, 750
        max_val = max((max(0.0, v) for _, v in pairs), default=1.0) or 1.0

        for step in range(5):
            gy = bottom - int((bottom - top) * (step / 4))
            draw.line([(left, gy), (right, gy)], fill=grid, width=2)
            tick = max_val * (step / 4)
            draw.text((42, gy - 14), _fmt_val(tick)[:10], fill=muted, font=axis_font)

        count = len(pairs[:10])
        slot = (right - left) / max(1, count)
        bar_w = min(110, int(slot * 0.56))

        for idx, (lbl, val) in enumerate(pairs[:10]):
            cx = int(left + idx * slot + slot / 2)
            x0, x1 = cx - bar_w // 2, cx + bar_w // 2
            bh = int((max(0.0, val) / max_val) * (bottom - top))
            y0 = bottom - bh
            color = colors[idx % len(colors)]
            if bh > 4:
                draw.rounded_rectangle([x0, y0, x1, bottom], radius=12, fill=color)
            val_txt = _fmt_val(val)
            draw.text((cx - len(val_txt) * 7, max(top - 36, y0 - 38)), val_txt, fill=ink, font=value_font)
            short_lbl = lbl[:14]
            draw.text((cx - len(short_lbl) * 6, bottom + 22), short_lbl, fill=ink, font=axis_font)

    final = img.resize((800, 460), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    final.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def make_decorative_placeholder_banner(title: str, primary_hex: str, accent_hex: str) -> bytes:
    """Create a subtle geometric banner PNG if needed."""
    w, h = 1200, 260
    p_rgb = _hex_to_rgb(primary_hex)
    a_rgb = _hex_to_rgb(accent_hex)
    img = Image.new("RGB", (w, h), p_rgb)
    draw = ImageDraw.Draw(img)
    for x in range(w):
        ratio = x / max(1, w - 1)
        col = tuple(int(p_rgb[i] * (1 - ratio) + a_rgb[i] * ratio) for i in range(3))
        draw.line([(x, 0), (x, h)], fill=col)
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    for cx, cy, r, alpha in ((1020, 40, 180, 38), (1120, 210, 140, 28), (140, 240, 120, 24)):
        odraw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 255, 255, alpha))
    combined = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
    f = _load_font(42, bold=True)
    ImageDraw.Draw(combined).text((56, int(math.floor(h / 2)) - 26), title[:48], fill=(255, 255, 255), font=f)
    buf = io.BytesIO()
    combined.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
