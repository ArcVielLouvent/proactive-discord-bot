from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import discord
from discord import app_commands
from discord.ext import commands
import wavelink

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
from bot.ui.music_view import TrackDisambiguationView

if TYPE_CHECKING:
    from bot.main import ProactiveBot

logger = logging.getLogger(__name__)

ALONE_DISCONNECT_SECONDS = 15.0
IDLE_DISCONNECT_SECONDS = 180.0
CHECKPOINT_INTERVAL_SECONDS = 5.0
MAX_RESUME_AGE_SECONDS = 600.0  # Auto-resume only if bot was down < 10 minutes
NEAR_EOF_SKIP_MS = 10_000  # Skip directly to next track if <10s left on restart (avoids seek-near-EOF crash)
VOICE_CONNECT_TIMEOUT_SECONDS = 25.0
FALLBACK_TTL_SECONDS = 300.0
MAX_FALLBACK_HOPS = 3

_YT_MIX_ID_RE = re.compile(r"^RD(?:AMVM|CLAK5uy_|MM|EM)?([A-Za-z0-9_-]{11})$")
_NOISY_TITLE_TAG_RE = re.compile(
    r"\s*[\(\[【「]\s*(?:full(?:\s+ver\.?)?|official\s*(?:music\s*)?(?:video|mv|pv|audio|lyric(?:s)?)|"
    r"m/?v|p/?v|hd|hq|4k|lyrics?|color\s*coded(?:\s+lyrics?)?|sub\s*\w+|audio|short\s*ver\.?)\s*[\)\]】」]",
    re.IGNORECASE,
)
_AUTHOR_SUFFIX_RE = re.compile(
    r"(?:\s*-\s*topic|\s*vevo|\s+official(?:\s+channel)?|\s+channel|\s+music)\s*$",
    re.IGNORECASE,
)
_UNICODE_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]+")
_DERIVATIVE_WORDS = (
    "cover",
    "remix",
    "nightcore",
    "slowed",
    "sped up",
    "8d",
    "karaoke",
    "instrumental",
    "off vocal",
    "piano ver",
    "guitar ver",
    "music box",
    "オルゴール",
    "歌ってみた",
    "カラオケ",
    "弾いてみた",
)


def _clean_author(author: str) -> str:
    """Clean channel suffixes like '- Topic', 'VEVO', 'Official' so queries & scoring stay accurate."""
    raw = (author or "").strip()
    if not raw:
        return ""
    cleaned = _AUTHOR_SUFFIX_RE.sub("", raw).strip()
    # Split camel-case channel names like "BackNumber" -> "Back Number" only if no spaces
    if cleaned and " " not in cleaned and re.search(r"[a-z][A-Z]", cleaned):
        cleaned = re.sub(r"([a-z])([A-Z])", r"\1 \2", cleaned)
    return cleaned.strip() or raw


def clean_fallback_title(title: str) -> str:
    """Strip bracketed noise like '(full)' or '[Official MV]' while keeping core song title/Japanese text."""
    cleaned = _NOISY_TITLE_TAG_RE.sub("", (title or "").strip())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -|/")
    return cleaned or (title or "").strip()


def extract_artist_and_track_from_title(title: str, author: str = "") -> tuple[str, str]:
    """Extract (artist, track_title) cleanly without polluting queries with 'BackNumberVEVO'."""
    clean_t = clean_fallback_title(title)
    clean_a = _clean_author(author)

    # Common YouTube music title format: "Artist - Song Title"
    for sep in (" - ", " – ", " — ", " ― "):
        if sep in clean_t:
            left, right = clean_t.split(sep, 1)
            left_s, right_s = left.strip(), right.strip()
            if left_s and right_s:
                return left_s, right_s

    # Avoid duplicating author if already embedded in title (ignoring whitespace/case, e.g. "back number" vs "BackNumber")
    compact_t = re.sub(r"\s+", "", clean_t.lower())
    compact_a = re.sub(r"\s+", "", clean_a.lower())
    if compact_a and compact_a in compact_t:
        return "", clean_t
    return clean_a, clean_t


def _unicode_tokens(text: str) -> list[str]:
    return _UNICODE_TOKEN_RE.findall((text or "").lower())


def _cjk_char_set(text: str) -> set[str]:
    return {ch for ch in (text or "") if "\u3040" <= ch <= "\u9fff" or "\uac00" <= ch <= "\ud7af"}


def score_fallback_candidate(
    candidate: Any,
    *,
    artist: str,
    track: str,
    orig_title: str,
    orig_length_ms: int = 0,
    prefer_different_author: str = "",
) -> float:
    """Unicode & CJK-aware similarity scorer for fallback replacements (works for Japanese/Korean/English + fan mirrors)."""
    cand_title = str(getattr(candidate, "title", "") or "").strip()
    cand_author = str(getattr(candidate, "author", "") or "").strip()
    cand_len = int(getattr(candidate, "length", 0) or 0)
    cand_haystack = f"{cand_title} {cand_author}".lower()
    cand_compact = re.sub(r"\s+", "", cand_haystack)

    if not cand_title:
        return 0.0

    # 1. Core track title match (supports both Latin tokens and CJK exact/character overlap)
    track_lower = (track or "").strip().lower()
    track_compact = re.sub(r"\s+", "", track_lower)
    track_score = 0.0
    if track_compact and track_compact in cand_compact:
        track_score = 1.0
    else:
        t_tokens = _unicode_tokens(track_lower)
        c_tokens = set(_unicode_tokens(cand_haystack))
        tok_ratio = (sum(1 for t in t_tokens if t in c_tokens) / len(t_tokens)) if t_tokens else 0.0
        t_cjk = _cjk_char_set(track_lower)
        c_cjk = _cjk_char_set(cand_haystack)
        cjk_ratio = (len(t_cjk & c_cjk) / len(t_cjk)) if t_cjk else 0.0
        track_score = max(tok_ratio, cjk_ratio)

    # 2. Artist match (checked against BOTH candidate title AND candidate author so fan lyric uploads score high)
    artist_lower = (artist or "").strip().lower()
    artist_compact = re.sub(r"\s+", "", artist_lower)
    artist_score = 0.5
    if artist_compact:
        if artist_compact in cand_compact:
            artist_score = 1.0
        else:
            a_tokens = _unicode_tokens(artist_lower)
            c_tokens = set(_unicode_tokens(cand_haystack))
            artist_score = (sum(1 for t in a_tokens if t in c_tokens) / len(a_tokens)) if a_tokens else 0.0

    score = 0.62 * track_score + 0.23 * artist_score

    # 3. Duration proximity (rewards full-length match, penalizes 30s previews or 1-hour loops)
    if orig_length_ms >= 60_000 and cand_len > 0:
        diff_ms = abs(cand_len - orig_length_ms)
        if diff_ms <= 20_000:
            score += 0.15
        elif diff_ms <= 50_000:
            score += 0.08
        elif cand_len <= 45_000 or cand_len > orig_length_ms * 2.5:
            score -= 0.35

    # 4. Penalize unwanted derivative versions (cover/nightcore/karaoke) unless requested in original title
    orig_lower = (orig_title or "").lower()
    for word in _DERIVATIVE_WORDS:
        if word in cand_haystack and word not in orig_lower:
            score -= 0.18
            break

    # 5. Penalize picking the exact same geo-blocked channel again
    if prefer_different_author and cand_author.lower() == prefer_different_author.lower():
        score -= 0.45

    return max(0.0, min(1.0, round(score, 4)))


