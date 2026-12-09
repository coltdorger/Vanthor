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

**Named chains** (ADR-0024, section 13). A routes file can name several
ordered lists, one per purpose (``chat``, ``work``). Each is this same class
with a name: its provider name is ``route_`` and the chain's name
(``route_chat``), and it does two things the unnamed router does not:

* It **labels** what it returns with the chain and the route that answered
  (``chat/fast``), on a response and on the first event of a stream, so the
  usage ledger can say what each route cost.
* It can **bound the wait for the first event of a stream**
  (``first_event_seconds``). A route that sends nothing in that time is left
  with a retryable error, which is what makes the runtime's next attempt go
  to the next route. Only the first event is bounded: once anything has
  arrived the route's own deadline is the only clock, so an answer that
  began is never cut by this.

Neither is state: the label is worked out from the route, and the bound is
one timer per call. While the first host is down, every call waits out the
bound again before the second host is asked. There is no circuit breaker.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Iterable, Iterator, Sequence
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
# A named chain is the provider "route_" + its name. Lower case, digits and
# "_" only, and at most 26 characters, so that the whole provider name fits
# the pattern an agent's stored provider already has (32 characters).
CHAIN_PREFIX = "route_"
_CHAIN_NAME = re.compile(r"^[a-z0-9][a-z0-9_]{0,25}$")
_ROUTE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def why_not_route_names(names: Iterable[str]) -> str | None:
    """Why ``names`` can't be the route names of one router, or None.

    One rule for the two places that ask: the router when it is built, and
    the routes file when it is read, which asks for every chain in the file
    and not only for the one a run is about to use (ADR-0024, decision 27).
    """
    seen: set[str] = set()
    for name in names:
        if not _ROUTE_NAME.fullmatch(name):
            return f"invalid route name {name!r}: use letters, digits, '.', '_' or '-'"
        if name in seen:
            return f"route name '{name}' is used more than once"
        seen.add(name)
    return None


def is_chain_name(name: str) -> bool:
    """Whether ``name`` can name a chain in a routes file."""
    return _CHAIN_NAME.fullmatch(name) is not None


def chain_of(provider_name: str) -> str | None:
    """The chain a provider name stands for (``route_chat`` gives ``chat``),
    or None when the name is not a chain's."""
    if not provider_name.startswith(CHAIN_PREFIX):
        return None
    chain = provider_name[len(CHAIN_PREFIX) :]
    return chain if is_chain_name(chain) else None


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

    def __init__(
        self,
        routes: Sequence[Route],
        *,
        chain: str | None = None,
        first_event_seconds: float | None = None,
    ) -> None:
        if not routes:
            raise ConfigurationError("a router needs at least one route")
        if chain is not None and not is_chain_name(chain):
            raise ConfigurationError(
                f"invalid chain name {chain!r}: use lower-case letters, digits or '_', "
                "at most 26 characters"
            )
        if first_event_seconds is not None and not first_event_seconds > 0:
            raise ConfigurationError("the wait for a stream's first event must be more than 0")
        self._chain = chain
        self._first_event_seconds = first_event_seconds
        problem = why_not_route_names(route.name for route in routes)
        if problem is not None:
            raise ConfigurationError(problem)
        for route in routes:
            if not route.model.strip():
                raise ConfigurationError(f"route '{route.name}' needs a model")
        self._routes = tuple(routes)

    @property
    def name(self) -> str:
        return ROUTER_NAME if self._chain is None else CHAIN_PREFIX + self._chain

    @property
    def chain(self) -> str | None:
        """The chain's name, or None for the unnamed router."""
        return self._chain

    @property
    def first_event_seconds(self) -> float | None:
        return self._first_event_seconds

    def label(self, route: Route) -> str | None:
        """What the usage ledger calls ``route``: ``CHAIN/ROUTE``. None for
        the unnamed router, which labels nothing."""
        return None if self._chain is None else f"{self._chain}/{route.name}"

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

    def asked(self, request: ModelRequest) -> tuple[str, str, str | None] | None:
        """Who a call with ``request`` is sent to: the route's provider, its
        model and its label. None when no route can serve the request.

        Selection keeps no state, so this is the same answer :meth:`complete`
        and :meth:`stream` acted on. The runtime asks it when a call ended
        without saying who had been asked (an answer that could not be
        mapped, a run stopped before a stream's first event), so that the
        call is still filed under the route it went to (ADR-0024, decision
        28).
        """
        try:
            route = self.select(request)
        except ProviderError:
            return None
        return route.provider.name, route.model, self.label(route)

    async def complete(self, request: ModelRequest) -> ModelResponse:
        route = self.select(request)
        routed = request.model_copy(update={"model": route.model})
        label = self.label(route)
        with _route_errors(route, label):
            return _checked(route, await route.provider.complete(routed), label)

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        """Stream from the selected route (ADR-0013).

        Route selection, error mapping and the provider stamp are the same as
        in :meth:`complete`. A route whose provider can't stream is asked to
        ``complete()`` and its answer is delivered as one piece, so the router
        can always offer streaming whatever its routes are made of.

        With ``first_event_seconds`` (a named chain), a route that streams is
        given that long to yield its first event. The bound is not applied to
        a route that can't stream: its first event *is* its whole answer, and
        the bound would cut a slow answer instead of leaving a dead host.
        """
        route = self.select(request)
        routed = request.model_copy(update={"model": route.model})
        label = self.label(route)
        with _route_errors(route, label):
            if isinstance(route.provider, StreamingModelProvider):
                events = route.provider.stream(routed)
                try:
                    waiting = self._first_event_seconds
                    while True:
                        try:
                            if waiting is None:
                                event = await anext(events)
                            else:
                                event = await _first_event(events, waiting)
                                waiting = None
                        except StopAsyncIteration:
                            break
                        if isinstance(event, StreamStart):
                            event = _stamped_start(event, route, label)
                        yield event
                finally:
                    # Closing the router's stream closes the route's, so an
                    # abandoned stream releases its connection.
                    close = getattr(events, "aclose", None)
                    if close is not None:
                        await close()
            else:
                response = _checked(route, await route.provider.complete(routed), label)
                for event in replay_as_stream(response):
                    yield event


