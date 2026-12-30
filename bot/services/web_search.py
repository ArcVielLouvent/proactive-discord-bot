from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

try:
    from ddgs import DDGS
except ImportError:
    from duckduckgo_search import DDGS

logger = logging.getLogger(__name__)

# Descriptive User-Agent compliant with Wikimedia/Openverse policies on cloud IPs
WIKIMEDIA_USER_AGENT = "YumeDiscordBot/1.0 (https://github.com/ArcVielLouvent/proactive-discord-bot)"
_PAGE_BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str


@dataclass(frozen=True)
class ImageResult:
    title: str
    image_url: str
    source_url: str
    width: int = 0
    height: int = 0


_BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain", "metadata.google.internal"}
_BLOCKED_SUFFIXES = (".local", ".internal", ".localhost")
_SKIP_IMAGE_EXTENSIONS = (".svg", ".ico", ".pdf", ".djvu", ".tif", ".tiff", ".webm", ".ogv", ".ogg")
_MEDIAWIKI_HOST_SUFFIXES = (".fandom.com", ".wiki.gg", ".miraheze.org")
_SKIP_IMG_KEYWORDS = ("logo", "favicon", "site-logo", "icon_", "badge", "spacer", "pixel", "avatar", "placeholder")
_POP_CULTURE_HINTS = (
    "fgo",
    "fate",
    "fandom",
    "anime",
    "manga",
    "genshin",
    "arknights",
    "honkai",
    "wuthering",
    "blue archive",
    "azur lane",
    "granblue",
    "vtuber",
    "hololive",
    "pokemon",
    "game",
    "servant",
    "character",
    "karakter",
    "waifu",
    "husbando",
    "wiki",
)


def _is_disallowed_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _is_usable_image_url(url: str) -> bool:
    cleaned = (url or "").strip()
    if not cleaned.startswith(("http://", "https://")):
        return False
    parsed = urlparse(cleaned)
    path = (parsed.path or "").lower()
    if any(path.endswith(ext) for ext in _SKIP_IMAGE_EXTENSIONS):
        return False
    return True


def _clean_fandom_cdn_url(url: str) -> str:
    """Normalize Fandom/Wikia image URLs so they resolve cleanly to full raster images."""
    cleaned = (url or "").strip()
    if "static.wikia.nocookie.net" in cleaned:
        # Strip /scale-to-width-down/NNN suffixes so we get crisp full-size portrait instead of tiny thumbs
        cleaned = re.sub(r"/scale-to-width-down/\d+", "", cleaned)
        cleaned = re.sub(r"/window-crop/[^?]+", "", cleaned)
    return cleaned


def _looks_like_pop_culture_query(query: str) -> bool:
    lower = (query or "").lower()
    return any(hint in lower for hint in _POP_CULTURE_HINTS)


def validate_public_url(url: str, *, resolve_dns: bool = True) -> str:
    """Validate that a URL is public HTTP(S) to defend against SSRF attacks."""
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)

    if parsed.scheme not in {"http", "https"}:
        raise ValueError("URL harus menggunakan skema http:// atau https://.")

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ValueError("URL tidak memiliki hostname yang valid.")

    if hostname in _BLOCKED_HOSTNAMES or hostname.endswith(_BLOCKED_SUFFIXES):
        raise ValueError("Akses ke host lokal/internal diblokir demi keamanan.")

    try:
        if _is_disallowed_ip(hostname):
            raise ValueError("Akses ke alamat IP privat/loopback diblokir.")
        return cleaned
    except ValueError as exc:
        if "diblokir" in str(exc):
            raise

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
        except socket.gaierror as exc:
            raise ValueError(f"Hostname `{hostname}` tidak dapat di-resolve.") from exc

        for info in infos:
            ip_addr = info[4][0]
            if _is_disallowed_ip(ip_addr):
                raise ValueError("Hostname mengarah ke alamat IP internal yang diblokir.")

    return cleaned


