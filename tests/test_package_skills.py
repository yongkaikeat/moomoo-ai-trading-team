"""QCA skill packages must be reproducible and have the documented zip layout."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from tools import package_skills


def test_every_skill_has_one_top_level_directory_named_after_the_skill(tmp_path):
    rows = package_skills.build_all(Path("skills"), tmp_path)

    expected = sum(1 for path in Path("skills").iterdir() if (path / "SKILL.md").is_file())
    assert len(rows) == expected
    for row in rows:
        with zipfile.ZipFile(row["archive"]) as bundle:
            names = bundle.namelist()
        assert f"{row['name']}/SKILL.md" in names
        assert all(name.startswith(f"{row['name']}/") for name in names)
        assert not any(name.startswith("skills/") for name in names)


def test_the_manifest_hashes_the_archive_and_does_not_invent_a_qca_pin(tmp_path):
    package_skills.build_all(Path("skills"), tmp_path)

    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    for row in manifest["skills"]:
        archive = Path(row["archive"])
        assert row["version"] == str(package_skills._frontmatter(Path("skills") / row["name"] / "SKILL.md")["version"])
        assert row["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
        assert row["qca_skill_id"] is None
        assert row["qca_version"] is None


def test_a_rebuild_carries_the_uploaded_pin_forward(tmp_path):
    package_skills.build_all(Path("skills"), tmp_path)
    manifest_path = tmp_path / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for index, row in enumerate(manifest["skills"]):
        row["qca_skill_id"] = f"skill_{index:06d}"
        row["qca_version"] = str(1_794_907_300_000_000 + index)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    package_skills.build_all(Path("skills"), tmp_path)

    rebuilt = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert [row["qca_skill_id"] for row in rebuilt["skills"]] == [
        f"skill_{index:06d}" for index in range(len(rebuilt["skills"]))
    ]
    assert all(row["qca_version"] for row in rebuilt["skills"])


def test_a_changed_archive_drops_the_stale_pin(tmp_path):
    package_skills.build_all(Path("skills"), tmp_path)
    manifest_path = tmp_path / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    stale = manifest["skills"][0]
    stale["qca_skill_id"] = "skill_stale"
    stale["qca_version"] = "1"
    stale["sha256"] = "0" * 64  # the archive this pin described no longer exists
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    package_skills.build_all(Path("skills"), tmp_path)

    rebuilt = json.loads(manifest_path.read_text(encoding="utf-8"))
    for row in rebuilt["skills"]:
        assert row["qca_skill_id"] is None
        assert row["qca_version"] is None


def test_repeated_builds_are_byte_identical(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    one = package_skills.build_all(Path("skills"), first)
    two = package_skills.build_all(Path("skills"), second)

    for left, right in zip(one, two, strict=True):
        assert Path(left["archive"]).read_bytes() == Path(right["archive"]).read_bytes()
        assert left["sha256"] == right["sha256"]


def test_a_mismatched_frontmatter_name_is_refused(tmp_path):
    skill = tmp_path / "actual-name"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: different-name\ndescription: test\nversion: 1.0.0\n---\n\n# Test\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="must match directory"):
        package_skills.package(skill, tmp_path / "out")
