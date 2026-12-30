import io
from pathlib import Path
from types import SimpleNamespace
from PIL import Image

from bot.cogs.moderation import ModerationCog
from bot.services.media import render_learning_card_png
from bot.services.skill_registry import SkillRegistry
from bot.services.web_search import _normalize_fandom_image_url, detect_wiki_domains


def test_detect_wiki_domains_fgo_and_explicit() -> None:
    domains, subject = detect_wiki_domains("Taigong Wang dari FGO")
    assert "fategrandorder.fandom.com" in domains
    assert subject.lower() == "taigong wang"

    domains2, subject2 = detect_wiki_domains("Taigong Wang", explicit_wiki="fategrandorder.fandom.com")
    assert domains2 == ["fategrandorder.fandom.com"]
    assert subject2 == "Taigong Wang"

    clean = _normalize_fandom_image_url(
        "https://static.wikia.nocookie.net/fategrandorder/images/a/ab/S332_Stage1.webp/revision/latest/scale-to-width-down/350?cb=123"
    )
    assert clean.endswith("/revision/latest")


def test_render_learning_card_script_and_study() -> None:
    png_script = render_learning_card_png(
        title="Kanji Dasar JLPT N5",
        level="Modul 1/5 • Alam",
        card_type="script",
        items=[
            {
                "character": "日",
                "reading": "On: ニチ, ジツ | Kun: ひ, か",
                "meaning": "Matahari / Hari",
                "strokes": "4",
                "radical": "日",
                "stroke_tips": "Kiri turun, atas-kanan siku, garis tengah, tutup bawah",
                "example": "日本 (にほん) = Jepang",
            },
            {
                "character": "水",
                "reading": "On: スイ | Kun: みず",
                "meaning": "Air",
                "strokes": "4",
                "radical": "水",
                "stroke_tips": "Tengah vertikal dulu, kiri, kanan atas, kanan bawah",
                "example": "水曜日 (すいようび) = Rabu",
            },
        ],
    )
    assert png_script.startswith(b"\x89PNG")
    with Image.open(io.BytesIO(png_script)) as img:
        assert img.width == 900
        assert img.height > 400

    png_study = render_learning_card_png(
        title="Pola Kalimat Dasar Bahasa Jepang",
        level="JLPT N5 • Tata Bahasa",
        card_type="study",
        summary_points=["Pola: [Topik] は [Keterangan] です", "Partikel は dibaca 'wa'"],
        example="わたしは がくせい です。(Saya adalah pelajar.)",
    )
    assert png_study.startswith(b"\x89PNG")


def test_structured_learning_skill_auto_detected() -> None:
    registry = SkillRegistry(sources=(), cache_dir=Path("data/skills"), local_dir=Path("skills"))
    loaded = registry.load_from_disk()
    assert loaded >= 1
    detected = registry.detect_relevant_skills("ajarin aku bahasa jepang dan cara menulis kanji")
    assert "structured-learning" in detected


def test_moderation_category_resolution_and_default_group() -> None:
    cog = ModerationCog(SimpleNamespace())  # type: ignore[arg-type]
    cat_text = SimpleNamespace(id=101, name="Text Channels")
    cat_voice = SimpleNamespace(id=102, name="Voice Channels")
    guild = SimpleNamespace(
        categories=[cat_text, cat_voice],
        get_channel=lambda cid: {101: cat_text, 102: cat_voice}.get(cid),
    )

    assert cog.resolve_category(guild, "text channel") is cat_text  # type: ignore[arg-type]
    assert cog.resolve_category(guild, "voice") is cat_voice  # type: ignore[arg-type]

    current_ch = SimpleNamespace(category=cat_text)
    assert cog._default_category_for_type(guild, "text", current_ch) is cat_text  # type: ignore[arg-type]
    assert cog._default_category_for_type(guild, "voice", current_ch) is cat_voice  # type: ignore[arg-type]
