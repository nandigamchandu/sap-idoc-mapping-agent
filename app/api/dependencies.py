"""FastAPI dependency providers (the composition root for request handlers).

Tests override these via ``app.dependency_overrides`` instead of patching modules.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from app.config import Settings, get_settings
from app.llm.provider_factory import LLMProvider
from app.services.excel_service import ExcelService
from app.services.mapping_service import MappingWorkflowService
from app.services.package_service import PackageService

SettingsDep = Annotated[Settings, Depends(get_settings)]


def get_llm_provider(request: Request) -> LLMProvider:
    """The provider is built once at startup and stored on app.state."""
    provider: LLMProvider = request.app.state.llm_provider
    return provider


LLMProviderDep = Annotated[LLMProvider, Depends(get_llm_provider)]


def get_package_service(request: Request) -> PackageService:
    service: PackageService = request.app.state.package_service
    return service


PackageServiceDep = Annotated[PackageService, Depends(get_package_service)]


def get_mapping_service(request: Request) -> MappingWorkflowService:
    service: MappingWorkflowService = request.app.state.mapping_service
    return service


MappingServiceDep = Annotated[MappingWorkflowService, Depends(get_mapping_service)]


def get_excel_service(request: Request) -> ExcelService:
    service: ExcelService = request.app.state.excel_service
    return service


ExcelServiceDep = Annotated[ExcelService, Depends(get_excel_service)]
