from __future__ import annotations

import asyncio
import io
import logging
import re
import shutil
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx
import yaml

logger = logging.getLogger(__name__)

_FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", re.DOTALL)
_TEXT_RESOURCE_EXTENSIONS = {
    ".md",
    ".txt",
    ".py",
    ".js",
    ".ts",
    ".json",
    ".yaml",
    ".yml",
    ".sh",
    ".css",
    ".html",
    ".xml",
    ".csv",
}
_MAX_EXTRACT_FILE_BYTES = 2 * 1024 * 1024  # 2 MB per file cap (keeps GCP e2-micro disk lean)

# Deterministic routing rules to guarantee synced/local skills are actually loaded for matching tasks
_SKILL_TRIGGERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "structured-learning",
        (
            "ajarin",
            "ajari",
            "ajarkan",
            "belajar",
            "les ",
            "kursus",
            "kurikulum",
            "materi ",
            "pelajaran",
            "bahasa jepang",
            "kanji",
            "hiragana",
            "katakana",
            "jlpt",
            "hangul",
            "aksara",
            "teach me",
            "tutor",
            "study plan",
            "latihan soal",
        ),
    ),
    ("pdf", (".pdf", " pdf", "pdf ", "laporan", "makalah", "ebook", "e-book", "brosur", "modul", "dokumen riset")),
    ("docx", (".docx", "docx", " word", "ms word", "proposal", "surat resmi", "undangan", "notulen", "kontrak")),
    ("pptx", (".pptx", "pptx", "powerpoint", "slide", "presentasi", "pitch deck", "deck")),
    ("xlsx", (".xlsx", "xlsx", "excel", "spreadsheet", "anggaran", "budget", "keuangan", "tracker")),
    (
        "theme-factory",
        ("desain", "design", "menarik", "estetik", "cantik", "visual", "tema", "warna", "layout", "infografis"),
    ),
    ("canvas-design", ("poster", "flyer", "infografis", "desain menarik")),
    ("frontend-design", (".html", "landing page", "halaman web", "ui ", "web page", "website")),
    ("doc-coauthoring", ("proposal", "spesifikasi", "spec", "prd", "rfc", "whitepaper")),
    ("internal-comms", ("pengumuman", "announcement", "memo", "newsletter", "status update")),
    ("brainstorming", ("brainstorm", "ide proyek", "cari ide", "konsep")),
    ("systematic-debugging", ("debug", "error ini", "kenapa bug", "troubleshoot")),
)


