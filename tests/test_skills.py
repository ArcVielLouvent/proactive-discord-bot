from __future__ import annotations

from pathlib import Path
from typing import Any
import pytest

from bot.services.skills import (
    SkillRegistry,
    parse_repo_spec,
    parse_skill_markdown,
    sanitize_resource_path,
)


def test_parse_repo_spec_variants() -> None:
    s1 = parse_repo_spec("anthropics/skills")
    assert (s1.owner, s1.repo, s1.branch, s1.subdir) == ("anthropics", "skills", "main", "skills")

    s2 = parse_repo_spec("https://github.com/obra/superpowers:main:skills")
    assert (s2.owner, s2.repo, s2.branch, s2.subdir) == ("obra", "superpowers", "main", "skills")

    s3 = parse_repo_spec("user/repo:dev:")
    assert (s3.branch, s3.subdir) == ("dev", "")

    for bad in ("", "invalid-repo", "owner/repo with space", "bad/../owner/repo"):
        with pytest.raises(ValueError):
            parse_repo_spec(bad)


def test_parse_skill_markdown_frontmatter_and_fallbacks() -> None:
    md = (
        "---\n"
        "name: docx\n"
        "description: Create and edit Word documents professionally.\n"
        "---\n"
        "# Word Guide\nUse structured headings."
    )
    name, desc, body = parse_skill_markdown(md, fallback_name="fallback")
    assert name == "docx"
    assert "Word documents" in desc
    assert "# Word Guide" in body

    # Unquoted colon inside YAML value should still parse via fallback
    quirky = "---\nname: pdf\ndescription: PDF toolkit: merge, split, and create\n---\nBody text"
    name2, desc2, body2 = parse_skill_markdown(quirky, fallback_name="pdf-dir")
    assert name2 == "pdf"
    assert "PDF toolkit" in desc2
    assert body2 == "Body text"

    # Missing frontmatter uses fallback name and first line as description
    plain = "# Custom Skill\nStep 1: Do something."
    name3, desc3, _ = parse_skill_markdown(plain, fallback_name="my-skill")
    assert name3 == "my-skill"
    assert desc3 == "Custom Skill"


def test_sanitize_resource_path_blocks_traversal() -> None:
    assert sanitize_resource_path("ooxml.md") == "ooxml.md"
    assert sanitize_resource_path("scripts/helper.py") == "scripts/helper.py"
    for bad in ("", "/etc/passwd", "../secret.md", "docs/../../etc/hosts"):
        with pytest.raises(ValueError):
            sanitize_resource_path(bad)


@pytest.mark.asyncio
async def test_skill_registry_sync_disk_cache_and_resource(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree_payload = {
        "tree": [
            {"path": "skills/docx/SKILL.md", "type": "blob"},
            {"path": "skills/docx/ooxml.md", "type": "blob"},
            {"path": "skills/pptx/SKILL.md", "type": "blob"},
        ]
    }
    raw_files = {
        "https://raw.githubusercontent.com/anthropics/skills/main/skills/docx/SKILL.md": (
            "---\nname: docx\ndescription: Comprehensive Word document creation skill.\n---\n"
            "# DOCX Rules\nAlways use clean styles."
        ),
        "https://raw.githubusercontent.com/anthropics/skills/main/skills/pptx/SKILL.md": (
            "---\nname: pptx\ndescription: Presentation deck creation skill.\n---\n"
            "# PPTX Rules\nKeep slides concise."
        ),
        "https://raw.githubusercontent.com/anthropics/skills/main/skills/docx/ooxml.md": (
            "# OOXML Reference\nDetails about Word XML."
        ),
    }

    call_log: list[str] = []

    class FakeResponse:
        def __init__(self, *, text: str = "", json_data: dict[str, Any] | None = None) -> None:
            self.text = text
            self._json = json_data

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            assert self._json is not None
            return self._json

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str, **kwargs: Any) -> FakeResponse:
            call_log.append(url)
            if "api.github.com/repos/anthropics/skills/git/trees/main" in url:
                return FakeResponse(json_data=tree_payload)
            if url in raw_files:
                return FakeResponse(text=raw_files[url])
            raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("bot.services.skills.httpx.AsyncClient", FakeAsyncClient)

    registry = SkillRegistry(
        repo_specs=("anthropics/skills:main:skills",),
        cache_dir=str(tmp_path / "cache"),
        cache_ttl_seconds=3600,
    )
    counts = await registry.sync()
    assert counts == {"anthropics/skills": 2}
    assert len(registry.all_skills()) == 2

    docx_skill = registry.get_skill("docx")
    assert docx_skill is not None
    assert docx_skill.resource_files == ("ooxml.md",)
    assert "DOCX Rules" in docx_skill.instructions

    # Search works by keyword
    found = registry.search_skills("presentation")
    assert found and found[0].name == "pptx"

    # Prompt catalog contains synced skills
    catalog = registry.build_prompt_catalog()
    assert "`docx`" in catalog
    assert "`pptx`" in catalog

    # Load supplementary resource file
    res_text = await registry.load_resource(docx_skill, "ooxml.md")
    assert "OOXML Reference" in res_text

    # Second instance loads from disk cache without hitting GitHub API again
    calls_before = len(call_log)
    registry2 = SkillRegistry(
        repo_specs=("anthropics/skills:main:skills",),
        cache_dir=str(tmp_path / "cache"),
        cache_ttl_seconds=3600,
    )
    counts2 = await registry2.sync()
    assert counts2 == {"anthropics/skills": 2}
    assert len(call_log) == calls_before
