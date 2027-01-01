from __future__ import annotations

import datetime
import logging
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

from bot.services.doc_reader import DocumentChunk

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-zA-Z0-9_\u3040-\u30ff\u4e00-\u9fff]+")
_URL_RE = re.compile(r"https?://[^\s<>()\"'\]]+", re.IGNORECASE)

_STOPWORDS = {
    "yang",
    "dan",
    "di",
    "ke",
    "dari",
    "ini",
    "itu",
    "untuk",
    "pada",
    "dengan",
    "tidak",
    "gak",
    "ga",
    "yg",
    "aja",
    "saja",
    "bisa",
    "apa",
    "ada",
    "kamu",
    "aku",
    "saya",
    "kita",
    "kalian",
    "mereka",
    "yume",
    "tolong",
    "coba",
    "the",
    "and",
    "for",
    "with",
    "this",
    "that",
    "what",
    "from",
    "about",
}


@dataclass(frozen=True)
class StoredMessage:
    id: int
    platform: str
    scope_id: str
    channel_name: str
    author_name: str
    author_id: str
    is_bot: bool
    content: str
    created_at: float
    external_id: str = ""


@dataclass(frozen=True)
class StoredDocument:
    id: int
    platform: str
    scope_id: str
    filename: str
    file_type: str
    uploaded_by: str
    page_count: int
    char_count: int
    chunk_count: int
    summary: str
    created_at: float


@dataclass(frozen=True)
class RetrievedChunk:
    filename: str
    section_label: str
    chunk_index: int
    content: str
    score: float


@dataclass(frozen=True)
class SavedLink:
    id: int
    platform: str
    scope_id: str
    url: str
    domain: str
    label: str
    sender_name: str
    external_id: str
    created_at: float


@dataclass(frozen=True)
class StoredArtifact:
    id: int
    platform: str
    scope_id: str
    filename: str
    file_type: str
    mime_type: str
    size_bytes: int
    storage_rel_path: str
    source_type: str
    uploaded_by: str
    external_id: str
    created_at: float


def make_discord_scope(guild_id: int | None, channel_id: int) -> str:
    if guild_id:
        return f"discord:{guild_id}:{channel_id}"
    return f"discord:dm:{channel_id}"


def make_whatsapp_scope(chat_jid: str) -> str:
    cleaned = (chat_jid or "").strip().lower()
    return f"wa:{cleaned}"


def platform_for_scope(scope_id: str) -> str:
    """Derive strict platform boundary directly from scope_id prefix."""
    cleaned = (scope_id or "").strip().lower()
    if cleaned.startswith("discord:"):
        return "discord"
    if cleaned.startswith("wa:"):
        return "whatsapp"
    raise ValueError(f"Format scope_id tidak valid (harus diawali 'discord:' atau 'wa:'): {scope_id!r}")


def _derive_link_label(url: str, message_text: str) -> str:
    """Extract a readable label from URL path (e.g. Figma design title) and surrounding message text."""
    parsed = urlparse(url)
    path_segments = [unquote(seg) for seg in parsed.path.split("/") if seg.strip()]
    slug_label = ""
    # Figma URLs look like /design/<key>/<Readable-Title> or /proto/<key>/<Readable-Title>
    if "figma.com" in (parsed.hostname or "").lower() and len(path_segments) >= 3:
        slug_label = re.sub(r"[-_]+", " ", path_segments[2]).strip()
    elif path_segments:
        last_seg = path_segments[-1]
        if len(last_seg) >= 4 and not re.fullmatch(r"[0-9a-fA-F-]{8,}", last_seg):
            slug_label = re.sub(r"[-_]+", " ", last_seg).strip()

    # Strip all URLs from message_text to capture user notes like "9" or "P07 IA"
    note_text = _URL_RE.sub(" ", message_text or "")
    note_text = re.sub(r"\s+", " ", note_text).strip()[:100]

    parts = [p for p in (slug_label[:90], note_text[:80]) if p and p.lower() not in {"yaudh", "cobain", "kirim aja nie"}]
    if parts:
        combined = " — ".join(dict.fromkeys(parts))
        return combined[:150]
    return (parsed.hostname or "link")[:120]


def extract_urls_from_text(text: str) -> list[tuple[str, str, str]]:
    """Return unique list of (url, domain, derived_label) found in text."""
    if not text:
        return []
    found: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for match in _URL_RE.finditer(text):
        raw_url = match.group(0).rstrip(".,;:!?)")
        if not raw_url.startswith(("http://", "https://")) or raw_url in seen:
            continue
        parsed = urlparse(raw_url)
        domain = (parsed.hostname or "").lower().removeprefix("www.")
        if not domain:
            continue
        seen.add(raw_url)
        found.append((raw_url, domain, _derive_link_label(raw_url, text)))
    return found


