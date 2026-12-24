"""Shared fixture: the synthetic mapping package, analysed (structure, extraction, chains)."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.agents.mapping_analyzer import compose_chains
from app.agents.structure_analyzer import analyze_structure
from app.models.analysis import StructureAnalysis
from app.models.mapping import MappingAnalysisResult
from app.models.package import PackageInventory
from app.parsers.inventory import build_inventory
from app.parsers.webmethods_parser import ParsedPackage, extract_mappings, parse_package
from tests.mapping_package import write_mapping_package

MB = 1024 * 1024


class Analysed:
    def __init__(self, inventory: PackageInventory, parsed: ParsedPackage) -> None:
        self.inventory = inventory
        self.parsed = parsed
        self.structure: StructureAnalysis = analyze_structure(parsed)
        self.analysis: MappingAnalysisResult = extract_mappings(parsed)
        self.analysis.chains = compose_chains(self.analysis, self.structure)

    @property
    def inventory_files(self) -> set[str]:
        return {a.relative_path for a in self.inventory.artifacts}


@pytest.fixture
def analysed(tmp_path: Path) -> Analysed:
    root = write_mapping_package(tmp_path / "pkg")
    inventory = build_inventory(root, job_id="a" * 32, source_archive="p.zip", max_parse_bytes=MB)
    return Analysed(inventory, parse_package(root, inventory, max_bytes=MB))
