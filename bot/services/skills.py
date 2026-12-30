from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import httpx
import yaml

logger = logging.getLogger(__name__)

_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)


@dataclass(frozen=True)
class SkillRepoSpec:
    owner: str
    repo: str
    branch: str = "main"
    subdir: str = "skills"

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def spec_str(self) -> str:
        return f"{self.owner}/{self.repo}:{self.branch}:{self.subdir}"


@dataclass(frozen=True)
class SkillEntry:
    name: str
    description: str
    repo: str
    branch: str
    skill_dir: str
    instructions: str
    resource_files: tuple[str, ...] = ()

    @property
    def qualified_name(self) -> str:
        return f"{self.repo}:{self.name}"

    @property
    def github_url(self) -> str:
        return f"https://github.com/{self.repo}/tree/{self.branch}/{self.skill_dir}"


def parse_repo_spec(raw: str) -> SkillRepoSpec:
    """Parse 'owner/repo[:branch[:subdir]]' into a validated SkillRepoSpec."""
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValueError("Spesifikasi repo skill tidak boleh kosong.")

    # Allow full GitHub URLs like https://github.com/anthropics/skills
    cleaned = re.sub(r"^https?://github\.com/", "", cleaned).rstrip("/")
    parts = cleaned.split(":")
    repo_part = parts[0].strip()
    branch = parts[1].strip() if len(parts) >= 2 and parts[1].strip() else "main"
    subdir = parts[2].strip().strip("/") if len(parts) >= 3 else "skills"

    if "/" not in repo_part:
        raise ValueError(f"Format repo tidak valid `{raw}`. Gunakan `owner/repo` atau `owner/repo:branch:subdir`.")

    owner, repo = repo_part.split("/", 1)
    owner, repo = owner.strip(), repo.strip()
    if not _REPO_SEGMENT_RE.match(owner) or not _REPO_SEGMENT_RE.match(repo):
        raise ValueError(f"Nama owner/repo mengandung karakter tidak valid: `{repo_part}`.")
    if not _REPO_SEGMENT_RE.match(branch.replace("/", "_")):
        raise ValueError(f"Nama branch tidak valid: `{branch}`.")

    return SkillRepoSpec(owner=owner, repo=repo, branch=branch, subdir=subdir)


def parse_skill_markdown(raw_markdown: str, *, fallback_name: str) -> tuple[str, str, str]:
    """Parse Agent Skills SKILL.md YAML frontmatter and body safely."""
    text = (raw_markdown or "").replace("\r\n", "\n").lstrip("\ufeff")
    name = fallback_name.strip()
    description = ""
    body = text.strip()

    match = _FRONTMATTER_RE.match(text)
    if match:
        fm_raw, body_raw = match.group(1), match.group(2)
        body = body_raw.strip()
        meta: dict[str, Any] = {}
        try:
            loaded = yaml.safe_load(fm_raw)
            if isinstance(loaded, dict):
                meta = loaded
        except yaml.YAMLError:
            # Fallback line-by-line parser for community SKILL.md files with unquoted colons
            for line in fm_raw.splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    key = k.strip().lower()
                    val = v.strip().strip('"').strip("'")
                    if key in {"name", "description"} and val:
                        meta[key] = val

        if isinstance(meta.get("name"), str) and meta["name"].strip():
            name = meta["name"].strip()
        if isinstance(meta.get("description"), str) and meta["description"].strip():
            description = " ".join(meta["description"].split())

    if not description:
        for line in body.splitlines():
            stripped = line.strip().lstrip("#").strip()
            if stripped and not stripped.startswith("---"):
                description = stripped[:200]
                break

    return name, description or f"Skill {name}", body


