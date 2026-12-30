import io
import tarfile
from pathlib import Path
import pytest

from bot.services.skill_registry import (
    SkillRegistry,
    extract_skills_from_tarball,
    parse_skill_markdown,
    parse_skill_source,
)


def _make_tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_parse_skill_source_formats() -> None:
    s1 = parse_skill_source("anthropics/skills@main:skills")
    assert s1.owner == "anthropics"
    assert s1.repo == "skills"
    assert s1.branch == "main"
    assert s1.subdir == "skills"
    assert s1.tarball_url == "https://codeload.github.com/anthropics/skills/tar.gz/refs/heads/main"

    s2 = parse_skill_source("obra/superpowers")
    assert s2.branch == "main"
    assert s2.subdir == "skills"

    s3 = parse_skill_source("https://github.com/anthropics/skills/tree/main/skills")
    assert s3.repo_slug == "anthropics/skills"
    assert s3.subdir == "skills"

    with pytest.raises(ValueError):
        parse_skill_source("https://evil.example.com/owner/repo")


def test_parse_skill_markdown_frontmatter_and_fallback() -> None:
    md = (
        "---\n"
        "name: docx\n"
        "description: Create and edit Word documents professionally.\n"
        "---\n\n"
        "# Word Document Skill\nUse clean headings and tables.\n"
    )
    name, desc, body = parse_skill_markdown(md, fallback_name="fallback")
    assert name == "docx"
    assert "Word documents" in desc
    assert "# Word Document Skill" in body

    name2, desc2, body2 = parse_skill_markdown("# Custom Guide\nDetails here.", fallback_name="custom")
    assert name2 == "custom"
    assert desc2 == "Custom Guide"
    assert "Details here." in body2


def test_extract_skills_from_tarball_filters_and_blocks_traversal(tmp_path: Path) -> None:
    tar_bytes = _make_tar_gz(
        {
            "skills-main/README.md": b"ignored root file",
            "skills-main/skills/docx/SKILL.md": (
                b"---\nname: docx\ndescription: Word creator\n---\n# DOCX Guide\n"
            ),
            "skills-main/skills/docx/examples/template.md": b"Example content",
            "skills-main/skills/../../escaped.txt": b"malicious",
        }
    )
    target = tmp_path / "anthropics__skills"
    count = extract_skills_from_tarball(tar_bytes, target, subdir="skills")
    assert count == 2
    assert (target / "docx" / "SKILL.md").is_file()
    assert (target / "docx" / "examples" / "template.md").is_file()
    assert not (tmp_path / "escaped.txt").exists()


def test_registry_loads_detects_and_reads_resources_safely(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    local_dir = tmp_path / "local_skills"

    repo_dir = cache_dir / "anthropics__skills"
    for sk_name, desc in (
        ("pdf", "Build polished PDFs"),
        ("docx", "Build Word files"),
        ("theme-factory", "Apply visual color themes"),
    ):
        (repo_dir / sk_name / "references").mkdir(parents=True)
        (repo_dir / sk_name / "SKILL.md").write_text(
            f"---\nname: {sk_name}\ndescription: {desc}\n---\nGuide for {sk_name}.",
            encoding="utf-8",
        )
    (repo_dir / "docx" / "references" / "style.md").write_text("Use Calibri 10.5pt.", encoding="utf-8")

    (local_dir / "my-notes").mkdir(parents=True)
    (local_dir / "my-notes" / "SKILL.md").write_text(
        "---\nname: my-notes\ndescription: Personal study notes template\n---\nUse Cornell format.",
        encoding="utf-8",
    )

    registry = SkillRegistry(
        sources=("anthropics/skills@main:skills",),
        cache_dir=cache_dir,
        local_dir=local_dir,
    )
    loaded = registry.load_from_disk()
    assert loaded == 4
    assert len(registry.list_skills("word")) == 1
    assert "docx" in registry.build_catalog_prompt()

    detected = registry.detect_relevant_skills("Buatkan laporan PDF dengan gambar dan desain menarik")
    assert "pdf" in detected
    assert "theme-factory" in detected

    preloaded = registry.build_preloaded_skills_prompt(detected)
    assert "Guide for pdf." in preloaded

    res = registry.read_skill_resource("docx", "references/style.md")
    assert "Calibri" in res

    blocked = registry.read_skill_resource("docx", "../../secret.txt")
    assert "diblokir" in blocked.lower()
