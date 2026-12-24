"""Inventory of the real webMethods sample packages in samples/sample_packages/.

The archives are customer material and are git-ignored, so these tests skip
when they are absent. Assertions are about structure (counts and kinds), not content.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.models.package import ArtifactKind, SupportStatus
from app.parsers.inventory import build_inventory
from app.parsers.zip_parser import ArchiveLimits, extract_zip_safely

pytestmark = pytest.mark.integration

SAMPLES = Path(__file__).resolve().parents[2] / "samples" / "sample_packages"
LIMITS = ArchiveLimits(max_extracted_bytes=500 * 1024 * 1024, max_entries=20_000, max_compression_ratio=200)


def _sample(name: str) -> Path:
    path = SAMPLES / name
    if not path.is_file():
        pytest.skip(f"sample package {name} not present")
    return path


@pytest.mark.parametrize(
    ("archive", "package", "flow_services", "backups"),
    [
        ("MU007_USREGION_ItemMaster_v1.zip", "MU007_USREGION_ItemMaster_v1", 44, 45),
        ("MU007_USREGION_ItemMaster_MT2OTC_MLC_v1.zip", "MU007_USREGION_ItemMaster_MT2OTC_MLC_v1", 11, 11),
    ],
)
def test_real_package_inventory(
    tmp_path: Path, archive: str, package: str, flow_services: int, backups: int
) -> None:
    extracted = extract_zip_safely(_sample(archive), tmp_path / "x", LIMITS)
    inventory = build_inventory(
        extracted.root, job_id="a" * 32, source_archive=archive, max_parse_bytes=50 * 2**20
    )

    assert [p.package_name for p in inventory.packages] == [package]
    kinds = inventory.count_by_kind()
    assert kinds["flow_service"] == flow_services
    assert kinds["flow_definition"] == flow_services  # every flow service has its flow.xml
    assert kinds["backup"] == backups
    # Nothing unexplained: no parse failures, nothing unclassified, every non-supported file has a note.
    assert inventory.count_by_status().get("parse_failed", 0) == 0
    assert ArtifactKind.UNCLASSIFIED.value not in kinds
    assert all(a.notes for a in inventory.artifacts if a.support_status is SupportStatus.EXCLUDED)
    assert len(inventory.artifacts) == len(extracted.files)
