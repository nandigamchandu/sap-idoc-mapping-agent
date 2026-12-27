"""Package inventory: detect, classify and validate every extracted file.

Classification is deterministic and based on the structure of real IS package
exports::

    <package root>/manifest.v3                   package manifest (Values XML)
    <package root>/ns/<folder>/.../node.idf      namespace folder
    <package root>/ns/.../<node>/node.ndf        service / document type / trigger / FF schema
    <package root>/ns/.../<node>/flow.xml        flow steps of a flow service
    <package root>/ns/.../<node>/java.frag       Java service body
    *.bak                                        previous revisions (excluded, not authoritative)
    <package root>/code/{classes,jars,source}    compiled / Java code
    <package root>/pub, web                      web resources

Every file is kept in the inventory. Files without a parser, or that fail to
parse, are reported with a status and a note, never silently dropped.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from app.core.exceptions import ArtifactParseError
from app.models.package import (
    ArtifactKind,
    ArtifactMetadata,
    FileFormat,
    PackageInventory,
    PackageMetadata,
    SupportStatus,
)
from app.parsers.excel_parser import OLE2_MAGIC, summarize_workbook
from app.parsers.flow_parser import parse_flow_xml
from app.parsers.is_values_parser import parse_values_file
from app.parsers.json_parser import is_json_schema, load_json_file
from app.parsers.manifest_parser import parse_manifest
from app.parsers.xml_parser import parse_xml_file, summarize_xml
from app.parsers.xsd_parser import is_xsd, parse_xsd_tree

MANIFEST = "manifest.v3"
_SNIFF_BYTES = 8192
_PENDING_PARSER_NOTE = "Classified; content parser not implemented yet"

# Kinds whose content is understood but whose semantic parser arrives in a later phase.
# Kinds that are recognised but whose content is not analysed (no mapping semantics).
_PENDING_KINDS = {ArtifactKind.TRIGGER}
# Kinds whose content parsers exist (signatures, document structure).
_PARSED_KINDS = {ArtifactKind.FLOW_SERVICE, ArtifactKind.DOCUMENT_TYPE}


@dataclass
class _Classification:
    kind: ArtifactKind
    status: SupportStatus
    namespace: str | None = None
    notes: list[str] = field(default_factory=list)


# --- format detection ------------------------------------------------------------------------


def detect_format(path: Path) -> FileFormat:
    suffix = path.suffix.lower()
    with path.open("rb") as fh:
        head = fh.read(_SNIFF_BYTES)
    if suffix in (".class", ".jar", ".zip", ".gz"):
        return FileFormat.BINARY
    if head.startswith(OLE2_MAGIC) or (suffix in (".xlsx", ".xlsm") and head.startswith(b"PK")):
        return FileFormat.EXCEL
    if b"\x00" in head:
        return FileFormat.BINARY
    text = head.decode("utf-8-sig", errors="replace").lstrip()
    if text.startswith("<"):
        root = _root_tag(text)
        if root == "Values":
            return FileFormat.IS_VALUES
        if suffix == ".xsd" or (root is not None and root.split(":")[-1] == "schema" and "XMLSchema" in text):
            return FileFormat.XSD
        return FileFormat.XML
    if suffix == ".json" or text.startswith(("{", "[")):
        return FileFormat.JSON
    try:
        head.decode("utf-8")
    except UnicodeDecodeError:
        return FileFormat.BINARY
    return FileFormat.TEXT if head else FileFormat.UNKNOWN


_PROLOG = re.compile(r"<\?.*?\?>|<!--.*?-->|<!DOCTYPE[^>]*>", re.S)
_START_TAG = re.compile(r"<([A-Za-z_][\w.:-]*)")


def _root_tag(text: str) -> str | None:
    """Name of the first element, ignoring the XML declaration, comments and DOCTYPE."""
    match = _START_TAG.search(_PROLOG.sub("", text))
    return match.group(1) if match else None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --- package structure ------------------------------------------------------------------------


def find_package_roots(files: Iterable[PurePosixPath]) -> list[PurePosixPath]:
    """Directories that contain a manifest.v3, plus, for files outside those, the folder holding
    an ns/ folder up to two levels down (several uploaded archives may mix both layouts)."""
    files = list(files)
    manifest_roots = {f.parent for f in files if f.name == MANIFEST}
    roots = set(manifest_roots)
    for f in files:
        if any(r == _TOP or f.is_relative_to(r) for r in manifest_roots):
            continue
        for i, part in enumerate(f.parts[:-1][:3]):
            if part == "ns":
                roots.add(PurePosixPath(*f.parts[:i]))
                break
    return sorted(roots)


_TOP = PurePosixPath(".")


def _owning_root(path: PurePosixPath, roots: list[PurePosixPath]) -> PurePosixPath | None:
    matches = [r for r in roots if r == _TOP or path.is_relative_to(r)]
    return max(matches, key=lambda r: len(r.parts), default=None)


def _relative_to_root(path: PurePosixPath, root: PurePosixPath) -> PurePosixPath:
    return path if root == _TOP else path.relative_to(root)


def _ns_package_name(files: list[PurePosixPath], root: PurePosixPath) -> str | None:
    """The single top-level folder under <root>/ns, which IS names after the package by convention."""
    ns_dir = root / "ns"
    names = {
        f.relative_to(ns_dir).parts[0]
        for f in files
        if f.is_relative_to(ns_dir) and len(f.relative_to(ns_dir).parts) > 1
    }
    return next(iter(names)) if len(names) == 1 else None


def _derive_namespace(rel_to_root: PurePosixPath) -> str | None:
    """ns/a/b/c/node.ndf -> 'a.b:c'; ns/a/b/node.idf -> 'a.b'."""
    parts = rel_to_root.parts
    if len(parts) < 3 or parts[0] != "ns":
        return None
    node_parts = parts[1:-1]
    if rel_to_root.name == "node.idf":
        return ".".join(node_parts)
    if len(node_parts) == 1:
        return node_parts[0]
    return ".".join(node_parts[:-1]) + ":" + node_parts[-1]


# --- classification ---------------------------------------------------------------------------


class _Classifier:
    def __init__(self, extract_root: Path, max_parse_bytes: int) -> None:
        self.extract_root = extract_root
        self.max_parse_bytes = max_parse_bytes

    def classify(
        self, rel: PurePosixPath, rel_to_root: PurePosixPath | None, fmt: FileFormat
    ) -> _Classification:
        path = self.extract_root / rel
        source = str(rel)
        name = rel.name
        suffix = rel.suffix.lower()
        parts = rel_to_root.parts if rel_to_root is not None else rel.parts

        if suffix == ".bak":
            return self._backup(rel)
        if fmt is FileFormat.BINARY:
            kind = ArtifactKind.COMPILED_CODE if suffix in (".class", ".jar") else ArtifactKind.OTHER
            return _Classification(kind, SupportStatus.UNSUPPORTED, notes=["Binary file; not parsed"])
        if path.stat().st_size > self.max_parse_bytes:
            return _Classification(
                ArtifactKind.OTHER,
                SupportStatus.UNSUPPORTED,
                notes=[f"Exceeds parse size limit ({self.max_parse_bytes} bytes)"],
            )
        if parts and parts[0] in ("pub", "web"):
            return _Classification(ArtifactKind.WEB_RESOURCE, SupportStatus.UNSUPPORTED)
        if parts and parts[0] == "code":
            return _Classification(
                ArtifactKind.JAVA_SOURCE if suffix == ".java" else ArtifactKind.OTHER,
                SupportStatus.UNSUPPORTED,
            )

        try:
            if name == MANIFEST and rel_to_root is not None and len(rel_to_root.parts) == 1:
                parse_values_file(path, source_file=source, max_bytes=self.max_parse_bytes)
                return _Classification(ArtifactKind.PACKAGE_MANIFEST, SupportStatus.SUPPORTED)
            if fmt is FileFormat.IS_VALUES:
                return self._values_node(path, source, rel_to_root)
            if name == "flow.xml" and parts and parts[0] == "ns":
                return self._flow_xml(path, source, rel_to_root)
            if fmt in (FileFormat.XML, FileFormat.XSD):
                return self._generic_xml(path, source)
            if fmt is FileFormat.JSON:
                data = load_json_file(path, source_file=source, max_bytes=self.max_parse_bytes)
                kind = ArtifactKind.SCHEMA if is_json_schema(data) else ArtifactKind.DATA_FILE
                return _Classification(kind, SupportStatus.SUPPORTED)
            if fmt is FileFormat.EXCEL:
                summary = summarize_workbook(path, source_file=source, max_bytes=self.max_parse_bytes)
                sheets = ", ".join(s.name for s in summary.sheets)
                return _Classification(
                    ArtifactKind.DATA_FILE, SupportStatus.SUPPORTED, notes=[f"Sheets: {sheets}"]
                )
        except ArtifactParseError as exc:
            return _Classification(ArtifactKind.UNCLASSIFIED, SupportStatus.PARSE_FAILED, notes=[exc.message])

        return _Classification(
            ArtifactKind.OTHER, SupportStatus.UNSUPPORTED, notes=["No parser for this file type"]
        )

    def _backup(self, rel: PurePosixPath) -> _Classification:
        candidates = [rel.with_suffix("")]
        if rel.name == "manifest.bak":
            candidates.append(rel.with_name(MANIFEST))
        current = next(
            (self.extract_root / c for c in candidates if (self.extract_root / c).is_file()),
            self.extract_root / candidates[0],
        )
        notes = ["Backup of a previous revision; excluded because it is not authoritative"]
        if current.is_file():
            same = current.read_bytes() == (self.extract_root / rel).read_bytes()
            notes.append(f"Identical to {current.name}" if same else f"Differs from current {current.name}")
        else:
            notes.append("No current file exists alongside this backup")
        return _Classification(ArtifactKind.BACKUP, SupportStatus.EXCLUDED, notes=notes)

    def _values_node(self, path: Path, source: str, rel_to_root: PurePosixPath | None) -> _Classification:
        data = parse_values_file(path, source_file=source, max_bytes=self.max_parse_bytes)
        derived_ns = _derive_namespace(rel_to_root) if rel_to_root is not None else None
        name = path.name
        if name == "node.idf":
            return _Classification(
                ArtifactKind.NAMESPACE_FOLDER, SupportStatus.SUPPORTED, namespace=derived_ns
            )
        if name == "java.frag":
            return _Classification(
                ArtifactKind.JAVA_SOURCE,
                SupportStatus.UNSUPPORTED,
                namespace=derived_ns,
                notes=["Java service body; not analysed"],
            )
        if name != "node.ndf":
            return _Classification(
                ArtifactKind.OTHER,
                SupportStatus.UNSUPPORTED,
                namespace=derived_ns,
                notes=["IS Values file with an unrecognised role"],
            )
        return self._ndf(data, derived_ns)

    def _ndf(self, data: dict[str, Any], derived_ns: str | None) -> _Classification:
        node_type = data.get("node_type")
        svc_type = data.get("svc_type")
        record = data.get("record")
        declared_ns = data.get("node_nsName") or (
            record.get("node_nsName") if isinstance(record, dict) else None
        )
        # IS resolves a node by its folder location; a stored node_nsName goes stale when nodes are
        # copied or moved (observed in real packages), so the folder path is authoritative.
        namespace = derived_ns or declared_ns
        notes = []
        if declared_ns and derived_ns and declared_ns != derived_ns:
            notes.append(
                f"Stored node_nsName '{declared_ns}' differs from folder location '{derived_ns}' "
                "(folder location used; node was likely copied or moved)"
            )
        if data.duplicates:  # type: ignore[attr-defined]
            notes.append(f"Repeated keys preserved: {', '.join(sorted(data.duplicates))}")  # type: ignore[attr-defined]

        kind: ArtifactKind
        if svc_type == "flow":
            kind = ArtifactKind.FLOW_SERVICE
        elif svc_type == "java":
            kind = ArtifactKind.JAVA_SERVICE
        elif node_type == "webMethods/trigger":
            kind = ArtifactKind.TRIGGER
        elif node_type == "Flat File Schema":
            kind = ArtifactKind.FLAT_FILE_SCHEMA
            notes.append("Schema definition is stored as a binary 'IDataEncoded' blob; not decoded")
        elif isinstance(record, dict) and record.get("node_type") == "record":
            kind = ArtifactKind.DOCUMENT_TYPE
        else:
            notes.append(f"Unrecognised node (node_type={node_type!r}, svc_type={svc_type!r})")
            return _Classification(ArtifactKind.OTHER, SupportStatus.UNSUPPORTED, namespace, notes)

        if kind in _PENDING_KINDS:
            notes.append(_PENDING_PARSER_NOTE)
        status = SupportStatus.SUPPORTED if kind in _PARSED_KINDS else SupportStatus.UNSUPPORTED
        return _Classification(kind, status, namespace, notes)

    def _flow_xml(self, path: Path, source: str, rel_to_root: PurePosixPath | None) -> _Classification:
        namespace = _derive_namespace(rel_to_root.with_name("node.ndf")) if rel_to_root is not None else None
        # Full parse validates the flow vocabulary; unknown constructs surface as parse failures.
        flow = parse_flow_xml(
            path, source_file=source, namespace=namespace or "", max_bytes=self.max_parse_bytes
        )
        return _Classification(
            ArtifactKind.FLOW_DEFINITION,
            SupportStatus.SUPPORTED,
            namespace,
            [f"FLOW version {flow.flow_version or '?'}, {len(flow.steps)} top-level step(s)"],
        )

    def _generic_xml(self, path: Path, source: str) -> _Classification:
        tree = parse_xml_file(path, source_file=source, max_bytes=self.max_parse_bytes)
        if is_xsd(tree):
            result = parse_xsd_tree(tree, source_file=source)
            notes = [f"{len(result.documents)} global element(s)", *result.warnings]
            return _Classification(ArtifactKind.SCHEMA, SupportStatus.SUPPORTED, notes=notes)
        summary = summarize_xml(tree)
        return _Classification(
            ArtifactKind.DATA_FILE,
            SupportStatus.SUPPORTED,
            notes=[f"Root element <{summary.root_tag}>, {summary.element_count} elements"],
        )


# --- public entry point -----------------------------------------------------------------------


def build_inventory(
    extract_root: Path,
    *,
    job_id: str,
    source_archive: str,
    max_parse_bytes: int,
    source_archives: list[str] | None = None,
) -> PackageInventory:
    rel_files = sorted(
        PurePosixPath(p.relative_to(extract_root).as_posix())
        for p in extract_root.rglob("*")
        if p.is_file() and not p.is_symlink()
    )
    roots = find_package_roots(rel_files)
    classifier = _Classifier(extract_root, max_parse_bytes)
    warnings: list[str] = []

    packages: list[PackageMetadata] = []
    package_by_root: dict[PurePosixPath, str] = {}
    for root in roots:
        manifest = root / MANIFEST
        fallback = _ns_package_name(rel_files, root)
        if manifest in rel_files:
            try:
                meta = parse_manifest(
                    extract_root / manifest,
                    source_file=str(manifest),
                    root_path=str(root),
                    fallback_name=fallback,
                    max_bytes=max_parse_bytes,
                )
            except ArtifactParseError as exc:
                warnings.append(f"Manifest {manifest} could not be parsed: {exc.message}")
                meta = PackageMetadata(
                    package_name=fallback or root.name or "unknown_package",
                    root_path=str(root),
                    notes=["Manifest unreadable"],
                )
        else:
            meta = PackageMetadata(
                package_name=fallback or root.name or "unknown_package",
                root_path=str(root),
                notes=["No manifest.v3 found; package inferred from ns/ folder"],
            )
        packages.append(meta)
        package_by_root[root] = meta.package_name

    if not roots:
        warnings.append(
            "No webMethods package structure (manifest.v3 or ns/) found; files inventoried generically"
        )

    artifacts = []
    for rel in rel_files:
        path = extract_root / rel
        owner = _owning_root(rel, roots)
        rel_to_root = _relative_to_root(rel, owner) if owner is not None else None
        fmt = detect_format(path)
        c = classifier.classify(rel, rel_to_root, fmt)
        artifacts.append(
            ArtifactMetadata(
                relative_path=str(rel),
                size_bytes=path.stat().st_size,
                sha256=_sha256(path),
                file_format=fmt,
                kind=c.kind,
                package_name=package_by_root.get(owner) if owner is not None else None,
                namespace=c.namespace,
                support_status=c.status,
                notes=c.notes,
            )
        )

    included = {p.package_name for p in packages}
    for package in packages:
        missing = [d for d in package.dependencies if d not in included]
        if missing:
            warnings.append(
                f"Package '{package.package_name}' depends on packages not in this upload: "
                f"{', '.join(missing)}. Document types, services or translation objects "
                "defined there cannot be resolved."
            )
    backups = sum(1 for a in artifacts if a.kind is ArtifactKind.BACKUP)
    if backups:
        warnings.append(f"{backups} backup file(s) (*.bak) excluded from analysis")

    return PackageInventory(
        job_id=job_id,
        source_archive=source_archive,
        source_archives=source_archives or [source_archive],
        packages=packages,
        artifacts=artifacts,
        warnings=warnings,
    )