@dataclass(frozen=True)
class SkillSource:
    owner: str
    repo: str
    branch: str = "main"
    subdir: str = "skills"

    @property
    def repo_slug(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def cache_key(self) -> str:
        safe_owner = re.sub(r"[^a-zA-Z0-9_.-]+", "_", self.owner)
        safe_repo = re.sub(r"[^a-zA-Z0-9_.-]+", "_", self.repo)
        return f"{safe_owner}__{safe_repo}"

    @property
    def tarball_url(self) -> str:
        return f"https://codeload.github.com/{self.owner}/{self.repo}/tar.gz/refs/heads/{self.branch}"

    @property
    def github_url(self) -> str:
        if self.subdir:
            return f"https://github.com/{self.owner}/{self.repo}/tree/{self.branch}/{self.subdir}"
        return f"https://github.com/{self.owner}/{self.repo}/tree/{self.branch}"


@dataclass(frozen=True)
class SkillMetadata:
    skill_id: str
    name: str
    description: str
    source_repo: str
    source_url: str
    skill_dir: Path
    skill_md_path: Path
    resources: tuple[str, ...] = ()


def parse_skill_source(spec: str) -> SkillSource:
    """Parse specs like 'anthropics/skills@main:skills' or 'https://github.com/anthropics/skills'."""
    raw = (spec or "").strip()
    if not raw:
        raise ValueError("Spesifikasi repo skill tidak boleh kosong.")

    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        if parsed.netloc.lower() not in {"github.com", "www.github.com"}:
            raise ValueError(f"URL repo harus berasal dari github.com: {raw}")
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if len(parts) < 2:
            raise ValueError(f"URL GitHub tidak valid: {raw}")
        owner, repo = parts[0], parts[1].removesuffix(".git")
        branch = "main"
        subdir = "skills"
        if len(parts) >= 4 and parts[2] == "tree":
            branch = parts[3]
            subdir = "/".join(parts[4:])
        return SkillSource(owner=owner, repo=repo, branch=branch, subdir=subdir.strip("/"))

    subdir = "skills"
    if ":" in raw:
        repo_part, subdir = raw.split(":", 1)
    else:
        repo_part = raw

    branch = "main"
    if "@" in repo_part:
        slug_part, branch = repo_part.split("@", 1)
    else:
        slug_part = repo_part

    slug_pieces = [p for p in slug_part.strip("/").split("/") if p]
    if len(slug_pieces) != 2:
        raise ValueError(f"Format repo skill tidak valid (gunakan owner/repo@branch:subdir): {spec}")

    return SkillSource(
        owner=slug_pieces[0].strip(),
        repo=slug_pieces[1].strip().removesuffix(".git"),
        branch=branch.strip() or "main",
        subdir=subdir.strip().strip("/"),
    )


def parse_skill_markdown(raw_text: str, fallback_name: str) -> tuple[str, str, str]:
    """Parse Agent Skills SKILL.md YAML frontmatter and body safely."""
    text = (raw_text or "").lstrip("\ufeff")
    match = _FRONTMATTER_RE.match(text)
    if not match:
        first_line = next((ln.strip("# ").strip() for ln in text.splitlines() if ln.strip()), "")
        return fallback_name, first_line[:240] or f"Skill {fallback_name}", text.strip()

    frontmatter_raw, body = match.group(1), match.group(2).strip()
    name = fallback_name
    description = ""

    try:
        parsed = yaml.safe_load(frontmatter_raw)
        if isinstance(parsed, dict):
            if parsed.get("name"):
                name = str(parsed["name"]).strip()
            if parsed.get("description"):
                description = " ".join(str(parsed["description"]).split())
    except yaml.YAMLError:
        for line in frontmatter_raw.splitlines():
            if line.lower().startswith("name:"):
                name = line.split(":", 1)[1].strip().strip("\"'") or name
            elif line.lower().startswith("description:"):
                description = line.split(":", 1)[1].strip().strip("\"'")

    if not description:
        first_body = next((ln.strip("# ").strip() for ln in body.splitlines() if ln.strip()), "")
        description = first_body[:240] or f"Skill {name}"

    return name, description, body


def extract_skills_from_tarball(tar_bytes: bytes, target_dir: Path, subdir: str = "skills") -> int:
    """Safely extract only the skills subdirectory from a GitHub tar.gz archive."""
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = target_dir.parent / f".tmp_{target_dir.name}_{int(time.time() * 1000)}"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    normalized_subdir = subdir.strip("/")
    prefix_match = f"{normalized_subdir}/" if normalized_subdir else ""
    extracted_files = 0

    try:
        tmp_resolved = tmp_dir.resolve()
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as archive:
            for member in archive.getmembers():
                if not member.isfile() or member.size > _MAX_EXTRACT_FILE_BYTES:
                    continue

                member_parts = Path(member.name).parts
                if len(member_parts) < 2:
                    continue

                rel_after_root = "/".join(member_parts[1:])
                if prefix_match:
                    if not rel_after_root.startswith(prefix_match):
                        continue
                    rel_inside = rel_after_root[len(prefix_match) :]
                else:
                    rel_inside = rel_after_root

                if not rel_inside or rel_inside.startswith("/") or ".." in Path(rel_inside).parts:
                    continue

                dest_path = (tmp_dir / rel_inside).resolve()
                try:
                    dest_path.relative_to(tmp_resolved)
                except ValueError:
                    continue

                dest_path.parent.mkdir(parents=True, exist_ok=True)
                extracted_stream = archive.extractfile(member)
                if extracted_stream is None:
                    continue
                with extracted_stream, dest_path.open("wb") as out_fp:
                    shutil.copyfileobj(extracted_stream, out_fp)
                extracted_files += 1

        if target_dir.exists():
            shutil.rmtree(target_dir)
        tmp_dir.rename(target_dir)
        return extracted_files
    except Exception:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def _collect_resources(skill_dir: Path) -> tuple[str, ...]:
    resources: list[str] = []
    for path in sorted(skill_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(skill_dir).as_posix()
        if rel in {"SKILL.md", "LICENSE.txt", "LICENSE"} or rel.startswith("."):
            continue
        if path.suffix.lower() in _TEXT_RESOURCE_EXTENSIONS:
            resources.append(rel)
    return tuple(resources[:40])


class SkillRegistry:
    """Loads, caches, syncs, and auto-routes Agent Skills (SKILL.md) from public GitHub repos & local dir."""

    def __init__(
        self,
        *,
        sources: tuple[str, ...] = ("anthropics/skills@main:skills", "obra/superpowers@main:skills"),
        cache_dir: Path | str = "data/skills",
        local_dir: Path | str = "skills",
        cache_ttl_seconds: int = 86400,
        github_token: str = "",
        timeout: float = 30.0,
    ) -> None:
        self.sources: tuple[SkillSource, ...] = tuple(parse_skill_source(s) for s in sources if s.strip())
        self.cache_dir = Path(cache_dir)
        self.local_dir = Path(local_dir)
        self.cache_ttl_seconds = cache_ttl_seconds
        self.github_token = github_token.strip()
        self.timeout = timeout
        self._skills: dict[str, SkillMetadata] = {}

    @property
    def count(self) -> int:
        return len(self._skills)

    def _register_skill_dir(self, skill_md: Path, *, source_repo: str, source_url: str) -> None:
        skill_dir = skill_md.parent
        fallback_name = skill_dir.name
        try:
            raw_text = skill_md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return

        name, description, _ = parse_skill_markdown(raw_text, fallback_name=fallback_name)
        base_id = re.sub(r"[^a-zA-Z0-9_.-]+", "-", name.lower()).strip("-") or fallback_name.lower()
        skill_id = base_id
        if skill_id in self._skills and self._skills[skill_id].source_repo != source_repo:
            skill_id = f"{source_repo}:{base_id}"

        resources = _collect_resources(skill_dir)
        self._skills[skill_id] = SkillMetadata(
            skill_id=skill_id,
            name=name,
            description=description,
            source_repo=source_repo,
            source_url=source_url,
            skill_dir=skill_dir,
            skill_md_path=skill_md,
            resources=resources,
        )

    def load_from_disk(self) -> int:
        """Scan local skills and cached GitHub skill repos into memory."""
        self._skills.clear()

        if self.local_dir.is_dir():
            for skill_md in sorted(self.local_dir.glob("*/SKILL.md")):
                self._register_skill_dir(skill_md, source_repo="local", source_url="local")

        for src in self.sources:
            repo_dir = self.cache_dir / src.cache_key
            if not repo_dir.is_dir():
                continue
            for skill_md in sorted(repo_dir.rglob("SKILL.md")):
                rel_folder = skill_md.parent.relative_to(repo_dir).as_posix()
                url = f"{src.github_url}/{rel_folder}" if rel_folder != "." else src.github_url
                self._register_skill_dir(skill_md, source_repo=src.repo_slug, source_url=url)

        return len(self._skills)

    def _is_cache_fresh(self, repo_dir: Path) -> bool:
        marker = repo_dir / ".synced_at"
        if not marker.is_file():
            return False
        try:
            synced_at = float(marker.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return False
        has_skills = any(repo_dir.rglob("SKILL.md"))
        return has_skills and (time.time() - synced_at) < self.cache_ttl_seconds

    async def sync(self, *, force: bool = False) -> dict[str, str]:
        """Download and extract skills from configured public GitHub repos."""
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        headers = {"User-Agent": "YumeDiscordBot/1.0"}
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"

        results: dict[str, str] = {}
        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True, headers=headers) as client:
            for src in self.sources:
                repo_dir = self.cache_dir / src.cache_key
                if not force and self._is_cache_fresh(repo_dir):
                    results[src.repo_slug] = "cached"
                    continue

                try:
                    resp = await client.get(src.tarball_url)
                    resp.raise_for_status()
                    file_count = await asyncio.to_thread(
                        extract_skills_from_tarball,
                        resp.content,
                        repo_dir,
                        src.subdir,
                    )
                    (repo_dir / ".synced_at").write_text(str(time.time()), encoding="utf-8")
                    skill_count = sum(1 for _ in repo_dir.rglob("SKILL.md"))
                    results[src.repo_slug] = f"synced ({skill_count} skills, {file_count} files)"
                    logger.info("Skill repo disinkronkan: %s -> %s", src.repo_slug, results[src.repo_slug])
                except Exception as exc:
                    results[src.repo_slug] = f"error: {exc}"
                    logger.warning("Gagal sinkronisasi skill repo %s: %s", src.repo_slug, exc)

        self.load_from_disk()
        return results

    def list_skills(self, query: str = "") -> list[SkillMetadata]:
        skills = list(self._skills.values())
        q = (query or "").strip().lower()
        if not q:
            return skills
        tokens = [tok for tok in re.split(r"\s+", q) if tok]
        matched: list[SkillMetadata] = []
        for sk in skills:
            haystack = f"{sk.skill_id} {sk.name} {sk.description} {sk.source_repo}".lower()
            if all(tok in haystack for tok in tokens):
                matched.append(sk)
        return matched

    def get_skill(self, name_or_id: str) -> SkillMetadata | None:
        key = (name_or_id or "").strip().lower()
        if not key:
            return None
        if key in self._skills:
            return self._skills[key]
        for sk in self._skills.values():
            if sk.name.lower() == key or sk.skill_id.endswith(f":{key}"):
                return sk
        return None

    def detect_relevant_skills(self, user_text: str, *, max_skills: int = 2) -> list[str]:
        """Deterministically detect matching loaded skills so the LLM cannot silently skip them."""
        lower = f" {(user_text or '').lower()} "
        selected: list[str] = []

        for skill_id in self._skills:
            if re.search(rf"\b{re.escape(skill_id)}\b", lower) and skill_id not in selected:
                selected.append(skill_id)
                if len(selected) >= max_skills:
                    return selected

        for skill_id, keywords in _SKILL_TRIGGERS:
            if skill_id not in self._skills or skill_id in selected:
                continue
            if any(kw in lower for kw in keywords):
                selected.append(skill_id)
                if len(selected) >= max_skills:
                    return selected

        return selected

    def load_skill_instructions(self, name_or_id: str, max_chars: int = 12000) -> str:
        skill = self.get_skill(name_or_id)
        if skill is None:
            available = ", ".join(sorted(self._skills.keys())[:25])
            return f"Skill `{name_or_id}` tidak ditemukan. Skill tersedia: {available or '(belum ada)'}"

        raw_text = skill.skill_md_path.read_text(encoding="utf-8", errors="replace")
        _, description, body = parse_skill_markdown(raw_text, fallback_name=skill.name)
        body_trimmed = body[:max_chars]
        if len(body) > max_chars:
            body_trimmed += "\n\n...(instruksi dipotong; gunakan read_skill_resource jika butuh detail)"

        resource_block = ", ".join(skill.resources[:20]) if skill.resources else "(tidak ada file tambahan)"
        return (
            f"### Skill Aktif: {skill.name} (`{skill.skill_id}`)\n"
            f"Sumber: {skill.source_repo} ({skill.source_url})\n"
            f"Deskripsi: {description}\n"
            f"File pendukung tersedia (`read_skill_resource`): {resource_block}\n"
            f"Adaptasi Eksekusi Yume (PENTING): Terapkan standar desain, tipografi, struktur, dan kualitas dari "
            f"skill ini menggunakan tool yang sesuai (`create_study_card` untuk kartu Kanji/aksara/konsep, "
            f"`search_images`/`display_web_images` untuk gambar web, dan `generate_file` dengan `html_content` "
            f"HTML+CSS penuh untuk `.pdf`/`.html`, `theme`, `images`, `charts`, `slides`, `sheets`).\n\n"
            f"---\n{body_trimmed}"
        )

    def build_preloaded_skills_prompt(self, skill_ids: list[str], max_chars_each: int = 4500) -> str:
        blocks: list[str] = []
        for sid in skill_ids:
            if self.get_skill(sid) is not None:
                blocks.append(self.load_skill_instructions(sid, max_chars=max_chars_each))
        if not blocks:
            return ""
        return (
            "## INSTRUKSI SKILL YANG SUDAH DIMUAT OTOMATIS UNTUK TUGAS INI\n"
            "Ikuti standar dan prinsip kualitas dari skill berikut:\n\n"
            + "\n\n".join(blocks)
        )

    def read_skill_resource(self, name_or_id: str, relative_path: str, max_chars: int = 10000) -> str:
        skill = self.get_skill(name_or_id)
        if skill is None:
            return f"Skill `{name_or_id}` tidak ditemukan."

        clean_rel = (relative_path or "").strip().lstrip("/")
        if not clean_rel or ".." in Path(clean_rel).parts:
            return "Path file resource tidak valid (path traversal diblokir)."

        base_resolved = skill.skill_dir.resolve()
        target = (skill.skill_dir / clean_rel).resolve()
        try:
            target.relative_to(base_resolved)
        except ValueError:
            return "Akses file di luar direktori skill diblokir."

        if not target.is_file():
            return f"File `{clean_rel}` tidak ditemukan di skill `{skill.skill_id}`."

        content = target.read_text(encoding="utf-8", errors="replace")
        if len(content) > max_chars:
            return content[:max_chars] + "\n...(dipotong)"
        return content

    def build_catalog_prompt(self, max_skills: int = 50) -> str:
        if not self._skills:
            return ""
        lines = [
            "Daftar Skill Terintegrasi (panggil `load_skill` untuk skill lain yang belum dimuat otomatis):"
        ]
        for sk in list(self._skills.values())[:max_skills]:
            short_desc = sk.description[:150]
            if len(sk.description) > 150:
                short_desc = short_desc.rstrip() + "..."
            lines.append(f"- `{sk.skill_id}` [{sk.source_repo}]: {short_desc}")
        return "\n".join(lines)
