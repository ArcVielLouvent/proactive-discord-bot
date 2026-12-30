from __future__ import annotations

import asyncio
import base64
import gc
import io
import logging
import mimetypes
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw, ImageFont

from bot.services.web_search import validate_public_url

try:
    from ddgs import DDGS
except ImportError:
    from duckduckgo_search import DDGS

logger = logging.getLogger(__name__)

MAX_IMAGE_DOWNLOAD_BYTES = 6 * 1024 * 1024
MAX_IMAGE_DIMENSION = 1400

THEME_PALETTES: dict[str, dict[str, Any]] = {
    "modern_navy": {
        "primary": "#0F172A",
        "accent": "#2563EB",
        "secondary": "#0EA5E9",
        "tint": "#EFF6FF",
        "surface": "#FFFFFF",
        "bg": "#F8FAFC",
        "ink": "#1E293B",
        "muted": "#64748B",
        "border": "#E2E8F0",
        "series": ["#2563EB", "#0EA5E9", "#10B981", "#F59E0B", "#8B5CF6", "#EC4899"],
    },
    "editorial_warm": {
        "primary": "#1C1917",
        "accent": "#C2410C",
        "secondary": "#D97706",
        "tint": "#FFF7ED",
        "surface": "#FFFFFF",
        "bg": "#FAF7F2",
        "ink": "#292524",
        "muted": "#78716C",
        "border": "#E7E5E4",
        "series": ["#C2410C", "#D97706", "#0D9488", "#4F46E5", "#BE123C", "#65A30D"],
    },
    "emerald_exec": {
        "primary": "#064E3B",
        "accent": "#059669",
        "secondary": "#0D9488",
        "tint": "#ECFDF5",
        "surface": "#FFFFFF",
        "bg": "#F8FAFC",
        "ink": "#1F2937",
        "muted": "#6B7280",
        "border": "#D1FAE5",
        "series": ["#059669", "#0D9488", "#2563EB", "#D97706", "#7C3AED", "#E11D48"],
    },
    "minimal_mono": {
        "primary": "#111827",
        "accent": "#334155",
        "secondary": "#64748B",
        "tint": "#F1F5F9",
        "surface": "#FFFFFF",
        "bg": "#FAFAFA",
        "ink": "#111827",
        "muted": "#6B7280",
        "border": "#E5E7EB",
        "series": ["#111827", "#475569", "#94A3B8", "#0F766E", "#B45309", "#6D28D9"],
    },
    "pastel_yume": {
        "primary": "#3B0764",
        "accent": "#9333EA",
        "secondary": "#EC4899",
        "tint": "#FAF5FF",
        "surface": "#FFFFFF",
        "bg": "#FDFCFE",
        "ink": "#1F2937",
        "muted": "#6B7280",
        "border": "#F3E8FF",
        "series": ["#9333EA", "#EC4899", "#3B82F6", "#14B8A6", "#F59E0B", "#6366F1"],
    },
    "dark_tech": {
        "primary": "#09090B",
        "accent": "#06B6D4",
        "secondary": "#6366F1",
        "tint": "#18181B",
        "surface": "#111827",
        "bg": "#09090B",
        "ink": "#F4F4F5",
        "muted": "#A1A1AA",
        "border": "#27272A",
        "series": ["#06B6D4", "#6366F1", "#10B981", "#F59E0B", "#F43F5E", "#A855F7"],
    },
}


def get_theme_palette(theme_name: str | None) -> dict[str, Any]:
    key = (theme_name or "modern_navy").strip().lower().replace("-", "_").replace(" ", "_")
    return THEME_PALETTES.get(key, THEME_PALETTES["modern_navy"])


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    cleaned = hex_color.lstrip("#")
    if len(cleaned) != 6:
        return (15, 23, 42)
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


def _safe_asset_name(name: str, default_ext: str = ".png") -> str:
    base = Path((name or "").strip()).name
    stem = re.sub(r"[^a-zA-Z0-9_.-]+", "_", Path(base).stem).strip("._-") or "visual"
    ext = Path(base).suffix.lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
        ext = default_ext
    return f"{stem[:60]}{ext}"


