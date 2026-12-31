"""Provider selection: turn configuration into a :class:`ModelProvider`.

This is the one place that knows which adapters exist. Interfaces (the CLI
today, the HTTP API later) call :func:`build_provider` and hand the result to
the runtime, which is why adding a provider never touches ``runtime/``.

The factory lives in ``gateway/`` and takes its own small config type instead
of ``config.Settings``, because ``config`` imports ``runtime`` and ``gateway``
must not (AGENTS.md §5).
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator

from vanthor.core.errors import ConfigurationError, ProviderError
from vanthor.gateway.adapter_support import clip_detail
from vanthor.gateway.anthropic import DEFAULT_BASE_URL as DEFAULT_ANTHROPIC_BASE_URL
from vanthor.gateway.anthropic import AnthropicProvider
from vanthor.gateway.bedrock import DEFAULT_REGION as DEFAULT_BEDROCK_REGION
from vanthor.gateway.bedrock import BedrockProvider
from vanthor.gateway.config_files import describe_validation_error, read_json_object
from vanthor.gateway.mock import ArithmeticMockProvider
from vanthor.gateway.ollama import DEFAULT_BASE_URL, DEFAULT_TIMEOUT_SECONDS, OllamaProvider
from vanthor.gateway.openai_compat import (
    COMPAT_PREFIX,
    Endpoint,
    build_endpoint_provider,
    endpoint_of,
)
from vanthor.gateway.provider import ModelProvider, ModelRequest, ModelResponse
from vanthor.gateway.routing import (
    CHAIN_PREFIX,
    ROUTER_NAME,
    Route,
    RoutingProvider,
    chain_of,
    is_chain_name,
    why_not_route_names,
)
from vanthor.gateway.transport import DEFAULT_CONNECT_TIMEOUT_SECONDS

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


# How many chains one routes file may name. A chain is a purpose (``chat``,
# ``work``), and nobody has dozens of purposes: a bound keeps a mistaken file
# from building hundreds of providers.
MAX_CHAINS = 16


class RoutesFile(BaseModel):
    """A routes file: the unnamed router's routes, named chains, or both.

    ``routes`` is the provider ``router``, as before ADR-0024. ``chains`` maps
    a name to an ordered list of the same kind, and the chain ``chat`` is the
    provider ``route_chat`` (section 13.2).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    routes: tuple[RouteConfig, ...] = ()
    chains: dict[str, tuple[RouteConfig, ...]] = Field(default_factory=dict, max_length=MAX_CHAINS)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.routes and not self.chains:
            raise ValueError("a routes file needs 'routes', 'chains' or both")
        for name, routes in self.chains.items():
            if not is_chain_name(name):
                raise ValueError(
                    "a chain's name is lower-case letters, digits or '_', at most 26 characters"
                )
            if not routes:
                raise ValueError(f"chain '{name}' needs at least one route")
        # Every list is checked when the file is read, not only the one a run
        # is about to build: a `work` chain with two routes of one name is
        # found by the first `route_chat` run, not weeks later by the worker
        # (ADR-0024, decision 27). The rule is the router's own.
        lists = [("'routes'", self.routes)]
        lists += [(f"chain '{name}'", routes) for name, routes in self.chains.items()]
        for what, listed in lists:
            problem = why_not_route_names(route.name or route.provider for route in listed)
            if problem is not None:
                raise ValueError(f"{what}: {problem}")
        return self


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
    # How long connecting may take, inside timeout_seconds (ADR-0024,
    # decision 39). For a route of a chain with a bound on the first event it
    # is at most that bound: the chain has left the route by then anyway.
    connect_timeout_seconds: float = Field(default=DEFAULT_CONNECT_TIMEOUT_SECONDS, gt=0)
    # The OpenAI-compatible endpoints of the endpoints file (ADR-0024,
    # section 4.3). The endpoint NAME is the provider ``compat_NAME``. There
    # is no default: with none listed, no such provider exists.
    endpoints: tuple[Endpoint, ...] = ()
    # The keys that were read for them, by endpoint name. Read in ``cli/``
    # (the one place), SecretStr so that a repr shows asterisks, and never
    # written anywhere.
    endpoint_keys: dict[str, SecretStr] = Field(default_factory=dict)
    # Only used by the "router" provider and by a named chain ("route_NAME"),
    # in preference order. For a chain these are that chain's routes: whoever
    # builds the config has already picked them out of the routes file.
    routes: tuple[RouteConfig, ...] = ()
    # How long a named chain waits for the first event of a streamed answer
    # before it leaves the route (ADR-0024, section 13.3). None: no bound.
    # The unnamed router never applies it.
    first_event_seconds: float | None = Field(default=None, gt=0)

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
        if self.provider == ROUTER_NAME or chain_of(self.provider) is not None:
            return ROUTER_MODEL_LABEL
        raise ConfigurationError(
            f"provider '{self.provider}' needs a model: set VANTHOR_MODEL or pass --model "
            "(for example --model llama3.2 for Ollama)"
        )

    def endpoint(self, provider: str) -> Endpoint | None:
        """The endpoint the provider name ``compat_NAME`` names, if it is listed."""
        name = endpoint_of(provider)
        return next((found for found in self.endpoints if found.name == name), None)


