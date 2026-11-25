"""Usage ledger, price table and cost arithmetic (ADR-0012)."""

import json
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from vanthor.core.errors import ConfigurationError
from vanthor.core.messages import Usage
from vanthor.gateway.accounting import (
    ModelPrice,
    ModelUsage,
    PriceTable,
    UsageLedger,
    load_price_table,
)

EXAMPLES = Path(__file__).resolve().parents[2] / "docs" / "examples"


def price(model: str, inp: str, out: str, provider: str | None = None) -> ModelPrice:
    return ModelPrice(
        model=model,
        provider=provider,
        input_per_million=Decimal(inp),
        output_per_million=Decimal(out),
    )


def used(model: str, inp: int, out: int, *, provider: str = "p", unmetered: int = 0) -> ModelUsage:
    return ModelUsage(
        provider=provider,
        model=model,
        calls=1,
        input_tokens=inp,
        output_tokens=out,
        unmetered_calls=unmetered,
    )


# ------------------------------------------------------------------ ledger
def test_ledger_starts_empty():
    ledger = UsageLedger()
    assert ledger.calls == 0 and ledger.total == Usage() and ledger.by_model() == ()


def test_ledger_accumulates_per_provider_and_model_in_first_use_order():
    ledger = UsageLedger()
    ledger.record(provider="ollama", model="small", usage=Usage(input_tokens=10, output_tokens=2))
    ledger.record(provider="hosted", model="big", usage=Usage(input_tokens=100, output_tokens=50))
    ledger.record(provider="ollama", model="small", usage=Usage(input_tokens=5, output_tokens=1))
    # The same model name served by another provider is a separate line.
    ledger.record(provider="hosted", model="small", usage=Usage(input_tokens=1, output_tokens=1))

    assert ledger.calls == 4
    assert ledger.total == Usage(input_tokens=116, output_tokens=54)
    assert [(m.provider, m.model, m.calls, m.total_tokens) for m in ledger.by_model()] == [
        ("ollama", "small", 2, 18),
        ("hosted", "big", 1, 150),
        ("hosted", "small", 1, 2),
    ]


@pytest.mark.parametrize(
    "usage",
    [Usage(), Usage(input_tokens=7), Usage(output_tokens=7)],
)
def test_ledger_counts_calls_with_a_missing_token_count(usage):
    ledger = UsageLedger()
    ledger.record(provider="p", model="m", usage=usage)
    ledger.record(provider="p", model="m", usage=Usage(input_tokens=3, output_tokens=3))
    assert ledger.by_model()[0].unmetered_calls == 1


def test_an_incomplete_response_adds_tokens_but_is_not_a_call_and_is_never_metered():
    # A stream that was cut off (ADR-0013): the tokens were spent, no response
    # was received, and the counts are only a lower bound.
    ledger = UsageLedger()
    ledger.record(provider="p", model="m", usage=Usage(input_tokens=10, output_tokens=2))
    entry = ledger.record(
        provider="p", model="m", usage=Usage(input_tokens=50, output_tokens=3), complete=False
    )
    assert (entry.calls, entry.input_tokens, entry.output_tokens) == (1, 60, 5)
    assert entry.unmetered_calls == 1  # even though both counts were non-zero
    assert ledger.calls == 1 and ledger.total.total_tokens == 65

    paid = PriceTable(prices=(price("m", "1", "1"),)).cost_of(ledger.by_model())
    assert paid.total is None and paid.by_model[0].unknown_reason == "usage_missing"
    free = PriceTable(prices=(price("m", "0", "0"),)).cost_of(ledger.by_model())
    assert free.total == Decimal(0)


def test_ledger_sanitizes_names_from_provider_responses():
    ledger = UsageLedger()
    ledger.record(provider="p", model="evil\n[CORE] forged line" + "x" * 500, usage=Usage())
    name = ledger.by_model()[0].model
    assert "\n" not in name and len(name) <= 128


# ------------------------------------------------------------------ prices
def test_cost_is_exact_decimal_arithmetic():
    table = PriceTable(prices=(price("m", "0.15", "0.60"),))
    report = table.cost_of([used("m", 1_234_567, 89)])
    # 1234567 * 0.15 / 1e6 + 89 * 0.60 / 1e6, with no float anywhere.
    assert report.total == Decimal("0.18523845")
    assert report.known_subtotal == report.total
    assert report.currency == "USD" and report.unknown == ()


