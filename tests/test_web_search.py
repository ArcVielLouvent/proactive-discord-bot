import pytest

from bot.services.web_search import (
    SearchResult,
    extract_text_from_html,
    format_search_results,
    validate_public_url,
)


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/file",
        "http://localhost:8000/admin",
        "http://127.0.0.1/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "http://192.168.1.1/router",
        "https://service.internal/api",
        "not-a-url",
    ],
)
def test_validate_public_url_blocks_ssrf(bad_url: str) -> None:
    with pytest.raises(ValueError):
        validate_public_url(bad_url, resolve_dns=False)


def test_validate_public_url_allows_public_https() -> None:
    assert validate_public_url("https://docs.python.org/3/", resolve_dns=False) == "https://docs.python.org/3/"


def test_extract_text_from_html_strips_noise() -> None:
    html = """
    <html>
      <head><style>body{color:red}</style><script>alert(1)</script></head>
      <body>
        <nav>Menu Navigasi</nav>
        <main><h1>Judul Artikel</h1><p>Isi utama yang berguna.</p></main>
        <footer>Hak cipta</footer>
      </body>
    </html>
    """
    text = extract_text_from_html(html)
    assert "Judul Artikel" in text
    assert "Isi utama yang berguna." in text
    assert "alert(1)" not in text
    assert "Menu Navigasi" not in text
    assert "Hak cipta" not in text


def test_format_search_results() -> None:
    assert "Tidak ada hasil" in format_search_results([])
    formatted = format_search_results([SearchResult("Docs", "https://example.com", "Ringkasan singkat")])
    assert "1. **Docs**" in formatted
    assert "https://example.com" in formatted
