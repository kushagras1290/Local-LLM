"""The calculator does arithmetic and nothing else."""

from __future__ import annotations

import pytest

from suar.errors import ToolFailure
from suar.features.calculate import evaluate
from suar.research.claims import assess


@pytest.mark.parametrize(
    ("expression", "result"),
    [("10*5 + 2*150 + 1*700", "1050"), ("17*23", "391"), ("7/2", "3.5"), ("-(2**10)", "-1024")],
)
def test_arithmetic(expression: str, result: str) -> None:
    assert evaluate(expression) == result


@pytest.mark.parametrize(
    "expression",
    ["__import__('os')", "open('x')", "a+1", "1/0", "9**9**9", "(10**100)**100", "'a'*9", "True+1"],
)
def test_everything_else_is_refused(expression: str) -> None:
    with pytest.raises(ToolFailure):
        evaluate(expression)


def test_a_calculated_figure_may_be_stated_beside_its_source() -> None:
    passage = {1: {"passage": "qty 10 price 5 total rows", "title": "sales", "published_utc": None}}
    summary = "The total of qty times price rows is 1050 [E1]."
    (without,) = assess(summary, passage)  # type: ignore[arg-type]
    (with_sum,) = assess(summary, passage, ["1050"])  # type: ignore[arg-type]
    assert without.problem and with_sum.problem is None
