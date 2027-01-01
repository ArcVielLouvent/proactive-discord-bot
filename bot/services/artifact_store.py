from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import mimetypes
import os
import re
import time
import zipfile
from pathlib import Path
from typing import Any

from pypdf import PdfReader, PdfWriter

from bot.services.file_generator import ALLOWED_EXTENSIONS as RICH_DOC_EXTENSIONS
from bot.services.file_generator import GeneratedFile, create_file_async
from bot.services.rag_memory import RAGMemoryStore, StoredArtifact

logger = logging.getLogger(__name__)

# Native source-code, script, and config extensions preserved with their exact extension (never downgraded to .md!)
CODE_AND_TEXT_EXTENSIONS: dict[str, str] = {
    ".py": "text/x-python; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".cjs": "text/javascript; charset=utf-8",
    ".ts": "text/typescript; charset=utf-8",
    ".tsx": "text/typescript; charset=utf-8",
    ".jsx": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".yaml": "application/x-yaml; charset=utf-8",
    ".yml": "application/x-yaml; charset=utf-8",
    ".sql": "application/sql; charset=utf-8",
    ".sh": "text/x-shellscript; charset=utf-8",
    ".bash": "text/x-shellscript; charset=utf-8",
    ".ps1": "text/plain; charset=utf-8",
    ".bat": "text/plain; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".scss": "text/x-scss; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".java": "text/x-java-source; charset=utf-8",
    ".kt": "text/x-kotlin; charset=utf-8",
    ".c": "text/x-c; charset=utf-8",
    ".cpp": "text/x-c++; charset=utf-8",
    ".cc": "text/x-c++; charset=utf-8",
    ".h": "text/x-c; charset=utf-8",
    ".hpp": "text/x-c++; charset=utf-8",
    ".cs": "text/plain; charset=utf-8",
    ".go": "text/x-go; charset=utf-8",
    ".rs": "text/x-rust; charset=utf-8",
    ".php": "text/x-php; charset=utf-8",
    ".rb": "text/x-ruby; charset=utf-8",
    ".swift": "text/x-swift; charset=utf-8",
    ".r": "text/plain; charset=utf-8",
    ".ini": "text/plain; charset=utf-8",
    ".cfg": "text/plain; charset=utf-8",
    ".toml": "application/toml; charset=utf-8",
    ".env": "text/plain; charset=utf-8",
    ".tex": "application/x-tex; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
}

ALL_GENERATABLE_EXTENSIONS = set(RICH_DOC_EXTENSIONS) | set(CODE_AND_TEXT_EXTENSIONS.keys())

_FENCE_WRAP_RE = re.compile(r"^\s*```[a-zA-Z0-9_+-]*\r?\n(.*?)\r?\n```\s*$", re.DOTALL)
_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._ -]+")


def sanitize_artifact_filename(filename: str, fallback: str = "file.txt") -> str:
    """Sanitize a filename without altering valid code/document extensions."""
    base = os.path.basename((filename or "").strip())
    base = _SAFE_NAME_RE.sub("_", base).strip(". ")
    if not base:
        return fallback
    return base[:150]


def _unwrap_markdown_code_fence(text: str) -> str:
    """If the LLM wrapped raw source code inside ```lang ... ```, strip the outer fences cleanly."""
    raw = text or ""
    match = _FENCE_WRAP_RE.match(raw)
    if match:
        return match.group(1)
    return raw


async def create_any_file_async(
    filename: str,
    content: str = "",
    *,
    title: str | None = None,
    subtitle: str | None = None,
    theme: str | None = None,
    html_content: str | None = None,
    headers: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    sheets: list[dict[str, Any]] | None = None,
    slides: list[dict[str, Any]] | None = None,
    images: list[dict[str, Any]] | None = None,
    charts: list[dict[str, Any]] | None = None,
) -> GeneratedFile:
    """Generate either a rich designed document (.pdf/.docx/.xlsx/.pptx/.html/.md/.csv/.txt)
    OR a native source-code/script/config file (.py/.js/.ts/.json/.yaml/.sql/.sh/etc.) keeping its exact extension.
    """
    safe_name = sanitize_artifact_filename(filename, fallback="dokumen.md")
    ext = Path(safe_name).suffix.lower()

    if ext in CODE_AND_TEXT_EXTENSIONS:
        clean_code = _unwrap_markdown_code_fence(content or "")
        if clean_code and not clean_code.endswith("\n"):
            clean_code += "\n"
        return GeneratedFile(
            filename=safe_name,
            content_bytes=clean_code.encode("utf-8"),
            mime_type=CODE_AND_TEXT_EXTENSIONS[ext],
            engine="code-text",
            theme="",
        )

    return await create_file_async(
        filename=safe_name,
        content=content,
        title=title,
        subtitle=subtitle,
        theme=theme,
        html_content=html_content,
        headers=headers,
        rows=rows,
        sheets=sheets,
        slides=slides,
        images=images,
        charts=charts,
    )


