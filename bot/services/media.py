from __future__ import annotations

import asyncio
import base64
import html as html_lib
import io
import logging
import math
import os
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from PIL import Image, ImageDraw, ImageFont

from bot.services.web_search import WIKIMEDIA_USER_AGENT, validate_public_url

logger = logging.getLogger(__name__)

_MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB download cap
_MAX_IMAGE_DIM = 1400
_MAX_REDIRECTS = 5

_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# Deliberately omit image/avif so CDNs serve JPEG/PNG/WEBP supported by Pillow in python:3.12-slim
_IMAGE_ACCEPT_HEADER = "image/jpeg,image/png,image/webp,*/*;q=0.5"

_BLOCKED_CONTENT_TYPES = ("text/html", "application/json", "application/xml", "image/svg+xml", "text/plain")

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


@dataclass(frozen=True)
class FetchedImage:
    url: str
    data: bytes
    mime_type: str
    width: int
    height: int

    def to_data_uri(self) -> str:
        encoded = base64.b64encode(self.data).decode("ascii")
        return f"data:{self.mime_type};base64,{encoded}"

    @property
    def extension(self) -> str:
        return ".png" if self.mime_type == "image/png" else ".jpg"


def _load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = _BOLD_FONTS if bold else _REGULAR_FONTS
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _is_wikimedia_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return "wikimedia.org" in host or "wikipedia.org" in host


def build_image_request_headers(url: str, *, referer: str = "", minimal: bool = False) -> dict[str, str]:
    """Choose compliant headers per host so Wikimedia never returns 403 for spoofed Chrome UAs."""
    if _is_wikimedia_host(url):
        return {
            "User-Agent": WIKIMEDIA_USER_AGENT,
            "Accept": _IMAGE_ACCEPT_HEADER,
        }

    if minimal:
        return {
            "User-Agent": WIKIMEDIA_USER_AGENT,
            "Accept": "image/*,*/*;q=0.5",
        }

    headers: dict[str, str] = {
        "User-Agent": _BROWSER_USER_AGENT,
        "Accept": _IMAGE_ACCEPT_HEADER,
    }
    clean_ref = (referer or "").strip()
    if clean_ref.startswith(("http://", "https://")):
        headers["Referer"] = clean_ref
    else:
        parsed = urlparse(url)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            headers["Referer"] = f"{parsed.scheme}://{parsed.netloc}/"
    return headers


def normalize_image_bytes(raw_bytes: bytes, max_dim: int = _MAX_IMAGE_DIM) -> tuple[bytes, str, int, int]:
    """Validate and normalize downloaded images (handles WEBP/CMYK/RGBA cleanly for PDF/DOCX/PPTX/Discord)."""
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


async def _get_with_safe_redirects(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
) -> httpx.Response:
    current = url
    for _ in range(_MAX_REDIRECTS + 1):
        safe_current = validate_public_url(current, resolve_dns=True)
        resp = await client.get(safe_current, headers=headers)
        if resp.is_redirect:
            location = resp.headers.get("location")
            if not location:
                resp.raise_for_status()
            current = urljoin(safe_current, location)
            continue
        return resp
    raise ValueError("Terlalu banyak redirect saat mengunduh gambar.")


async def _download_single_url(
    url: str,
    *,
    timeout: float,
    referer: str = "",
) -> FetchedImage | None:
    clean_url = html_lib.unescape((url or "").strip())
    if not clean_url:
        return None

    attempts = [build_image_request_headers(clean_url, referer=referer, minimal=False)]
    if not _is_wikimedia_host(clean_url):
        attempts.append(build_image_request_headers(clean_url, minimal=True))

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        for idx, headers in enumerate(attempts):
            try:
                resp = await _get_with_safe_redirects(client, clean_url, headers)
                if resp.status_code in {403, 406, 429} and idx + 1 < len(attempts):
                    logger.warning(
                        "Unduh gambar '%s' HTTP %s, mencoba ulang dengan header alternatif...",
                        clean_url[:100],
                        resp.status_code,
                    )
                    continue
                resp.raise_for_status()

                content_type = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                if any(content_type.startswith(bad) for bad in _BLOCKED_CONTENT_TYPES):
                    logger.warning(
                        "Respons URL gambar bukan raster valid (Content-Type=%s): %s",
                        content_type,
                        clean_url[:100],
                    )
                    return None

                content_len = resp.headers.get("content-length")
                if content_len and content_len.isdigit() and int(content_len) > _MAX_IMAGE_BYTES:
                    logger.warning("Ukuran gambar melebihi batas (%s bytes): %s", content_len, clean_url[:100])
                    return None

                if len(resp.content) > _MAX_IMAGE_BYTES:
                    logger.warning("Ukuran gambar melebihi batas (%d bytes): %s", len(resp.content), clean_url[:100])
                    return None

                data, mime_type, width, height = await asyncio.to_thread(normalize_image_bytes, resp.content)
                return FetchedImage(url=clean_url, data=data, mime_type=mime_type, width=width, height=height)
            except Exception as exc:
                logger.warning("Gagal mengunduh gambar '%s': %s", clean_url[:100], exc)
                if idx + 1 >= len(attempts):
                    return None
    return None


async def fetch_image(
    url: str,
    *,
    timeout: float = 10.0,
    referer: str = "",
    fallback_url: str = "",
) -> FetchedImage | None:
    """Safely download and normalize a public web image (SSRF-protected, host-aware headers, fallback URL)."""
    result = await _download_single_url(url, timeout=timeout, referer=referer)
    if result is not None:
        return result

    clean_fallback = html_lib.unescape((fallback_url or "").strip())
    if clean_fallback and clean_fallback != html_lib.unescape((url or "").strip()):
        logger.warning("Mencoba URL thumbnail fallback untuk gambar '%s'", url[:80])
        fb_result = await _download_single_url(clean_fallback, timeout=timeout)
        if fb_result is not None:
            return FetchedImage(
                url=html_lib.unescape((url or "").strip()),
                data=fb_result.data,
                mime_type=fb_result.mime_type,
                width=fb_result.width,
                height=fb_result.height,
            )
    return None


async def fetch_images_map(
    urls: list[str],
    *,
    max_images: int = 8,
    fallbacks: dict[str, str] | None = None,
    referers: dict[str, str] | None = None,
) -> dict[str, FetchedImage]:
    """Download multiple unique image URLs concurrently, preserving both raw & HTML-unescaped keys."""
    fb_map = fallbacks or {}
    ref_map = referers or {}

    unique_pairs: list[tuple[str, str]] = []
    seen_clean: set[str] = set()
    for raw in urls:
        raw_stripped = (raw or "").strip()
        cleaned = html_lib.unescape(raw_stripped)
        if cleaned and cleaned not in seen_clean and cleaned.startswith(("http://", "https://")):
            seen_clean.add(cleaned)
            unique_pairs.append((raw_stripped, cleaned))
        if len(unique_pairs) >= max_images:
            break

    if not unique_pairs:
        return {}

    coros = [
        fetch_image(
            cleaned,
            referer=ref_map.get(cleaned) or ref_map.get(raw_key) or "",
            fallback_url=fb_map.get(cleaned) or fb_map.get(raw_key) or "",
        )
        for raw_key, cleaned in unique_pairs
    ]
    fetched = await asyncio.gather(*coros)

    result_map: dict[str, FetchedImage] = {}
    for (raw_key, cleaned), img in zip(unique_pairs, fetched):
        if img is not None:
            result_map[cleaned] = img
            result_map[raw_key] = img
            result_map[html_lib.escape(cleaned, quote=True)] = img
    return result_map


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
