"""Build reproducible QCA skill archives and a local pin manifest.

QCA requires one zip per skill with a single top-level directory whose name matches
`SKILL.md`. Server-side versions are epoch-microsecond strings assigned only after
upload; a build never invents one, and a rebuild carries an existing pin forward only
while that skill's archive is byte-identical. The local `version` in frontmatter
identifies the archive content, not the QCA version.

Usage:
    python -m tools.package_skills
    python -m tools.package_skills --out dist/skills
"""

from __future__ import annotations

import argparse
import hashlib
import json
import zipfile
from pathlib import Path

import yaml

ZIP_TIMESTAMP = (2026, 1, 1, 0, 0, 0)


def _frontmatter(skill_md: Path) -> dict:
    text = skill_md.read_text(encoding="utf-8")
    parts = text.split("---\n", 2)
    if len(parts) != 3 or parts[0]:
        raise ValueError(f"{skill_md}: expected YAML frontmatter delimited by ---")
    metadata = yaml.safe_load(parts[1])
    if not isinstance(metadata, dict):
        raise ValueError(f"{skill_md}: frontmatter must be a mapping")
    name = metadata.get("name")
    if name != skill_md.parent.name:
        raise ValueError(f"{skill_md}: name {name!r} must match directory {skill_md.parent.name!r}")
    if not metadata.get("description") or not metadata.get("version"):
        raise ValueError(f"{skill_md}: name, description and version are required")
    return metadata


def package(skill_dir: Path, out_dir: Path) -> dict:
    """Write one archive and return its manifest row."""
    metadata = _frontmatter(skill_dir / "SKILL.md")
    name = str(metadata["name"])
    version = str(metadata["version"])
    out_dir.mkdir(parents=True, exist_ok=True)
    archive = out_dir / f"{name}-v{version}.zip"
    files = sorted(p for p in skill_dir.rglob("*") if p.is_file())
    if any(p.is_symlink() for p in skill_dir.rglob("*")):
        raise ValueError(f"{skill_dir}: symlinks are not allowed in a skill package")
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for path in files:
            info = zipfile.ZipInfo(f"{name}/{path.relative_to(skill_dir).as_posix()}", ZIP_TIMESTAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            bundle.writestr(info, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return {
        "name": name,
        "version": version,
        "archive": archive.as_posix(),
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "files": [f"{name}/{p.relative_to(skill_dir).as_posix()}" for p in files],
        "qca_skill_id": None,
        "qca_version": None,
    }


def _carried_pins(manifest_path: Path) -> dict[tuple[str, str], dict]:
    """Pins from an earlier manifest, keyed by (skill name, archive hash).

    Rebuilding must not erase a server-assigned pin: losing it would force a re-upload and
    a re-bind for no reason. Keying on the hash means a changed skill drops its stale pin
    rather than claiming the old upload still matches the new archive.
    """
    if not manifest_path.exists():
        return {}
    try:
        previous = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    pins: dict[tuple[str, str], dict] = {}
    for row in previous.get("skills") or []:
        if not row.get("qca_skill_id"):
            continue
        key = (str(row.get("name")), str(row.get("sha256")))
        pins[key] = {
            "qca_skill_id": row["qca_skill_id"],
            "qca_version": row.get("qca_version"),
        }
    return pins


def build_all(source: Path, out_dir: Path) -> list[dict]:
    rows = [package(path, out_dir) for path in sorted(source.iterdir()) if path.is_dir()]
    if not rows:
        raise ValueError(f"no skill directories found under {source}")
    manifest_path = out_dir / "manifest.json"
    pins = _carried_pins(manifest_path)
    for row in rows:
        pin = pins.get((row["name"], row["sha256"]))
        if pin:
            row.update(pin)
    manifest = {
        "schema_version": 1,
        "note": "Upload each zip, then replace the null QCA fields with the returned id and immutable version before binding an agent.",
        "skills": rows,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("skills"))
    parser.add_argument("--out", type=Path, default=Path("dist/skills"))
    args = parser.parse_args()
    for row in build_all(args.source, args.out):
        print(f"{row['name']} {row['version']} {row['sha256']} {row['archive']}")


if __name__ == "__main__":
    main()
