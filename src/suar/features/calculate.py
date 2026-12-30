"""Plug for math.calculate: exact arithmetic, so the model does not have to do it in its head."""

from __future__ import annotations

import ast
import math
import operator
from collections.abc import Callable
from typing import Annotated, ClassVar, Final

from pydantic import Field

from suar.errors import ToolFailure
from suar.features import Feature, Services
from suar.policy.scope import Effect
from suar.policy.service import Facts
from suar.tools.base import Arguments, Prepared, Tool, ToolContext, ToolResult

MAX_LENGTH: Final = 500
MAX_BASE: Final = 1_000_000
MAX_EXPONENT: Final = 100
_BINARY: Final[dict[type[ast.operator], Callable[[float, float], float]]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY: Final[dict[type[ast.unaryop], Callable[[float], float]]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def _value(node: ast.expr) -> float:
    if isinstance(node, ast.Constant):
        number = node.value
        if isinstance(number, int | float) and not isinstance(number, bool):
            return number
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        return _UNARY[type(node.op)](_value(node.operand))
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
        left, right = _value(node.left), _value(node.right)
        if isinstance(node.op, ast.Pow) and (abs(left) > MAX_BASE or abs(right) > MAX_EXPONENT):
            raise ToolFailure("that power is too large")
        return _BINARY[type(node.op)](left, right)
    raise ToolFailure("only numbers, + - * / // % ** and brackets are allowed")


def evaluate(expression: str) -> str:
    """The result of plain arithmetic. Nothing is executed: the syntax tree is walked."""
    try:
        value = _value(ast.parse(expression.strip(), mode="eval").body)
        if isinstance(value, complex) or (isinstance(value, float) and not math.isfinite(value)):
            raise ToolFailure("the result is not a real number")
        if isinstance(value, float):
            return str(int(value)) if value.is_integer() else f"{value:.12g}"
        return str(value)
    except (SyntaxError, ValueError, ZeroDivisionError, OverflowError, RecursionError) as error:
        raise ToolFailure(f"cannot calculate that: {type(error).__name__}") from error


class CalculateArguments(Arguments):
    expression: Annotated[str, Field(min_length=1, max_length=MAX_LENGTH)]


class Calculate(Tool[CalculateArguments]):
    name = "math.calculate"
    output = "trusted"
    description = (
        "Do arithmetic exactly. Write the whole sum as one expression with numbers only, for"
        " example to total a table: 2*3.5 + 4*10. Use this, not a shell command, to calculate."
    )
    tags = ("math", "calculate", "total", "sum")
    effect_class: ClassVar[Effect] = "READ"
    timeout_ms = 5_000
    example: ClassVar[dict[str, object]] = {"expression": "2*3.5 + 4*10"}
    arguments = CalculateArguments

    def prepare(self, args: CalculateArguments, context: ToolContext) -> Prepared:
        return Prepared(
            facts=Facts(self.name, "READ", identity={"expression": args.expression}),
            preview={"summary": "Calculate", "expression": args.expression, "effect": "READ"},
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: CalculateArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        return ToolResult("SUCCEEDED", {"result": evaluate(args.expression)})


def build(services: Services) -> Feature:
    return Feature(name="calculate", tools=(Calculate(),))
