"""A safe demonstration calculator.

The calculator deliberately takes structured arguments (an operation and two
operands) rather than an expression string. There is no ``eval``, no parser
and no way to express anything except one bounded arithmetic operation, so the
attack surface is effectively zero (VAN-013).
"""

from __future__ import annotations

import math
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt

from vanthor.core.errors import ToolExecutionError
from vanthor.tools.base import RiskLevel, Tool, ToolContext

MAX_ABS_OPERAND = 1e15
MAX_EXPONENT = 64
MAX_ABS_RESULT = 1e300

Number = StrictInt | StrictFloat  # StrictInt rejects booleans and numeric strings


class Operation(StrEnum):
    ADD = "add"
    SUBTRACT = "subtract"
    MULTIPLY = "multiply"
    DIVIDE = "divide"
    MODULO = "modulo"
    POWER = "power"


class CalculatorArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    operation: Operation = Field(description="The arithmetic operation to apply.")
    a: Number = Field(ge=-MAX_ABS_OPERAND, le=MAX_ABS_OPERAND, description="Left operand.")
    b: Number = Field(ge=-MAX_ABS_OPERAND, le=MAX_ABS_OPERAND, description="Right operand.")


class CalculatorResult(BaseModel):
    operation: Operation
    a: int | float
    b: int | float
    result: int | float


def calculate(args: CalculatorArgs, _context: ToolContext | None = None) -> CalculatorResult:
    a, b = args.a, args.b
    match args.operation:
        case Operation.ADD:
            value: int | float = a + b
        case Operation.SUBTRACT:
            value = a - b
        case Operation.MULTIPLY:
            value = a * b
        case Operation.DIVIDE:
            if b == 0:
                raise ToolExecutionError("division by zero")
            value = a / b
        case Operation.MODULO:
            if b == 0:
                raise ToolExecutionError("modulo by zero")
            value = a % b
        case Operation.POWER:
            if abs(b) > MAX_EXPONENT:
                raise ToolExecutionError(f"exponent magnitude must be <= {MAX_EXPONENT}")
            if a == 0 and b < 0:
                raise ToolExecutionError("zero cannot be raised to a negative power")
            try:
                value = a**b
            except OverflowError as exc:
                raise ToolExecutionError("result is too large") from exc
            if isinstance(value, complex):
                raise ToolExecutionError("result is not a real number")

    if isinstance(value, float):
        if not math.isfinite(value) or abs(value) > MAX_ABS_RESULT:
            raise ToolExecutionError("result is too large")
        if value.is_integer() and abs(value) < 2**53:
            value = int(value)
    elif abs(value) > MAX_ABS_RESULT:
        raise ToolExecutionError("result is too large")
    return CalculatorResult(operation=args.operation, a=a, b=b, result=value)


calculator_tool = Tool(
    name="calculator",
    description=(
        "Perform one arithmetic operation (add, subtract, multiply, divide, modulo, "
        "power) on two numbers and return the exact result."
    ),
    args_model=CalculatorArgs,
    handler=calculate,
    risk=RiskLevel.READ_ONLY,
    timeout_seconds=2.0,
    tags=frozenset({"builtin", "math"}),
)