def extract_exception_details(exc_info: Any) -> tuple[str, str]:
    """Extract (short_display_reason, combined_text_for_classification) preserving Lavalink cause details."""
    if isinstance(exc_info, dict):
        msg = str(exc_info.get("message") or "").strip()
        cause = str(exc_info.get("cause") or "").strip()
    else:
        msg = str(getattr(exc_info, "message", "") or "").strip()
        cause = str(getattr(exc_info, "cause", "") or "").strip()

    combined = "\n".join(part for part in (msg, cause) if part) or str(exc_info or "").strip()
    # Prefer informative cause over Lavalink's generic "Something broke when playing the track."
    generic_msg = msg.lower() in {"", "something broke when playing the track.", "something broke when playing the track"}
    display_src = cause if (generic_msg and cause) else (msg or cause or combined)
    short_display = display_src.splitlines()[0][:200] if display_src else "Sumber audio gagal dimuat"
    return short_display, combined


def classify_track_exception(err_text: str) -> str:
    """Classify Lavalink TrackException root cause so fallback & user hints are accurate."""
    lower = (err_text or "").lower()
    if any(
        k in lower
        for k in (
            "not made this video available in your country",
            "available in your country",
            "geo-restricted",
            "country restriction",
            "blocked it in your country",
        )
    ):
        return "geo_blocked"
    if any(k in lower for k in ("must find sig function", "scriptextractionexception", "cipher")):
        return "cipher_error"
    if any(k in lower for k in ("not a bot", "requires login", "sign in to confirm", "confirm you're not a bot")):
        return "bot_check"
    if any(k in lower for k in ("age-restricted", "age restricted", "private video", "members-only", "unplayable")):
        return "age_or_private"
    return "other"


