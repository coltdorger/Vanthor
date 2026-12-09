"""Usage and cost accounting (ADR-0012).

Three small pieces, all plain data and arithmetic with no I/O of their own:

* :class:`UsageLedger` adds up the :class:`~vanthor.core.messages.Usage` of
  every model response in one execution, per provider and model.
* :class:`PriceTable` holds prices the *operator* supplies. VANTHOR ships no
  prices: they change, they differ per contract, and a stale built-in number
  would be a confident lie.
* :meth:`PriceTable.cost_of` turns a ledger into a :class:`CostReport`.

The rule that shapes all of it: **an unknown cost is reported as unknown
(``None``), never as zero.** A model with no price, or a call whose provider
reported no token counts, makes the total unknown. "Free" has to be said
explicitly, by pricing a model at ``0``.

The runtime decides *when* to record (once per response it receives). The
types live in ``gateway/`` because token accounting and cost tracking are
gateway responsibilities and ``config/`` needs to load a price table without
importing the runtime's internals.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Context, Decimal, Inexact
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    SerializerFunctionWrapHandler,
    ValidationError,
    model_serializer,
    model_validator,
)

from vanthor.core.errors import AccountingError, ConfigurationError
from vanthor.core.messages import MAX_TOKEN_COUNT, Usage
from vanthor.gateway.adapter_support import clip_detail
from vanthor.gateway.config_files import describe_validation_error, read_json_object

TOKENS_PER_PRICE_UNIT_EXPONENT = 6  # prices are quoted per 10**6 tokens
MAX_NAME_CHARS = 128

# Cost arithmetic is exact or it is an error. Trapping Inexact means a result
# that would need rounding raises instead of being silently rounded. 60 digits
# are enough because both factors are bounded: a ledger holds at most
# MAX_TOKEN_COUNT tokens (16 digits) and a price has at most 18 digits, so no
# product or sum of them comes near the precision. The token bound is what
# keeps that true: counts come from a provider's server, and an unbounded one
# would turn "exact or an error" into an exception in the middle of a run.
_EXACT = Context(prec=60, traps=[Inexact])


def format_money(value: Decimal) -> str:
    """Fixed-point text with no exponent and no trailing zeros (``0.00015``)."""
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


# Money is a Decimal in Python and a plain string in JSON. A JSON number would
# be read back as a float by most consumers, which is the inexactness Decimal
# is here to avoid.
Money = Annotated[Decimal, PlainSerializer(format_money, return_type=str, when_used="json")]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# ------------------------------------------------------------------- usage
class ModelUsage(_Frozen):
    """What one provider and model consumed during an execution."""

    provider: str
    model: str
    calls: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    # Calls whose provider reported zero input or zero output tokens. Adapters
    # map a missing count to 0 (ADR-0011), so 0 here means "not reported", and
    # the cost of such a call can't be computed from the counts. A streamed
    # response that was cut off is counted here too (ADR-0013).
    unmetered_calls: int = Field(default=0, ge=0)
    # Which route of a named chain these calls went to (``chat/fast``), or ""
    # for a provider that was called directly and for the unnamed router
    # (ADR-0024, section 13.4). See :func:`merged_route` for the one case
    # where it is not a single route.
    route: str = ""

    @model_serializer(mode="wrap")
    def _without_an_empty_route(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # A run that no chain answered is written down exactly as before
        # there were chains: events and JSON output gain a key only when
        # there is a route to name.
        data: dict[str, Any] = handler(self)
        if not data.get("route"):
            data.pop("route", None)
        return data

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


# What a ledger line says when its calls went to more than one route.
MIXED_ROUTE = "*"


def merged_route(current: str, new: str) -> str:
    """The label of a ledger line that already has ``current`` and gets a
    call labelled ``new``.

    The ledger's key is provider and model, because that is what a price
    belongs to. Two routes of one chain can name the same provider and
    model (the same host asked twice), and their calls are then one line.
    That line can't name one route, so it names the chain and says "more
    than one": ``chat/*``. Calls with nothing in common are ``*``. The cost
    per chain stays exact either way.
    """
    if current == new:
        return current
    chain, _, _ = current.partition("/")
    other, _, _ = new.partition("/")
    if chain and chain == other and "/" in current and "/" in new:
        return f"{chain}/{MIXED_ROUTE}"
    return MIXED_ROUTE


class UsageLedger:
    """Cumulative usage for one execution, broken down by provider and model.

    The breakdown is keyed by what *answered* (``ModelResponse.provider`` and
    ``.model``), not by what the runtime asked for, because with routing those
    differ and the price depends on who actually did the work. "What answered"
    is the model the adapter was asked for, never a name a remote server
    chose: see ADR-0012 section 1.

    The ledger as a whole holds at most ``MAX_TOKEN_COUNT`` tokens in each
    direction. A call that would take it past that is refused with an
    :class:`AccountingError` and nothing is recorded, so the totals always fit
    a :class:`Usage` and the cost arithmetic stays exact.
    """

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], ModelUsage] = {}

    def record(
        self,
        *,
        provider: str,
        model: str,
        usage: Usage,
        complete: bool = True,
        route: str | None = None,
    ) -> ModelUsage:
        """Add one model response's usage and return that model's running entry.

        The entry's ``provider`` and ``model`` are the sanitized names, which
        is what callers should put in events.

        ``complete=False`` is for a call that may have cost something but
        never became a response: a stream that was cut off, a request whose
        answer was lost or unusable (ADR-0012 section 3, ADR-0013 section 8).
        Whatever tokens were reported are added, because they were spent. It
        is not counted as a call, because no response was received. And it
        always counts as unmetered: the counts are a lower bound at best, so
        a cost computed from them would be too.

        ``route`` is the label a named chain put on the call (``chat/fast``).
        It is kept with the entry and is not part of its key.
        """
        # Names come from provider responses, so they are untrusted text that
        # ends up in events and console lines.
        key = (clip_detail(provider, MAX_NAME_CHARS), clip_detail(model, MAX_NAME_CHARS))
        # A label is text from a response too, like the names.
        label = clip_detail(route, MAX_NAME_CHARS) if route else ""
        current = self._entries.get(key)
        if current is None:
            current = ModelUsage(provider=key[0], model=key[1], route=label)
        total = self.total
        if (
            not 0 <= usage.input_tokens <= MAX_TOKEN_COUNT - total.input_tokens
            or not 0 <= usage.output_tokens <= MAX_TOKEN_COUNT - total.output_tokens
        ):
            # Usage validates its own fields, so this takes either an object
            # built without validation or an absurd number of absurd calls.
            raise AccountingError("token counts are outside the range the ledger can account for")
        unmetered = not complete or usage.input_tokens == 0 or usage.output_tokens == 0
        entry = ModelUsage(
            provider=key[0],
            model=key[1],
            calls=current.calls + (1 if complete else 0),
            input_tokens=current.input_tokens + usage.input_tokens,
            output_tokens=current.output_tokens + usage.output_tokens,
            unmetered_calls=current.unmetered_calls + (1 if unmetered else 0),
            route=merged_route(current.route, label),
        )
        self._entries[key] = entry
        return entry

    @property
    def calls(self) -> int:
        """Model responses received. Failed attempts are not counted."""
        return sum(entry.calls for entry in self._entries.values())

    @property
    def total(self) -> Usage:
        return Usage(
            input_tokens=sum(entry.input_tokens for entry in self._entries.values()),
            output_tokens=sum(entry.output_tokens for entry in self._entries.values()),
        )

    def by_model(self) -> tuple[ModelUsage, ...]:
        """One entry per (provider, model), in the order they first answered."""
        return tuple(self._entries.values())


# ------------------------------------------------------------------ prices
_Price = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=9, allow_inf_nan=False)]


class ModelPrice(_Frozen):
    """The price of one model, per million tokens, in the table's currency.

    ``provider`` is optional. Without it the price applies to that model name
    whichever provider serves it. With it, the price applies only to that
    provider and wins over a provider-less entry, which is how the same model
    can be free locally and paid when hosted.
    """

    model: str = Field(min_length=1, max_length=MAX_NAME_CHARS)
    provider: str | None = Field(default=None, min_length=1, max_length=MAX_NAME_CHARS)
    input_per_million: _Price
    output_per_million: _Price

    @property
    def is_free(self) -> bool:
        return self.input_per_million == 0 and self.output_per_million == 0

    def cost(self, usage: ModelUsage) -> Decimal:
        """The exact cost of ``usage`` at this price."""
        spent = _EXACT.add(
            _EXACT.multiply(Decimal(usage.input_tokens), self.input_per_million),
            _EXACT.multiply(Decimal(usage.output_tokens), self.output_per_million),
        )
        # Dividing by a million is a shift of the decimal point, which scaleb
        # does without any rounding.
        return _EXACT.scaleb(spent, -TOKENS_PER_PRICE_UNIT_EXPONENT)


UnknownReason = Literal["no_price", "usage_missing"]


class ModelCost(_Frozen):
    provider: str
    model: str
    cost: Money | None
    # Why ``cost`` is None: the table has no entry for this model, or the
    # token counts of at least one call are missing or incomplete (not
    # reported, or the call never became a response).
    unknown_reason: UnknownReason | None = None


class CostReport(_Frozen):
    """What an execution cost, as far as the price table can say."""

    currency: str
    # None unless the cost of *every* model that answered is known. A sum that
    # leaves something out would look like a total and be an undercount.
    total: Money | None
    # The part that is known: a lower bound on the real cost.
    known_subtotal: Money
    by_model: tuple[ModelCost, ...] = ()

    @property
    def unknown(self) -> tuple[ModelCost, ...]:
        return tuple(entry for entry in self.by_model if entry.cost is None)


class PriceTable(_Frozen):
    """Operator-supplied prices. The default table is empty: nothing is known."""

    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    prices: tuple[ModelPrice, ...] = ()

    @model_validator(mode="after")
    def _no_duplicates(self) -> PriceTable:
        seen: set[tuple[str | None, str]] = set()
        for price in self.prices:
            key = (price.provider, price.model)
            if key in seen:
                where = f"{price.provider}/{price.model}" if price.provider else price.model
                raise ValueError(f"model '{where}' is priced more than once")
            seen.add(key)
        return self

    def price_for(self, provider: str, model: str) -> ModelPrice | None:
        """The provider-specific price if there is one, else the model's, else None.

        Matching is exact. A near miss (a tag, a dated alias) stays unknown,
        and the report names the exact provider and model to add.
        """
        fallback: ModelPrice | None = None
        for price in self.prices:
            if price.model != model:
                continue
            if price.provider == provider:
                return price
            if price.provider is None:
                fallback = price
        return fallback

    def cost_of(self, usages: Iterable[ModelUsage]) -> CostReport:
        entries: list[ModelCost] = []
        subtotal = Decimal(0)
        for usage in usages:
            price = self.price_for(usage.provider, usage.model)
            cost: Decimal | None
            reason: UnknownReason | None = None
            if price is None:
                cost, reason = None, "no_price"
            elif price.is_free:
                cost = Decimal(0)  # free is free, however many tokens went unreported
            elif usage.unmetered_calls:
                cost, reason = None, "usage_missing"
            else:
                cost = price.cost(usage)
            if cost is not None:
                subtotal = _EXACT.add(subtotal, cost)
            entries.append(
                ModelCost(
                    provider=usage.provider, model=usage.model, cost=cost, unknown_reason=reason
                )
            )
        complete = all(entry.cost is not None for entry in entries)
        return CostReport(
            currency=self.currency,
            total=subtotal if complete else None,
            known_subtotal=subtotal,
            by_model=tuple(entries),
        )


def load_price_table(path: Path) -> PriceTable:
    """Load a price table from a JSON file (see ``docs/examples/price-table.json``)."""
    data = read_json_object(path, "price table")
    try:
        return PriceTable.model_validate(data)
    except ValidationError as exc:
        raise ConfigurationError(
            f"invalid price table '{path}': {describe_validation_error(exc)}"
        ) from exc