class ScopedArtifactBucket:
    """Zero-RAM-idle local disk bucket for archiving uploaded & generated files strictly isolated per chat scope.

    Files are stored under `<bucket_dir>/<sha256(scope_id)[:16]>/...` with metadata indexed in SQLite
    (`RAGMemoryStore.artifacts`) and automatic oldest-first LRU eviction when total size exceeds `max_total_mb`.
    """

    def __init__(
        self,
        *,
        rag_store: RAGMemoryStore,
        bucket_dir: Path | str = "data/artifacts",
        max_total_mb: int = 250,
        max_single_file_bytes: int = 12 * 1024 * 1024,
    ) -> None:
        self.rag_store = rag_store
        self.bucket_dir = Path(bucket_dir)
        self.max_total_bytes = max(0, int(max_total_mb)) * 1024 * 1024
        self.max_single_file_bytes = max_single_file_bytes
        if self.enabled:
            self.bucket_dir.mkdir(parents=True, exist_ok=True)

    @property
    def enabled(self) -> bool:
        return self.max_total_bytes > 0

    def _scope_folder(self, scope_id: str) -> str:
        return hashlib.sha256(scope_id.encode("utf-8")).hexdigest()[:16]

    def _safe_abs_path(self, rel_path: str) -> Path:
        base = self.bucket_dir.resolve()
        target = (self.bucket_dir / rel_path).resolve()
        target.relative_to(base)  # raises ValueError on traversal
        return target

    def _unlink_rel_paths(self, rel_paths: list[str]) -> None:
        for rel in rel_paths:
            if not rel:
                continue
            try:
                p = self._safe_abs_path(rel)
                p.unlink(missing_ok=True)
            except Exception:
                pass

    def save_artifact(
        self,
        *,
        platform: str,
        scope_id: str,
        filename: str,
        raw_bytes: bytes,
        mime_type: str = "",
        source_type: str = "upload",
        uploaded_by: str = "",
        external_id: str = "",
    ) -> StoredArtifact | None:
        if not self.enabled or not raw_bytes:
            return None
        if len(raw_bytes) > self.max_single_file_bytes:
            logger.info("Artifact '%s' dilewati karena melebihi batas ukuran bucket.", filename)
            return None

        safe_name = sanitize_artifact_filename(filename, fallback="artifact.bin")
        ext = Path(safe_name).suffix.lower()
        file_type = ext.lstrip(".") or "bin"
        resolved_mime = (mime_type or "").split(";", 1)[0].strip() or (
            mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
        )

        scope_dir_name = self._scope_folder(scope_id)
        scope_dir = self.bucket_dir / scope_dir_name
        scope_dir.mkdir(parents=True, exist_ok=True)

        unique_prefix = f"{int(time.time() * 1000)}_{hashlib.md5(raw_bytes[:2048]).hexdigest()[:6]}"
        rel_path = f"{scope_dir_name}/{unique_prefix}_{safe_name}"
        abs_path = self._safe_abs_path(rel_path)

        tmp_path = abs_path.with_suffix(abs_path.suffix + ".tmp")
        tmp_path.write_bytes(raw_bytes)
        os.replace(tmp_path, abs_path)

        art_id, replaced_paths = self.rag_store.register_artifact(
            platform=platform,
            scope_id=scope_id,
            filename=safe_name,
            file_type=file_type,
            mime_type=resolved_mime,
            size_bytes=len(raw_bytes),
            storage_rel_path=rel_path,
            source_type=source_type,
            uploaded_by=uploaded_by,
            external_id=external_id,
        )
        self._unlink_rel_paths(replaced_paths)

        evicted = self.rag_store.evict_oldest_artifacts_over_quota(self.max_total_bytes)
        self._unlink_rel_paths(evicted)

        return StoredArtifact(
            id=art_id,
            platform=platform,
            scope_id=scope_id,
            filename=safe_name,
            file_type=file_type,
            mime_type=resolved_mime,
            size_bytes=len(raw_bytes),
            storage_rel_path=rel_path,
            source_type=source_type,
            uploaded_by=uploaded_by,
            external_id=external_id,
            created_at=time.time(),
        )

    def delete_by_external_id(self, scope_id: str, external_id: str) -> None:
        removed_paths = self.rag_store.delete_message_by_external_id(scope_id, external_id)
        self._unlink_rel_paths(removed_paths)

    def read_artifact(self, scope_id: str, identifier: str) -> tuple[StoredArtifact, bytes] | None:
        art = self.rag_store.find_artifact(scope_id, identifier)
        if art is None:
            return None
        try:
            abs_path = self._safe_abs_path(art.storage_rel_path)
            if not abs_path.is_file():
                return None
            return art, abs_path.read_bytes()
        except Exception as exc:
            logger.warning("Gagal membaca artifact '%s' dari bucket: %s", art.filename, exc)
            return None

    def _resolve_target_artifacts(
        self,
        scope_id: str,
        identifiers: list[str] | None = None,
        *,
        only_pdf: bool = False,
    ) -> list[tuple[StoredArtifact, bytes]]:
        resolved: list[tuple[StoredArtifact, bytes]] = []
        seen_ids: set[int] = set()

        if identifiers:
            for ident in identifiers[:25]:
                found = self.read_artifact(scope_id, str(ident))
                if found is None:
                    continue
                art, data = found
                if art.id in seen_ids:
                    continue
                if only_pdf and art.file_type.lower() != "pdf":
                    continue
                seen_ids.add(art.id)
                resolved.append((art, data))
            return resolved

        # If no explicit list provided, gather all stored artifacts in chronological order (oldest -> newest)
        all_arts = list(reversed(self.rag_store.list_artifacts(scope_id, limit=30)))
        for art in all_arts:
            if only_pdf and art.file_type.lower() != "pdf":
                continue
            try:
                abs_path = self._safe_abs_path(art.storage_rel_path)
                if abs_path.is_file():
                    resolved.append((art, abs_path.read_bytes()))
            except Exception:
                continue
        return resolved

    def merge_pdfs(
        self,
        *,
        platform: str,
        scope_id: str,
        identifiers: list[str] | None = None,
        output_filename: str = "gabungan_dokumen.pdf",
    ) -> tuple[GeneratedFile, list[str], list[str]]:
        """Merge multiple archived PDFs strictly from this scope into one combined PDF."""
        targets = self._resolve_target_artifacts(scope_id, identifiers, only_pdf=True)
        if not targets:
            raise ValueError("Tidak ada file PDF tersimpan yang cocok di bucket chat ini untuk digabungkan.")

        writer = PdfWriter()
        merged_names: list[str] = []
        skipped_names: list[str] = []

        for art, data in targets:
            try:
                reader = PdfReader(io.BytesIO(data))
                if reader.is_encrypted:
                    try:
                        reader.decrypt("")
                    except Exception:
                        skipped_names.append(f"{art.filename} (terenkripsi)")
                        continue
                for page in reader.pages:
                    writer.add_page(page)
                merged_names.append(art.filename)
            except Exception as exc:
                skipped_names.append(f"{art.filename} ({exc})")

        if not merged_names:
            raise ValueError("Semua file PDF kandidat gagal dibaca saat penggabungan.")

        out_buf = io.BytesIO()
        writer.write(out_buf)
        pdf_bytes = out_buf.getvalue()

        safe_out = sanitize_artifact_filename(output_filename or "gabungan_dokumen.pdf", fallback="gabungan_dokumen.pdf")
        if not safe_out.lower().endswith(".pdf"):
            safe_out = f"{Path(safe_out).stem}.pdf"

        self.save_artifact(
            platform=platform,
            scope_id=scope_id,
            filename=safe_out,
            raw_bytes=pdf_bytes,
            mime_type="application/pdf",
            source_type="generated",
            uploaded_by="Yume",
        )
        return (
            GeneratedFile(
                filename=safe_out,
                content_bytes=pdf_bytes,
                mime_type="application/pdf",
                engine="pypdf-merge",
                theme="",
            ),
            merged_names,
            skipped_names,
        )

    def zip_artifacts(
        self,
        *,
        platform: str,
        scope_id: str,
        identifiers: list[str] | None = None,
        output_filename: str = "arsip_dokumen.zip",
    ) -> tuple[GeneratedFile, list[str]]:
        """Bundle multiple archived files strictly from this scope into one ZIP archive."""
        targets = self._resolve_target_artifacts(scope_id, identifiers, only_pdf=False)
        if not targets:
            raise ValueError("Tidak ada file tersimpan di bucket chat ini untuk dikemas menjadi ZIP.")

        out_buf = io.BytesIO()
        included: list[str] = []
        used_arcnames: set[str] = set()
        with zipfile.ZipFile(out_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for art, data in targets:
                arcname = art.filename
                if arcname in used_arcnames:
                    arcname = f"{art.id}_{arcname}"
                used_arcnames.add(arcname)
                zf.writestr(arcname, data)
                included.append(art.filename)

        zip_bytes = out_buf.getvalue()
        safe_out = sanitize_artifact_filename(output_filename or "arsip_dokumen.zip", fallback="arsip_dokumen.zip")
        if not safe_out.lower().endswith(".zip"):
            safe_out = f"{Path(safe_out).stem}.zip"

        self.save_artifact(
            platform=platform,
            scope_id=scope_id,
            filename=safe_out,
            raw_bytes=zip_bytes,
            mime_type="application/zip",
            source_type="generated",
            uploaded_by="Yume",
        )
        return (
            GeneratedFile(
                filename=safe_out,
                content_bytes=zip_bytes,
                mime_type="application/zip",
                engine="zip-bundle",
                theme="",
            ),
            included,
        )

    async def merge_pdfs_async(self, **kwargs: Any) -> tuple[GeneratedFile, list[str], list[str]]:
        return await asyncio.to_thread(self.merge_pdfs, **kwargs)

    async def zip_artifacts_async(self, **kwargs: Any) -> tuple[GeneratedFile, list[str]]:
        return await asyncio.to_thread(self.zip_artifacts, **kwargs)