@dataclass(frozen=True)
class AssetRecord:
    asset_ref: str
    filename: str
    path: Path
    title: str
    width: int
    height: int
    source_url: str = ""


class AssetWorkspace:
    """Temporary per-turn workspace holding downloaded images, generated charts, and illustrations."""

    def __init__(self, root: Path | None = None) -> None:
        if root is not None:
            self.root = Path(root)
            self.root.mkdir(parents=True, exist_ok=True)
            self._owns_dir = False
        else:
            self.root = Path(tempfile.mkdtemp(prefix="yume_assets_"))
            self._owns_dir = True
        self.assets: dict[str, AssetRecord] = {}

    def save_image_bytes(
        self,
        raw_bytes: bytes,
        filename: str,
        *,
        title: str = "",
        source_url: str = "",
    ) -> AssetRecord:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.load()
            if max(img.size) > MAX_IMAGE_DIMENSION:
                img.thumbnail((MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION), Image.Resampling.LANCZOS)

            safe_name = _safe_asset_name(filename, default_ext=".png")
            # Avoid overwriting different images with the same name
            candidate = safe_name
            counter = 2
            while (self.root / candidate).exists():
                candidate = f"{Path(safe_name).stem}_{counter}{Path(safe_name).suffix}"
                counter += 1

            dest = self.root / candidate
            ext = dest.suffix.lower()
            if ext in {".jpg", ".jpeg"}:
                rgb = img.convert("RGB")
                rgb.save(dest, format="JPEG", quality=88, optimize=True)
                width, height = rgb.size
            else:
                rgba = img.convert("RGBA") if img.mode in {"RGBA", "LA", "P"} else img.convert("RGB")
                rgba.save(dest, format="PNG", optimize=True)
                width, height = rgba.size

        record = AssetRecord(
            asset_ref=f"asset://{candidate}",
            filename=candidate,
            path=dest,
            title=title or Path(candidate).stem,
            width=width,
            height=height,
            source_url=source_url,
        )
        self.assets[candidate] = record
        return record

    def resolve(self, ref: str | None) -> Path | None:
        raw = (ref or "").strip()
        if not raw:
            return None
        if raw.startswith("asset://"):
            rel = raw[len("asset://") :].strip().lstrip("/")
        else:
            rel = raw.lstrip("/")

        if not rel or ".." in Path(rel).parts:
            return None
        candidate = (self.root / Path(rel).name).resolve()
        try:
            candidate.relative_to(self.root.resolve())
        except ValueError:
            return None
        return candidate if candidate.is_file() else None

    def to_data_uri(self, ref: str) -> str | None:
        path = self.resolve(ref)
        if path is None:
            return None
        mime, _ = mimetypes.guess_type(path.name)
        mime = mime or "image/png"
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{b64}"

    def list_refs(self) -> list[str]:
        return [rec.asset_ref for rec in self.assets.values()]

    def cleanup(self) -> None:
        if self._owns_dir and self.root.exists():
            shutil.rmtree(self.root, ignore_errors=True)


async def _search_wikimedia_images(query: str, limit: int, timeout: float = 10.0) -> list[tuple[str, str]]:
    """Fetch high-res public image candidates from Wikimedia Commons (no API key required)."""
    params = {
        "action": "query",
        "format": "json",
        "generator": "search",
        "gsrsearch": query,
        "gsrnamespace": "6",  # File namespace
        "gsrlimit": str(max(limit * 3, 6)),
        "prop": "imageinfo",
        "iiprop": "url|mime",
        "iiurlwidth": "1200",
    }
    headers = {"User-Agent": "YumeDiscordBot/1.0 (https://github.com/ArcVielLouvent)"}
    async with httpx.AsyncClient(timeout=timeout, headers=headers, follow_redirects=True) as client:
        resp = await client.get("https://commons.wikimedia.org/w/api.php", params=params)
        resp.raise_for_status()
        payload = resp.json()

    pages = payload.get("query", {}).get("pages", {})
    found: list[tuple[str, str]] = []
    for page in pages.values():
        infos = page.get("imageinfo") or []
        if not infos:
            continue
        info = infos[0]
        mime = str(info.get("mime", "")).lower()
        if mime not in {"image/jpeg", "image/png", "image/webp"}:
            continue
        url = info.get("thumburl") or info.get("url")
        title = str(page.get("title", "")).removeprefix("File:")
        if url:
            found.append((url, title))
    return found[: limit * 2]