def _build_mock(config: ProviderConfig) -> ModelProvider:
    return ArithmeticMockProvider(config.resolved_model())


def _build_ollama(config: ProviderConfig) -> ModelProvider:
    return OllamaProvider(
        base_url=config.ollama_base_url,
        timeout_seconds=config.timeout_seconds,
        connect_timeout_seconds=config.connect_timeout_seconds,
    )


def _build_compat(config: ProviderConfig) -> ModelProvider:
    """An endpoint of the endpoints file. One that is not listed does not
    exist: there is no default address (ADR-0024, section 4.3)."""
    endpoint = config.endpoint(config.provider)
    if endpoint is None:
        has = ", ".join(sorted(found.provider for found in config.endpoints)) or "none"
        raise ConfigurationError(
            f"provider '{config.provider}' is not an endpoint of the endpoints file "
            f"(it has {has}): set VANTHOR_ENDPOINTS_FILE to a file that lists it "
            "(see docs/examples/endpoints.json)"
        )
    return build_endpoint_provider(
        endpoint,
        api_key=config.endpoint_keys.get(endpoint.name),
        timeout_seconds=config.timeout_seconds,
        connect_timeout_seconds=config.connect_timeout_seconds,
    )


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
    return RoutingProvider(_routes(config))


def _build_chain(config: ProviderConfig) -> ModelProvider:
    """A named chain: the same router, with a name, a label for the ledger
    and the bound on a stream's first event (ADR-0024, section 13)."""
    chain = chain_of(config.provider)
    if chain is None:  # pragma: no cover - build_provider asked before it called
        raise ConfigurationError(f"'{config.provider}' does not name a chain")
    if not config.routes:
        raise ConfigurationError(
            f"provider '{config.provider}' needs the chain '{chain}': set VANTHOR_ROUTES_FILE "
            'to a routes file with "chains" (see docs/examples/routes-by-purpose.json)'
        )
    return RoutingProvider(
        _routes(config), chain=chain, first_event_seconds=config.first_event_seconds
    )


def _routes(config: ProviderConfig) -> list[Route]:
    routes: list[Route] = []
    for route in config.routes:
        builder = _adapter(route.provider)
        if builder is None:
            if route.provider == ROUTER_NAME or route.provider.startswith(CHAIN_PREFIX):
                # Said on its own, because it is the mistake a person makes
                # on purpose: a chain is a list of adapters, never of chains.
                raise ConfigurationError(
                    f"route provider '{route.provider}' is a router or a chain: a route names "
                    f"one of {_ADAPTERS_SHOWN}, and a chain can't contain a chain"
                )
            raise ConfigurationError(
                f"route provider '{route.provider}' is not one of {_ADAPTERS_SHOWN}"
            )
        # A route is built exactly like a standalone provider, so it gets the
        # same validation and the same per-provider settings.
        leaf = config.model_copy(
            update={
                "provider": route.provider,
                "model": route.model,
                "routes": (),
                "first_event_seconds": None,
                # A chain leaves a silent route at its bound. A connection
                # attempt that outlives the bound would only keep a thread.
                "connect_timeout_seconds": min(
                    config.connect_timeout_seconds,
                    config.first_event_seconds or config.connect_timeout_seconds,
                ),
            }
        )
        routes.append(
            Route(
                name=route.name or route.provider,
                provider=builder(leaf),
                model=leaf.resolved_model(),
                supports_tools=route.supports_tools,
            )
        )
    return routes


# Providers that talk to a model themselves. A route must name one of these,
# so a router can't contain another router through configuration.
_ADAPTERS: dict[str, Callable[[ProviderConfig], ModelProvider]] = {
    "mock": _build_mock,
    "ollama": _build_ollama,
    "anthropic": _build_anthropic,
    "bedrock": _build_bedrock,
}

_ADAPTERS_SHOWN = f"{', '.join(sorted(_ADAPTERS))}, or {COMPAT_PREFIX}NAME for an endpoint"


def _adapter(provider: str) -> Callable[[ProviderConfig], ModelProvider] | None:
    """The builder of a provider that talks to a model itself, or None."""
    if endpoint_of(provider) is not None:
        return _build_compat
    return _ADAPTERS.get(provider)


_BUILDERS: dict[str, Callable[[ProviderConfig], ModelProvider]] = {
    **_ADAPTERS,
    ROUTER_NAME: _build_router,
}

# Not a model provider, and never built here (ADR-0026, decision 7). An
# agent stored with this word named the Claude Code CLI as Forge's coder.
# Nothing starts that CLI now (ADR-0030: the bridge was removed), and every
# task of such an agent is refused. The word stays a provider's *name* so
# that a stored agent can still be read and shown, and so that every rule
# about where a model is treats it as "not on this machine". Nothing in
# ``gateway/`` knows more of it than this.
CODER_PROCESS_NAME = "claude_code"