def extract_images_from_html(html: str, page_url: str, *, fallback_title: str = "", limit: int = 4) -> list[ImageResult]:
    """Extract primary artwork/portraits (Fandom infobox, og:image, twitter:image, main <img>) from a webpage."""
    soup = BeautifulSoup(html, "html.parser")
    page_title = (soup.title.string.strip() if soup.title and soup.title.string else fallback_title or page_url)[:120]

    raw_candidates: list[tuple[str, str]] = []

    # 1. Fandom / MediaWiki portable infobox portraits (highest accuracy for anime/game characters)
    for img in soup.select("img.pi-image-thumbnail, .portable-infobox img, .infobox img"):
        src = (img.get("data-src") or img.get("src") or "").strip()
        if src and not src.startswith("data:"):
            raw_candidates.append((_clean_fandom_cdn_url(urljoin(page_url, src)), (img.get("alt") or page_title).strip()))

    # 2. OpenGraph / Twitter Card hero images
    for attr_name, attr_val in (("property", "og:image"), ("name", "twitter:image"), ("property", "og:image:secure_url")):
        tag = soup.find("meta", attrs={attr_name: attr_val})
        if tag and tag.get("content"):
            src = _clean_fandom_cdn_url(urljoin(page_url, str(tag["content"]).strip()))
            raw_candidates.append((src, page_title))

    # 3. Prominent content images
    for img in soup.select("article img, main img, .mw-parser-output img"):
        src = (img.get("data-src") or img.get("src") or "").strip()
        if not src or src.startswith("data:"):
            continue
        w_attr = str(img.get("width") or "").strip()
        if w_attr.isdigit() and int(w_attr) < 160:
            continue
        raw_candidates.append((_clean_fandom_cdn_url(urljoin(page_url, src)), (img.get("alt") or page_title).strip()))

    results: list[ImageResult] = []
    seen: set[str] = set()
    for img_url, title in raw_candidates:
        if img_url in seen or not _is_usable_image_url(img_url):
            continue
        lower_u = img_url.lower()
        if any(bad in lower_u for bad in _SKIP_IMG_KEYWORDS):
            continue
        seen.add(img_url)
        results.append(ImageResult(title=(title or page_title)[:120], image_url=img_url, source_url=page_url))
        if len(results) >= limit:
            break
    return results


