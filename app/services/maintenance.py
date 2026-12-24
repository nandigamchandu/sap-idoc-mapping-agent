"""Periodic enforcement of the storage policy (expired jobs: files and workflow checkpoints)."""

from __future__ import annotations

import asyncio
import contextlib

from starlette.concurrency import run_in_threadpool

from app.core.logging import get_logger
from app.services.mapping_service import MappingWorkflowService
from app.services.package_service import PackageService

logger = get_logger(__name__)


async def purge_expired_jobs(packages: PackageService, mappings: MappingWorkflowService) -> list[str]:
    removed = await run_in_threadpool(packages.purge_expired)
    if removed:
        threads = await mappings.forget_jobs(removed)
        logger.info("expired_checkpoints_purged", jobs=len(removed), threads=threads)
    return removed


class CleanupTask:
    def __init__(
        self, packages: PackageService, mappings: MappingWorkflowService, interval_seconds: float
    ) -> None:
        self.packages = packages
        self.mappings = mappings
        self.interval = interval_seconds
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        await purge_expired_jobs(self.packages, self.mappings)
        self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            try:
                await purge_expired_jobs(self.packages, self.mappings)
            except Exception as exc:  # noqa: BLE001 - cleanup must never stop the service
                logger.error("cleanup_failed", error_type=type(exc).__name__)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
