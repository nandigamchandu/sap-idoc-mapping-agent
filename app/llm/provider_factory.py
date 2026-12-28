"""LLM provider abstraction and factory.

Agent business logic depends only on :class:`LLMProvider` (and the LangChain
``BaseChatModel`` it returns). Switching between Ollama and Azure OpenAI is a
configuration change (``LLM_PROVIDER``) and never touches agent code.

Adding a provider: subclass :class:`LLMProvider` and register it in
``_PROVIDER_REGISTRY``.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Literal

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage
from pydantic import BaseModel, ConfigDict, Field

from app.config import LLMProviderName, Settings
from app.core.exceptions import LLMConfigurationError
from app.core.logging import get_logger
from app.llm.prompts import load_prompt

logger = get_logger(__name__)


class LLMHealthStatus(BaseModel):
    """Result of an LLM connectivity check. Contains no credentials."""

    model_config = ConfigDict(extra="forbid")

    provider: LLMProviderName
    model: str
    status: Literal["ok", "degraded", "unavailable"]
    reachable: bool
    model_available: bool | None = Field(
        default=None, description="Whether the configured model is installed/deployed (None = not checked)."
    )
    generation_ok: bool | None = Field(
        default=None, description="Whether a test generation succeeded (None = not attempted)."
    )
    latency_ms: float | None = None
    detail: str | None = None


class LLMProvider(ABC):
    """Provider-neutral interface used by agents and API layers."""

    name: LLMProviderName

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._chat_model: BaseChatModel | None = None
        self._json_chat_model: BaseChatModel | None = None

    @property
    @abstractmethod
    def model_name(self) -> str: ...

    @abstractmethod
    def _build_chat_model(self, *, json_mode: bool = False) -> BaseChatModel: ...

    def get_chat_model(self, *, json_mode: bool = False) -> BaseChatModel:
        """Return a (lazily constructed, cached) LangChain chat model.

        ``json_mode`` asks the provider to constrain output to a JSON object, using the
        provider's native mechanism. Callers still validate the output with Pydantic.
        """
        if json_mode:
            if self._json_chat_model is None:
                self._json_chat_model = self._chat_model or self._build_chat_model(json_mode=True)
            return self._json_chat_model
        if self._chat_model is None:
            self._chat_model = self._build_chat_model()
        return self._chat_model

    async def check_health(self, *, test_generation: bool = True) -> LLMHealthStatus:
        """Verify connectivity; optionally run a tiny generation round-trip."""
        reachable, model_available, detail = await self._probe()
        if not reachable or model_available is False:
            return LLMHealthStatus(
                provider=self.name,
                model=self.model_name,
                status="unavailable",
                reachable=reachable,
                model_available=model_available,
                detail=detail,
            )
        if not test_generation:
            return LLMHealthStatus(
                provider=self.name,
                model=self.model_name,
                status="ok",
                reachable=True,
                model_available=model_available,
                detail=detail,
            )
        return await self._check_generation(model_available)

    async def _check_generation(self, model_available: bool | None) -> LLMHealthStatus:
        started = time.perf_counter()
        try:
            response = await self.get_chat_model().ainvoke(
                [HumanMessage(content=load_prompt("connectivity_check"))]
            )
        except Exception as exc:  # noqa: BLE001 - provider SDKs raise heterogeneous errors
            logger.warning("llm_generation_check_failed", provider=self.name, error_type=type(exc).__name__)
            return LLMHealthStatus(
                provider=self.name,
                model=self.model_name,
                status="degraded",
                reachable=True,
                model_available=model_available,
                generation_ok=False,
                detail=f"Generation failed: {type(exc).__name__}",
            )
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        text = response.content if isinstance(response.content, str) else str(response.content)
        ok = bool(text.strip())
        return LLMHealthStatus(
            provider=self.name,
            model=self.model_name,
            status="ok" if ok else "degraded",
            reachable=True,
            model_available=model_available,
            generation_ok=ok,
            latency_ms=latency_ms,
            detail=None if ok else "Model returned an empty response",
        )

    @abstractmethod
    async def _probe(self) -> tuple[bool, bool | None, str | None]:
        """Lightweight reachability check -> (reachable, model_available, detail)."""


class OllamaProvider(LLMProvider):
    name = LLMProviderName.OLLAMA

    def __init__(
        self,
        settings: Settings,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
        chat_model: BaseChatModel | None = None,
    ) -> None:
        super().__init__(settings)
        self._http_transport = http_transport
        self._chat_model = chat_model

    @property
    def model_name(self) -> str:
        return self._settings.ollama_model

    def _build_chat_model(self, *, json_mode: bool = False) -> BaseChatModel:
        from langchain_ollama import ChatOllama

        return ChatOllama(
            model=self._settings.ollama_model,
            base_url=self._settings.ollama_base_url_str,
            temperature=self._settings.llm_temperature,
            format="json" if json_mode else None,
            num_ctx=self._settings.ollama_num_ctx,
            client_kwargs={"timeout": self._settings.llm_timeout_seconds},
        )

    async def _probe(self) -> tuple[bool, bool | None, str | None]:
        url = f"{self._settings.ollama_base_url_str}/api/tags"
        try:
            async with httpx.AsyncClient(transport=self._http_transport, timeout=5.0) as client:
                response = await client.get(url)
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "ollama_unreachable",
                base_url=self._settings.ollama_base_url_str,
                error_type=type(exc).__name__,
            )
            return (
                False,
                None,
                f"Ollama not reachable at {self._settings.ollama_base_url_str}: {type(exc).__name__}",
            )

        installed = {m.get("name", "") for m in payload.get("models", []) if isinstance(m, dict)}
        if not _ollama_model_installed(self.model_name, installed):
            return (
                True,
                False,
                (f"Model '{self.model_name}' is not installed in Ollama. Run: ollama pull {self.model_name}"),
            )
        return True, True, None


def _ollama_model_installed(model: str, installed: set[str]) -> bool:
    """Ollama reports 'llama3.1:latest'; config may say 'llama3.1' (implicit :latest tag)."""
    wanted = model if ":" in model else f"{model}:latest"
    return wanted in installed or model in installed


class AzureOpenAIProvider(LLMProvider):
    name = LLMProviderName.AZURE_OPENAI

    def __init__(self, settings: Settings, *, chat_model: BaseChatModel | None = None) -> None:
        super().__init__(settings)
        self._chat_model = chat_model
        if (
            settings.azure_openai_endpoint is None
            or not settings.azure_openai_deployment
            or not settings.azure_openai_api_version
            or settings.azure_openai_api_key is None
        ):
            raise LLMConfigurationError("Azure OpenAI provider selected but its configuration is incomplete")

    @property
    def model_name(self) -> str:
        return self._settings.azure_openai_deployment or ""

    def _build_chat_model(self, *, json_mode: bool = False) -> BaseChatModel:
        from langchain_openai import AzureChatOpenAI

        s = self._settings
        assert s.azure_openai_api_key is not None  # validated in __init__
        return AzureChatOpenAI(
            azure_endpoint=str(s.azure_openai_endpoint),
            api_version=s.azure_openai_api_version,
            azure_deployment=s.azure_openai_deployment,
            api_key=s.azure_openai_api_key,
            temperature=s.llm_temperature,
            timeout=s.llm_timeout_seconds,
            model_kwargs={"response_format": {"type": "json_object"}} if json_mode else {},
        )

    async def _probe(self) -> tuple[bool, bool | None, str | None]:
        # Azure has no cheap unauthenticated "list models" call scoped to a deployment;
        # reachability is established by the generation round-trip.
        return True, None, None


_PROVIDER_REGISTRY: dict[LLMProviderName, Callable[[Settings], LLMProvider]] = {
    LLMProviderName.OLLAMA: OllamaProvider,
    LLMProviderName.AZURE_OPENAI: AzureOpenAIProvider,
}


def create_llm_provider(settings: Settings) -> LLMProvider:
    """Instantiate the provider selected by ``LLM_PROVIDER``."""
    try:
        factory = _PROVIDER_REGISTRY[settings.llm_provider]
    except KeyError as exc:  # pragma: no cover - enum guards this
        raise LLMConfigurationError(f"Unsupported LLM provider: {settings.llm_provider}") from exc
    logger.info("llm_provider_created", provider=settings.llm_provider.value)
    return factory(settings)
