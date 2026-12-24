"""Per-job analysis artifacts on disk (kept out of graph state to keep checkpoints small).

    <job>/extraction.json            raw deterministic extraction (immutable, for audit)
    <job>/mappings.json              current mapping analysis (interpreted, validated, reviewed)
    <job>/llm_interpretations.json   LLM description cache for this job

The parsed package (flow IR, large) is cached in memory and re-parsed on demand
from the extracted files, which is deterministic and takes a second or two.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from app.core.exceptions import NotFoundError
from app.models.mapping import MappingAnalysisResult
from app.models.package import PackageInventory
from app.parsers.webmethods_parser import ParsedPackage, parse_package
from app.services.package_service import JobStorage

EXTRACTION = "extraction.json"
MAPPINGS = "mappings.json"
LLM_CACHE = "llm_interpretations.json"


class ArtifactStore:
    def __init__(self, storage: JobStorage, *, max_parse_bytes: int, max_cached_packages: int = 4) -> None:
        self.storage = storage
        self.max_parse_bytes = max_parse_bytes
        self._parsed: dict[str, ParsedPackage] = {}
        self._max_cached = max_cached_packages
        self._lock = threading.Lock()

    def _path(self, job_id: str, name: str) -> Path:
        return self.storage.job_dir(job_id) / name

    def _write(self, path: Path, text: str) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)

    # --- inventory / parsed package ---------------------------------------------------------

    def inventory(self, job_id: str) -> PackageInventory:
        path = self.storage.inventory_path(job_id)
        if not path.is_file():
            raise NotFoundError(f"Job '{job_id}' has no inventory")
        return PackageInventory.model_validate_json(path.read_text(encoding="utf-8"))

    def parsed_package(self, job_id: str) -> ParsedPackage:
        with self._lock:
            cached = self._parsed.get(job_id)
        if cached is not None:
            return cached
        parsed = parse_package(
            self.storage.extracted_dir(job_id), self.inventory(job_id), max_bytes=self.max_parse_bytes
        )
        with self._lock:
            if len(self._parsed) >= self._max_cached:
                self._parsed.pop(next(iter(self._parsed)))
            self._parsed[job_id] = parsed
        return parsed

    def forget(self, job_id: str) -> None:
        with self._lock:
            self._parsed.pop(job_id, None)

    # --- mapping analysis -------------------------------------------------------------------

    def save_extraction(self, job_id: str, analysis: MappingAnalysisResult) -> None:
        self._write(self._path(job_id, EXTRACTION), analysis.model_dump_json())

    def save_mappings(self, job_id: str, analysis: MappingAnalysisResult) -> None:
        self._write(self._path(job_id, MAPPINGS), analysis.model_dump_json())

    def has_mappings(self, job_id: str) -> bool:
        return self._path(job_id, MAPPINGS).is_file()

    def load_mappings(self, job_id: str) -> MappingAnalysisResult:
        path = self._path(job_id, MAPPINGS)
        if not path.is_file():
            raise NotFoundError(f"Job '{job_id}' has no mapping analysis yet")
        return MappingAnalysisResult.model_validate_json(path.read_text(encoding="utf-8"))

    # --- LLM cache --------------------------------------------------------------------------

    def load_llm_cache(self, job_id: str) -> dict[str, dict[str, Any]]:
        path = self._path(job_id, LLM_CACHE)
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}

    def save_llm_cache(self, job_id: str, cache: dict[str, dict[str, Any]]) -> None:
        self._write(self._path(job_id, LLM_CACHE), json.dumps(cache, indent=1))