def _build_fts_query(raw_query: str, *, max_terms: int = 8) -> str:
    """Safely convert arbitrary user text into an FTS5 OR query without syntax errors."""
    tokens = _TOKEN_RE.findall((raw_query or "").lower())
    filtered: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        if len(tok) < 2 and not ("\u3040" <= tok <= "\u9fff"):
            continue
        if tok in _STOPWORDS:
            continue
        if tok not in seen:
            seen.add(tok)
            filtered.append(tok)
        if len(filtered) >= max_terms:
            break

    if not filtered:
        for tok in tokens:
            if tok not in seen:
                seen.add(tok)
                filtered.append(tok)
            if len(filtered) >= 4:
                break

    if not filtered:
        return ""
    return " OR ".join(f'"{tok}"' for tok in filtered)


def _format_local_ts(ts: float, tz_offset_hours: int = 7) -> str:
    tz = datetime.timezone(datetime.timedelta(hours=tz_offset_hours))
    return datetime.datetime.fromtimestamp(ts, tz=tz).strftime("%Y-%m-%d %H:%M")


class RAGMemoryStore:
    """Lightweight, strictly-isolated SQLite + FTS5 (BM25) store for messages, documents, links, and artifacts.

    Privacy guarantees enforced at the DB query layer:
    - Every query requires BOTH `platform` (derived from scope prefix) and exact `scope_id`.
    - Cross-platform (Discord <-> WhatsApp) leakage is impossible.
    - WhatsApp chats/groups (`wa:{jid}`) are strictly sealed per chat JID.
    - Discord servers (`discord:{guild_id}:{channel_id}`) and DMs (`discord:dm:{channel_id}`)
      are strictly sealed per server/channel; cross-channel reads within the SAME Discord server
      are only possible when explicitly authorized by caller-side RBAC checks.
    """

    def __init__(
        self,
        db_path: Path | str = "data/yume_memory.db",
        *,
        retention_days: int = 30,
        tz_offset_hours: int = 7,
    ) -> None:
        self.db_path = Path(db_path)
        self.retention_days = max(1, retention_days)
        self.tz_offset_hours = tz_offset_hours
        self._lock = threading.RLock()
        self._last_prune_at: float = 0.0

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;
                PRAGMA foreign_keys=ON;

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    channel_name TEXT NOT NULL DEFAULT '',
                    author_name TEXT NOT NULL,
                    author_id TEXT NOT NULL DEFAULT '',
                    is_bot INTEGER NOT NULL DEFAULT 0,
                    content TEXT NOT NULL,
                    external_id TEXT DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_messages_scope_time
                    ON messages(scope_id, created_at DESC);

                CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_scope_ext
                    ON messages(scope_id, external_id)
                    WHERE external_id != '';

                CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                    content,
                    author_name,
                    content='messages',
                    content_rowid='id',
                    tokenize='unicode61'
                );

                CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
                    INSERT INTO messages_fts(rowid, content, author_name)
                    VALUES (new.id, new.content, new.author_name);
                END;

                CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
                    INSERT INTO messages_fts(messages_fts, rowid, content, author_name)
                    VALUES ('delete', old.id, old.content, old.author_name);
                END;

                CREATE TABLE IF NOT EXISTS documents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    file_type TEXT NOT NULL,
                    uploaded_by TEXT NOT NULL DEFAULT '',
                    page_count INTEGER NOT NULL DEFAULT 1,
                    char_count INTEGER NOT NULL DEFAULT 0,
                    chunk_count INTEGER NOT NULL DEFAULT 0,
                    summary TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_documents_scope_time
                    ON documents(scope_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS document_chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                    scope_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    section_label TEXT NOT NULL DEFAULT '',
                    chunk_index INTEGER NOT NULL DEFAULT 0,
                    content TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_doc_chunks_scope_doc
                    ON document_chunks(scope_id, doc_id, chunk_index);

                CREATE VIRTUAL TABLE IF NOT EXISTS document_chunks_fts USING fts5(
                    content,
                    filename,
                    section_label,
                    content='document_chunks',
                    content_rowid='id',
                    tokenize='unicode61'
                );

                CREATE TRIGGER IF NOT EXISTS doc_chunks_ai AFTER INSERT ON document_chunks BEGIN
                    INSERT INTO document_chunks_fts(rowid, content, filename, section_label)
                    VALUES (new.id, new.content, new.filename, new.section_label);
                END;

                CREATE TRIGGER IF NOT EXISTS doc_chunks_ad AFTER DELETE ON document_chunks BEGIN
                    INSERT INTO document_chunks_fts(document_chunks_fts, rowid, content, filename, section_label)
                    VALUES ('delete', old.id, old.content, old.filename, old.section_label);
                END;

                CREATE TABLE IF NOT EXISTS saved_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    url TEXT NOT NULL,
                    domain TEXT NOT NULL DEFAULT '',
                    label TEXT NOT NULL DEFAULT '',
                    sender_name TEXT NOT NULL DEFAULT '',
                    external_id TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    UNIQUE(scope_id, url)
                );

                CREATE INDEX IF NOT EXISTS idx_saved_links_scope_time
                    ON saved_links(scope_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS artifacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    file_type TEXT NOT NULL DEFAULT '',
                    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    storage_rel_path TEXT NOT NULL,
                    source_type TEXT NOT NULL DEFAULT 'upload',
                    uploaded_by TEXT NOT NULL DEFAULT '',
                    external_id TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_artifacts_scope_time
                    ON artifacts(scope_id, created_at DESC);
                """
            )
            self._conn.commit()

    def _maybe_prune(self, now: float) -> None:
        if (now - self._last_prune_at) < 3600:
            return
        self._last_prune_at = now
        cutoff = now - (self.retention_days * 86400)
        try:
            self._conn.execute("DELETE FROM messages WHERE created_at < ?", (cutoff,))
            self._conn.commit()
        except sqlite3.Error as exc:
            logger.warning("Prune RAG messages gagal: %s", exc)

    def add_message(
        self,
        *,
        platform: str,
        scope_id: str,
        channel_name: str,
        author_name: str,
        author_id: str,
        content: str,
        is_bot: bool = False,
        external_id: str = "",
        timestamp: float | None = None,
    ) -> int | None:
        cleaned = (content or "").strip()
        if not cleaned or not scope_id:
            return None

        expected_platform = platform_for_scope(scope_id)
        if platform.strip().lower() != expected_platform:
            raise ValueError(
                f"Platform mismatch: scope_id '{scope_id}' milik '{expected_platform}', bukan '{platform}'."
            )

        ts = time.time() if timestamp is None else float(timestamp)
        with self._lock:
            self._maybe_prune(time.time())
            try:
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO messages
                        (platform, scope_id, channel_name, author_name, author_id, is_bot, content, external_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        expected_platform,
                        scope_id,
                        (channel_name or "")[:120],
                        (author_name or "User")[:100],
                        str(author_id or "")[:80],
                        1 if is_bot else 0,
                        cleaned[:3500],
                        (external_id or "")[:120],
                        ts,
                    ),
                )
                row_id = cur.lastrowid if cur.rowcount > 0 else None

                # Automatically extract & catalog every URL shared by users in this scope
                if not is_bot:
                    urls = extract_urls_from_text(cleaned)
                    for url, domain, label in urls:
                        self._conn.execute(
                            """
                            INSERT INTO saved_links
                                (platform, scope_id, url, domain, label, sender_name, external_id, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(scope_id, url) DO UPDATE SET
                                label = CASE WHEN length(excluded.label) > length(saved_links.label) THEN excluded.label ELSE saved_links.label END,
                                sender_name = excluded.sender_name,
                                external_id = CASE WHEN excluded.external_id != '' THEN excluded.external_id ELSE saved_links.external_id END,
                                created_at = excluded.created_at
                            """,
                            (
                                expected_platform,
                                scope_id,
                                url[:1000],
                                domain[:120],
                                label[:200],
                                (author_name or "User")[:100],
                                (external_id or "")[:120],
                                ts,
                            ),
                        )

                self._conn.commit()
                return row_id
            except sqlite3.Error as exc:
                logger.warning("Gagal menyimpan pesan ke RAG DB: %s", exc)
                return None

    def delete_message_by_external_id(self, scope_id: str, external_id: str) -> list[str]:
        """Remove a revoked/deleted message, its links, and return any artifact rel-paths to unlink from disk."""
        clean_ext = (external_id or "").strip()
        if not clean_ext:
            return []
        platform = platform_for_scope(scope_id)
        removed_paths: list[str] = []
        with self._lock:
            self._conn.execute(
                "DELETE FROM messages WHERE platform = ? AND scope_id = ? AND external_id = ?",
                (platform, scope_id, clean_ext),
            )
            self._conn.execute(
                "DELETE FROM saved_links WHERE platform = ? AND scope_id = ? AND external_id = ?",
                (platform, scope_id, clean_ext),
            )
            rows = self._conn.execute(
                "SELECT id, storage_rel_path, filename FROM artifacts WHERE platform = ? AND scope_id = ? AND external_id = ?",
                (platform, scope_id, clean_ext),
            ).fetchall()
            for r in rows:
                removed_paths.append(str(r["storage_rel_path"]))
                self._conn.execute("DELETE FROM artifacts WHERE id = ?", (int(r["id"]),))
                self._conn.execute(
                    "DELETE FROM documents WHERE platform = ? AND scope_id = ? AND lower(filename) = lower(?)",
                    (platform, scope_id, str(r["filename"])),
                )
            self._conn.commit()
        return removed_paths

    def list_saved_links(
        self,
        scope_id: str,
        *,
        query: str = "",
        limit: int = 30,
    ) -> list[SavedLink]:
        """List saved URLs strictly inside `platform` + `scope_id`, optionally filtered by keyword/domain."""
        platform = platform_for_scope(scope_id)
        clamped = max(1, min(100, limit))
        q = (query or "").strip().lower()

        with self._lock:
            if q:
                like = f"%{q}%"
                rows = self._conn.execute(
                    """
                    SELECT id, platform, scope_id, url, domain, label, sender_name, external_id, created_at
                    FROM saved_links
                    WHERE platform = ? AND scope_id = ?
                      AND (lower(url) LIKE ? OR lower(domain) LIKE ? OR lower(label) LIKE ? OR lower(sender_name) LIKE ?)
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (platform, scope_id, like, like, like, like, clamped),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, platform, scope_id, url, domain, label, sender_name, external_id, created_at
                    FROM saved_links
                    WHERE platform = ? AND scope_id = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (platform, scope_id, clamped),
                ).fetchall()

        return [
            SavedLink(
                id=int(r["id"]),
                platform=str(r["platform"]),
                scope_id=str(r["scope_id"]),
                url=str(r["url"]),
                domain=str(r["domain"]),
                label=str(r["label"]),
                sender_name=str(r["sender_name"]),
                external_id=str(r["external_id"]),
                created_at=float(r["created_at"]),
            )
            for r in rows
        ]

    def register_artifact(
        self,
        *,
        platform: str,
        scope_id: str,
        filename: str,
        file_type: str,
        mime_type: str,
        size_bytes: int,
        storage_rel_path: str,
        source_type: str = "upload",
        uploaded_by: str = "",
        external_id: str = "",
        timestamp: float | None = None,
    ) -> tuple[int, list[str]]:
        """Insert/replace artifact record strictly inside `platform` + `scope_id`; returns (id, replaced_rel_paths)."""
        expected_platform = platform_for_scope(scope_id)
        if platform.strip().lower() != expected_platform:
            raise ValueError(
                f"Platform mismatch: scope_id '{scope_id}' milik '{expected_platform}', bukan '{platform}'."
            )

        ts = time.time() if timestamp is None else float(timestamp)
        replaced_paths: list[str] = []
        with self._lock:
            old_rows = self._conn.execute(
                "SELECT id, storage_rel_path FROM artifacts WHERE platform = ? AND scope_id = ? AND lower(filename) = lower(?)",
                (expected_platform, scope_id, filename),
            ).fetchall()
            for r in old_rows:
                if str(r["storage_rel_path"]) != storage_rel_path:
                    replaced_paths.append(str(r["storage_rel_path"]))
                self._conn.execute("DELETE FROM artifacts WHERE id = ?", (int(r["id"]),))

            cur = self._conn.execute(
                """
                INSERT INTO artifacts
                    (platform, scope_id, filename, file_type, mime_type, size_bytes, storage_rel_path,
                     source_type, uploaded_by, external_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    expected_platform,
                    scope_id,
                    filename[:180],
                    file_type[:24],
                    mime_type[:120],
                    max(0, int(size_bytes)),
                    storage_rel_path,
                    source_type[:20],
                    uploaded_by[:100],
                    external_id[:120],
                    ts,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid), replaced_paths

    def list_artifacts(
        self,
        scope_id: str,
        *,
        query: str = "",
        limit: int = 30,
    ) -> list[StoredArtifact]:
        """List archived binary artifacts strictly inside `platform` + `scope_id`."""
        platform = platform_for_scope(scope_id)
        clamped = max(1, min(100, limit))
        q = (query or "").strip().lower()

        with self._lock:
            if q:
                like = f"%{q}%"
                rows = self._conn.execute(
                    """
                    SELECT id, platform, scope_id, filename, file_type, mime_type, size_bytes,
                           storage_rel_path, source_type, uploaded_by, external_id, created_at
                    FROM artifacts
                    WHERE platform = ? AND scope_id = ?
                      AND (lower(filename) LIKE ? OR lower(file_type) LIKE ? OR lower(uploaded_by) LIKE ?)
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (platform, scope_id, like, like, like, clamped),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, platform, scope_id, filename, file_type, mime_type, size_bytes,
                           storage_rel_path, source_type, uploaded_by, external_id, created_at
                    FROM artifacts
                    WHERE platform = ? AND scope_id = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (platform, scope_id, clamped),
                ).fetchall()

        return [
            StoredArtifact(
                id=int(r["id"]),
                platform=str(r["platform"]),
                scope_id=str(r["scope_id"]),
                filename=str(r["filename"]),
                file_type=str(r["file_type"]),
                mime_type=str(r["mime_type"]),
                size_bytes=int(r["size_bytes"]),
                storage_rel_path=str(r["storage_rel_path"]),
                source_type=str(r["source_type"]),
                uploaded_by=str(r["uploaded_by"]),
                external_id=str(r["external_id"]),
                created_at=float(r["created_at"]),
            )
            for r in rows
        ]

    def find_artifact(self, scope_id: str, identifier: str) -> StoredArtifact | None:
        """Resolve a single artifact strictly inside `scope_id` by numeric ID, exact filename, or partial filename."""
        platform = platform_for_scope(scope_id)
        key = (identifier or "").strip()
        if not key:
            return None

        with self._lock:
            row = None
            if key.isdigit():
                row = self._conn.execute(
                    """
                    SELECT id, platform, scope_id, filename, file_type, mime_type, size_bytes,
                           storage_rel_path, source_type, uploaded_by, external_id, created_at
                    FROM artifacts
                    WHERE platform = ? AND scope_id = ? AND id = ?
                    """,
                    (platform, scope_id, int(key)),
                ).fetchone()

            if row is None:
                row = self._conn.execute(
                    """
                    SELECT id, platform, scope_id, filename, file_type, mime_type, size_bytes,
                           storage_rel_path, source_type, uploaded_by, external_id, created_at
                    FROM artifacts
                    WHERE platform = ? AND scope_id = ? AND lower(filename) = lower(?)
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (platform, scope_id, key),
                ).fetchone()

            if row is None:
                row = self._conn.execute(
                    """
                    SELECT id, platform, scope_id, filename, file_type, mime_type, size_bytes,
                           storage_rel_path, source_type, uploaded_by, external_id, created_at
                    FROM artifacts
                    WHERE platform = ? AND scope_id = ? AND lower(filename) LIKE lower(?)
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (platform, scope_id, f"%{key}%"),
                ).fetchone()

        if row is None:
            return None
        return StoredArtifact(
            id=int(row["id"]),
            platform=str(row["platform"]),
            scope_id=str(row["scope_id"]),
            filename=str(row["filename"]),
            file_type=str(row["file_type"]),
            mime_type=str(row["mime_type"]),
            size_bytes=int(row["size_bytes"]),
            storage_rel_path=str(row["storage_rel_path"]),
            source_type=str(row["source_type"]),
            uploaded_by=str(row["uploaded_by"]),
            external_id=str(row["external_id"]),
            created_at=float(row["created_at"]),
        )

    def evict_oldest_artifacts_over_quota(self, max_total_bytes: int) -> list[str]:
        """Delete oldest artifact records across the bucket if total stored size exceeds `max_total_bytes`."""
        if max_total_bytes <= 0:
            return []
        evicted_paths: list[str] = []
        with self._lock:
            total_row = self._conn.execute("SELECT COALESCE(SUM(size_bytes), 0) AS total FROM artifacts").fetchone()
            total_bytes = int(total_row["total"]) if total_row else 0
            if total_bytes <= max_total_bytes:
                return []

            rows = self._conn.execute(
                "SELECT id, size_bytes, storage_rel_path FROM artifacts ORDER BY created_at ASC"
            ).fetchall()
            for r in rows:
                if total_bytes <= max_total_bytes:
                    break
                self._conn.execute("DELETE FROM artifacts WHERE id = ?", (int(r["id"]),))
                evicted_paths.append(str(r["storage_rel_path"]))
                total_bytes -= int(r["size_bytes"])
            self._conn.commit()
        return evicted_paths

    def get_recent_messages(self, scope_id: str, *, limit: int = 12) -> list[StoredMessage]:
        platform = platform_for_scope(scope_id)
        clamped = max(1, min(100, limit))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, platform, scope_id, channel_name, author_name, author_id, is_bot, content, created_at, external_id
                FROM messages
                WHERE platform = ? AND scope_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (platform, scope_id, clamped),
            ).fetchall()

        return [
            StoredMessage(
                id=int(r["id"]),
                platform=str(r["platform"]),
                scope_id=str(r["scope_id"]),
                channel_name=str(r["channel_name"]),
                author_name=str(r["author_name"]),
                author_id=str(r["author_id"]),
                is_bot=bool(r["is_bot"]),
                content=str(r["content"]),
                created_at=float(r["created_at"]),
                external_id=str(r["external_id"] or ""),
            )
            for r in reversed(rows)
        ]

    def get_messages_by_timeframe(
        self,
        scope_id: str,
        *,
        today_only: bool = False,
        days: int = 0,
        hours: int = 0,
        limit: int = 200,
        now: float | None = None,
    ) -> list[StoredMessage]:
        """Deterministically fetch messages from today (local TZ) or last N days/hours within ONE strict scope."""
        platform = platform_for_scope(scope_id)
        clamped = max(1, min(500, limit))
        current = time.time() if now is None else float(now)

        if today_only:
            tz = datetime.timezone(datetime.timedelta(hours=self.tz_offset_hours))
            dt_now = datetime.datetime.fromtimestamp(current, tz=tz)
            start_of_day = dt_now.replace(hour=0, minute=0, second=0, microsecond=0)
            since_ts = start_of_day.timestamp()
        elif days > 0:
            since_ts = current - (days * 86400)
        elif hours > 0:
            since_ts = current - (hours * 3600)
        else:
            since_ts = 0.0

        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, platform, scope_id, channel_name, author_name, author_id, is_bot, content, created_at, external_id
                FROM messages
                WHERE platform = ? AND scope_id = ? AND created_at >= ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (platform, scope_id, since_ts, clamped),
            ).fetchall()

        return [
            StoredMessage(
                id=int(r["id"]),
                platform=str(r["platform"]),
                scope_id=str(r["scope_id"]),
                channel_name=str(r["channel_name"]),
                author_name=str(r["author_name"]),
                author_id=str(r["author_id"]),
                is_bot=bool(r["is_bot"]),
                content=str(r["content"]),
                created_at=float(r["created_at"]),
                external_id=str(r["external_id"] or ""),
            )
            for r in reversed(rows)
        ]

    def search_messages(
        self,
        scope_id: str,
        query: str,
        *,
        days: int | None = None,
        limit: int = 8,
        exclude_ids: set[int] | None = None,
        now: float | None = None,
    ) -> list[StoredMessage]:
        """Search past messages strictly inside `scope_id` and its `platform` using SQLite FTS5 BM25."""
        platform = platform_for_scope(scope_id)
        fts_query = _build_fts_query(query)
        if not fts_query:
            return []

        clamped = max(1, min(30, limit))
        current = time.time() if now is None else float(now)
        since_ts = (current - days * 86400) if (days and days > 0) else 0.0
        skip = exclude_ids or set()

        with self._lock:
            try:
                rows = self._conn.execute(
                    """
                    SELECT m.id, m.platform, m.scope_id, m.channel_name, m.author_name,
                           m.author_id, m.is_bot, m.content, m.created_at, m.external_id,
                           bm25(messages_fts) AS rank
                    FROM messages_fts
                    JOIN messages m ON m.id = messages_fts.rowid
                    WHERE messages_fts MATCH ?
                      AND m.platform = ?
                      AND m.scope_id = ?
                      AND m.created_at >= ?
                    ORDER BY rank ASC, m.created_at DESC
                    LIMIT ?
                    """,
                    (fts_query, platform, scope_id, since_ts, clamped + len(skip) + 4),
                ).fetchall()
            except sqlite3.Error as exc:
                logger.warning("FTS5 search_messages gagal untuk '%s': %s", fts_query, exc)
                return []

        results: list[StoredMessage] = []
        for r in rows:
            mid = int(r["id"])
            if mid in skip:
                continue
            results.append(
                StoredMessage(
                    id=mid,
                    platform=str(r["platform"]),
                    scope_id=str(r["scope_id"]),
                    channel_name=str(r["channel_name"]),
                    author_name=str(r["author_name"]),
                    author_id=str(r["author_id"]),
                    is_bot=bool(r["is_bot"]),
                    content=str(r["content"]),
                    created_at=float(r["created_at"]),
                    external_id=str(r["external_id"] or ""),
                )
            )
            if len(results) >= clamped:
                break
        return results

    def index_document(
        self,
        *,
        platform: str,
        scope_id: str,
        filename: str,
        file_type: str,
        uploaded_by: str,
        chunks: list[DocumentChunk],
        summary: str = "",
        page_count: int = 1,
        char_count: int = 0,
        timestamp: float | None = None,
    ) -> int:
        """Index a parsed document strictly under `platform` + `scope_id`."""
        expected_platform = platform_for_scope(scope_id)
        if platform.strip().lower() != expected_platform:
            raise ValueError(
                f"Platform mismatch: scope_id '{scope_id}' milik '{expected_platform}', bukan '{platform}'."
            )

        ts = time.time() if timestamp is None else float(timestamp)
        with self._lock:
            self._conn.execute(
                "DELETE FROM documents WHERE platform = ? AND scope_id = ? AND lower(filename) = lower(?)",
                (expected_platform, scope_id, filename),
            )
            cur = self._conn.execute(
                """
                INSERT INTO documents
                    (platform, scope_id, filename, file_type, uploaded_by, page_count, char_count, chunk_count, summary, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    expected_platform,
                    scope_id,
                    filename[:160],
                    file_type[:20],
                    uploaded_by[:100],
                    page_count,
                    char_count,
                    len(chunks),
                    summary[:500],
                    ts,
                ),
            )
            doc_id = int(cur.lastrowid)
            if chunks:
                self._conn.executemany(
                    """
                    INSERT INTO document_chunks (doc_id, scope_id, filename, section_label, chunk_index, content)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (doc_id, scope_id, filename[:160], ch.section_label[:120], ch.chunk_index, ch.content)
                        for ch in chunks
                    ],
                )
            self._conn.commit()
            return doc_id

    def list_documents(self, scope_id: str, *, limit: int = 25) -> list[StoredDocument]:
        platform = platform_for_scope(scope_id)
        clamped = max(1, min(60, limit))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, platform, scope_id, filename, file_type, uploaded_by,
                       page_count, char_count, chunk_count, summary, created_at
                FROM documents
                WHERE platform = ? AND scope_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (platform, scope_id, clamped),
            ).fetchall()

        return [
            StoredDocument(
                id=int(r["id"]),
                platform=str(r["platform"]),
                scope_id=str(r["scope_id"]),
                filename=str(r["filename"]),
                file_type=str(r["file_type"]),
                uploaded_by=str(r["uploaded_by"]),
                page_count=int(r["page_count"]),
                char_count=int(r["char_count"]),
                chunk_count=int(r["chunk_count"]),
                summary=str(r["summary"]),
                created_at=float(r["created_at"]),
            )
            for r in rows
        ]

    def get_document_chunks(self, scope_id: str, filename: str, *, limit: int = 8) -> list[RetrievedChunk]:
        platform = platform_for_scope(scope_id)
        clamped = max(1, min(25, limit))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT c.filename, c.section_label, c.chunk_index, c.content
                FROM document_chunks c
                JOIN documents d ON d.id = c.doc_id
                WHERE d.platform = ? AND d.scope_id = ? AND c.scope_id = ?
                  AND lower(c.filename) LIKE lower(?)
                ORDER BY c.chunk_index ASC
                LIMIT ?
                """,
                (platform, scope_id, scope_id, f"%{filename.strip()}%", clamped),
            ).fetchall()
        return [
            RetrievedChunk(
                filename=str(r["filename"]),
                section_label=str(r["section_label"]),
                chunk_index=int(r["chunk_index"]),
                content=str(r["content"]),
                score=1.0,
            )
            for r in rows
        ]

    def search_documents(
        self,
        scope_id: str,
        query: str,
        *,
        filename: str = "",
        limit: int = 5,
    ) -> list[RetrievedChunk]:
        """Search indexed document chunks strictly inside `platform` + `scope_id` using FTS5 BM25."""
        platform = platform_for_scope(scope_id)
        fts_query = _build_fts_query(query)
        clamped = max(1, min(15, limit))

        if not fts_query:
            if filename.strip():
                return self.get_document_chunks(scope_id, filename, limit=clamped)
            return []

        with self._lock:
            try:
                if filename.strip():
                    rows = self._conn.execute(
                        """
                        SELECT c.filename, c.section_label, c.chunk_index, c.content,
                               bm25(document_chunks_fts) AS rank
                        FROM document_chunks_fts
                        JOIN document_chunks c ON c.id = document_chunks_fts.rowid
                        JOIN documents d ON d.id = c.doc_id
                        WHERE document_chunks_fts MATCH ?
                          AND d.platform = ?
                          AND d.scope_id = ?
                          AND c.scope_id = ?
                          AND lower(c.filename) LIKE lower(?)
                        ORDER BY rank ASC, c.chunk_index ASC
                        LIMIT ?
                        """,
                        (fts_query, platform, scope_id, scope_id, f"%{filename.strip()}%", clamped),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        """
                        SELECT c.filename, c.section_label, c.chunk_index, c.content,
                               bm25(document_chunks_fts) AS rank
                        FROM document_chunks_fts
                        JOIN document_chunks c ON c.id = document_chunks_fts.rowid
                        JOIN documents d ON d.id = c.doc_id
                        WHERE document_chunks_fts MATCH ?
                          AND d.platform = ?
                          AND d.scope_id = ?
                          AND c.scope_id = ?
                        ORDER BY rank ASC, c.chunk_index ASC
                        LIMIT ?
                        """,
                        (fts_query, platform, scope_id, scope_id, clamped),
                    ).fetchall()
            except sqlite3.Error as exc:
                logger.warning("FTS5 search_documents gagal untuk '%s': %s", fts_query, exc)
                return []

        results = [
            RetrievedChunk(
                filename=str(r["filename"]),
                section_label=str(r["section_label"]),
                chunk_index=int(r["chunk_index"]),
                content=str(r["content"]),
                score=float(-r["rank"]),
            )
            for r in rows
        ]
        if not results and filename.strip():
            return self.get_document_chunks(scope_id, filename, limit=clamped)
        return results

    def build_rag_context(
        self,
        scope_id: str,
        query: str,
        *,
        exclude_message_ids: set[int] | None = None,
        max_msg_hits: int = 4,
        max_doc_hits: int = 4,
        max_chars: int = 5800,
    ) -> str:
        """Build a strictly-scoped RAG context block including full document/artifact & saved-link inventories."""
        blocks: list[str] = []

        # 1. Always expose up-to-date inventory of files/artifacts & links in THIS scope so Yume never misses them
        artifacts = self.list_artifacts(scope_id, limit=25)
        docs = self.list_documents(scope_id, limit=25)
        if artifacts:
            art_lines = [
                f"- #{a.id} `{a.filename}` ({a.file_type.upper()}, {max(1, a.size_bytes // 1024)} KB, oleh {a.uploaded_by or 'Yume'})"
                for a in artifacts
            ]
            blocks.append(f"### Artifact & File Tersimpan di Chat Ini ({len(artifacts)} file)\n" + "\n".join(art_lines))
        elif docs:
            doc_inventory = ", ".join(f"`{d.filename}` ({d.file_type.upper()})" for d in docs)
            blocks.append(f"### Daftar Dokumen Terindeks di Chat Ini ({len(docs)} file)\n{doc_inventory}")

        links = self.list_saved_links(scope_id, limit=18)
        if links:
            link_lines = [
                f"- [{_format_local_ts(lk.created_at, self.tz_offset_hours)}] {lk.sender_name}: {lk.label} -> {lk.url}"
                for lk in links
            ]
            blocks.append(f"### Link Tersimpan di Chat Ini ({len(links)} link)\n" + "\n".join(link_lines))

        # 2. FTS5 retrieval hits for older messages & document chunks
        msg_hits = self.search_messages(
            scope_id,
            query,
            limit=max_msg_hits,
            exclude_ids=exclude_message_ids,
        )
        if msg_hits:
            lines = [
                f"- [{_format_local_ts(m.created_at, self.tz_offset_hours)}] {m.author_name}: {m.content[:320]}"
                for m in msg_hits
            ]
            blocks.append("### Memori Obrolan Relevan (Khusus Chat/Channel Ini)\n" + "\n".join(lines))

        doc_hits = self.search_documents(scope_id, query, limit=max_doc_hits)
        if doc_hits:
            doc_lines = [
                f"- [Dokumen: `{d.filename}` | {d.section_label}]\n  {d.content[:600]}"
                for d in doc_hits
            ]
            blocks.append("### Kutipan Dokumen Terindeks (Khusus Chat/Channel Ini)\n" + "\n".join(doc_lines))

        if not blocks:
            return ""

        combined = (
            "## KONTEKS DATABASE & RAG KHUSUS CHAT/CHANNEL INI\n"
            "Semua daftar file, artifact, link, dan kutipan di bawah BENAR-BENAR ADA di database chat ini dan boleh kamu "
            "gunakan, rangkum, kirim ulang (`send_artifact`), gabungkan (`bundle_artifacts`), atau analisis kapan saja. "
            "Jangan mengarang file/link yang tidak ada di daftar.\n\n"
            + "\n\n".join(blocks)
        )
        return combined[:max_chars]

    def format_messages_transcript(self, messages: list[StoredMessage], *, max_chars: int = 12000) -> str:
        lines = [
            f"[{_format_local_ts(m.created_at, self.tz_offset_hours)}] {m.author_name}: {m.content[:400]}"
            for m in messages
            if m.content.strip()
        ]
        return "\n".join(lines)[:max_chars]
