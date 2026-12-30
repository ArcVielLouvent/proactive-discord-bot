from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

try:
    from ddgs import DDGS
except ImportError:
    from duckduckgo_search import DDGS

logger = logging.getLogger(__name__)

# Descriptive User-Agent compliant with Wikimedia/Openverse/MediaWiki policies on cloud IPs
WIKIMEDIA_USER_AGENT = "YumeDiscordBot/1.0 (https://github.com/ArcVielLouvent/proactive-discord-bot)"

# Known anime/game/pop-culture MediaWiki/Fandom domains for accurate character artwork lookup
_KNOWN_WIKI_ALIASES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("fgo", "fate grand order", "fate/grand order", "fategrandorder", "type-moon", "typemoon"), ("fategrandorder.fandom.com", "typemoon.fandom.com")),
    (("genshin", "genshin impact"), ("genshin-impact.fandom.com",)),
    (("hsr", "honkai star rail", "star rail"), ("honkai-star-rail.fandom.com",)),
    (("arknights", "endfield"), ("arknights.wiki.gg", "arknights.fandom.com")),
    (("wuwa", "wuthering waves"), ("wutheringwaves.fandom.com", "wutheringwaves.wiki.gg")),
    (("blue archive", "bluearchive"), ("bluearchive.wiki", "bluearchive.fandom.com")),
    (("zenless", "zzz", "zenless zone zero"), ("zenless-zone-zero.fandom.com",)),
    (("honkai impact", "hi3"), ("honkaiimpact3.fandom.com",)),
    (("granblue", "gbf"), ("gbf.wiki",)),
    (("frieren",), ("frieren.fandom.com",)),
    (("sao", "sword art online"), ("swordartonline.fandom.com",)),
    (("naruto",), ("naruto.fandom.com",)),
    (("one piece", "onepiece"), ("onepiece.fandom.com",)),
    (("bleach",), ("bleach.fandom.com",)),
    (("jujutsu", "jjk"), ("jujutsu-kaisen.fandom.com",)),
    (("demon slayer", "kimetsu"), ("kimetsu-no-yaiba.fandom.com",)),
    (("attack on titan", "shingeki"), ("attackontitan.fandom.com",)),
    (("hololive", "vtuber"), ("virtualyoutuber.fandom.com",)),
    (("minecraft",), ("minecraft.wiki",)),
    (("terraria",), ("terraria.wiki.gg",)),
    (("elden ring",), ("eldenring.wiki.fextralife.com",)),
)

_POP_CULTURE_HINTS = (
    "fgo",
    "fandom",
    "anime",
    "manga",
    "game",
    "character",
    "karakter",
    "servant",
    "waifu",
    "husbando",
    "genshin",
    "arknights",
    "honkai",
    "wuthering",
    "wuwa",
    "blue archive",
    "fate",
    "vtuber",
    "hololive",
    "wiki",
)

_EXPLICIT_WIKI_DOMAIN_RE = re.compile(r"\b([a-z0-9-]+\.(?:fandom\.com|wiki\.gg|wiki|miraheze\.org))\b", re.IGNORECASE)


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
_SKIP_IMAGE_EXTENSIONS = (".svg", ".pdf", ".djvu", ".tif", ".tiff", ".webm", ".ogv", ".ogg", ".ico")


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
    path = (urlparse(cleaned).path or "").lower()
    if any(path.endswith(ext) for ext in _SKIP_IMAGE_EXTENSIONS):
        return False
    # Skip tiny Fandom/MediaWiki UI icons or site logos
    if any(noise in path for noise in ("site-logo", "favicon", "site-favicon", "/avatars/", "placeholder")):
        return False
    return True


def detect_wiki_domains(query: str, explicit_wiki: str = "") -> tuple[list[str], str]:
    """Detect relevant Fandom/MediaWiki domains and strip wiki noise keywords from character query."""
    domains: list[str] = []
    seen: set[str] = set()

    def _add(dom: str) -> None:
        clean_dom = dom.strip().lower().removeprefix("https://").removeprefix("http://").split("/")[0]
        if clean_dom and clean_dom not in seen:
            seen.add(clean_dom)
            domains.append(clean_dom)

    if explicit_wiki:
        _add(explicit_wiki)

    for match in _EXPLICIT_WIKI_DOMAIN_RE.finditer(query or ""):
        _add(match.group(1))

    lower = f" {(query or '').lower()} "
    cleaned_query = query or ""
    for aliases, wiki_list in _KNOWN_WIKI_ALIASES:
        matched_alias = False
        for alias in aliases:
            if re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", lower):
                matched_alias = True
                cleaned_query = re.sub(rf"(?<!\w){re.escape(alias)}(?!\w)", " ", cleaned_query, flags=re.IGNORECASE)
        if matched_alias:
            for w in wiki_list:
                _add(w)

    cleaned_query = re.sub(
        r"\b(?:fandom|wiki|artwork|art|illust|ilustrasi|gambar|foto|character|karakter|dari|from)\b",
        " ",
        cleaned_query,
        flags=re.IGNORECASE,
    )
    cleaned_query = _EXPLICIT_WIKI_DOMAIN_RE.sub(" ", cleaned_query)
    cleaned_query = re.sub(r"\s+", " ", cleaned_query).strip()
    return domains, cleaned_query or (query or "").strip()