async def _search_ddg_images(query: str, limit: int) -> list[tuple[str, str]]:
    def _run() -> list[tuple[str, str]]:
        with DDGS() as ddgs:
            raw = list(ddgs.images(query, max_results=max(limit * 2, 6)))
        results: list[tuple[str, str]] = []
        for item in raw:
            url = item.get("image") or item.get("thumbnail")
            title = item.get("title") or query
            if url:
                results.append((str(url), str(title)))
        return results

    return await asyncio.to_thread(_run)


async def search_and_download_images(
    query: str,
    workspace: AssetWorkspace,
    *,
    count: int = 2,
    timeout: float = 12.0,
) -> list[AssetRecord]:
    """Search public web images and download verified copies into the turn's AssetWorkspace."""
    clean_query = (query or "").strip()
    if not clean_query:
        return []

    target_count = max(1, min(4, count))
    candidates: list[tuple[str, str]] = []

    try:
        candidates.extend(await _search_wikimedia_images(clean_query, target_count))
    except Exception as exc:
        logger.debug("Wikimedia image search gagal untuk '%s': %s", clean_query, exc)

    if len(candidates) < target_count:
        try:
            candidates.extend(await _search_ddg_images(clean_query, target_count))
        except Exception as exc:
            logger.debug("DuckDuckGo image search gagal untuk '%s': %s", clean_query, exc)

    saved: list[AssetRecord] = []
    headers = {"User-Agent": "Mozilla/5.0 (compatible; YumeDiscordBot/1.0)"}

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=headers) as client:
        for idx, (url, title) in enumerate(candidates, start=1):
            if len(saved) >= target_count:
                break
            try:
                safe_url = validate_public_url(url, resolve_dns=True)
                resp = await client.get(safe_url)
                resp.raise_for_status()
                if len(resp.content) > MAX_IMAGE_DOWNLOAD_BYTES or len(resp.content) < 1024:
                    continue
                slug = re.sub(r"[^a-zA-Z0-9]+", "_", clean_query.lower()).strip("_")[:24] or "photo"
                rec = workspace.save_image_bytes(
                    resp.content,
                    f"{slug}_{idx}.jpg",
                    title=title[:120],
                    source_url=safe_url,
                )
                saved.append(rec)
            except Exception as exc:
                logger.debug("Skip kandidat gambar %s: %s", url, exc)

    return saved


