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
    "/usr/share/fonts/opentype/ipafont-gothic/ipag.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
)

_BOLD_FONTS = (
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/opentype/ipafont-gothic/ipag.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
)

_CJK_FONTS = (
    "/usr/share/fonts/opentype/ipafont-gothic/ipag.ttf",
    "/usr/share/fonts/truetype/ipafont-gothic/ipag.ttf",
    "/usr/share/fonts/opentype/ipafont-gothic/ipagp.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "C:/Windows/Fonts/meiryo.ttc",
    "C:/Windows/Fonts/msgothic.ttc",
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


def _load_font(size: int, *, bold: bool = False, cjk: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (_CJK_FONTS + _REGULAR_FONTS) if cjk else (_BOLD_FONTS if bold else _REGULAR_FONTS)
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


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
    if "static.wikia.nocookie.net" in (parsed.hostname or "").lower():
        browser_headers["Referer"] = "https://fandom.com/"
    elif origin_referer:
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
    """Safely download and normalize a public web image (SSRF-protected, Wikimedia & Fandom resilient)."""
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


def render_study_card_png(
    *,
    card_type: str = "character",
    title: str = "Kartu Belajar",
    character: str = "",
    meaning: str = "",
    readings: list[str] | None = None,
    strokes: str = "",
    examples: list[str] | None = None,
    points: list[str] | None = None,
    tip: str = "",
    theme_primary: str = "#0F172A",
    theme_accent: str = "#38BDF8",
) -> bytes:
    """Render a crisp visual study/Kanji flashcard PNG (with stroke-practice grid for CJK characters)."""
    w, h = 1280, 740
    bg = (15, 23, 42)
    panel_bg = (30, 41, 59)
    border_c = (51, 65, 85)
    ink = (248, 250, 252)
    muted = (148, 163, 184)
    accent = _hex_to_rgb(theme_accent)

    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)

    # Outer frame & top accent bar
    draw.rounded_rectangle([18, 18, w - 18, h - 18], radius=24, fill=bg, outline=border_c, width=3)
    draw.rectangle([18, 18, w - 18, 30], fill=accent)

    title_font = _load_font(34, bold=True, cjk=True)
    sub_font = _load_font(26, bold=True, cjk=True)
    body_font = _load_font(22, bold=False, cjk=True)
    small_font = _load_font(19, bold=False, cjk=True)

    draw.text((48, 46), (title or "Kartu Belajar")[:58], fill=ink, font=title_font)

    if card_type == "character" and character.strip():
        char_txt = character.strip()[:4]

        # Left genkouyoushi writing-practice square
        bx0, by0, bx1, by1 = 48, 118, 468, 538
        draw.rounded_rectangle([bx0, by0, bx1, by1], radius=20, fill=(255, 255, 255), outline=accent, width=4)

        # Dashed center guide crosshairs (like Japanese kanji practice sheets)
        mx = (bx0 + bx1) // 2
        my = (by0 + by1) // 2
        guide_c = (203, 213, 225)
        for y in range(by0 + 14, by1 - 14, 18):
            draw.line([(mx, y), (mx, min(y + 9, by1 - 14))], fill=guide_c, width=2)
        for x in range(bx0 + 14, bx1 - 14, 18):
            draw.line([(x, my), (min(x + 9, bx1 - 14), my)], fill=guide_c, width=2)

        # Centered giant character
        char_size = 250 if len(char_txt) == 1 else (165 if len(char_txt) == 2 else 110)
        char_font = _load_font(char_size, bold=False, cjk=True)
        bbox = draw.textbbox((0, 0), char_txt, font=char_font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        cx = bx0 + (bx1 - bx0 - tw) // 2 - bbox[0]
        cy = by0 + (by1 - by0 - th) // 2 - bbox[1]
        draw.text((cx, cy), char_txt, fill=(15, 23, 42), font=char_font)

        # Meaning badge under the practice box
        if meaning.strip():
            draw.rounded_rectangle([48, 560, 468, 692], radius=16, fill=panel_bg, outline=border_c, width=2)
            draw.text((68, 574), "ARTI / MAKNA", fill=accent, font=small_font)
            y_m = 606
            for ln in textwrap.wrap(meaning.strip(), width=28)[:2]:
                draw.text((68, y_m), ln, fill=ink, font=sub_font)
                y_m += 34

        # Right panel: Readings, Stroke Order, Examples, Tip
        rx0, ry0, rx1, ry1 = 500, 118, w - 48, 692
        draw.rounded_rectangle([rx0, ry0, rx1, ry1], radius=20, fill=panel_bg, outline=border_c, width=2)

        cursor_y = ry0 + 24
        if readings:
            draw.text((rx0 + 28, cursor_y), "CARA BACA", fill=accent, font=small_font)
            cursor_y += 30
            for rd in readings[:3]:
                for ln in textwrap.wrap(str(rd).strip(), width=54)[:2]:
                    draw.text((rx0 + 28, cursor_y), f"• {ln}", fill=ink, font=body_font)
                    cursor_y += 30
            cursor_y += 10

        if strokes.strip():
            draw.text((rx0 + 28, cursor_y), "PANDUAN PENULISAN & CORETAN", fill=accent, font=small_font)
            cursor_y += 30
            for ln in textwrap.wrap(strokes.strip(), width=56)[:3]:
                draw.text((rx0 + 28, cursor_y), ln, fill=ink, font=body_font)
                cursor_y += 28
            cursor_y += 10

        if examples:
            draw.text((rx0 + 28, cursor_y), "CONTOH KATA / KALIMAT", fill=accent, font=small_font)
            cursor_y += 30
            for ex in examples[:4]:
                if cursor_y > ry1 - 95:
                    break
                for ln in textwrap.wrap(str(ex).strip(), width=54)[:2]:
                    draw.text((rx0 + 28, cursor_y), f"▸ {ln}", fill=ink, font=body_font)
                    cursor_y += 28
            cursor_y += 8

        if tip.strip() and cursor_y < ry1 - 45:
            draw.line([(rx0 + 28, cursor_y), (rx1 - 28, cursor_y)], fill=border_c, width=2)
            cursor_y += 12
            for ln in textwrap.wrap(f"Tip: {tip.strip()}", width=58)[:2]:
                draw.text((rx0 + 28, cursor_y), ln, fill=muted, font=small_font)
                cursor_y += 26
    else:
        # Concept / Summary Flashcard layout
        px0, py0, px1, py1 = 48, 118, w - 48, 692
        draw.rounded_rectangle([px0, py0, px1, py1], radius=20, fill=panel_bg, outline=border_c, width=2)
        cursor_y = py0 + 28

        if meaning.strip():
            draw.text((px0 + 32, cursor_y), "RINGKASAN KONSEP", fill=accent, font=small_font)
            cursor_y += 30
            for ln in textwrap.wrap(meaning.strip(), width=84)[:3]:
                draw.text((px0 + 32, cursor_y), ln, fill=ink, font=sub_font)
                cursor_y += 34
            cursor_y += 12

        items = list(points or []) + list(examples or [])
        if items:
            draw.text((px0 + 32, cursor_y), "POIN INTI & CONTOH", fill=accent, font=small_font)
            cursor_y += 32
            for item in items[:7]:
                if cursor_y > py1 - 80:
                    break
                for ln in textwrap.wrap(str(item).strip(), width=88)[:2]:
                    draw.text((px0 + 32, cursor_y), f"▸ {ln}", fill=ink, font=body_font)
                    cursor_y += 30
                cursor_y += 4

        if tip.strip() and cursor_y < py1 - 40:
            draw.line([(px0 + 32, cursor_y), (px1 - 32, cursor_y)], fill=border_c, width=2)
            cursor_y += 14
            for ln in textwrap.wrap(f"Tip Belajar: {tip.strip()}", width=90)[:2]:
                draw.text((px0 + 32, cursor_y), ln, fill=muted, font=small_font)
                cursor_y += 26

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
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