class YumePlayer(wavelink.Player):
    """Wavelink Player subclass fixing two upstream issues:
    1. Race condition when Discord sends VOICE_SERVER_UPDATE before VOICE_STATE_UPDATE
       (upstream on_voice_state_update sets session_id/channel_id without calling _dispatch_voice_update).
    2. Silent disconnect + 30s hang when Lavalink rejects _update_player (retries transient 5xx once,
       logs exact error, and fails fast).
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.last_voice_error: str = ""

    async def on_voice_state_update(self, data: Any, /) -> None:
        await super().on_voice_state_update(data)
        voice_data = self._voice_state.get("voice", {}) if isinstance(self._voice_state, dict) else {}
        if (
            data.get("channel_id")
            and voice_data.get("session_id")
            and voice_data.get("token")
            and voice_data.get("endpoint")
            and not self._connection_event.is_set()
        ):
            logger.debug("Menyelesaikan voice handshake pasca VOICE_STATE_UPDATE di guild %s", getattr(self.guild, "id", "?"))
            await self._dispatch_voice_update()

    async def _dispatch_voice_update(self) -> None:
        assert self.guild is not None
        data = self._voice_state["voice"]

        session_id: str | None = data.get("session_id", None)
        token: str | None = data.get("token", None)
        endpoint: str | None = data.get("endpoint", None)
        channel_id: str | None = self._voice_state.get("channel_id", None)

        if not session_id or not token or not endpoint:
            return

        resolved_channel_id = str(channel_id) if channel_id else (str(self.channel.id) if self.channel else None)
        voice_payload: dict[str, Any] = {
            "sessionId": session_id,
            "token": token,
            "endpoint": endpoint,
        }
        if resolved_channel_id:
            voice_payload["channelId"] = resolved_channel_id

        last_err = ""
        for attempt in range(2):
            try:
                await self.node._update_player(self.guild.id, data={"voice": voice_payload})  # type: ignore[arg-type]
                self.last_voice_error = ""
                self._connected = True
                self._connection_event.set()
                return
            except Exception as exc:
                last_err = str(exc)
                lower_err = last_err.lower()

                # Compatibility fallback for older Lavalink < 4.2 that rejects channelId
                if "channelId" in voice_payload and any(
                    k in lower_err for k in ("400", "bad request", "unrecognized", "unknown property")
                ):
                    try:
                        await self.node._update_player(
                            self.guild.id,
                            data={"voice": {"sessionId": session_id, "token": token, "endpoint": endpoint}},  # type: ignore[arg-type]
                        )
                        self.last_voice_error = ""
                        self._connected = True
                        self._connection_event.set()
                        logger.warning(
                            "Lavalink voice update berhasil tanpa channelId (disarankan `docker compose pull lavalink` ke v4.3+)."
                        )
                        return
                    except Exception as exc2:
                        last_err = str(exc2)

                # Retry once on transient 500/timeout (e.g. e2-micro GC pause during Discord voice/DAVE handshake)
                if attempt == 0 and any(k in lower_err for k in ("500", "502", "503", "504", "timeout")):
                    logger.warning(
                        "Lavalink voice update gagal sementara di guild %s (percobaan 1/2), mencoba ulang: %s",
                        self.guild.id,
                        last_err[:180],
                    )
                    await asyncio.sleep(1.0)
                    continue
                break

        logger.error(
            "Lavalink voice update gagal di guild %s (channelId=%s): %s",
            self.guild.id,
            resolved_channel_id,
            last_err,
        )
        self.last_voice_error = last_err[:240]
        try:
            await self.disconnect()
        except Exception:
            pass
        self._connection_event.set()


def build_direct_url_candidates(url: str) -> list[str]:
    """Return URL search candidates, adding watch?v= fallbacks for YouTube Mix URLs (playlist?list=RD...)."""
    clean = (url or "").strip()
    if not clean:
        return []
    candidates = [clean]
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower()
    if "youtube.com" in host and "/playlist" in parsed.path:
        list_vals = parse_qs(parsed.query).get("list") or []
        if list_vals:
            list_id = list_vals[0].strip()
            match = _YT_MIX_ID_RE.match(list_id)
            if match:
                vid = match.group(1)
                watch_mix = f"https://www.youtube.com/watch?v={vid}&list={list_id}"
                watch_single = f"https://www.youtube.com/watch?v={vid}"
                if watch_mix not in candidates:
                    candidates.append(watch_mix)
                if watch_single not in candidates:
                    candidates.append(watch_single)
    return candidates


def count_human_members(channel: discord.VoiceChannel | discord.StageChannel | None) -> int:
    """Count non-bot members currently present in a Discord voice/stage channel."""
    if channel is None:
        return 0
    return sum(1 for member in channel.members if not member.bot)


def is_youtube_track(track: Any) -> bool:
    source = str(getattr(track, "source", "") or "").lower()
    uri = str(getattr(track, "uri", "") or "").lower()
    return "youtube" in source or "youtu.be" in uri or "youtube.com" in uri


def _serialize_track(track: Any, *, position_ms: int | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "uri": str(getattr(track, "uri", "") or ""),
        "title": str(getattr(track, "title", "") or ""),
        "author": str(getattr(track, "author", "") or ""),
        "identifier": str(getattr(track, "identifier", "") or ""),
        "source": str(getattr(track, "source", "") or ""),
        "length_ms": int(getattr(track, "length", 0) or 0),
    }
    if position_ms is not None:
        data["position_ms"] = max(0, int(position_ms))
    return data


def _default_state_path(bot: Any) -> Path:
    settings = getattr(bot, "settings", None)
    rag_path = getattr(settings, "rag_db_path", "data/yume_memory.db") if settings else "data/yume_memory.db"
    return Path(rag_path).parent / "music_state.json"


class MusicCog(commands.Cog):
    """Multi-platform Lavalink + LavaSrc music engine with anti-mismatch NLP, auto-fallback, auto-leave, and restart auto-resume."""

    def __init__(
        self,
        bot: ProactiveBot,
        *,
        alone_timeout_seconds: float = ALONE_DISCONNECT_SECONDS,
        idle_timeout_seconds: float = IDLE_DISCONNECT_SECONDS,
        state_path: Path | str | None = None,
    ) -> None:
        self.bot = bot
        self._node_connected = False
        self._connect_task: asyncio.Task[None] | None = None
        self._checkpoint_task: asyncio.Task[None] | None = None
        self._restore_task: asyncio.Task[None] | None = None
        self._restore_done = False
        self._shutting_down = False
        self._text_channels: dict[int, discord.abc.Messageable] = {}
        self._leave_tasks: dict[int, asyncio.Task[None]] = {}
        self._leave_reasons: dict[int, str] = {}
        self._fallback_tried: dict[tuple[int, str], float] = {}
        self._failed_identifiers: dict[int, dict[str, float]] = {}
        self._active_fallback_hops: dict[tuple[int, str], int] = {}
        self.alone_timeout_seconds = alone_timeout_seconds
        self.idle_timeout_seconds = idle_timeout_seconds
        self.state_path = Path(state_path) if state_path is not None else _default_state_path(bot)

    async def cog_load(self) -> None:
        self._checkpoint_task = asyncio.create_task(self._checkpoint_loop())

    async def cog_unload(self) -> None:
        self._shutting_down = True
        self.save_all_playback_states(preserve_existing_on_empty=True)

        for task in (
            [self._connect_task, self._checkpoint_task, self._restore_task]
            + list(self._leave_tasks.values())
        ):
            if task is not None and not task.done():
                task.cancel()
        self._leave_tasks.clear()
        self._leave_reasons.clear()

    def _prune_fallback_state(self) -> None:
        now = time.monotonic()
        for k in [k for k, ts in self._fallback_tried.items() if now - ts > FALLBACK_TTL_SECONDS]:
            self._fallback_tried.pop(k, None)
        for gid in list(self._failed_identifiers.keys()):
            id_map = self._failed_identifiers[gid]
            for ident in [i for i, ts in id_map.items() if now - ts > FALLBACK_TTL_SECONDS]:
                id_map.pop(ident, None)
            if not id_map:
                self._failed_identifiers.pop(gid, None)

    def _clear_guild_fallbacks(self, guild_id: int) -> None:
        for key in [k for k in self._fallback_tried if k[0] == guild_id]:
            self._fallback_tried.pop(key, None)
        for key in [k for k in self._active_fallback_hops if k[0] == guild_id]:
            self._active_fallback_hops.pop(key, None)
        self._failed_identifiers.pop(guild_id, None)

    def _mark_fallback_attempted(self, guild_id: int, track_key: str) -> bool:
        """Return True if fallback has not yet been attempted for this track recently, and mark it tried."""
        self._prune_fallback_state()
        key = (guild_id, track_key.lower().strip()[:160])
        if key in self._fallback_tried:
            return False
        self._fallback_tried[key] = time.monotonic()
        return True

    def _record_failed_identifier(self, guild_id: int, identifier: str) -> None:
        ident = (identifier or "").strip()
        if not ident:
            return
        self._failed_identifiers.setdefault(guild_id, {})[ident] = time.monotonic()

    def _get_failed_identifiers(self, guild_id: int) -> set[str]:
        self._prune_fallback_state()
        return set(self._failed_identifiers.get(guild_id, {}).keys())

    async def _search_fallback_candidates(
        self,
        queries: list[str],
        *,
        exclude_ids: set[str],
        min_length_ms: int = 0,
        exclude_author_lower: str = "",
        max_pool: int = 16,
    ) -> list[Any]:
        """Pool unique candidates across multiple search queries so one bad query doesn't hide good mirrors."""
        pooled: list[Any] = []
        seen_ids: set[str] = set(exclude_ids)

        for sq in queries:
            try:
                res = await wavelink.Playable.search(sq, source=None)
                items: list[Any] = []
                if isinstance(res, wavelink.Playlist):
                    items = list(res.tracks[:8])
                elif res:
                    items = list(res[:8])
                for t in items:
                    tid = str(getattr(t, "identifier", "") or getattr(t, "uri", "") or "").strip()
                    if tid and tid in seen_ids:
                        continue
                    t_len = int(getattr(t, "length", 0) or 0)
                    if min_length_ms > 0 and 0 < t_len < min_length_ms:
                        continue
                    if exclude_author_lower and str(getattr(t, "author", "") or "").strip().lower() == exclude_author_lower:
                        continue
                    if tid:
                        seen_ids.add(tid)
                    pooled.append(t)
                    if len(pooled) >= max_pool:
                        return pooled
            except Exception as exc:
                logger.debug("Fallback search '%s' gagal: %s", sq, exc)
        return pooled

    async def _try_track_fallback(
        self,
        player: wavelink.Player,
        failed_track: Any,
        *,
        err_kind: str,
    ) -> tuple[Any | None, str]:
        """Automatically recover from geo-blocked / cipher-broken / bot-checked tracks across SoundCloud & YouTube mirrors.

        - Properly parses 'Artist - Title' (e.g. 'back number - 花束 (full)' by 'BackNumberVEVO')
          without polluting search queries with 'BackNumberVEVO'.
        - Pools candidates across multiple queries and scores them with CJK-aware `score_fallback_candidate`.
        - For geo-blocked YouTube VEVO/official uploads: excludes the blocked channel and tries non-VEVO
          YouTube mirrors ('lyrics'/'audio') AND SoundCloud full tracks across up to 3 hops.
        """
        guild = getattr(player, "guild", None)
        if guild is None:
            return None, ""
        vc_channel = getattr(player, "channel", None)
        if vc_channel is not None and count_human_members(vc_channel) == 0:
            return None, ""

        failed_id = str(getattr(failed_track, "identifier", "") or "").strip()
        raw_title = str(getattr(failed_track, "title", "") or "").strip()
        raw_author = str(getattr(failed_track, "author", "") or "").strip()
        orig_len = int(getattr(failed_track, "length", 0) or 0)

        track_key = failed_id or raw_title or str(getattr(failed_track, "uri", "") or "")
        if not track_key or not self._mark_fallback_attempted(guild.id, track_key):
            return None, ""

        self._record_failed_identifier(guild.id, failed_id)
        hop_count = self._active_fallback_hops.pop((guild.id, failed_id), 0)
        if hop_count >= MAX_FALLBACK_HOPS:
            return None, ""

        artist, song = extract_artist_and_track_from_title(raw_title, raw_author)
        clean_title = clean_fallback_title(raw_title)
        if not song and not clean_title:
            return None, ""

        primary_query = f"{artist} {song}".strip() if artist else (song or clean_title)
        min_sc_length = 45_000 if orig_len >= 90_000 else 0
        exclude_ids = self._get_failed_identifiers(guild.id)

        sc_queries = list(dict.fromkeys([q for q in [
            f"scsearch:{primary_query}",
            f"scsearch:{clean_title}" if clean_title and clean_title != primary_query else "",
            f"scsearch:{song}" if song and song != primary_query and len(song) >= 2 else "",
        ] if q]))

        yt_mirror_queries = list(dict.fromkeys([q for q in [
            f"ytsearch:{primary_query} lyrics",
            f"ytsearch:{primary_query} audio",
            f"ytsearch:{primary_query}",
            f"ytmsearch:{primary_query}",
        ] if q]))

        # Strategy: (label, queries, min_length_ms, exclude_author_lower, min_score)
        plans: list[tuple[str, list[str], int, str, float]] = []
        failed_is_yt = is_youtube_track(failed_track)

        if not failed_is_yt:
            # Non-YouTube (e.g. SoundCloud) broke -> try YouTube
            plans.append(("YouTube", yt_mirror_queries, 0, "", 0.30))
        elif err_kind in {"geo_blocked", "age_or_private"}:
            # Avoid the exact same geo-blocked channel (e.g. BackNumberVEVO) on YouTube
            blocked_author = raw_author.lower() if err_kind == "geo_blocked" else ""
            if hop_count == 0:
                plans.append(("SoundCloud", sc_queries, min_sc_length, "", 0.35))
                plans.append(("YouTube alternatif", yt_mirror_queries, 0, blocked_author, 0.30))
            elif hop_count == 1:
                plans.append(("YouTube alternatif", yt_mirror_queries, 0, blocked_author, 0.28))
                plans.append(("SoundCloud", sc_queries, min_sc_length, "", 0.28))
            else:
                plans.append(("SoundCloud", sc_queries, min_sc_length, "", 0.25))
        else:
            # YouTube cipher_error / bot_check / generic playback failure -> prefer SoundCloud first
            plans.append(("SoundCloud", sc_queries, min_sc_length, "", 0.30))
            if err_kind == "other":
                plans.append(("YouTube alternatif", yt_mirror_queries, 0, "", 0.35))

        for label, queries, min_len, excl_author, min_score in plans:
            found = await self._search_fallback_candidates(
                queries,
                exclude_ids=exclude_ids,
                min_length_ms=min_len,
                exclude_author_lower=excl_author,
            )
            if not found:
                logger.info("Fallback %s untuk '%s': 0 kandidat (queries=%s)", label, raw_title, queries[:2])
                continue

            scored = sorted(
                (
                    (
                        t,
                        score_fallback_candidate(
                            t,
                            artist=artist,
                            track=song or clean_title,
                            orig_title=raw_title,
                            orig_length_ms=orig_len,
                            prefer_different_author=excl_author,
                        ),
                    )
                    for t in found
                ),
                key=lambda pair: pair[1],
                reverse=True,
            )
            best_track, best_score = scored[0]
            logger.info(
                "Fallback %s untuk '%s': top='%s' (%s, %s) score=%.2f (min=%.2f)",
                label,
                raw_title,
                getattr(best_track, "title", "?"),
                getattr(best_track, "author", "?"),
                format_duration(int(getattr(best_track, "length", 0) or 0)),
                best_score,
                min_score,
            )
            if best_score < min_score:
                continue

            if vc_channel is not None and count_human_members(vc_channel) == 0:
                return None, ""

            chosen_id = str(getattr(best_track, "identifier", "") or "").strip()
            if chosen_id:
                self._active_fallback_hops[(guild.id, chosen_id)] = hop_count + 1

            await player.play(best_track, replace=True)
            self.save_all_playback_states(preserve_existing_on_empty=True)
            return best_track, label

        return None, ""

    def prepare_shutdown_snapshot(self) -> None:
        """Called by ProactiveBot.close() BEFORE voice clients disconnect so exact ms position is saved."""
        self._shutting_down = True
        saved_count = self.save_all_playback_states(preserve_existing_on_empty=True)
        if saved_count > 0:
            logger.info("Snapshot musik disimpan untuk %d server sebelum restart.", saved_count)

    def _read_state_file(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception as exc:
            logger.warning("Gagal membaca music_state.json: %s", exc)
            return {}

    def _write_state_file(self, data: dict[str, Any]) -> None:
        try:
            if not data:
                if self.state_path.exists():
                    self.state_path.unlink(missing_ok=True)
                return
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.state_path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, self.state_path)
        except Exception as exc:
            logger.warning("Gagal menyimpan music_state.json: %s", exc)

    def _snapshot_guild_player(self, guild: discord.Guild) -> dict[str, Any] | None:
        vc = getattr(guild, "voice_client", None)
        if vc is None:
            return None
        vc_channel = getattr(vc, "channel", None)
        current = getattr(vc, "current", None)
        if vc_channel is None or current is None:
            return None

        position_ms = int(max(0, getattr(vc, "position", 0) or 0))
        queue_items: list[dict[str, Any]] = []
        raw_queue = getattr(vc, "queue", None)
        if raw_queue is not None:
            try:
                queue_items = [_serialize_track(t) for t in list(raw_queue)[:50]]
            except Exception:
                queue_items = []

        text_ch = self._text_channels.get(guild.id)
        return {
            "guild_id": guild.id,
            "voice_channel_id": vc_channel.id,
            "text_channel_id": getattr(text_ch, "id", None),
            "saved_at": time.time(),
            "paused": bool(getattr(vc, "paused", False)),
            "volume": int(getattr(vc, "volume", 100) or 100),
            "current": _serialize_track(current, position_ms=position_ms),
            "queue": queue_items,
        }

    def save_all_playback_states(self, *, preserve_existing_on_empty: bool = False) -> int:
        """Persist every active guild's playback position & queue to disk."""
        guilds = getattr(self.bot, "guilds", None) or []
        snapshots: dict[str, Any] = {}
        for guild in guilds:
            snap = self._snapshot_guild_player(guild)
            if snap is not None:
                snapshots[str(guild.id)] = snap

        if not snapshots and preserve_existing_on_empty:
            return 0

        self._write_state_file(snapshots)
        return len(snapshots)

    def clear_guild_playback_state(self, guild_id: int) -> None:
        """Remove a guild's saved resume snapshot (called when playback is intentionally stopped or ends)."""
        if self._shutting_down:
            return
        data = self._read_state_file()
        if str(guild_id) in data:
            data.pop(str(guild_id), None)
            self._write_state_file(data)

    async def _checkpoint_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(CHECKPOINT_INTERVAL_SECONDS)
                if self._shutting_down or not self._restore_done:
                    continue
                self.save_all_playback_states(preserve_existing_on_empty=False)
        except asyncio.CancelledError:
            return

    def schedule_restore_playback(self) -> None:
        """Trigger one-time playback restoration after startup once both Discord & Lavalink are ready."""
        if self._restore_done or self._shutting_down:
            return
        if self._restore_task is not None and not self._restore_task.done():
            return
        self._restore_task = asyncio.create_task(self._restore_saved_players())

    async def _resolve_saved_track(self, track_data: dict[str, Any]) -> wavelink.Playable | None:
        uri = str(track_data.get("uri") or "").strip()
        title = str(track_data.get("title") or "").strip()
        author = str(track_data.get("author") or "").strip()

        queries: list[str] = []
        if uri:
            queries.append(uri)
        artist, song = extract_artist_and_track_from_title(title, author)
        search_label = f"{artist} {song}".strip() if artist else song
        if search_label:
            queries.extend([f"ytmsearch:{search_label}", f"ytsearch:{search_label}", f"scsearch:{search_label}"])

        for sq in queries:
            try:
                res = await wavelink.Playable.search(sq, source=None)
                if isinstance(res, wavelink.Playlist):
                    if res.tracks:
                        return res.tracks[0]
                elif res:
                    return res[0]
            except Exception as exc:
                logger.debug("Restore search gagal untuk '%s': %s", sq[:80], exc)
        return None

    async def _restore_queue_background(
        self,
        player: wavelink.Player,
        queue_entries: list[dict[str, Any]],
    ) -> None:
        restored = 0
        for item in queue_entries[:50]:
            if self._shutting_down or not getattr(player, "connected", True):
                break
            playable = await self._resolve_saved_track(item)
            if playable is not None:
                await player.queue.put_wait(playable)
                restored += 1
        if restored > 0:
            logger.info("Berhasil memulihkan %d lagu antrean pasca-restart.", restored)

    async def _restore_saved_players(self) -> None:
        try:
            wait_fn = getattr(self.bot, "wait_until_ready", None)
            if callable(wait_fn):
                await wait_fn()

            for _ in range(20):
                if self.is_lavalink_connected():
                    break
                await asyncio.sleep(0.5)

            if not self.is_lavalink_connected():
                return

            saved_all = self._read_state_file()
            self._restore_done = True
            if not saved_all:
                return

            now = time.time()
            self._write_state_file({})

            for raw_gid, entry in saved_all.items():
                if not isinstance(entry, dict):
                    continue
                saved_at = float(entry.get("saved_at") or 0.0)
                if (now - saved_at) > MAX_RESUME_AGE_SECONDS:
                    logger.info("Melewati snapshot musik lama untuk guild %s (>10 menit).", raw_gid)
                    continue

                guild_id = int(entry.get("guild_id") or raw_gid)
                guild = self.bot.get_guild(guild_id)
                if guild is None:
                    continue

                existing_vc = getattr(guild, "voice_client", None)
                if existing_vc is not None and getattr(existing_vc, "playing", False):
                    continue

                vc_id = int(entry.get("voice_channel_id") or 0)
                vc_channel = guild.get_channel(vc_id) if vc_id else None
                if not isinstance(vc_channel, (discord.VoiceChannel, discord.StageChannel)):
                    continue

                if count_human_members(vc_channel) == 0:
                    logger.info("Voice channel #%s kosong saat restart, tidak perlu auto-resume.", vc_channel.name)
                    continue

                text_ch_id = entry.get("text_channel_id")
                text_ch = guild.get_channel(int(text_ch_id)) if text_ch_id else None
                if text_ch is not None:
                    self._text_channels[guild.id] = text_ch

                current_data = entry.get("current") or {}
                queue_entries = list(entry.get("queue") or [])
                length_ms = int(current_data.get("length_ms") or 0)
                position_ms = int(current_data.get("position_ms") or 0)
                was_paused = bool(entry.get("paused", False))
                volume = max(1, min(200, int(entry.get("volume", 100) or 100)))

                start_ms = 0
                target_track_data: dict[str, Any] | None = current_data if current_data else None
                if length_ms > 0 and position_ms >= max(0, length_ms - NEAR_EOF_SKIP_MS):
                    target_track_data = queue_entries.pop(0) if queue_entries else None
                    start_ms = 0
                elif length_ms > 0:
                    start_ms = max(0, min(position_ms, max(0, length_ms - NEAR_EOF_SKIP_MS)))
                else:
                    start_ms = 0

                if not target_track_data:
                    continue

                playable = await self._resolve_saved_track(target_track_data)
                if playable is None:
                    logger.warning("Gagal memuat ulang track untuk auto-resume di guild %s.", guild.id)
                    continue

                player = await self._ensure_player(guild, vc_channel)
                await player.play(playable, replace=True, start=start_ms, volume=volume, paused=was_paused)
                logger.info(
                    "Auto-resume berhasil di guild %s: '%s' dari %s (paused=%s, queue=%d)",
                    guild.id,
                    playable.title,
                    format_duration(start_ms),
                    was_paused,
                    len(queue_entries),
                )

                if queue_entries:
                    asyncio.create_task(self._restore_queue_background(player, queue_entries))

                if text_ch is not None:
                    try:
                        q_note = f" (+ {len(queue_entries)} lagu antrean dipulihkan)" if queue_entries else ""
                        pos_note = f" dari `{format_duration(start_ms)}`" if start_ms > 0 else ""
                        pause_note = " *(tetap dijeda)*" if was_paused else ""
                        await text_ch.send(
                            f"Aku sudah balik dari update nih! Lanjut putar **{playable.title}**"
                            f"{pos_note}{pause_note}{q_note} ✨"
                        )
                    except discord.HTTPException:
                        pass
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Auto-resume musik pasca-restart gagal: %s", exc)
            self._restore_done = True

    def _cancel_leave_task(self, guild_id: int) -> None:
        task = self._leave_tasks.pop(guild_id, None)
        self._leave_reasons.pop(guild_id, None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _schedule_auto_leave(self, guild: discord.Guild, *, delay: float, reason: str) -> None:
        existing_reason = self._leave_reasons.get(guild.id)
        existing_task = self._leave_tasks.get(guild.id)
        if (
            existing_task is not None
            and not existing_task.done()
            and existing_reason == "alone"
            and reason == "idle"
        ):
            return
        if existing_task is not None and not existing_task.done() and existing_reason == reason:
            return

        self._cancel_leave_task(guild.id)
        self._leave_reasons[guild.id] = reason
        self._leave_tasks[guild.id] = asyncio.create_task(
            self._auto_leave_worker(guild, delay=delay, reason=reason)
        )

    async def _auto_leave_worker(self, guild: discord.Guild, *, delay: float, reason: str) -> None:
        try:
            await asyncio.sleep(delay)
            vc = guild.voice_client
            if vc is None:
                return

            vc_channel = getattr(vc, "channel", None)
            if reason == "alone":
                if count_human_members(vc_channel) > 0:
                    return
                notice = (
                    "Voice Channel sudah kosong nih, jadi aku izin keluar dulu ya. "
                    "Kalau mau putar musik lagi tinggal panggil aku!"
                )
            else:
                if isinstance(vc, wavelink.Player) and (vc.playing or not vc.queue.is_empty):
                    return
                if count_human_members(vc_channel) == 0:
                    notice = (
                        "Voice Channel sudah kosong nih, jadi aku izin keluar dulu ya. "
                        "Kalau mau putar musik lagi tinggal panggil aku!"
                    )
                else:
                    mins = max(1, int(round(self.idle_timeout_seconds / 60)))
                    notice = f"Sudah {mins} menit nggak ada lagu yang diputar, aku izin keluar dulu ya."

            await self._disconnect_and_cleanup(guild, notice=notice)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Auto-leave gagal di guild %s: %s", guild.id, exc)
        finally:
            if self._leave_tasks.get(guild.id) is asyncio.current_task():
                self._leave_tasks.pop(guild.id, None)
                self._leave_reasons.pop(guild.id, None)

    async def _disconnect_and_cleanup(self, guild: discord.Guild, *, notice: str | None = None) -> bool:
        self._cancel_leave_task(guild.id)
        self._clear_guild_fallbacks(guild.id)
        self.clear_guild_playback_state(guild.id)
        vc = guild.voice_client
        if vc is None:
            return False

        if isinstance(vc, wavelink.Player):
            try:
                vc.queue.clear()
            except Exception:
                pass
            try:
                await vc.stop()
            except Exception:
                pass

        try:
            await vc.disconnect(force=True)
        except Exception as exc:
            logger.warning("Disconnect voice gagal di guild %s: %s", guild.id, exc)
            return False

        if notice:
            channel = self._text_channels.get(guild.id)
            if channel is not None:
                try:
                    await channel.send(notice)
                except discord.HTTPException:
                    pass
        logger.info("Keluar dari Voice Channel di guild %s", guild.id)
        return True

    def is_lavalink_connected(self) -> bool:
        for node in wavelink.Pool.nodes.values():
            if node.status == wavelink.NodeStatus.CONNECTED:
                self._node_connected = True
                return True
        self._node_connected = False
        return False

    def start_lavalink_background(self) -> None:
        """Kick off Lavalink connection asynchronously so Discord startup never blocks."""
        if self.is_lavalink_connected():
            return
        if self._connect_task is not None and not self._connect_task.done():
            return
        self._connect_task = asyncio.create_task(self._connect_lavalink_worker())

    async def _connect_lavalink_worker(self) -> None:
        try:
            await self.connect_lavalink()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Background koneksi Lavalink berhenti: %s", exc)

    async def connect_lavalink(self) -> bool:
        try:
            if self.is_lavalink_connected():
                return True

            if "yume-lavalink" in wavelink.Pool.nodes:
                existing = wavelink.Pool.nodes["yume-lavalink"]
                if existing.status == wavelink.NodeStatus.CONNECTING:
                    return False

            node = wavelink.Node(
                identifier="yume-lavalink",
                uri=self.bot.settings.lavalink_uri,
                password=self.bot.settings.lavalink_password,
            )
            await wavelink.Pool.connect(nodes=[node], client=self.bot, cache_capacity=100)
            self._node_connected = self.is_lavalink_connected()
            if self._node_connected:
                logger.info("Terhubung ke Lavalink di %s", self.bot.settings.lavalink_uri)
            return self._node_connected
        except Exception as exc:
            self._node_connected = False
            logger.warning("Lavalink belum tersedia di %s: %s", self.bot.settings.lavalink_uri, exc)
            return False

    async def ensure_lavalink_ready(self, wait_timeout: float = 5.0) -> bool:
        """Ensure Lavalink is connected without hanging Discord commands."""
        if self.is_lavalink_connected():
            return True

        self.start_lavalink_background()
        deadline = asyncio.get_running_loop().time() + wait_timeout
        while asyncio.get_running_loop().time() < deadline:
            if self.is_lavalink_connected():
                return True
            await asyncio.sleep(0.5)
        return self.is_lavalink_connected()

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        guild = member.guild
        if self.bot.user is not None and member.id == self.bot.user.id:
            if after.channel is None:
                self._cancel_leave_task(guild.id)
                self._clear_guild_fallbacks(guild.id)
                if not self._shutting_down:
                    self.clear_guild_playback_state(guild.id)
            elif count_human_members(after.channel) == 0:
                self._schedule_auto_leave(guild, delay=self.alone_timeout_seconds, reason="alone")
            else:
                if self._leave_reasons.get(guild.id) == "alone":
                    self._cancel_leave_task(guild.id)
            return

        vc = guild.voice_client
        if vc is None or vc.channel is None:
            return

        if before.channel == vc.channel or after.channel == vc.channel:
            if count_human_members(vc.channel) == 0:
                self._schedule_auto_leave(guild, delay=self.alone_timeout_seconds, reason="alone")
            elif self._leave_reasons.get(guild.id) == "alone":
                self._cancel_leave_task(guild.id)

    @commands.Cog.listener()
    async def on_wavelink_node_ready(self, payload: wavelink.NodeReadyEventPayload) -> None:
        self._node_connected = True
        logger.info("Lavalink node siap: %s (resumed=%s)", payload.node.identifier, payload.resumed)
        self.schedule_restore_playback()
        for guild in self.bot.guilds:
            vc = guild.voice_client
            if vc is not None and count_human_members(getattr(vc, "channel", None)) == 0:
                self._schedule_auto_leave(guild, delay=self.alone_timeout_seconds, reason="alone")

    @commands.Cog.listener()
    async def on_wavelink_track_start(self, payload: wavelink.TrackStartEventPayload) -> None:
        player = payload.player
        if player is None or player.guild is None:
            return
        if self._leave_reasons.get(player.guild.id) == "idle":
            self._cancel_leave_task(player.guild.id)
        if count_human_members(getattr(player, "channel", None)) == 0:
            self._schedule_auto_leave(player.guild, delay=self.alone_timeout_seconds, reason="alone")
        self.save_all_playback_states(preserve_existing_on_empty=True)

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload) -> None:
        player = payload.player
        if player is None or player.guild is None:
            return
        if count_human_members(getattr(player, "channel", None)) == 0:
            self._schedule_auto_leave(player.guild, delay=self.alone_timeout_seconds, reason="alone")
        elif player.queue.is_empty and not player.playing:
            self.clear_guild_playback_state(player.guild.id)
            self._schedule_auto_leave(player.guild, delay=self.idle_timeout_seconds, reason="idle")
        else:
            self.save_all_playback_states(preserve_existing_on_empty=True)

    @commands.Cog.listener()
    async def on_wavelink_track_exception(self, payload: wavelink.TrackExceptionEventPayload) -> None:
        player = payload.player
        if player is None or player.guild is None:
            return

        guild = player.guild
        short_reason, combined_err = extract_exception_details(payload.exception)
        err_kind = classify_track_exception(combined_err)
        logger.error(
            "TrackException (%s) di guild %s untuk '%s' [%s]: %s",
            err_kind,
            guild.id,
            payload.track.title,
            getattr(payload.track, "author", ""),
            combined_err[:360],
        )
        channel = self._text_channels.get(guild.id) or player.channel

        if player.channel is not None and count_human_members(player.channel) == 0:
            await self._disconnect_and_cleanup(guild)
            return

        # Automatic fallback to SoundCloud / non-VEVO YouTube mirror
        replacement, source_label = await self._try_track_fallback(
            player,
            payload.track,
            err_kind=err_kind,
        )
        if replacement is not None:
            if self._leave_reasons.get(guild.id) == "idle":
                self._cancel_leave_task(guild.id)
            if channel is not None:
                reason_phrase = {
                    "geo_blocked": "dibatasi wilayah (*region-locked* di IP server GCP US)",
                    "cipher_error": "kendala skrip pemutar YouTube",
                    "bot_check": "diminta verifikasi bot YouTube di IP server",
                    "age_or_private": "dibatasi usia/privat di YouTube",
                }.get(err_kind, "gagal diputar dari sumber awalnya")
                try:
                    await channel.send(
                        f"Video **{payload.track.title}** {reason_phrase}, jadi aku otomatis putar lewat "
                        f"**{source_label}** ya: **{replacement.title}** — {replacement.author} "
                        f"(`{format_duration(replacement.length)}`)"
                    )
                except discord.HTTPException:
                    pass
            return

        if channel is not None:
            hint_map = {
                "geo_blocked": (
                    "Video YouTube ini dibatasi wilayah (*region-locked*) untuk lokasi IP server GCP (US), "
                    "dan aku belum nemu versi penggantinya di SoundCloud maupun YouTube alternatif. "
                    "Coba kirim link upload lain atau link SoundCloud ya!"
                ),
                "cipher_error": (
                    "YouTube baru mengubah skrip pemutar JS-nya (`youtube-plugin`), dan versi pengganti di SoundCloud "
                    "belum ketemu. Coba link SoundCloud atau lagu lain dulu ya."
                ),
                "bot_check": (
                    "IP server GCP sedang diminta login/verifikasi bot oleh YouTube, dan pengganti di SoundCloud "
                    "belum ketemu. Coba link SoundCloud dulu, atau aktifkan blok `oauth` (akun Google cadangan) "
                    "di `lavalink/application.yml`."
                ),
                "age_or_private": (
                    "Video YouTube ini dibatasi usia atau bersifat privat, dan versi penggantinya belum ketemu. "
                    "Coba versi upload lain atau link SoundCloud ya."
                ),
            }
            hint = hint_map.get(
                err_kind,
                "Coba lagu lain atau pakai link SoundCloud kalau YouTube lagi bermasalah.",
            )
            try:
                await channel.send(
                    f"Maaf ya, gagal memutar **{payload.track.title}** dari sumber audio.\n"
                    f"Alasan: `{short_reason}`\n"
                    f"{hint}"
                )
            except discord.HTTPException:
                pass

        if count_human_members(getattr(player, "channel", None)) == 0:
            self._schedule_auto_leave(guild, delay=self.alone_timeout_seconds, reason="alone")
        elif player.queue.is_empty and not player.playing:
            self.clear_guild_playback_state(guild.id)
            self._schedule_auto_leave(guild, delay=self.idle_timeout_seconds, reason="idle")

    @commands.Cog.listener()
    async def on_wavelink_track_stuck(self, payload: wavelink.TrackStuckEventPayload) -> None:
        player = payload.player
        if player is None or player.guild is None:
            return

        channel = self._text_channels.get(player.guild.id) or player.channel
        if channel is not None:
            try:
                await channel.send(
                    f"Audio untuk **{payload.track.title}** sempat macet di server, aku coba lanjut ke antrean berikutnya ya."
                )
            except discord.HTTPException:
                pass

        if count_human_members(getattr(player, "channel", None)) == 0:
            self._schedule_auto_leave(player.guild, delay=self.alone_timeout_seconds, reason="alone")
        elif player.queue.is_empty and not player.playing:
            self.clear_guild_playback_state(player.guild.id)
            self._schedule_auto_leave(player.guild, delay=self.idle_timeout_seconds, reason="idle")

    async def _ensure_player(
        self,
        guild: discord.Guild,
        voice_channel: discord.VoiceChannel | discord.StageChannel,
    ) -> wavelink.Player:
        vc = guild.voice_client
        if isinstance(vc, wavelink.Player) and getattr(vc, "connected", False):
            if vc.channel != voice_channel:
                await vc.move_to(voice_channel)
            vc.autoplay = wavelink.AutoPlayMode.partial
            return vc

        if vc is not None:
            try:
                await vc.disconnect(force=True)
            except Exception:
                pass
            await asyncio.sleep(0.3)

        player: YumePlayer = await voice_channel.connect(
            cls=YumePlayer,
            timeout=VOICE_CONNECT_TIMEOUT_SECONDS,
            self_deaf=True,
        )
        if player.last_voice_error:
            raise RuntimeError(f"Lavalink menolak koneksi voice: {player.last_voice_error}")

        player.autoplay = wavelink.AutoPlayMode.partial
        return player

    async def _enqueue_playable(
        self,
        guild: discord.Guild,
        voice_channel: discord.VoiceChannel | discord.StageChannel,
        playable: wavelink.Playable,
    ) -> str:
        self._cancel_leave_task(guild.id)
        try:
            player = await self._ensure_player(guild, voice_channel)
        except Exception as exc:
            logger.exception("Gagal terhubung ke Voice Channel")
            return (
                f"Maaf ya, aku gagal terhubung ke Voice Channel `{voice_channel.name}`: `{str(exc)[:220]}`.\n"
                "Coba cek `docker compose logs --tail=30 lavalink` atau restart container `lavalink`."
            )

        duration = format_duration(playable.length)
        if not player.playing:
            await player.play(playable)
            self.save_all_playback_states(preserve_existing_on_empty=True)
            return f"Oke, aku putarkan sekarang: **{playable.title}** — {playable.author} (`{duration}`)"

        await player.queue.put_wait(playable)
        self.save_all_playback_states(preserve_existing_on_empty=True)
        return (
            f"Sudah aku masukkan ke antrean (#{len(player.queue)}): "
            f"**{playable.title}** — {playable.author} (`{duration}`)"
        )

    async def resolve_and_play(
        self,
        *,
        guild: discord.Guild,
        requester: discord.Member,
        query: str,
        raw_url: str | None = None,
        artist: str = "",
        track: str = "",
        ambiguous: bool = False,
        text_channel: discord.abc.Messageable | None = None,
    ) -> tuple[str, discord.ui.View | None]:
        if text_channel is not None:
            self._text_channels[guild.id] = text_channel

        if not requester.voice or not requester.voice.channel:
            return "Masuk ke Voice Channel dulu ya, baru nanti aku nyusul putarkan lagunya!", None

        voice_channel = requester.voice.channel
        if not await self.ensure_lavalink_ready(wait_timeout=5.0):
            return (
                "Server audio **Lavalink** masih booting atau belum bisa aku hubungi. "
                "Tunggu sebentar lalu coba lagi ya."
            ), None

        direct_url = (raw_url or "").strip() or (extract_url(query) if is_direct_music_url(query) else None)

        if direct_url:
            tracks: Any = None
            last_exc: Exception | None = None
            for url_candidate in build_direct_url_candidates(direct_url):
                try:
                    tracks = await wavelink.Playable.search(url_candidate, source=None)
                    if tracks:
                        break
                except Exception as exc:
                    last_exc = exc
                    logger.debug("Gagal memuat direct URL '%s': %s", url_candidate, exc)

            if not tracks:
                if last_exc is not None:
                    return f"Maaf, aku gagal memuat link audio dari Lavalink: `{last_exc}`", None
                return f"Aku tidak menemukan audio dari link `{direct_url}` nih.", None

            if isinstance(tracks, wavelink.Playlist):
                self._cancel_leave_task(guild.id)
                try:
                    player = await self._ensure_player(guild, voice_channel)
                except Exception as exc:
                    logger.exception("Gagal terhubung ke Voice Channel untuk playlist")
                    return (
                        f"Maaf ya, aku gagal terhubung ke Voice Channel `{voice_channel.name}`: `{str(exc)[:220]}`.\n"
                        "Coba cek `docker compose logs --tail=30 lavalink` atau restart container `lavalink`."
                    ), None
                added = await player.queue.put_wait(tracks)
                if not player.playing and not player.queue.is_empty:
                    await player.play(player.queue.get())
                self.save_all_playback_states(preserve_existing_on_empty=True)
                return f"Playlist **{tracks.name}** ({added} lagu) sudah aku masukkan ke antrean!", None

            return await self._enqueue_playable(guild, voice_channel, tracks[0]), None

        intent = MusicIntent(
            raw_url=None,
            artist=artist.strip(),
            track=track.strip(),
            ambiguous=ambiguous,
            fallback_query=query.strip(),
        )
        search_queries = build_search_queries(intent)
        if not search_queries:
            return "Kasih tahu aku judul lagu atau link-nya dulu ya!", None

        base_q = " ".join(p for p in (intent.artist, intent.track) if p) or intent.fallback_query
        if base_q and not any(sq.startswith("scsearch:") for sq in search_queries):
            search_queries.append(f"scsearch:{base_q}")

        found_playables: list[wavelink.Playable] = []
        for sq in search_queries:
            try:
                res = await wavelink.Playable.search(sq, source=None)
                if isinstance(res, wavelink.Playlist):
                    found_playables = list(res.tracks[:8])
                elif res:
                    found_playables = list(res[:8])
                if found_playables:
                    break
            except Exception as exc:
                logger.debug("Pencarian `%s` gagal: %s", sq, exc)

        if not found_playables:
            return f"Maaf, aku belum ketemu lagu untuk `{query}` di YouTube Music, YouTube, maupun SoundCloud.", None

        candidates = [
            MusicCandidate(
                title=t.title,
                author=t.author,
                uri=t.uri or "",
                length_ms=t.length,
                source=str(t.source),
                raw=t,
            )
            for t in found_playables
        ]
        ranked = rank_candidates(candidates, intent, original_query=query)

        if should_disambiguate(ranked, intent):
            top_candidates = [cand for cand, _ in ranked[:5]]

            async def _on_pick(chosen: MusicCandidate) -> str:
                if not isinstance(chosen.raw, wavelink.Playable):
                    return "Track tidak valid."
                return await self._enqueue_playable(guild, voice_channel, chosen.raw)

            view = TrackDisambiguationView(
                requester_id=requester.id,
                candidates=top_candidates,
                on_select_coro=_on_pick,
            )
            return (
                "Biar aku nggak salah putar lagu, pilih dulu kandidat yang paling pas di bawah ini ya:"
            ), view

        best_candidate, best_score = ranked[0]
        assert isinstance(best_candidate.raw, wavelink.Playable)
        msg = await self._enqueue_playable(guild, voice_channel, best_candidate.raw)
        return f"{msg}\n*(Match confidence: {int(best_score * 100)}%)*", None

    async def control_playback(self, guild: discord.Guild, action: str) -> str:
        vc = guild.voice_client
        if vc is None:
            return "Aku sedang tidak berada di Voice Channel nih."

        if action == "stop":
            await self._disconnect_and_cleanup(guild)
            return "Musik sudah aku hentikan, antrean dibersihkan, dan aku izin keluar dari Voice Channel ya."

        if not isinstance(vc, wavelink.Player):
            return "Aku terhubung ke Voice Channel, tapi player musik belum aktif."

        if action == "pause":
            await vc.pause(True)
            self.save_all_playback_states(preserve_existing_on_empty=True)
            return "Sip, lagunya sudah aku jeda ya."
        if action == "resume":
            await vc.pause(False)
            self.save_all_playback_states(preserve_existing_on_empty=True)
            return "Oke, aku lanjutkan lagi lagunya!"
        if action == "skip":
            current = vc.current
            await vc.skip(force=True)
            return f"Oke, aku skip lagu **{current.title}**." if current else "Lagu dilewati."
        if action == "now_playing":
            if not vc.current:
                return "Sekarang belum ada lagu yang diputar."
            pos = format_duration(vc.position)
            dur = format_duration(vc.current.length)
            return f"Sekarang lagi mutar: **{vc.current.title}** — {vc.current.author} (`{pos} / {dur}`)"
        if action == "queue":
            if vc.queue.is_empty:
                return "Antrean lagunya lagi kosong nih."
            lines = [
                f"{idx}. **{t.title}** — {t.author} (`{format_duration(t.length)}`)"
                for idx, t in enumerate(list(vc.queue)[:10], start=1)
            ]
            extra = f"\n...dan {len(vc.queue) - 10} lagu lainnya." if len(vc.queue) > 10 else ""
            return "**Antrean Lagu:**\n" + "\n".join(lines) + extra
        return f"Aksi musik `{action}` belum aku kenali."

    @app_commands.command(name="play", description="Minta Yume putar musik dari URL atau judul lagu.")
    @app_commands.describe(query="Link langsung atau judul + artis lagu")
    async def slash_play(self, interaction: discord.Interaction, query: str) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Perintah ini cuma bisa dipakai di server ya.", ephemeral=True)
            return
        await interaction.response.defer()
        try:
            text, view = await self.resolve_and_play(
                guild=interaction.guild,
                requester=interaction.user,
                query=query,
                text_channel=interaction.channel,
            )
            msg = await interaction.followup.send(content=text, view=view or discord.utils.MISSING, wait=True)
            if isinstance(view, TrackDisambiguationView):
                view.message = msg
        except Exception as exc:
            logger.exception("Error tidak terduga pada /play")
            await interaction.followup.send(
                f"Maaf ya, terjadi kendala saat menjalankan `/play`: `{str(exc)[:220]}`"
            )

    @app_commands.command(name="skip", description="Lewati lagu yang sedang diputar.")
    async def slash_skip(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(await self.control_playback(interaction.guild, "skip"))

    @app_commands.command(name="pause", description="Jeda pemutaran musik.")
    async def slash_pause(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(await self.control_playback(interaction.guild, "pause"))

    @app_commands.command(name="resume", description="Lanjutkan pemutaran musik.")
    async def slash_resume(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(await self.control_playback(interaction.guild, "resume"))

    @app_commands.command(name="stop", description="Hentikan musik dan keluarkan Yume dari voice channel.")
    async def slash_stop(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(await self.control_playback(interaction.guild, "stop"))

    @app_commands.command(name="leave", description="Keluarkan Yume dari voice channel dan bersihkan antrean.")
    async def slash_leave(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(await self.control_playback(interaction.guild, "stop"))

    @app_commands.command(name="queue", description="Lihat antrean lagu saat ini.")
    async def slash_queue(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(await self.control_playback(interaction.guild, "queue"))

    @app_commands.command(name="nowplaying", description="Lihat lagu yang sedang diputar.")
    async def slash_nowplaying(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(await self.control_playback(interaction.guild, "now_playing"))


async def setup(bot: ProactiveBot) -> None:
    await bot.add_cog(MusicCog(bot))
