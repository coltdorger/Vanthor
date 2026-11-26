"""Basic model routing (ADR-0012).

A :class:`RoutingProvider` is a :class:`~vanthor.gateway.provider.ModelProvider`
made of other providers. The runtime calls it like any adapter and never
learns that a choice was made, which is why routing needs no runtime change.

The rules are deliberately few, and all of them are declared, not learned:

1. **Order is preference.** Routes are tried in the order they are listed.
   Put the one you want used first (usually the cheapest that is good enough).
2. **Capability.** A request that offers tools only goes to routes that
   declare ``supports_tools``.
3. **Fallback follows the runtime's retry.** The router makes exactly one
   provider call per ``complete()``. Which route gets it depends on
   ``ModelRequest.attempt``: attempt 1 goes to the first eligible route,
   attempt 2 to the second, and so on, wrapping around. The runtime only
   makes another attempt after a *retryable* ``ProviderError``, so that is
   the only thing that triggers a fallback, and ``max_provider_retries``
   remains the single budget for "how many times may one model invocation
   be tried".

Same request and same attempt number always pick the same route. The router
keeps no state between calls, so it is safe to share between executions.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from vanthor.core.errors import ConfigurationError, InvalidModelResponse, ProviderError
from vanthor.gateway.adapter_support import clip_detail
from vanthor.gateway.provider import ModelProvider, ModelRequest, ModelResponse
from vanthor.gateway.streaming import (
    StreamEvent,
    StreamingModelProvider,
    StreamStart,
    replay_as_stream,
)

ROUTER_NAME = "router"
_ROUTE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


@dataclass(frozen=True)
class Route:
    """One destination: a provider, the model to ask it for, and what it can do."""

    name: str
    provider: ModelProvider
    model: str
    supports_tools: bool = True

    def describe(self) -> str:
        return f"route '{self.name}' ({self.provider.name}/{clip_detail(self.model, 128)})"


class RoutingProvider:
    """Chooses one of several providers for each request by declared rules."""

    def __init__(self, routes: Sequence[Route]) -> None:
        if not routes:
            raise ConfigurationError("a router needs at least one route")
        seen: set[str] = set()
        for route in routes:
            if not _ROUTE_NAME.fullmatch(route.name):
                raise ConfigurationError(
                    f"invalid route name {route.name!r}: use letters, digits, '.', '_' or '-'"
                )
            if route.name in seen:
                raise ConfigurationError(f"route name '{route.name}' is used more than once")
            if not route.model.strip():
                raise ConfigurationError(f"route '{route.name}' needs a model")
            seen.add(route.name)
        self._routes = tuple(routes)

    @property
    def name(self) -> str:
        return ROUTER_NAME

    @property
    def routes(self) -> tuple[Route, ...]:
        return self._routes

    def eligible(self, request: ModelRequest) -> tuple[Route, ...]:
        """Routes able to serve ``request``, in preference order."""
        if request.tools:
            return tuple(route for route in self._routes if route.supports_tools)
        return self._routes

    def select(self, request: ModelRequest) -> Route:
        """The route this request and attempt number go to."""
        eligible = self.eligible(request)
        if not eligible:
            # Sending the request to a route that can't use tools would
            # silently drop them. Refusing is the honest outcome, and trying
            # again can't change it.
            raise ProviderError(
                "no route supports tool calling, and this request offers tools", retryable=False
            )
        return eligible[(request.attempt - 1) % len(eligible)]

    async def complete(self, request: ModelRequest) -> ModelResponse:
        route = self.select(request)
        routed = request.model_copy(update={"model": route.model})
        with _route_errors(route):
            return _checked(route, await route.provider.complete(routed))

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        """Stream from the selected route (ADR-0013).

        Route selection, error mapping and the provider stamp are the same as
        in :meth:`complete`. A route whose provider can't stream is asked to
        ``complete()`` and its answer is delivered as one piece, so the router
        can always offer streaming whatever its routes are made of.
        """
        route = self.select(request)
        routed = request.model_copy(update={"model": route.model})
        with _route_errors(route):
            if isinstance(route.provider, StreamingModelProvider):
                events = route.provider.stream(routed)
                try:
                    async for event in events:
                        if isinstance(event, StreamStart) and event.provider is None:
                            event = event.model_copy(update={"provider": route.provider.name})
                        yield event
                finally:
                    # Closing the router's stream closes the route's, so an
                    # abandoned stream releases its connection.
                    close = getattr(events, "aclose", None)
                    if close is not None:
                        await close()
            else:
                response = _checked(route, await route.provider.complete(routed))
                for event in replay_as_stream(response):
                    yield event


def candidate_models(provider: ModelProvider, model: str) -> tuple[tuple[str, str], ...]:
    """The provider and model pairs a call to ``provider`` may be answered by.

    For a router that is every route, because a retry may fall back to any of
    them. For anything else it is the provider itself and the model asked
    for. The runtime uses it to decide, before a call, whether the call could
    cost anything (ADR-0018, section 11).
    """
    if isinstance(provider, RoutingProvider):
        return tuple((route.provider.name, route.model) for route in provider.routes)
    return ((provider.name, model),)


@contextmanager
def _route_errors(route: Route) -> Iterator[None]:
    """Re-raise a route's failure with the route named, classification unchanged."""
    try:
        yield
    except ProviderError as exc:
        # Same classification, plus which route failed, so a model.retry
        # event shows what the fallback is falling back *from*.
        # The route is also recorded as who was asked: if the answer was lost
        # (exc.unmetered), the runtime accounts for it under this route's
        # provider and model, not under "router/auto", which has no price.
        raise ProviderError(
            f"{route.describe()}: {exc.message}",
            retryable=exc.retryable,
            unmetered=exc.unmetered,
            provider=exc.provider or route.provider.name,
            model=exc.model or route.model,
        ) from exc
    except InvalidModelResponse as exc:
        raise InvalidModelResponse(f"{route.describe()}: {exc.message}") from exc
    except Exception as exc:
        # The contract (ADR-0011): no raw exception leaves a provider.
        raise ProviderError(
            f"{route.describe()} raised an unexpected {type(exc).__name__}", retryable=False
        ) from exc


def _checked(route: Route, response: object) -> ModelResponse:
    if not isinstance(response, ModelResponse):
        raise InvalidModelResponse("returned a non-ModelResponse")
    if response.provider is None:
        # Stamp who actually answered. A nested router has already done so.
        response = response.model_copy(update={"provider": route.provider.name})
    return response
