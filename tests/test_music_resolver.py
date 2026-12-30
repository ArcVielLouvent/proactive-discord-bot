from bot.services.music_resolver import (
    MusicCandidate,
    MusicIntent,
    build_search_queries,
    extract_url,
    format_duration,
    is_direct_music_url,
    rank_candidates,
    should_disambiguate,
)


def test_direct_music_url_detection() -> None:
    assert is_direct_music_url("putar https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT")
    assert is_direct_music_url("https://youtu.be/dQw4w9WgXcQ")
    assert is_direct_music_url("https://soundcloud.com/artist/track")
    assert is_direct_music_url("https://music.apple.com/id/album/test/12345")
    assert not is_direct_music_url("https://example.com/article")
    assert extract_url("coba putar https://youtu.be/abc123.") == "https://youtu.be/abc123"


def test_build_search_queries_priority() -> None:
    intent = MusicIntent(artist="YOASOBI", track="Yuusha")
    queries = build_search_queries(intent)
    assert queries[0] == "ytmsearch:YOASOBI Yuusha"
    assert queries[1] == "spsearch:YOASOBI Yuusha"
    assert queries[2] == "ytsearch:YOASOBI Yuusha official audio"

    url_intent = MusicIntent(raw_url="https://open.spotify.com/track/123")
    assert build_search_queries(url_intent) == ["https://open.spotify.com/track/123"]


def test_official_track_beats_nightcore_and_remix() -> None:
    intent = MusicIntent(artist="YOASOBI", track="Yuusha")
    candidates = [
        MusicCandidate("YOASOBI - Yuusha (Nightcore Remix)", "RandomUploader", "u1", 180_000),
        MusicCandidate("Yuusha", "YOASOBI - Topic", "u2", 195_000),
        MusicCandidate("Yuusha Guitar Cover", "GuitarGuy", "u3", 190_000),
    ]
    ranked = rank_candidates(candidates, intent, original_query="putar lagu yuusha yoasobi")
    assert ranked[0][0].uri == "u2"
    assert ranked[0][1] > 0.85
    assert ranked[1][1] < ranked[0][1]
    assert not should_disambiguate(ranked, intent)


def test_word_boundary_does_not_penalize_alive_or_discover() -> None:
    intent = MusicIntent(artist="Pearl Jam", track="Alive")
    official = MusicCandidate("Alive", "Pearl Jam - Topic", "u1", 340_000)
    live_ver = MusicCandidate("Alive (Live 1992)", "Pearl Jam", "u2", 360_000)
    ranked = rank_candidates([live_ver, official], intent, original_query="play alive pearl jam")
    assert ranked[0][0].uri == "u1"
    assert ranked[0][1] >= 0.90
    assert ranked[1][1] < ranked[0][1]


def test_disambiguation_triggers_for_ambiguous_or_weak_match() -> None:
    ambiguous_intent = MusicIntent(fallback_query="lagu galau hujan", ambiguous=True)
    candidates = [
        MusicCandidate("Lagu Sedih 1", "Artis A", "u1", 210_000),
        MusicCandidate("Lagu Sedih 2", "Artis B", "u2", 220_000),
    ]
    ranked = rank_candidates(candidates, ambiguous_intent)
    assert should_disambiguate(ranked, ambiguous_intent)


def test_format_duration() -> None:
    assert format_duration(195_000) == "3:15"
    assert format_duration(3_661_000) == "1:01:01"
    assert format_duration(0) == "LIVE"
