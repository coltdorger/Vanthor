import pytest
from pydantic import ValidationError

from vanthor.core.errors import ToolExecutionError
from vanthor.tools.builtin.calculator import CalculatorArgs, calculate


def calc(operation: str, a: object, b: object) -> int | float:
    return calculate(CalculatorArgs.model_validate({"operation": operation, "a": a, "b": b})).result


@pytest.mark.parametrize(
    ("operation", "a", "b", "expected"),
    [
        ("add", 2, 3, 5),
        ("subtract", 2, 3, -1),
        ("multiply", 25, 17, 425),
        ("divide", 10, 4, 2.5),
        ("divide", 10, 5, 2),
        ("modulo", 10, 3, 1),
        ("power", 2, 10, 1024),
        ("add", 0.1, 0.2, pytest.approx(0.3)),
    ],
)
def test_operations(operation, a, b, expected):
    assert calc(operation, a, b) == expected


def test_whole_float_results_become_ints():
    assert isinstance(calc("divide", 10, 5), int)


@pytest.mark.parametrize("operation", ["divide", "modulo"])
def test_division_by_zero(operation):
    with pytest.raises(ToolExecutionError, match="by zero"):
        calc(operation, 1, 0)


@pytest.mark.parametrize(
    "bad",
    [
        {"operation": "eval", "a": 1, "b": 2},  # not an allowed operation
        {"operation": "add", "a": "1", "b": 2},  # numeric strings rejected
        {"operation": "add", "a": True, "b": 2},  # booleans rejected
        {"operation": "add", "a": float("nan"), "b": 2},
        {"operation": "add", "a": float("inf"), "b": 2},
        {"operation": "add", "a": 1e16, "b": 2},  # operand bound
        {"operation": "add", "a": 1},  # missing operand
        {"operation": "add", "a": 1, "b": 2, "expr": "__import__('os')"},  # extra field
        {"expression": "25*17"},  # expression strings are not a thing
    ],
)
def test_rejects_unsafe_or_malformed_arguments(bad):
    with pytest.raises(ValidationError):
        CalculatorArgs.model_validate(bad)


def test_exponent_bound():
    with pytest.raises(ToolExecutionError, match="exponent"):
        calc("power", 2, 65)


def test_result_bound():
    with pytest.raises(ToolExecutionError, match="too large"):
        calc("power", 1e15, 64)


def test_zero_negative_power():
    with pytest.raises(ToolExecutionError, match="negative power"):
        calc("power", 0, -1)


def test_complex_results_rejected():
    with pytest.raises(ToolExecutionError, match="real"):
        calc("power", -8, 0.5)