def _is_pop_culture_query(query: str) -> bool:
    lower = (query or "").lower()
    return any(hint in lower for hint in _POP_CULTURE_HINTS)


def _normalize_fandom_image_url(url: str) -> str:
    """Ensure Fandom/Wikia static image URLs resolve cleanly to high-res raster images."""
    cleaned = (url or "").strip()
    if "static.wikia.nocookie.net" in cleaned and "/revision/latest" in cleaned:
        # Keep up to /revision/latest (removes broken scale/crop suffixes while preserving full image)
        base = cleaned.split("/revision/latest", 1)[0]
        return f"{base}/revision/latest"
    return cleaned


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


class WebSearchService:
    """Multi-provider web search, Fandom/Wiki + cloud-reliable image search, & page reader."""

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

    async def search_images(
        self,
        query: str,
        max_results: int = 4,
        *,
        wiki_domain: str = "",
    ) -> list[ImageResult]:
        """Search public web images with Fandom/MediaWiki + web-page OG extraction + cloud-reliable fallbacks."""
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
                if (item.width and item.width < 180) or (item.height and item.height < 140):
                    continue
                seen_urls.add(item.image_url)
                collected.append(item)
                if len(collected) >= clamped:
                    return

        wiki_domains, stripped_subject = detect_wiki_domains(clean_query, explicit_wiki=wiki_domain)
        is_fandom_or_anime = bool(wiki_domains) or _is_pop_culture_query(clean_query)

        # 1. If a specific Fandom/Game/Anime wiki is matched, query its MediaWiki API FIRST!
        # This prevents historical Wikipedia paintings from hijacking FGO/Genshin/Arknights character lookups.
        if wiki_domains:
            for dom in wiki_domains:
                if len(collected) >= clamped:
                    break
                try:
                    batch = await self._search_images_mediawiki(dom, stripped_subject, max(clamped, 4))
                    before = len(collected)
                    _append_unique(batch)
                    if len(collected) > before:
                        logger.info(
                            "Image search '%s' (Wiki %s): +%d hasil",
                            stripped_subject[:40],
                            dom,
                            len(collected) - before,
                        )
                except Exception as exc:
                    logger.warning("Wiki image search %s gagal untuk '%s': %s", dom, stripped_subject[:40], exc)

        # 2. General providers — order depends on whether this is pop-culture/fandom or general/factual
        if is_fandom_or_anime:
            providers = (
                ("DuckDuckGo Images", self._search_images_duckduckgo),
                ("Web Page OG/Infobox", self._search_images_from_web_pages),
                ("Wikimedia Commons", self._search_images_wikimedia),
                ("Openverse", self._search_images_openverse),
                ("Wikipedia PageImages", self._search_images_wikipedia),
            )
        else:
            providers = (
                ("DuckDuckGo Images", self._search_images_duckduckgo),
                ("Wikimedia Commons", self._search_images_wikimedia),
                ("Openverse", self._search_images_openverse),
                ("Wikipedia PageImages", self._search_images_wikipedia),
                ("Web Page OG/Infobox", self._search_images_from_web_pages),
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

    async def _search_images_mediawiki(self, domain: str, query: str, max_results: int) -> list[ImageResult]:
        """Query a Fandom / Wiki.gg / MediaWiki API directly for character pageimages & file artwork."""
        safe_api = validate_public_url(f"https://{domain}/api.php", resolve_dns=True)
        headers = {
            "User-Agent": WIKIMEDIA_USER_AGENT,
            "Accept": "application/json",
        }
        results: list[ImageResult] = []
        seen: set[str] = set()

        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True, headers=headers) as client:
            # Pass A: Search character/article pages and grab pageimages (original/thumbnail)
            params_pages = {
                "action": "query",
                "format": "json",
                "generator": "search",
                "gsrsearch": query,
                "gsrlimit": str(min(10, max_results * 2)),
                "prop": "pageimages|info",
                "inprop": "url",
                "piprop": "original|thumbnail",
                "pithumbsize": "1000",
            }
            resp = await client.get(safe_api, params=params_pages)
            if resp.status_code == 200:
                pages = (resp.json().get("query") or {}).get("pages") or {}
                for page in sorted(pages.values(), key=lambda p: p.get("index", 999)):
                    orig = page.get("original") or {}
                    thumb = page.get("thumbnail") or {}
                    raw_img = str(orig.get("source") or thumb.get("source") or "").strip()
                    img_url = _normalize_fandom_image_url(raw_img)
                    if not img_url or img_url in seen or not _is_usable_image_url(img_url):
                        continue
                    seen.add(img_url)
                    results.append(
                        ImageResult(
                            title=f"{str(page.get('title') or query)} ({domain})"[:120],
                            image_url=img_url,
                            source_url=str(page.get("fullurl") or f"https://{domain}/wiki/{query.replace(' ', '_')}"),
                            width=int(orig.get("width") or thumb.get("width") or 0),
                            height=int(orig.get("height") or thumb.get("height") or 0),
                        )
                    )
                    if len(results) >= max_results:
                        return results

            # Pass B: Search File namespace (namespace 6) on the wiki for character stage/portrait art
            params_files = {
                "action": "query",
                "format": "json",
                "generator": "search",
                "gsrnamespace": "6",
                "gsrsearch": query,
                "gsrlimit": str(min(12, max_results * 3)),
                "prop": "imageinfo",
                "iiprop": "url|size|mime",
                "iiurlwidth": "1000",
            }
            resp_files = await client.get(safe_api, params=params_files)
            if resp_files.status_code == 200:
                file_pages = (resp_files.json().get("query") or {}).get("pages") or {}
                for page in sorted(file_pages.values(), key=lambda p: p.get("index", 999)):
                    infos = page.get("imageinfo") or []
                    if not infos:
                        continue
                    info = infos[0]
                    mime = str(info.get("mime") or "").lower()
                    if mime and not mime.startswith(("image/jpeg", "image/png", "image/webp")):
                        continue
                    raw_img = str(info.get("thumburl") or info.get("url") or "").strip()
                    img_url = _normalize_fandom_image_url(raw_img)
                    if not img_url or img_url in seen or not _is_usable_image_url(img_url):
                        continue
                    seen.add(img_url)
                    title = str(page.get("title") or query).removeprefix("File:")
                    results.append(
                        ImageResult(
                            title=f"{title} ({domain})"[:120],
                            image_url=img_url,
                            source_url=str(info.get("descriptionurl") or f"https://{domain}"),
                            width=int(info.get("thumbwidth") or info.get("width") or 0),
                            height=int(info.get("thumbheight") or info.get("height") or 0),
                        )
                    )
                    if len(results) >= max_results:
                        return results

        return results

    async def _search_images_from_web_pages(self, query: str, max_results: int) -> list[ImageResult]:
        """Use web search results and extract og:image / infobox artwork from matching public pages."""
        web_results = await self.search(query, max_results=4)
        if not web_results:
            return []

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
        }
        results: list[ImageResult] = []
        seen: set[str] = set()

        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True, headers=headers) as client:
            for res in web_results:
                if len(results) >= max_results:
                    break
                if not res.url:
                    continue
                try:
                    safe_url = validate_public_url(res.url, resolve_dns=True)
                    parsed = urlparse(safe_url)
                    host = (parsed.hostname or "").lower()
                    # If the search hit a Fandom/Wiki.gg page directly, try its MediaWiki API too
                    if host.endswith(("fandom.com", "wiki.gg")):
                        wiki_imgs = await self._search_images_mediawiki(host, query, max_results - len(results))
                        for wi in wiki_imgs:
                            if wi.image_url not in seen:
                                seen.add(wi.image_url)
                                results.append(wi)
                        if len(results) >= max_results:
                            break

                    page_resp = await client.get(safe_url)
                    if page_resp.status_code >= 400:
                        continue
                    soup = BeautifulSoup(page_resp.text[:250_000], "html.parser")
                    candidate_urls: list[str] = []

                    # 1. OpenGraph / Twitter image meta tags
                    for meta_key, meta_val in (("property", "og:image"), ("name", "twitter:image")):
                        tag = soup.find("meta", attrs={meta_key: meta_val})
                        if tag and tag.get("content"):
                            candidate_urls.append(urljoin(safe_url, str(tag["content"]).strip()))

                    # 2. Fandom / MediaWiki infobox hero images
                    for img_tag in soup.select(".pi-image-thumbnail, .infobox img, figure.pi-item img")[:4]:
                        src = img_tag.get("data-src") or img_tag.get("src")
                        if src:
                            candidate_urls.append(urljoin(safe_url, str(src).strip()))

                    for raw_u in candidate_urls:
                        img_url = _normalize_fandom_image_url(raw_u)
                        if img_url in seen or not _is_usable_image_url(img_url):
                            continue
                        seen.add(img_url)
                        results.append(
                            ImageResult(
                                title=res.title[:120],
                                image_url=img_url,
                                source_url=res.url,
                            )
                        )
                        if len(results) >= max_results:
                            break
                except Exception:
                    continue
        return results

    async def _search_images_duckduckgo(self, query: str, max_results: int) -> list[ImageResult]:
        def _run() -> list[ImageResult]:
            with DDGS() as ddgs:
                raw = list(ddgs.images(query, max_results=max_results * 2))
            results: list[ImageResult] = []
            for item in raw:
                img_url = _normalize_fandom_image_url(str(item.get("image") or "").strip())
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