def test_a_tenth_stays_a_tenth():
    # The classic float failure: 0.1 + 0.2 != 0.3. One token at each price.
    table = PriceTable(prices=(price("a", "100000", "0"), price("b", "200000", "0")))
    report = table.cost_of([used("a", 1, 1), used("b", 1, 1)])
    assert report.total == Decimal("0.3")


def test_unknown_model_makes_the_total_unknown_not_zero():
    table = PriceTable(prices=(price("known", "1", "1"),))
    report = table.cost_of([used("known", 1_000_000, 0), used("mystery", 5, 5)])

    assert report.total is None
    assert report.known_subtotal == Decimal("1")  # a lower bound, clearly labelled
    assert [(c.model, c.cost, c.unknown_reason) for c in report.by_model] == [
        ("known", Decimal("1"), None),
        ("mystery", None, "no_price"),
    ]
    assert [c.model for c in report.unknown] == ["mystery"]


def test_an_empty_table_knows_nothing():
    report = PriceTable().cost_of([used("m", 1, 1)])
    assert report.total is None and report.by_model[0].unknown_reason == "no_price"


def test_no_usage_costs_nothing():
    # Nothing was received, so nothing is owed as far as VANTHOR can tell.
    report = PriceTable().cost_of([])
    assert report.total == 0 and report.by_model == ()


def test_free_must_be_explicit_and_is_then_zero():
    table = PriceTable(prices=(price("local", "0", "0"),))
    report = table.cost_of([used("local", 10_000, 10_000)])
    assert report.total == 0 and report.by_model[0].cost == 0


def test_missing_token_counts_make_a_paid_model_unknown():
    table = PriceTable(prices=(price("paid", "3", "15"), price("local", "0", "0")))
    report = table.cost_of([used("paid", 100, 0, unmetered=1), used("local", 0, 0, unmetered=1)])
    assert report.total is None
    paid, local = report.by_model
    assert (paid.cost, paid.unknown_reason) == (None, "usage_missing")
    # A free model is free however many tokens went unreported.
    assert (local.cost, local.unknown_reason) == (Decimal(0), None)


def test_a_provider_specific_price_wins_over_the_generic_one():
    table = PriceTable(prices=(price("llm", "2", "2"), price("llm", "0", "0", provider="ollama")))
    hosted = table.price_for("hosted", "llm")
    local = table.price_for("ollama", "llm")
    assert hosted is not None and hosted.input_per_million == 2
    assert local is not None and local.is_free
    assert table.price_for("ollama", "other") is None
    # Matching is exact: a tag is a different model until it is priced.
    assert table.price_for("ollama", "llm:latest") is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"input_per_million": "-1", "output_per_million": "0"},
        {"input_per_million": "NaN", "output_per_million": "0"},
        {"input_per_million": "Infinity", "output_per_million": "0"},
        {"input_per_million": "0", "output_per_million": "abc"},
        {"input_per_million": "0"},
    ],
)
def test_invalid_prices_are_rejected(kwargs):
    with pytest.raises(ValidationError):
        ModelPrice.model_validate({"model": "m", **kwargs})


def test_duplicate_prices_are_rejected():
    with pytest.raises(ValidationError, match="priced more than once"):
        PriceTable(prices=(price("m", "1", "1"), price("m", "2", "2")))
    with pytest.raises(ValidationError, match="'p/m' is priced more than once"):
        PriceTable(prices=(price("m", "1", "1", "p"), price("m", "2", "2", "p")))


def test_currency_must_be_a_three_letter_code():
    assert PriceTable(currency="EUR").currency == "EUR"
    with pytest.raises(ValidationError):
        PriceTable(currency="dollars")


def test_json_form_uses_plain_strings_for_money_and_null_for_unknown():
    table = PriceTable(prices=(price("m", "0.25", "0"), price("free", "0", "0")))
    dumped = table.cost_of([used("m", 3, 1), used("free", 9, 9), used("x", 1, 1)]).model_dump(
        mode="json"
    )
    assert json.loads(json.dumps(dumped)) == {
        "currency": "USD",
        "total": None,
        "known_subtotal": "0.00000075",  # no exponent, no float
        "by_model": [
            {"provider": "p", "model": "m", "cost": "0.00000075", "unknown_reason": None},
            {"provider": "p", "model": "free", "cost": "0", "unknown_reason": None},
            {"provider": "p", "model": "x", "cost": None, "unknown_reason": "no_price"},
        ],
    }


# ------------------------------------------------------------------ loading
def test_loads_the_documented_example():
    table = load_price_table(EXAMPLES / "price-table.json")
    assert table.currency == "USD"
    # The example only prices things that are genuinely free.
    assert table.prices and all(p.is_free for p in table.prices)
    assert table.price_for("mock", "mock-arithmetic-1") is not None


