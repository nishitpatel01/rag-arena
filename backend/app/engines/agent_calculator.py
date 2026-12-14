"""Level 4 ``calculate_contract_pricing`` core, delegated to ``rag_composer.tools.calculator``."""

from __future__ import annotations

from rag_composer.tools.calculator import (
    MAX_ABS_VALUE,
    MAX_AST_NODES,
    MAX_DEPTH,
    MAX_EXPRESSION_CHARS,
    MAX_VARIABLES,
    CalcResult,
    CalculationResult,
    CalculatorError,
    evaluate_expression,
)

__all__ = [
    "CalcResult",
    "CalculationResult",
    "CalculatorError",
    "MAX_ABS_VALUE",
    "MAX_AST_NODES",
    "MAX_DEPTH",
    "MAX_EXPRESSION_CHARS",
    "MAX_VARIABLES",
    "evaluate_expression",
]
