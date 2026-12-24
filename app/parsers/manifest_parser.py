"""webMethods package manifest (``manifest.v3``) parser."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.models.package import PackageMetadata
from app.parsers.is_values_parser import parse_values_file


def _keys(value: Any) -> list[str]:
    """'requires' / 'startup_services' are records whose *keys* are the entries."""
    return list(value.keys()) if isinstance(value, dict) else []


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def parse_manifest(
    path: Path, *, source_file: str, root_path: str, fallback_name: str | None, max_bytes: int
) -> PackageMetadata:
    """Parse a manifest. ``fallback_name`` is used (and noted) when the manifest has no 'name'."""
    data = parse_values_file(path, source_file=source_file, max_bytes=max_bytes)
    notes: list[str] = []
    name = _text(data.get("name"))
    if name is None:
        if fallback_name is None:
            name = Path(root_path).name if root_path != "." else "unknown_package"
            notes.append("Package name not in manifest and could not be derived from ns/; using folder name")
        else:
            name = fallback_name
            notes.append("Package name not in manifest; derived from ns/ folder")
    return PackageMetadata(
        package_name=name,
        root_path=root_path,
        version=_text(data.get("version")),
        build=_text(data.get("build")),
        description=_text(data.get("description")),
        dependencies=_keys(data.get("requires")),
        startup_services=_keys(data.get("startup_services")),
        manifest_file=source_file,
        notes=notes,
    )