async def _first_event(events: AsyncIterator[StreamEvent], seconds: float) -> StreamEvent:
    """The first event of ``events``, or a retryable error after ``seconds``.

    The timer is around this one wait and nothing else, so it can't fire
    after an event was handed on. Cancelling the wait runs the route's own
    cleanup (its ``finally``), which is what closes its connection.

    The error is ``unmetered``: the request went out, and a host that is
    silent may still be working and billing. "Unknown is never zero"
    (ADR-0012), here too.
    """
    timer = asyncio.timeout(seconds)
    try:
        async with timer:
            return await anext(events)
    except TimeoutError:
        if not timer.expired():
            raise  # the route's own timeout, not this bound: classified by the caller
        raise ProviderError(
            f"sent no first event of its stream within {seconds:g}s",
            retryable=True,
            unmetered=True,
        ) from None


def _stamped_start(event: StreamStart, route: Route, label: str | None) -> StreamStart:
    """``event`` saying who answers: the provider, and the route of a chain."""
    # The label is always written, also when it is None: the chain's own, or
    # none at all for the unnamed router. A provider can't choose what the
    # ledger files its answer under, inside a chain or outside one.
    update: dict[str, object] = {"route": label}
    if event.provider is None:
        update["provider"] = route.provider.name
    return event.model_copy(update=update)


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


def output_token_cap(provider: ModelProvider, requested: int) -> int:
    """The most output tokens one call to ``provider`` can have been allowed.

    ``requested`` is what the request carries. An adapter may send a cap of
    its own in its place (an endpoint of the endpoints file with
    ``max_output_tokens``, ADR-0024 decision 48) and says so with an
    attribute of that name. For a router it is the largest among its routes
    and ``requested``, because a lost call may have gone to any of them. The
    runtime uses it for the worst case of a call whose usage is unknown:
    that bound must never be lower than what was sent.
    """
    if isinstance(provider, RoutingProvider):
        return max([requested, *(output_token_cap(r.provider, requested) for r in provider.routes)])
    own = getattr(provider, "max_output_tokens", None)
    if isinstance(own, int) and not isinstance(own, bool) and own > 0:
        return own
    return requested


@contextmanager
def _route_errors(route: Route, label: str | None = None) -> Iterator[None]:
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
            route=label,
        ) from exc
    except InvalidModelResponse as exc:
        raise InvalidModelResponse(f"{route.describe()}: {exc.message}") from exc
    except Exception as exc:
        # The contract (ADR-0011): no raw exception leaves a provider.
        # Nobody classified this failure, so nobody knows whether the route
        # had done work before it: the call is unmetered ("unknown is never
        # zero", ADR-0012), exactly as the runtime counts the same exception
        # from a provider it called directly, and it is filed under the
        # route that was asked.
        raise ProviderError(
            f"{route.describe()} raised an unexpected {type(exc).__name__}",
            retryable=False,
            unmetered=True,
            provider=route.provider.name,
            model=route.model,
            route=label,
        ) from exc


def _checked(route: Route, response: object, label: str | None = None) -> ModelResponse:
    if not isinstance(response, ModelResponse):
        raise InvalidModelResponse("returned a non-ModelResponse")
    # The label is always written, also when it is None: the chain's own, or
    # none at all for the unnamed router. A provider can't choose what the
    # ledger files its answer under, inside a chain or outside one.
    update: dict[str, object] = {"route": label}
    if response.provider is None:
        # Stamp who actually answered. A nested router has already done so.
        update["provider"] = route.provider.name
    return response.model_copy(update=update)