def sanitize_resource_path(resource_path: str) -> str:
    """Validate relative resource path inside a skill folder against path traversal."""
    raw = (resource_path or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/"):
        raise ValueError("Path resource harus berupa path relatif di dalam direktori skill.")
    pure = PurePosixPath(raw)
    if ".." in pure.parts:
        raise ValueError("Path traversal (`..`) tidak diizinkan.")
    return str(pure)


class SkillRegistry:
    """Syncs, caches, searches, and loads Agent Skills directly from public GitHub repositories."""

    def __init__(
        self,
        *,
        repo_specs: tuple[str, ...],
        cache_dir: str = ".skills_cache",
        cache_ttl_seconds: int = 86400,
        github_token: str = "",
        timeout: float = 15.0,
    ) -> None:
        self.repos: list[SkillRepoSpec] = []
        for raw in repo_specs:
            try:
                self.repos.append(parse_repo_spec(raw))
            except ValueError as exc:
                logger.warning("Mengabaikan SKILL_REPOS tidak valid `%s`: %s", raw, exc)

        self.cache_dir = Path(cache_dir)
        self.cache_ttl_seconds = cache_ttl_seconds
        self.github_token = github_token.strip()
        self.timeout = timeout

        self._skills_by_qualified: dict[str, SkillEntry] = {}
        self._skills_by_name: dict[str, SkillEntry] = {}
        self._last_sync_at: float = 0.0
        self._lock = asyncio.Lock()

    @property
    def cache_file(self) -> Path:
        return self.cache_dir / "skills_index.json"

    def _github_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "YumeDiscordBot/1.0 (+https://github.com/ArcVielLouvent/proactive-discord-bot)",
        }
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"
        return headers

    def _index_skills(self, entries: list[SkillEntry]) -> None:
        self._skills_by_qualified.clear()
        self._skills_by_name.clear()
        for entry in entries:
            self._skills_by_qualified[entry.qualified_name.lower()] = entry
            short_key = entry.name.lower()
            if short_key not in self._skills_by_name:
                self._skills_by_name[short_key] = entry

    def _load_disk_cache(self) -> bool:
        if not self.cache_file.is_file():
            return False
        try:
            payload = json.loads(self.cache_file.read_text(encoding="utf-8"))
            cached_repos = payload.get("repos", [])
            expected_repos = [r.spec_str for r in self.repos]
            if cached_repos != expected_repos:
                return False

            entries = [
                SkillEntry(
                    name=item["name"],
                    description=item["description"],
                    repo=item["repo"],
                    branch=item["branch"],
                    skill_dir=item["skill_dir"],
                    instructions=item["instructions"],
                    resource_files=tuple(item.get("resource_files", [])),
                )
                for item in payload.get("skills", [])
            ]
            self._index_skills(entries)
            self._last_sync_at = float(payload.get("synced_at", 0.0))
            return bool(entries)
        except Exception as exc:
            logger.warning("Gagal membaca cache skill lokal: %s", exc)
            return False

    def _save_disk_cache(self, entries: list[SkillEntry]) -> None:
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "synced_at": time.time(),
                "repos": [r.spec_str for r in self.repos],
                "skills": [
                    {**asdict(entry), "resource_files": list(entry.resource_files)}
                    for entry in entries
                ],
            }
            self.cache_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            logger.warning("Gagal menyimpan cache skill lokal: %s", exc)

    async def _sync_single_repo(self, client: httpx.AsyncClient, spec: SkillRepoSpec) -> list[SkillEntry]:
        tree_url = f"https://api.github.com/repos/{spec.owner}/{spec.repo}/git/trees/{spec.branch}"
        resp = await client.get(tree_url, params={"recursive": "1"}, headers=self._github_headers())
        resp.raise_for_status()
        tree = resp.json().get("tree", [])

        prefix = f"{spec.subdir}/" if spec.subdir else ""
        skill_md_paths: list[tuple[str, str]] = []
        all_blobs: list[str] = []

        for item in tree:
            if item.get("type") != "blob":
                continue
            path = str(item.get("path", ""))
            if prefix and not path.startswith(prefix):
                continue
            all_blobs.append(path)
            if path.endswith("/SKILL.md") or path == "SKILL.md":
                skill_dir = str(PurePosixPath(path).parent)
                skill_md_paths.append((skill_dir, path))

        if not skill_md_paths:
            return []

        # Map supplementary files per skill directory from the same tree response (0 extra API calls)
        resources_by_dir: dict[str, list[str]] = {sdir: [] for sdir, _ in skill_md_paths}
        for blob in all_blobs:
            for sdir in resources_by_dir:
                sdir_prefix = f"{sdir}/" if sdir != "." else ""
                if blob.startswith(sdir_prefix) and not blob.endswith("/SKILL.md") and blob != "SKILL.md":
                    rel = blob[len(sdir_prefix):]
                    if rel:
                        resources_by_dir[sdir].append(rel)

        sem = asyncio.Semaphore(8)

        async def _fetch_skill(skill_dir: str, md_path: str) -> SkillEntry | None:
            raw_url = f"https://raw.githubusercontent.com/{spec.owner}/{spec.repo}/{spec.branch}/{md_path}"
            async with sem:
                try:
                    raw_resp = await client.get(raw_url)
                    raw_resp.raise_for_status()
                except Exception as exc:
                    logger.debug("Gagal unduh %s: %s", raw_url, exc)
                    return None

            fallback_name = PurePosixPath(skill_dir).name if skill_dir != "." else spec.repo
            name, desc, body = parse_skill_markdown(raw_resp.text, fallback_name=fallback_name)
            return SkillEntry(
                name=name,
                description=desc,
                repo=spec.full_name,
                branch=spec.branch,
                skill_dir=skill_dir,
                instructions=body,
                resource_files=tuple(sorted(resources_by_dir.get(skill_dir, []))[:25]),
            )

        fetched = await asyncio.gather(*[_fetch_skill(sdir, path) for sdir, path in skill_md_paths])
        return [entry for entry in fetched if entry is not None]

    async def sync(self, *, force: bool = False) -> dict[str, int]:
        """Sync skills from all configured public GitHub repos with disk-cache fallback."""
        async with self._lock:
            if not force:
                if self._skills_by_qualified and (time.time() - self._last_sync_at) < self.cache_ttl_seconds:
                    return self.repo_counts()
                if self._load_disk_cache() and (time.time() - self._last_sync_at) < self.cache_ttl_seconds:
                    logger.info("Skill dimuat dari cache lokal: %d skill", len(self._skills_by_qualified))
                    return self.repo_counts()

            all_entries: list[SkillEntry] = []
            counts: dict[str, int] = {}

            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
                for spec in self.repos:
                    try:
                        entries = await self._sync_single_repo(client, spec)
                        all_entries.extend(entries)
                        counts[spec.full_name] = len(entries)
                        logger.info("Sinkronisasi skill %s: %d skill", spec.full_name, len(entries))
                    except Exception as exc:
                        counts[spec.full_name] = 0
                        logger.warning("Gagal sinkronisasi repo skill %s: %s", spec.full_name, exc)

            if all_entries:
                self._index_skills(all_entries)
                self._last_sync_at = time.time()
                self._save_disk_cache(all_entries)
            elif not self._skills_by_qualified:
                # Fall back to stale cache if GitHub is temporarily unreachable
                self._load_disk_cache()

            return counts

    async def add_repo(self, raw_spec: str) -> tuple[SkillRepoSpec, int]:
        spec = parse_repo_spec(raw_spec)
        if not any(existing.full_name.lower() == spec.full_name.lower() for existing in self.repos):
            self.repos.append(spec)
        counts = await self.sync(force=True)
        return spec, counts.get(spec.full_name, 0)

    def repo_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {r.full_name: 0 for r in self.repos}
        for entry in self._skills_by_qualified.values():
            counts[entry.repo] = counts.get(entry.repo, 0) + 1
        return counts

    def all_skills(self) -> list[SkillEntry]:
        return list(self._skills_by_qualified.values())

    def get_skill(self, skill_name: str) -> SkillEntry | None:
        key = (skill_name or "").strip().lower()
        if not key:
            return None
        if key in self._skills_by_qualified:
            return self._skills_by_qualified[key]
        if key in self._skills_by_name:
            return self._skills_by_name[key]
        # Partial fallback match
        for entry in self._skills_by_qualified.values():
            if entry.name.lower() == key or entry.qualified_name.lower().endswith(f":{key}"):
                return entry
        return None

    def search_skills(self, query: str = "", limit: int = 20) -> list[SkillEntry]:
        clean = (query or "").strip().lower()
        items = self.all_skills()
        if not clean:
            return items[:limit]

        tokens = [tok for tok in re.split(r"\s+", clean) if tok]
        scored: list[tuple[int, SkillEntry]] = []
        for entry in items:
            haystack = f"{entry.name} {entry.description} {entry.repo}".lower()
            score = 0
            if clean == entry.name.lower():
                score += 10
            if clean in entry.name.lower():
                score += 5
            for tok in tokens:
                if tok in entry.name.lower():
                    score += 3
                elif tok in haystack:
                    score += 1
            if score > 0:
                scored.append((score, entry))

        scored.sort(key=lambda pair: (-pair[0], pair[1].name.lower()))
        return [entry for _, entry in scored[:limit]]

    async def load_resource(self, entry: SkillEntry, resource_path: str, max_chars: int = 12000) -> str:
        """Fetch a supplementary file (e.g., reference.md) inside a skill's GitHub directory."""
        safe_rel = sanitize_resource_path(resource_path)
        full_rel = f"{entry.skill_dir}/{safe_rel}" if entry.skill_dir != "." else safe_rel
        raw_url = f"https://raw.githubusercontent.com/{entry.repo}/{entry.branch}/{full_rel}"

        cache_target = self.cache_dir / "resources" / entry.repo.replace("/", "_") / entry.name / safe_rel
        if cache_target.is_file():
            return cache_target.read_text(encoding="utf-8", errors="replace")[:max_chars]

        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
            resp = await client.get(raw_url)
            resp.raise_for_status()
            text = resp.text

        try:
            cache_target.parent.mkdir(parents=True, exist_ok=True)
            cache_target.write_text(text, encoding="utf-8")
        except Exception:
            pass

        return text[:max_chars]

    def build_prompt_catalog(self, max_items: int = 80) -> str:
        """Render a compact skill directory catalog for Yume's system prompt."""
        skills = self.all_skills()
        if not skills:
            return "(Belum ada skill tersinkronisasi dari GitHub.)"

        lines: list[str] = []
        for entry in skills[:max_items]:
            short_desc = entry.description[:130].rstrip()
            if len(entry.description) > 130:
                short_desc += "..."
            lines.append(f"- `{entry.name}` ({entry.repo}): {short_desc}")

        if len(skills) > max_items:
            lines.append(f"- ...dan {len(skills) - max_items} skill lain (gunakan `list_skills` untuk mencari).")
        return "\n".join(lines)
