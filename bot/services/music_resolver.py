from __future__ import annotations

import re
from dataclasses import dataclass

_URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

SUPPORTED_MUSIC_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "music.youtube.com",
    "open.spotify.com",
    "spotify.com",
    "soundcloud.com",
    "music.apple.com",
    "deezer.com",
    "bandcamp.com",
)

NOISE_KEYWORDS = (
    "nightcore",
    "slowed",
    "reverb",
    "sped up",
    "8d audio",
    "8d",
    "karaoke",
    "instrumental",
    "cover",
    "live",
    "remix",
    "1 hour",
    "10 hours",
    "loop",
    "mashup",
    "reaction",
)

_NOISE_PATTERNS = tuple((kw, re.compile(rf"\b{re.escape(kw)}\b", re.IGNORECASE)) for kw in NOISE_KEYWORDS)

OFFICIAL_AUTHOR_HINTS = ("- topic", "vevo", "official")


@dataclass(frozen=True)
class MusicIntent:
    raw_url: str | None = None
    artist: str = ""
    track: str = ""
    ambiguous: bool = False
    fallback_query: str = ""


@dataclass(frozen=True)
class MusicCandidate:
    title: str
    author: str
    uri: str
    length_ms: int
    source: str = ""
    raw: object | None = None


def extract_url(text: str) -> str | None:
    match = _URL_REGEX.search(text or "")
    if not match:
        return None
    return match.group(0).rstrip(").,;!?")


def is_direct_music_url(text: str) -> bool:
    url = extract_url(text)
    if not url:
        return False
    lower = url.lower()
    return any(domain in lower for domain in SUPPORTED_MUSIC_DOMAINS)


def _normalize_tokens(text: str) -> set[str]:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", (text or "").lower())
    return {tok for tok in cleaned.split() if len(tok) > 1}


def build_search_queries(intent: MusicIntent) -> list[str]:
    """Build prioritized Lavalink search queries favoring official studio sources."""
    if intent.raw_url:
        return [intent.raw_url.strip()]

    core_parts = [part.strip() for part in (intent.artist, intent.track) if part and part.strip()]
    base = " ".join(core_parts) if core_parts else intent.fallback_query.strip()
    if not base:
        return []

    return [
        f"ytmsearch:{base}",
        f"spsearch:{base}",
        f"ytsearch:{base} official audio",
    ]


def score_candidate(
    candidate: MusicCandidate,
    intent: MusicIntent,
    original_query: str = "",
) -> float:
    """Score how accurately a Lavalink track matches the user's intended song."""
    title_lower = (candidate.title or "").lower()
    author_lower = (candidate.author or "").lower()
    combined_candidate_tokens = _normalize_tokens(f"{candidate.title} {candidate.author}")
    title_tokens = _normalize_tokens(candidate.title)
    requested_lower = f"{original_query} {intent.artist} {intent.track}".lower()

    # 1. Track title token match (weight 0.60)
    track_tokens = _normalize_tokens(intent.track or intent.fallback_query)
    if track_tokens:
        title_overlap = len(track_tokens & combined_candidate_tokens) / len(track_tokens)
        direct_title_overlap = len(track_tokens & title_tokens) / len(track_tokens)
        track_score = 0.7 * direct_title_overlap + 0.3 * title_overlap
    else:
        track_score = 0.5

    # 2. Artist token match (weight 0.30)
    artist_tokens = _normalize_tokens(intent.artist)
    if artist_tokens:
        artist_score = len(artist_tokens & combined_candidate_tokens) / len(artist_tokens)
    else:
        artist_score = 0.65

    # 3. Official/Topic channel signal (weight 0.10)
    official_bonus = 0.10 if any(hint in author_lower for hint in OFFICIAL_AUTHOR_HINTS) else 0.0
    if "official audio" in title_lower or "official music video" in title_lower:
        official_bonus = max(official_bonus, 0.08)

    score = (0.60 * track_score) + (0.30 * artist_score) + official_bonus

    # 4. Penalize unrequested variants using word boundaries (avoids penalizing 'Alive' or 'Discover')
    for _, pattern in _NOISE_PATTERNS:
        if pattern.search(title_lower) and not pattern.search(requested_lower):
            score -= 0.35
            break

    # 5. Penalize suspicious duration (<30s snippets or >15min compilations unless requested)
    allows_long = any(k in requested_lower for k in ("1 hour", "hour", "mix", "full album", "live", "concert", "ost"))
    if candidate.length_ms > 0:
        if candidate.length_ms < 30_000:
            score -= 0.30
        elif candidate.length_ms > 900_000 and not allows_long:
            score -= 0.25

    return max(0.0, min(1.0, round(score, 4)))


def rank_candidates(
    candidates: list[MusicCandidate],
    intent: MusicIntent,
    original_query: str = "",
) -> list[tuple[MusicCandidate, float]]:
    scored = [(cand, score_candidate(cand, intent, original_query)) for cand in candidates]
    scored.sort(key=lambda item: item[1], reverse=True)
    return scored


def should_disambiguate(
    ranked: list[tuple[MusicCandidate, float]],
    intent: MusicIntent,
    threshold: float = 0.62,
) -> bool:
    """Return True if the bot should show a Select Menu instead of auto-playing blindly."""
    if intent.raw_url:
        return False
    if intent.ambiguous:
        return True
    if not ranked:
        return False
    top_score = ranked[0][1]
    if top_score < threshold:
        return True
    if len(ranked) >= 2 and top_score < 0.85 and (top_score - ranked[1][1]) < 0.08:
        return True
    return False


def format_duration(length_ms: int) -> str:
    if length_ms <= 0:
        return "LIVE"
    total_seconds = length_ms // 1000
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"
