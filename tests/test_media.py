import io
from PIL import Image

from bot.services.media import _build_header_profiles, render_study_card_png
from bot.services.web_search import (
    WIKIMEDIA_USER_AGENT,
    _clean_fandom_cdn_url,
    _is_usable_image_url,
    _looks_like_pop_culture_query,
    extract_images_from_html,
)


def test_header_profiles_handle_wikimedia_and_fandom() -> None:
    wiki = _build_header_profiles("https://upload.wikimedia.org/wikipedia/commons/a/ab/Photo.jpg")
    assert wiki[0]["User-Agent"] == WIKIMEDIA_USER_AGENT
    assert "avif" not in wiki[0]["Accept"]

    fandom = _build_header_profiles("https://static.wikia.nocookie.net/fategrandorder/images/a/ab/Taigong.png/revision/latest")
    assert fandom[0]["Referer"] == "https://fandom.com/"
    assert "avif" not in fandom[0]["Accept"]


def test_fandom_url_cleanup_and_html_extraction() -> None:
    raw_url = "https://static.wikia.nocookie.net/fategrandorder/images/1/12/S333_Stage1.webp/revision/latest/scale-to-width-down/350?cb=2025"
    assert "/scale-to-width-down/350" not in _clean_fandom_cdn_url(raw_url)
    assert _looks_like_pop_culture_query("Taigong Wang FGO")
    assert not _looks_like_pop_culture_query("Candi Borobudur")

    html = """
    <html><head>
      <title>Taigong Wang | Fate/Grand Order Wiki | Fandom</title>
      <meta property="og:image" content="https://static.wikia.nocookie.net/fategrandorder/images/1/12/S333_Stage1.webp/revision/latest/scale-to-width-down/350" />
    </head><body>
      <img class="pi-image-thumbnail" data-src="https://static.wikia.nocookie.net/fategrandorder/images/1/12/S333_Stage2.png/revision/latest" alt="Stage 2" />
    </body></html>
    """
    imgs = extract_images_from_html(html, "https://fategrandorder.fandom.com/wiki/Taigong_Wang")
    assert len(imgs) == 2
    assert "S333_Stage2.png" in imgs[0].image_url
    assert "scale-to-width-down" not in imgs[1].image_url
    assert _is_usable_image_url(imgs[0].image_url)


def test_render_study_card_png_character_and_concept() -> None:
    kanji_png = render_study_card_png(
        card_type="character",
        title="Kanji N5 — Matahari / Hari",
        character="日",
        meaning="Matahari, Hari, Jepang",
        readings=["Onyomi: ニチ (nichi)", "Kunyomi: ひ (hi)"],
        strokes="4 coretan: kiri turun, atas-kanan, tengah, penutup bawah.",
        examples=["日本 (Nihon) — Jepang", "今日 (Kyou) — Hari ini"],
        tip="Tutup garis bawah paling akhir.",
    )
    assert kanji_png.startswith(b"\x89PNG")
    with Image.open(io.BytesIO(kanji_png)) as im:
        assert im.size == (1280, 740)

    concept_png = render_study_card_png(
        card_type="concept",
        title="Partikel Dasar Bahasa Jepang",
        meaning="Fungsi partikel は (wa), が (ga), dan を (o).",
        points=["は menandai topik kalimat", "を menandai objek langsung"],
        tip="Partikel は dibaca 'wa', bukan 'ha'.",
    )
    assert concept_png.startswith(b"\x89PNG")