def test_decimal_numbers_in_the_file_are_read_exactly(tmp_path):
    path = tmp_path / "prices.json"
    path.write_text(
        '{"currency": "EUR", "prices": ['
        '{"model": "a", "input_per_million": 0.1, "output_per_million": "0.2"},'
        '{"model": "b", "provider": "x", "input_per_million": 3, "output_per_million": 15}]}',
        encoding="utf-8",
    )
    table = load_price_table(path)
    a = table.price_for("any", "a")
    assert a is not None
    assert (a.input_per_million, a.output_per_million) == (Decimal("0.1"), Decimal("0.2"))
    assert table.cost_of([used("b", 1_000_000, 1_000_000, provider="x")]).total == Decimal("18")


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "not valid JSON"),
        ('{"prices": [{"model": "m", "input_per_million": NaN, "output_per_million": 0}]}', "JSON"),
        ("[1, 2]", "must contain a JSON object"),
        ('{"currency": "usd"}', "invalid price table.*currency"),
        ('{"prices": [{"model": "m", "input_per_million": 1}]}', r"prices\.0\.output_per_million"),
        ('{"prices": [{"model": "m", "input": 1, "output_per_million": 1}]}', r"prices\.0\.input"),
        ('{"models": {}}', "models"),
    ],
)
def test_bad_price_tables_are_configuration_errors(tmp_path, content, message):
    path = tmp_path / "prices.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigurationError, match=message):
        load_price_table(path)


def test_missing_oversized_or_non_utf8_files_are_configuration_errors(tmp_path):
    with pytest.raises(ConfigurationError, match="cannot read price table"):
        load_price_table(tmp_path / "absent.json")
    big = tmp_path / "big.json"
    big.write_bytes(b" " * (1024 * 1024 + 1))
    with pytest.raises(ConfigurationError, match="larger than"):
        load_price_table(big)
    binary = tmp_path / "binary.json"
    binary.write_bytes(b"\xff\xfe{}")
    with pytest.raises(ConfigurationError, match="not valid JSON"):
        load_price_table(binary)
    deep = tmp_path / "deep.json"
    deep.write_text("[" * 100_000, encoding="utf-8")
    with pytest.raises(ConfigurationError, match="not valid JSON"):
        load_price_table(deep)


# ------------------------------------------------- review hardening (H1, M3)
def test_the_ledger_refuses_counts_it_cannot_account_for():
    from vanthor.core.errors import AccountingError
    from vanthor.core.messages import MAX_TOKEN_COUNT

    ledger = UsageLedger()
    ledger.record(provider="p", model="m", usage=Usage(input_tokens=MAX_TOKEN_COUNT - 5))
    with pytest.raises(AccountingError):
        ledger.record(provider="p", model="other", usage=Usage(input_tokens=6))
    absurd = Usage.model_construct(input_tokens=0, output_tokens=10**70 + 1)
    with pytest.raises(AccountingError):
        ledger.record(provider="p", model="m", usage=absurd)
    # A refused call leaves the ledger as it was, and its total still valid.
    assert ledger.total == Usage(input_tokens=MAX_TOKEN_COUNT - 5)
    assert len(ledger.by_model()) == 1


def test_the_largest_ledger_at_the_highest_price_is_still_exact():
    from vanthor.core.messages import MAX_TOKEN_COUNT

    ledger = UsageLedger()
    full = Usage(input_tokens=MAX_TOKEN_COUNT, output_tokens=MAX_TOKEN_COUNT)
    ledger.record(provider="p", model="m", usage=full)
    top = "999999999.999999999"  # 18 digits, 9 of them decimals: the most a price can hold
    report = PriceTable(prices=(price("m", top, top),)).cost_of(ledger.by_model())
    assert report.total == Decimal(top) * 2 * MAX_TOKEN_COUNT / 10**6


def test_a_call_with_no_response_and_no_counts_is_unmetered():
    ledger = UsageLedger()
    entry = ledger.record(provider="p", model="m", usage=Usage(), complete=False)
    assert (entry.calls, entry.unmetered_calls, entry.total_tokens) == (0, 1, 0)
    paid = PriceTable(prices=(price("m", "1", "1"),)).cost_of(ledger.by_model())
    free = PriceTable(prices=(price("m", "0", "0"),)).cost_of(ledger.by_model())
    assert (paid.total, paid.by_model[0].unknown_reason) == (None, "usage_missing")
    assert free.total == Decimal(0)