def create_chart_asset(
    workspace: AssetWorkspace,
    *,
    filename: str,
    chart_type: str,
    title: str,
    labels: list[str],
    datasets: list[dict[str, Any]],
    theme_name: str = "modern_navy",
    x_label: str = "",
    y_label: str = "",
) -> AssetRecord:
    """Render a crisp, themed Matplotlib chart PNG into the AssetWorkspace."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    palette = get_theme_palette(theme_name)
    is_dark = theme_name.strip().lower() == "dark_tech"
    bg_hex = palette["surface"]
    ink_hex = palette["ink"]
    muted_hex = palette["muted"]
    grid_hex = palette["border"]
    colors = palette["series"]

    kind = (chart_type or "bar").strip().lower()
    clean_labels = [str(lbl) for lbl in labels]
    clean_datasets = datasets or []

    fig, ax = plt.subplots(figsize=(8.2, 4.6), dpi=180)
    fig.patch.set_facecolor(bg_hex)
    ax.set_facecolor(bg_hex)

    try:
        if kind in {"pie", "donut"}:
            first_vals = [float(v) for v in (clean_datasets[0].get("values", []) if clean_datasets else [])]
            if not first_vals:
                first_vals = [1.0]
                clean_labels = ["Data"]
            wedgeprops = {"edgecolor": bg_hex, "linewidth": 2}
            if kind == "donut":
                wedgeprops["width"] = 0.45
            wedges, texts, autotexts = ax.pie(
                first_vals,
                labels=clean_labels[: len(first_vals)],
                autopct="%1.1f%%",
                startangle=90,
                colors=colors[: len(first_vals)],
                wedgeprops=wedgeprops,
                textprops={"color": ink_hex, "fontsize": 9.5},
            )
            for at in autotexts:
                at.set_color("#FFFFFF" if not is_dark else "#09090B")
                at.set_fontweight("bold")
                at.set_fontsize(8.5)
            ax.axis("equal")

        elif kind == "horizontal_bar":
            y_pos = list(range(len(clean_labels)))
            n_series = max(1, len(clean_datasets))
            bar_h = 0.72 / n_series
            for s_idx, ds in enumerate(clean_datasets):
                vals = [float(v) for v in ds.get("values", [])]
                offsets = [y + (s_idx - (n_series - 1) / 2) * bar_h for y in y_pos[: len(vals)]]
                bars = ax.barh(
                    offsets,
                    vals,
                    height=bar_h * 0.9,
                    label=str(ds.get("label", f"Seri {s_idx + 1}")),
                    color=colors[s_idx % len(colors)],
                    zorder=3,
                )
                for bar in bars:
                    w = bar.get_width()
                    ax.text(
                        w,
                        bar.get_y() + bar.get_height() / 2,
                        f" {w:g}",
                        va="center",
                        ha="left",
                        color=ink_hex,
                        fontsize=8.5,
                    )
            ax.set_yticks(y_pos)
            ax.set_yticklabels(clean_labels, color=ink_hex, fontsize=9.5)
            ax.invert_yaxis()
            ax.grid(axis="x", linestyle="--", alpha=0.55, color=grid_hex, zorder=0)

        elif kind == "line":
            x_pos = list(range(len(clean_labels)))
            for s_idx, ds in enumerate(clean_datasets):
                vals = [float(v) for v in ds.get("values", [])]
                color = colors[s_idx % len(colors)]
                ax.plot(
                    x_pos[: len(vals)],
                    vals,
                    marker="o",
                    linewidth=2.4,
                    markersize=6,
                    label=str(ds.get("label", f"Seri {s_idx + 1}")),
                    color=color,
                    zorder=3,
                )
                if len(clean_datasets) == 1:
                    ax.fill_between(x_pos[: len(vals)], vals, alpha=0.12, color=color, zorder=2)
            ax.set_xticks(x_pos)
            ax.set_xticklabels(clean_labels, color=ink_hex, fontsize=9, rotation=15 if len(clean_labels) > 6 else 0)
            ax.grid(axis="y", linestyle="--", alpha=0.55, color=grid_hex, zorder=0)

        else:  # Default vertical bar chart
            x_pos = list(range(len(clean_labels)))
            n_series = max(1, len(clean_datasets))
            bar_w = 0.72 / n_series
            for s_idx, ds in enumerate(clean_datasets):
                vals = [float(v) for v in ds.get("values", [])]
                offsets = [x + (s_idx - (n_series - 1) / 2) * bar_w for x in x_pos[: len(vals)]]
                bars = ax.bar(
                    offsets,
                    vals,
                    width=bar_w * 0.9,
                    label=str(ds.get("label", f"Seri {s_idx + 1}")),
                    color=colors[s_idx % len(colors)],
                    zorder=3,
                )
                for bar in bars:
                    h = bar.get_height()
                    ax.text(
                        bar.get_x() + bar.get_width() / 2,
                        h,
                        f"{h:g}",
                        va="bottom",
                        ha="center",
                        color=ink_hex,
                        fontsize=8.5,
                        fontweight="bold",
                    )
            ax.set_xticks(x_pos)
            ax.set_xticklabels(clean_labels, color=ink_hex, fontsize=9, rotation=15 if len(clean_labels) > 6 else 0)
            ax.grid(axis="y", linestyle="--", alpha=0.55, color=grid_hex, zorder=0)

        if kind not in {"pie", "donut"}:
            ax.spines["top"].set_visible(False)
            ax.spines["right"].set_visible(False)
            ax.spines["left"].set_color(grid_hex)
            ax.spines["bottom"].set_color(grid_hex)
            ax.tick_params(colors=muted_hex)
            if x_label:
                ax.set_xlabel(x_label, color=muted_hex, fontsize=9.5, labelpad=8)
            if y_label:
                ax.set_ylabel(y_label, color=muted_hex, fontsize=9.5, labelpad=8)
            if len(clean_datasets) > 1:
                leg = ax.legend(frameon=False, fontsize=9)
                for text in leg.get_texts():
                    text.set_color(ink_hex)

        ax.set_title(title, color=ink_hex, fontsize=13, fontweight="bold", pad=14, loc="left")
        fig.tight_layout()

        buf = io.BytesIO()
        fig.savefig(buf, format="png", facecolor=fig.get_facecolor(), dpi=180)
        return workspace.save_image_bytes(buf.getvalue(), filename or "chart.png", title=title)
    finally:
        plt.close(fig)
        gc.collect()


def create_banner_illustration(
    workspace: AssetWorkspace,
    *,
    filename: str,
    title: str,
    subtitle: str = "",
    theme_name: str = "modern_navy",
) -> AssetRecord:
    """Create a sleek geometric editorial cover banner via Pillow (zero external API required)."""
    palette = get_theme_palette(theme_name)
    w, h = 1280, 520
    c1 = _hex_to_rgb(palette["primary"])
    c2 = _hex_to_rgb(palette["accent"])
    c3 = _hex_to_rgb(palette["secondary"])

    img = Image.new("RGB", (w, h), c1)
    draw = ImageDraw.Draw(img, "RGBA")

    # Smooth horizontal gradient backdrop
    for x in range(w):
        t = x / max(1, w - 1)
        r = int(c1[0] * (1 - t) + c2[0] * t)
        g = int(c1[1] * (1 - t) + c2[1] * t)
        b = int(c1[2] * (1 - t) + c2[2] * t)
        draw.line([(x, 0), (x, h)], fill=(r, g, b))

    # Decorative translucent geometric circles & lines
    draw.ellipse((w - 420, -140, w + 120, 400), fill=(*c3, 68))
    draw.ellipse((w - 280, 180, w + 180, 640), fill=(255, 255, 255, 34))
    draw.ellipse((-120, h - 220, 260, h + 160), fill=(255, 255, 255, 24))
    draw.rectangle((72, 118, 152, 126), fill=(255, 255, 255, 220))

    font_path = None
    for cand in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ):
        if Path(cand).is_file():
            font_path = cand
            break

    title_font = ImageFont.truetype(font_path, 52) if font_path else ImageFont.load_default()
    sub_font = ImageFont.truetype(font_path, 24) if font_path else ImageFont.load_default()

    # Simple word wrap for title
    words = (title or "Dokumen").split()
    wrapped_lines: list[str] = []
    cur = ""
    for word in words:
        trial = f"{cur} {word}".strip()
        if len(trial) > 34 and cur:
            wrapped_lines.append(cur)
            cur = word
        else:
            cur = trial
    if cur:
        wrapped_lines.append(cur)

    y_cursor = 152
    for ln in wrapped_lines[:3]:
        draw.text((72, y_cursor), ln, fill=(255, 255, 255, 255), font=title_font)
        y_cursor += 64

    if subtitle:
        draw.text((72, y_cursor + 18), subtitle[:85], fill=(241, 245, 249, 220), font=sub_font)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return workspace.save_image_bytes(buf.getvalue(), filename or "cover_banner.png", title=title)
