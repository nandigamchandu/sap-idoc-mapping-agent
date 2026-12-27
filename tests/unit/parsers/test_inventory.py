from __future__ import annotations

from pathlib import Path, PurePosixPath

import pytest

from app.models.package import ArtifactKind, ArtifactMetadata, FileFormat, PackageInventory, SupportStatus
from app.parsers.inventory import build_inventory, detect_format, find_package_roots
from tests.package_builder import FLOW_XML, PKG, standard_package_files

MB = 1024 * 1024


def _materialize(root: Path, files: dict[str, bytes]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return root


def _inventory(tmp_path: Path, files: dict[str, bytes] | None = None) -> PackageInventory:
    root = _materialize(tmp_path / "x", files if files is not None else standard_package_files())
    return build_inventory(root, job_id="a" * 32, source_archive="pkg.zip", max_parse_bytes=MB)


def _artifact(inventory: PackageInventory, suffix: str) -> ArtifactMetadata:
    return next(a for a in inventory.artifacts if a.relative_path.endswith(suffix))


# --- format detection ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "content", "expected"),
    [
        ("node.ndf", b'<?xml version="1.0"?>\n\n<Values version="2.0"></Values>', FileFormat.IS_VALUES),
        ("flow.xml", FLOW_XML.encode(), FileFormat.XML),  # embeds <Values> but root is <FLOW>
        ("x.xml", b"<!-- c --><?pi x?><root/>", FileFormat.XML),
        ("s.xsd", b"<xs:schema xmlns:xs='http://www.w3.org/2001/XMLSchema'/>", FileFormat.XSD),
        ("s.xml", b"<xsd:schema xmlns:xsd='http://www.w3.org/2001/XMLSchema'/>", FileFormat.XSD),
        ("d.json", b'\xef\xbb\xbf{"a": 1}', FileFormat.JSON),
        ("readme.txt", b"hello", FileFormat.TEXT),
        ("X.class", b"\xca\xfe\xba\xbe", FileFormat.BINARY),
        ("blob", b"abc\x00def", FileFormat.BINARY),
        ("empty", b"", FileFormat.UNKNOWN),
        ("t.xlsx", b"PK\x03\x04...", FileFormat.EXCEL),
    ],
)
def test_detect_format(tmp_path: Path, name: str, content: bytes, expected: FileFormat) -> None:
    path = tmp_path / name
    path.write_bytes(content)
    assert detect_format(path) is expected


# --- package roots ------------------------------------------------------------------------------


def test_package_roots() -> None:
    p = PurePosixPath
    assert find_package_roots([p("manifest.v3"), p("ns/A/node.idf")]) == [p(".")]
    assert find_package_roots([p("A/manifest.v3"), p("B/manifest.v3")]) == [p("A"), p("B")]
    assert find_package_roots([p("Pkg/ns/A/node.idf")]) == [p("Pkg")]
    assert find_package_roots([p("ns/A/node.idf")]) == [p(".")]
    assert find_package_roots([p("docs/readme.txt")]) == []
    # Several archives, one folder each: manifest and ns-only layouts mixed.
    mixed = [p("main/manifest.v3"), p("main/ns/A/node.idf"), p("dep/ns/B/node.idf"), p("dep2/B2/ns/C/x")]
    assert find_package_roots(mixed) == [p("dep"), p("dep2/B2"), p("main")]


# --- classification -----------------------------------------------------------------------------


def test_every_file_is_inventoried_and_classified(tmp_path: Path) -> None:
    files = standard_package_files()
    inventory = _inventory(tmp_path, files)
    assert sorted(a.relative_path for a in inventory.artifacts) == sorted(files)
    assert inventory.count_by_kind() == {
        "backup": 2,
        "compiled_code": 1,
        "data_file": 1,
        "document_type": 1,
        "flat_file_schema": 1,
        "flow_definition": 2,
        "flow_service": 2,
        "java_service": 1,
        "namespace_folder": 2,
        "package_manifest": 1,
        "schema": 1,
        "trigger": 1,
        "web_resource": 1,
    }
    assert all(a.package_name == PKG for a in inventory.artifacts)
    assert all(len(a.sha256) == 64 for a in inventory.artifacts)


def test_package_metadata_and_missing_dependency_warning(tmp_path: Path) -> None:
    inventory = _inventory(tmp_path)
    (package,) = inventory.packages
    assert package.package_name == PKG
    assert package.root_path == "."
    assert package.dependencies == ["WmPublic", "Test_TranslationObjects_v1"]
    warning = next(w for w in inventory.warnings if "depends on packages not in this upload" in w)
    assert "Test_TranslationObjects_v1" in warning


def test_namespaces_derived_from_folder_location(tmp_path: Path) -> None:
    inventory = _inventory(tmp_path)
    assert _artifact(inventory, "maps/mapItem/node.ndf").namespace == f"{PKG}.maps:mapItem"
    assert _artifact(inventory, "maps/mapItem/flow.xml").namespace == f"{PKG}.maps:mapItem"
    assert _artifact(inventory, "maps/node.idf").namespace == f"{PKG}.maps"
    assert _artifact(inventory, f"ns/{PKG}/node.idf").namespace == PKG


