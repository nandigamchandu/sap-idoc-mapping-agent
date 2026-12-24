from __future__ import annotations

from app.agents.mapping_analyzer import compose_chains
from app.models.analysis import ServiceRole
from app.models.mapping import ReviewStatus
from tests.analysed_package import Analysed
from tests.mapping_package import CANON
from tests.package_builder import PKG

IDOC_MAP = f"{PKG}.maps:idocToCanon"
MARC_MAP = f"{PKG}.maps:toMarc"


def test_service_roles(analysed: Analysed) -> None:
    profiles = {p.namespace: p for p in analysed.structure.services}
    inbound = profiles[IDOC_MAP]
    assert inbound.role is ServiceRole.IDOC_INBOUND
    assert inbound.idoc_types_read == ["ZMATMA05"] and inbound.idoc_types_written == []
    assert inbound.target_documents == [CANON]
    marc = profiles[MARC_MAP]
    assert marc.role is ServiceRole.DOCUMENT_MAP
    assert marc.source_documents == [CANON]
    assert marc.target_documents == [f"{PKG}.docs:MARC"]


def test_document_chain_detected(analysed: Analysed) -> None:
    (chain,) = analysed.structure.chains
    assert (chain.upstream_service, chain.downstream_service, chain.via_document) == (
        IDOC_MAP,
        MARC_MAP,
        CANON,
    )


def test_end_to_end_lineage(analysed: Analysed) -> None:
    rows = {(c.source_field, c.via_field, c.target_field) for c in analysed.analysis.chains}
    assert ("IDOC_Canonical/ZMATMA05/IDOC/E1MARAM/MATNR", "Header/ID", "SKU") in rows
    assert ("IDOC_Canonical/ZMATMA05/IDOC/E1MARAM/WRKST", "Header/Cat", "PROD_CAT") in rows
    assert ("IDOC_Canonical/ZMATMA05/IDOC/E1MARAM/MATNR", "Header/ID", "NOTE2") in rows
    chain = analysed.analysis.chains[0]
    assert analysed.analysis.find(chain.upstream_mapping_id) is not None
    assert analysed.analysis.find(chain.downstream_mapping_id) is not None


def test_rejected_mappings_are_not_joined(analysed: Analysed) -> None:
    analysis = analysed.analysis
    upstream = next(c for c in analysis.chains if c.target_field == "SKU").upstream_mapping_id
    found = analysis.find(upstream)
    assert found is not None
    mapping = found[1]
    mapping.reviewed_by = "r"
    mapping.review_status = ReviewStatus.REJECTED
    targets = {c.target_field for c in compose_chains(analysis, analysed.structure)}
    assert "SKU" not in targets and "NOTE2" not in targets
    assert "PROD_CAT" in targets