class NoModel:
    """What stands where a run's model provider would stand, for an agent
    whose provider word is ``claude_code`` (ADR-0026, section 8). It is no
    provider: :func:`build_provider` builds nothing for that word, and the
    worker refuses every task of such an agent before anything is called
    (ADR-0030). Should anything call it all the same, it answers nothing."""

    name = CODER_PROCESS_NAME

    async def complete(self, request: ModelRequest) -> ModelResponse:
        raise ProviderError(
            f"{CODER_PROCESS_NAME} is not a model provider: it answers no model call"
        )


PROVIDER_NAMES: tuple[str, ...] = tuple(sorted(_BUILDERS))
# How a person is told what a provider may be named.
PROVIDER_NAMES_SHOWN = (
    f"{', '.join(PROVIDER_NAMES)}, {COMPAT_PREFIX}NAME for an endpoint, "
    f"or {CHAIN_PREFIX}NAME for a chain"
)


def is_provider_name(name: str) -> bool:
    """Whether ``name`` can be a provider: a built-in word, ``compat_NAME``
    for an endpoint of the endpoints file, or ``route_NAME`` for a chain of
    the routes file. Whether a file has that endpoint or that chain is known
    only when the file is read."""
    return (
        name in _BUILDERS
        or name == CODER_PROCESS_NAME
        or endpoint_of(name) is not None
        or chain_of(name) is not None
    )


def provider_name(value: str) -> str:
    """``value`` if it can name a provider, for a command line's ``type=``.

    Raises :class:`argparse.ArgumentTypeError` otherwise. A parser prints
    that message as it is, so a wrong ``--provider`` is answered with the
    names that are allowed, with exit code 2 like a wrong choice. (A
    ``ValueError`` would be reported as "invalid provider_name value", which
    names a function and no provider.)
    """
    if not is_provider_name(value):
        raise argparse.ArgumentTypeError(
            f"'{clip_detail(value, 64)}' is not a provider: expected one of {PROVIDER_NAMES_SHOWN}"
        )
    return value


_NO_MODEL = (
    f"'{CODER_PROCESS_NAME}' is not a model provider: it names the Claude Code CLI, "
    "which this build of VANTHOR never starts (ADR-0030). Choose a model provider"
)


def model_provider_name(value: str) -> str:
    """As :func:`provider_name`, for a command that stores the name for
    runs to come (``agents create``, ``agents update``).

    The word of the removed coder bridge is still a provider's *name*: an
    agent stored with it is read, shown and refused. It names no model,
    though, and no run of an agent that has it is ever started, so a
    command does not store it any more (review of Phase 1, 2026-12-21).
    Refused here, a person learns it where the word is typed, not from a
    task that failed.
    """
    if value == CODER_PROCESS_NAME:
        raise argparse.ArgumentTypeError(_NO_MODEL)
    return provider_name(value)


def build_provider(config: ProviderConfig) -> ModelProvider:
    """Construct the configured provider.

    Raises :class:`ConfigurationError` for an unknown provider name, a missing
    model, or provider settings the adapter rejects.
    """
    if config.provider == CODER_PROCESS_NAME:
        raise ConfigurationError(_NO_MODEL)
    builder = _BUILDERS.get(config.provider) or _adapter(config.provider)
    if builder is None and chain_of(config.provider) is not None:
        builder = _build_chain
    if builder is None:
        raise ConfigurationError(
            f"unknown provider '{config.provider}': expected one of {PROVIDER_NAMES_SHOWN}"
        )
    config.resolved_model()  # fail on a missing model before constructing anything
    return builder(config)


def load_routes_file(path: Path) -> RoutesFile:
    """Load a routes file: the router's routes and the named chains."""
    data = read_json_object(path, "routes file")
    try:
        return RoutesFile.model_validate(data)
    except ValidationError as exc:
        raise ConfigurationError(
            f"invalid routes file '{path}': {describe_validation_error(exc)}"
        ) from exc


def load_routes(path: Path) -> tuple[RouteConfig, ...]:
    """Load the router's routes from a JSON file (see ``docs/examples/routes.json``).

    Empty for a file that only has chains: the provider ``router`` then says
    that it needs routes.
    """
    return load_routes_file(path).routes


def load_chain(path: Path, chain: str) -> tuple[RouteConfig, ...]:
    """The routes of the chain ``chain`` in the routes file at ``path``.

    A chain that is not in the file is an error that names the chains that
    are, so a typing error in ``VANTHOR_PROVIDER=route_caht`` is found when
    the provider is built and not at the first call.
    """
    chains = load_routes_file(path).chains
    routes = chains.get(chain)
    if routes is None:
        has = ", ".join(sorted(chains)) if chains else "no chains"
        raise ConfigurationError(
            f"routes file '{path}' has no chain '{chain}' (it has {has}): "
            f"the provider {CHAIN_PREFIX}{chain} needs one"
        )
    return routes
