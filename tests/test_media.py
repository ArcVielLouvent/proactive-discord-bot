from bot.cogs.agent import _collect_doc_image_urls
from bot.services.media import build_image_request_headers
from bot.services.web_search import WIKIMEDIA_USER_AGENT, _is_usable_image_url


def test_wikimedia_uses_descriptive_non_browser_user_agent() -> None:
    headers = build_image_request_headers("https://upload.wikimedia.org/wikipedia/commons/a/ab/Photo.jpg")
    assert headers["User-Agent"] == WIKIMEDIA_USER_AGENT
    assert "Chrome/" not in headers["User-Agent"]
    assert "avif" not in headers["Accept"]
    assert "Referer" not in headers


def test_regular_web_headers_avoid_avif_and_include_referer() -> None:
    headers = build_image_request_headers(
        "https://cdn.example.com/pics/hero.jpg",
        referer="https://example.com/article",
    )
    assert "Chrome/" in headers["User-Agent"]
    assert "avif" not in headers["Accept"]
    assert headers["Referer"] == "https://example.com/article"


def test_is_usable_image_url_filters_svg_and_login_walls() -> None:
    assert _is_usable_image_url("https://upload.wikimedia.org/wikipedia/commons/a/ab/Sun.jpg")
    assert not _is_usable_image_url("https://upload.wikimedia.org/wikipedia/commons/a/ab/Icon.svg")
    assert not _is_usable_image_url("https://lookaside.fbsbx.com/image/123.jpg")
    assert not _is_usable_image_url("ftp://example.com/image.png")


def test_collect_doc_image_urls_unescapes_html_entities() -> None:
    args = {
        "images": [{"url": "https://example.com/a.jpg?w=800&amp;h=600"}],
        "slides": [{"image_url": "https://example.com/b.png"}],
        "html_content": '<img src="https://example.com/c.jpg?fit=1&amp;q=80" />',
        "content": "![Alt](https://example.com/d.webp)",
    }
    urls = _collect_doc_image_urls(args)
    assert "https://example.com/a.jpg?w=800&h=600" in urls
    assert "https://example.com/b.png" in urls
    assert "https://example.com/c.jpg?fit=1&q=80" in urls
    assert "https://example.com/d.webp" in urls