def test_stale_node_nsname_is_reported_and_folder_location_wins(tmp_path: Path) -> None:
    doc = _artifact(_inventory(tmp_path), "documents/ItemDoc/node.ndf")
    assert doc.kind is ArtifactKind.DOCUMENT_TYPE
    assert doc.namespace == f"{PKG}.documents:ItemDoc"
    assert any("old_location:ItemDoc" in n and "folder location used" in n for n in doc.notes)


def test_backups_are_excluded_with_diff_note(tmp_path: Path) -> None:
    inventory = _inventory(tmp_path)
    changed = _artifact(inventory, "mapItem/flow.xml.bak")
    same = _artifact(inventory, "mapSame/flow.xml.bak")
    assert changed.support_status is SupportStatus.EXCLUDED
    assert any("Differs from current flow.xml" in n for n in changed.notes)
    assert any("Identical to flow.xml" in n for n in same.notes)
    assert any("2 backup file(s)" in w for w in inventory.warnings)


def test_statuses_reflect_available_parsers(tmp_path: Path) -> None:
    inventory = _inventory(tmp_path)
    flow = _artifact(inventory, "mapItem/node.ndf")
    assert flow.kind is ArtifactKind.FLOW_SERVICE
    assert flow.support_status is SupportStatus.SUPPORTED
    flow_xml = _artifact(inventory, "mapItem/flow.xml")
    assert flow_xml.support_status is SupportStatus.SUPPORTED
    assert "FLOW version 3.0" in flow_xml.notes[0]
    assert _artifact(inventory, "ItemDoc/node.ndf").support_status is SupportStatus.SUPPORTED
    trigger = _artifact(inventory, "onItem/node.ndf")
    assert trigger.support_status is SupportStatus.UNSUPPORTED
    assert any("Repeated keys preserved: trigger" in n for n in trigger.notes)
    assert "content parser not implemented yet" in trigger.notes[-1]
    ffs = _artifact(inventory, "ItemFFS/node.ndf")
    assert any("IDataEncoded" in n for n in ffs.notes)
    assert _artifact(inventory, "manifest.v3").support_status is SupportStatus.SUPPORTED
    assert _artifact(inventory, "item.xsd").kind is ArtifactKind.SCHEMA
    assert _artifact(inventory, "item.xsd").support_status is SupportStatus.SUPPORTED
    assert _artifact(inventory, "utils.class").file_format is FileFormat.BINARY


def test_flow_with_unknown_construct_is_a_parse_failure(tmp_path: Path) -> None:
    files = standard_package_files()
    files[f"ns/{PKG}/maps/mapItem/flow.xml"] = b'<FLOW VERSION="3.0"><RETRY/></FLOW>'
    flow_xml = _artifact(_inventory(tmp_path, files), "mapItem/flow.xml")
    assert flow_xml.support_status is SupportStatus.PARSE_FAILED
    assert "Unsupported flow element <RETRY>" in flow_xml.notes[0]


def test_parse_failures_are_reported_not_dropped(tmp_path: Path) -> None:
    files = standard_package_files()
    files[f"ns/{PKG}/broken/node.ndf"] = (
        b'<?xml version="1.0"?><Values><boolean name="x">1</boolean></Values>'
    )
    files["resources/bad.json"] = b'{"a": '
    inventory = _inventory(tmp_path, files)
    broken = _artifact(inventory, "broken/node.ndf")
    assert broken.support_status is SupportStatus.PARSE_FAILED
    assert "Unsupported Values element <boolean>" in broken.notes[0]
    assert _artifact(inventory, "bad.json").support_status is SupportStatus.PARSE_FAILED


def test_oversized_files_are_not_parsed(tmp_path: Path) -> None:
    files = standard_package_files()
    root = _materialize(tmp_path / "x", files)
    inventory = build_inventory(root, job_id="a" * 32, source_archive="p.zip", max_parse_bytes=100)
    manifest = _artifact(inventory, "manifest.v3")
    assert manifest.support_status is SupportStatus.UNSUPPORTED
    assert "parse size limit" in manifest.notes[0]


def test_nested_package_root(tmp_path: Path) -> None:
    inventory = _inventory(tmp_path, standard_package_files(prefix=f"{PKG}/"))
    assert inventory.packages[0].root_path == PKG
    assert _artifact(inventory, "mapItem/node.ndf").namespace == f"{PKG}.maps:mapItem"


def test_archive_without_package_structure(tmp_path: Path) -> None:
    inventory = _inventory(tmp_path, {"notes/readme.txt": b"hello", "data/x.json": b'{"a": 1}'})
    assert inventory.packages == []
    assert any("No webMethods package structure" in w for w in inventory.warnings)
    assert _artifact(inventory, "x.json").kind is ArtifactKind.DATA_FILE
    assert _artifact(inventory, "readme.txt").support_status is SupportStatus.UNSUPPORTED
