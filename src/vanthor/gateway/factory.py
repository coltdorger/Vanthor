"""Provider selection: turn configuration into a :class:`ModelProvider`.

This is the one place that knows which adapters exist. Interfaces (the CLI
today, the HTTP API later) call :func:`build_provider` and hand the result to
the runtime, which is why adding a provider never touches ``runtime/``.

The factory lives in ``gateway/`` and takes its own small config type instead
of ``config.Settings``, because ``config`` imports ``runtime`` and ``gateway``
must not (AGENTS.md §5).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from vanthor.core.errors import ConfigurationError
from vanthor.gateway.anthropic import DEFAULT_BASE_URL as DEFAULT_ANTHROPIC_BASE_URL
from vanthor.gateway.anthropic import AnthropicProvider
from vanthor.gateway.bedrock import DEFAULT_REGION as DEFAULT_BEDROCK_REGION
from vanthor.gateway.bedrock import BedrockProvider
from vanthor.gateway.config_files import describe_validation_error, read_json_object
from vanthor.gateway.mock import ArithmeticMockProvider
from vanthor.gateway.ollama import DEFAULT_BASE_URL, DEFAULT_TIMEOUT_SECONDS, OllamaProvider
from vanthor.gateway.provider import ModelProvider
from vanthor.gateway.routing import ROUTER_NAME, Route, RoutingProvider

DEFAULT_MOCK_MODEL = "mock-arithmetic-1"
# With the router, the model the runtime asks for is only a label: each route
# names the model it really uses, and responses report which one answered.
ROUTER_MODEL_LABEL = "auto"


class RouteConfig(BaseModel):
    """One route of the router, as written in configuration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str = Field(min_length=1)
    model: str | None = Field(default=None, min_length=1)
    # Defaults to the provider name. Two routes to the same provider need names.
    name: str | None = Field(default=None, min_length=1)
    supports_tools: bool = True


class _RoutesFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    routes: tuple[RouteConfig, ...] = Field(min_length=1)


class ProviderConfig(BaseModel):
    """Everything needed to construct a provider, and nothing else."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str = "mock"
    model: str | None = None
    ollama_base_url: str = DEFAULT_BASE_URL
    # A SecretStr: the repr of a config, and anything that prints one, shows
    # asterisks instead of the key.
    anthropic_api_key: SecretStr | None = None
    anthropic_base_url: str = DEFAULT_ANTHROPIC_BASE_URL
    bedrock_api_key: SecretStr | None = None
    bedrock_region: str = DEFAULT_BEDROCK_REGION
    bedrock_base_url: str | None = None
    timeout_seconds: float = Field(default=DEFAULT_TIMEOUT_SECONDS, gt=0)
    # Only used by the "router" provider, in preference order.
    routes: tuple[RouteConfig, ...] = ()

    def resolved_model(self) -> str:
        """The model name to request, or a clear error if one is required.

        The mock has an obvious default. A real provider does not: guessing a
        model name would fail later with a confusing "model not found", so the
        user is asked to choose.
        """
        if self.model:
            return self.model
        if self.provider == "mock":
            return DEFAULT_MOCK_MODEL
        if self.provider == ROUTER_NAME:
            return ROUTER_MODEL_LABEL
        raise ConfigurationError(
            f"provider '{self.provider}' needs a model: set VANTHOR_MODEL or pass --model "
            "(for example --model llama3.2 for Ollama)"
        )


def _build_mock(config: ProviderConfig) -> ModelProvider:
    return ArithmeticMockProvider(config.resolved_model())


def _build_ollama(config: ProviderConfig) -> ModelProvider:
    return OllamaProvider(base_url=config.ollama_base_url, timeout_seconds=config.timeout_seconds)


def _build_anthropic(config: ProviderConfig) -> ModelProvider:
    if config.anthropic_api_key is None:
        raise ConfigurationError(
            "provider 'anthropic' needs an API key: set the ANTHROPIC_API_KEY environment variable"
        )
    # Importing the adapter module is free. The SDK itself is only imported by
    # the constructor, which raises a ConfigurationError with installation
    # advice when the optional extra is missing (ADR-0014).
    return AnthropicProvider(
        api_key=config.anthropic_api_key,
        base_url=config.anthropic_base_url,
        timeout_seconds=config.timeout_seconds,
    )


def _build_bedrock(config: ProviderConfig) -> ModelProvider:
    if config.bedrock_api_key is None:
        raise ConfigurationError(
            "provider 'bedrock' needs a Bedrock API key: set the AWS_BEARER_TOKEN_BEDROCK "
            "environment variable"
        )
    return BedrockProvider(
        api_key=config.bedrock_api_key,
        region=config.bedrock_region,
        base_url=config.bedrock_base_url,
        timeout_seconds=config.timeout_seconds,
    )


def _build_router(config: ProviderConfig) -> ModelProvider:
    if not config.routes:
        raise ConfigurationError(
            "provider 'router' needs routes: set VANTHOR_ROUTES_FILE to a routes file "
            "(see docs/examples/routes.json)"
        )
    routes: list[Route] = []
    for route in config.routes:
        builder = _ADAPTERS.get(route.provider)
        if builder is None:
            raise ConfigurationError(
                f"route provider '{route.provider}' is not one of {', '.join(sorted(_ADAPTERS))}"
            )
        # A route is built exactly like a standalone provider, so it gets the
        # same validation and the same per-provider settings.
        leaf = config.model_copy(
            update={"provider": route.provider, "model": route.model, "routes": ()}
        )
        routes.append(
            Route(
                name=route.name or route.provider,
                provider=builder(leaf),
                model=leaf.resolved_model(),
                supports_tools=route.supports_tools,
            )
        )
    return RoutingProvider(routes)


# Providers that talk to a model themselves. A route must name one of these,
# so a router can't contain another router through configuration.
_ADAPTERS: dict[str, Callable[[ProviderConfig], ModelProvider]] = {
    "mock": _build_mock,
    "ollama": _build_ollama,
    "anthropic": _build_anthropic,
    "bedrock": _build_bedrock,
}

_BUILDERS: dict[str, Callable[[ProviderConfig], ModelProvider]] = {
    **_ADAPTERS,
    ROUTER_NAME: _build_router,
}

PROVIDER_NAMES: tuple[str, ...] = tuple(sorted(_BUILDERS))


def build_provider(config: ProviderConfig) -> ModelProvider:
    """Construct the configured provider.

    Raises :class:`ConfigurationError` for an unknown provider name, a missing
    model, or provider settings the adapter rejects.
    """
    builder = _BUILDERS.get(config.provider)
    if builder is None:
        raise ConfigurationError(
            f"unknown provider '{config.provider}': expected one of {', '.join(PROVIDER_NAMES)}"
        )
    config.resolved_model()  # fail on a missing model before constructing anything
    return builder(config)


def load_routes(path: Path) -> tuple[RouteConfig, ...]:
    """Load the router's routes from a JSON file (see ``docs/examples/routes.json``)."""
    data = read_json_object(path, "routes file")
    try:
        return _RoutesFile.model_validate(data).routes
    except ValidationError as exc:
        raise ConfigurationError(
            f"invalid routes file '{path}': {describe_validation_error(exc)}"
        ) from exc