class WebSearchService:
    """Multi-provider web search, contextual web/Fandom image search, & page reader."""

    def __init__(
        self,
        *,
        tavily_api_key: str = "",
        brave_api_key: str = "",
        timeout: float = 12.0,
    ) -> None:
        self.tavily_api_key = tavily_api_key.strip()
        self.brave_api_key = brave_api_key.strip()
        self.timeout = timeout

    async def search(self, query: str, max_results: int = 5) -> list[SearchResult]:
        clean_query = (query or "").strip()
        if not clean_query:
            return []

        clamped = max(1, min(8, max_results))

        if self.tavily_api_key:
            try:
                results = await self._search_tavily(clean_query, clamped)
                if results:
                    return results
            except Exception as exc:
                logger.warning("Tavily web search gagal: %s", exc)

        if self.brave_api_key:
            try:
                results = await self._search_brave(clean_query, clamped)
                if results:
                    return results
            except Exception as exc:
                logger.warning("Brave web search gagal: %s", exc)

        return await self._search_duckduckgo(clean_query, clamped)

    async def search_images(self, query: str, max_results: int = 4) -> list[ImageResult]:
        """Search web images: DuckDuckGo -> Contextual Web/Fandom Pages -> Wikimedia/Openverse/Wikipedia."""
        clean_query = (query or "").strip()
        if not clean_query:
            return []
        clamped = max(1, min(8, max_results))

        collected: list[ImageResult] = []
        seen_urls: set[str] = set()

        def _append_unique(items: list[ImageResult]) -> None:
            for item in items:
                if item.image_url in seen_urls or not _is_usable_image_url(item.image_url):
                    continue
                if (item.width and item.width < 200) or (item.height and item.height < 150):
                    continue
                seen_urls.add(item.image_url)
                collected.append(item)
                if len(collected) >= clamped:
                    return

        # For anime/game/fandom queries, prioritize web page & Fandom Wiki extraction BEFORE generic encyclopedias
        # so "Taigong Wang FGO" returns FGO artwork instead of historical paintings from Wikipedia!
        is_pop = _looks_like_pop_culture_query(clean_query)
        if is_pop:
            providers = (
                ("DuckDuckGo Images", self._search_images_duckduckgo),
                ("Web & Fandom Pages", self._search_images_from_web_pages),
                ("Openverse", self._search_images_openverse),
            )
        else:
            providers = (
                ("DuckDuckGo Images", self._search_images_duckduckgo),
                ("Web & Fandom Pages", self._search_images_from_web_pages),
                ("Wikimedia Commons", self._search_images_wikimedia),
                ("Openverse", self._search_images_openverse),
                ("Wikipedia PageImages", self._search_images_wikipedia),
            )

        for name, provider in providers:
            if len(collected) >= clamped:
                break
            try:
                remaining = clamped - len(collected)
                batch = await provider(clean_query, max(remaining, 4))
                before = len(collected)
                _append_unique(batch)
                if len(collected) > before:
                    logger.info("Image search '%s' (%s): +%d hasil", clean_query[:40], name, len(collected) - before)
            except Exception as exc:
                logger.warning("Image search provider %s gagal untuk '%s': %s", name, clean_query[:40], exc)

        if not collected:
            logger.warning("Tidak ada gambar yang ditemukan dari semua provider untuk '%s'", clean_query[:60])
        return collected[:clamped]

    async def _fetch_mediawiki_page_images(
        self,
        client: httpx.AsyncClient,
        page_url: str,
        fallback_title: str,
        limit: int = 3,
    ) -> list[ImageResult]:
        """Use MediaWiki API on Fandom / wiki.gg sites to pull official portrait artwork reliably."""
        parsed = urlparse(page_url)
        host = (parsed.hostname or "").lower()
        if not host.endswith(_MEDIAWIKI_HOST_SUFFIXES):
            return []

        if "/wiki/" not in parsed.path:
            return []
        raw_title = unquote(parsed.path.split("/wiki/", 1)[1]).strip("/")
        if not raw_title:
            return []

        api_url = f"{parsed.scheme}://{parsed.netloc}/api.php"
        params = {
            "action": "query",
            "format": "json",
            "titles": raw_title,
            "prop": "pageimages",
            "piprop": "original|thumbnail",
            "pithumbsize": "1024",
        }
        try:
            resp = await client.get(api_url, params=params, headers={"User-Agent": WIKIMEDIA_USER_AGENT})
            resp.raise_for_status()
            pages = (resp.json().get("query") or {}).get("pages") or {}
        except Exception:
            return []

        results: list[ImageResult] = []
        for page in pages.values():
            orig = page.get("original") or {}
            thumb = page.get("thumbnail") or {}
            img_url = _clean_fandom_cdn_url(str(orig.get("source") or thumb.get("source") or "").strip())
            if not _is_usable_image_url(img_url):
                continue
            results.append(
                ImageResult(
                    title=str(page.get("title") or fallback_title)[:120],
                    image_url=img_url,
                    source_url=page_url,
                    width=int(orig.get("width") or thumb.get("width") or 0),
                    height=int(orig.get("height") or thumb.get("height") or 0),
                )
            )
            if len(results) >= limit:
                break
        return results

    async def _search_images_from_web_pages(self, query: str, max_results: int) -> list[ImageResult]:
        """Find top relevant web/Fandom pages via web_search and extract their primary artwork/og:image."""
        web_results = await self.search(query, max_results=5)
        if not web_results:
            return []

        # Prioritize wiki / fandom / game databases first when present
        def _rank_url(res: SearchResult) -> int:
            u = (res.url or "").lower()
            if any(dom in u for dom in ("fandom.com", "wiki.gg", "gamepress.gg", "atlasacademy.io", "myanimelist.net")):
                return 0
            return 1

        ordered = sorted(web_results, key=_rank_url)[:4]
        found: list[ImageResult] = []
        seen: set[str] = set()

        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            for res in ordered:
                if len(found) >= max_results:
                    break
                try:
                    safe_url = validate_public_url(res.url, resolve_dns=True)
                except ValueError:
                    continue

                # Try fast MediaWiki API first for Fandom/wiki.gg pages
                mw_imgs = await self._fetch_mediawiki_page_images(client, safe_url, res.title, limit=2)
                for im in mw_imgs:
                    if im.image_url not in seen:
                        seen.add(im.image_url)
                        found.append(im)
                        if len(found) >= max_results:
                            return found

                # Scrape og:image & infobox images from HTML
                try:
                    resp = await client.get(
                        safe_url,
                        headers={
                            "User-Agent": _PAGE_BROWSER_UA,
                            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                        },
                    )
                    if resp.status_code >= 400:
                        continue
                    extracted = extract_images_from_html(
                        resp.text[:350_000],
                        safe_url,
                        fallback_title=res.title,
                        limit=3,
                    )
                    for im in extracted:
                        if im.image_url not in seen:
                            seen.add(im.image_url)
                            found.append(im)
                            if len(found) >= max_results:
                                return found
                except Exception:
                    continue

        return found[:max_results]

    async def _search_images_duckduckgo(self, query: str, max_results: int) -> list[ImageResult]:
        def _run() -> list[ImageResult]:
            with DDGS() as ddgs:
                raw = list(ddgs.images(query, max_results=max_results * 2))
            results: list[ImageResult] = []
            for item in raw:
                img_url = _clean_fandom_cdn_url(str(item.get("image") or "").strip())
                if not _is_usable_image_url(img_url):
                    continue
                results.append(
                    ImageResult(
                        title=str(item.get("title") or query)[:120],
                        image_url=img_url,
                        source_url=str(item.get("url") or ""),
                        width=int(item.get("width") or 0),
                        height=int(item.get("height") or 0),
                    )
                )
                if len(results) >= max_results * 2:
                    break
            return results

        return await asyncio.to_thread(_run)

    async def _search_images_wikimedia(self, query: str, max_results: int) -> list[ImageResult]:
        headers = {"User-Agent": WIKIMEDIA_USER_AGENT}
        search_terms = (f"{query} filetype:bitmap", query)

        async with httpx.AsyncClient(timeout=self.timeout, headers=headers) as client:
            for term in search_terms:
                params = {
                    "action": "query",
                    "format": "json",
                    "generator": "search",
                    "gsrnamespace": "6",  # File namespace
                    "gsrsearch": term,
                    "gsrlimit": str(min(20, max_results * 3)),
                    "prop": "imageinfo",
                    "iiprop": "url|size|mime",
                    "iiurlwidth": "1024",
                }
                resp = await client.get("https://commons.wikimedia.org/w/api.php", params=params)
                resp.raise_for_status()
                pages = (resp.json().get("query") or {}).get("pages") or {}

                results: list[ImageResult] = []
                for page in pages.values():
                    infos = page.get("imageinfo") or []
                    if not infos:
                        continue
                    info = infos[0]
                    mime = str(info.get("mime") or "").lower()
                    if not mime.startswith(("image/jpeg", "image/png", "image/webp")):
                        continue
                    img_url = str(info.get("thumburl") or info.get("url") or "").strip()
                    if not _is_usable_image_url(img_url):
                        continue
                    title = str(page.get("title") or query).removeprefix("File:")
                    results.append(
                        ImageResult(
                            title=title[:120],
                            image_url=img_url,
                            source_url=str(info.get("descriptionurl") or ""),
                            width=int(info.get("thumbwidth") or info.get("width") or 0),
                            height=int(info.get("thumbheight") or info.get("height") or 0),
                        )
                    )
                    if len(results) >= max_results * 2:
                        break
                if results:
                    return results
        return []

    async def _search_images_openverse(self, query: str, max_results: int) -> list[ImageResult]:
        headers = {"User-Agent": WIKIMEDIA_USER_AGENT, "Accept": "application/json"}
        params = {"q": query, "page_size": str(min(20, max_results * 2))}
        async with httpx.AsyncClient(timeout=self.timeout, headers=headers) as client:
            resp = await client.get("https://api.openverse.org/v1/images/", params=params)
            resp.raise_for_status()
            items = resp.json().get("results") or []

        results: list[ImageResult] = []
        for item in items:
            img_url = str(item.get("url") or "").strip()
            if not _is_usable_image_url(img_url):
                continue
            results.append(
                ImageResult(
                    title=str(item.get("title") or query)[:120],
                    image_url=img_url,
                    source_url=str(item.get("foreign_landing_url") or img_url),
                    width=int(item.get("width") or 0),
                    height=int(item.get("height") or 0),
                )
            )
            if len(results) >= max_results * 2:
                break
        return results

    async def _search_images_wikipedia(self, query: str, max_results: int) -> list[ImageResult]:
        headers = {"User-Agent": WIKIMEDIA_USER_AGENT}
        results: list[ImageResult] = []
        async with httpx.AsyncClient(timeout=self.timeout, headers=headers) as client:
            for lang in ("id", "en"):
                params = {
                    "action": "query",
                    "format": "json",
                    "generator": "search",
                    "gsrsearch": query,
                    "gsrlimit": str(min(12, max_results * 2)),
                    "prop": "pageimages|info",
                    "inprop": "url",
                    "piprop": "thumbnail|original",
                    "pithumbsize": "1024",
                }
                resp = await client.get(f"https://{lang}.wikipedia.org/w/api.php", params=params)
                resp.raise_for_status()
                pages = (resp.json().get("query") or {}).get("pages") or {}
                for page in pages.values():
                    thumb = page.get("thumbnail") or {}
                    orig = page.get("original") or {}
                    img_url = str(thumb.get("source") or orig.get("source") or "").strip()
                    if not _is_usable_image_url(img_url):
                        continue
                    results.append(
                        ImageResult(
                            title=str(page.get("title") or query)[:120],
                            image_url=img_url,
                            source_url=str(page.get("fullurl") or ""),
                            width=int(thumb.get("width") or orig.get("width") or 0),
                            height=int(thumb.get("height") or orig.get("height") or 0),
                        )
                    )
                    if len(results) >= max_results:
                        return results
                if results:
                    return results
        return results

    async def _search_tavily(self, query: str, max_results: int) -> list[SearchResult]:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": self.tavily_api_key,
                    "query": query,
                    "max_results": max_results,
                    "search_depth": "basic",
                },
            )
            resp.raise_for_status()
            payload = resp.json()
            return [
                SearchResult(
                    title=item.get("title", "Tanpa Judul"),
                    url=item.get("url", ""),
                    snippet=item.get("content", ""),
                )
                for item in payload.get("results", [])[:max_results]
            ]

    async def _search_brave(self, query: str, max_results: int) -> list[SearchResult]:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(
                "https://api.search.brave.com/res/v1/web/search",
                params={"q": query, "count": max_results},
                headers={
                    "Accept": "application/json",
                    "X-Subscription-Token": self.brave_api_key,
                },
            )
            resp.raise_for_status()
            payload = resp.json()
            items = payload.get("web", {}).get("results", [])
            return [
                SearchResult(
                    title=item.get("title", "Tanpa Judul"),
                    url=item.get("url", ""),
                    snippet=item.get("description", ""),
                )
                for item in items[:max_results]
            ]

    async def _search_duckduckgo(self, query: str, max_results: int) -> list[SearchResult]:
        def _run() -> list[SearchResult]:
            with DDGS() as ddgs:
                raw = list(ddgs.text(query, max_results=max_results))
            return [
                SearchResult(
                    title=item.get("title", "Tanpa Judul"),
                    url=item.get("href", "") or item.get("url", ""),
                    snippet=item.get("body", "") or item.get("snippet", ""),
                )
                for item in raw
            ]

        return await asyncio.to_thread(_run)

    async def read_webpage(self, url: str, max_chars: int = 6000) -> str:
        """Fetch clean readable text from a webpage via r.jina.ai with BeautifulSoup fallback."""
        safe_url = validate_public_url(url, resolve_dns=True)
        headers = {"User-Agent": WIKIMEDIA_USER_AGENT}

        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True, headers=headers) as client:
            try:
                jina_resp = await client.get(f"https://r.jina.ai/{safe_url}")
                if jina_resp.status_code == 200 and len(jina_resp.text.strip()) > 120:
                    return jina_resp.text.strip()[:max_chars]
            except Exception:
                pass

            resp = await client.get(safe_url)
            resp.raise_for_status()
            return extract_text_from_html(resp.text, max_chars=max_chars)


def extract_text_from_html(html: str, max_chars: int = 6000) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "header"]):
        tag.decompose()
    lines = [line.strip() for line in soup.get_text(separator="\n").splitlines() if line.strip()]
    return "\n".join(lines)[:max_chars]


def format_search_results(results: list[SearchResult]) -> str:
    if not results:
        return "Tidak ada hasil pencarian yang ditemukan."
    blocks = []
    for idx, res in enumerate(results, start=1):
        blocks.append(f"{idx}. **{res.title}**\n   URL: {res.url}\n   Ringkasan: {res.snippet}")
    return "\n\n".join(blocks)


def format_image_results(results: list[ImageResult]) -> str:
    if not results:
        return "Tidak ada gambar publik yang ditemukan untuk kata kunci tersebut."
    blocks = []
    for idx, res in enumerate(results, start=1):
        dim = f" ({res.width}x{res.height})" if res.width and res.height else ""
        blocks.append(f"{idx}. {res.title}{dim}\n   Image URL: {res.image_url}\n   Sumber: {res.source_url}")
    return "\n\n".join(blocks)
