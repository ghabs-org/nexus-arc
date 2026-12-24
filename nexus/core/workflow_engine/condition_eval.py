"""Safe evaluator for workflow conditions and route ``when`` clauses.

Workflow authors write small Python-like expressions. They are parsed once and
interpreted over an allowlist of syntax nodes, never passed to ``eval``, so an
expression can only read the step context it is given.

Supported: literals, names, ``and``/``or``/``not``, comparisons (including ``in``
and ``is``), ``a if b else c``, ``+ - * / // %``, ``value['key']``, ``step.key``
(a lookup in the step's outputs, not an attribute) and the read-only methods in
``_METHODS``.
"""

import ast
import logging
import operator
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

logger = logging.getLogger(__name__)

_MAX_LENGTH = 4096
_MAX_NODES = 500
_MAX_TEXT = 1_000_000

_LITERALS = {"true": True, "false": False, "null": None}
_COMPARE = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda left, right: left in right,
    ast.NotIn: lambda left, right: left not in right,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
}
_ARITHMETIC = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}
_UNARY = {ast.Not: operator.not_, ast.USub: operator.neg, ast.UAdd: operator.pos}
_METHODS = {
    "get": Mapping,
    "lower": str,
    "upper": str,
    "strip": str,
    "startswith": str,
    "endswith": str,
}
_SEQUENCES = {ast.List: list, ast.Tuple: tuple, ast.Set: set}


class ConditionError(ValueError):
    """The expression is malformed, unsupported or cannot be evaluated."""


class UndefinedNameError(ConditionError):
    """The expression refers to a step or output that is not in the context."""


def _check(node: ast.AST) -> None:
    if isinstance(node, ast.Constant):
        if node.value is None or isinstance(node.value, (bool, int, float, str)):
            return
    elif isinstance(node, ast.Name):
        if not node.id.startswith("__"):
            return
    elif isinstance(node, ast.Attribute):
        if not node.attr.startswith("_"):
            return
        raise ConditionError(f"'{node.attr}' is not available in a condition")
    elif isinstance(node, ast.Call):
        method = node.func.attr if isinstance(node.func, ast.Attribute) else None
        if method in _METHODS and not node.keywords:
            return
        raise ConditionError(
            "only these methods can be called in a condition: " + ", ".join(sorted(_METHODS))
        )
    elif isinstance(node, ast.BinOp):
        if type(node.op) in _ARITHMETIC:
            return
        node = node.op
    elif isinstance(node, ast.UnaryOp):
        if type(node.op) in _UNARY:
            return
        node = node.op
    elif isinstance(node, ast.Dict):
        if all(key is not None for key in node.keys):
            return
    elif isinstance(
        node,
        (ast.Expression, ast.BoolOp, ast.Compare, ast.IfExp, ast.Subscript, *_SEQUENCES)
        + (ast.boolop, ast.cmpop, ast.operator, ast.unaryop, ast.expr_context),
    ):
        return
    raise ConditionError(f"{type(node).__name__} is not supported in a condition")


@lru_cache(maxsize=512)
def _parse(expression: str) -> ast.expr:
    if len(expression) > _MAX_LENGTH:
        raise ConditionError(f"a condition can have at most {_MAX_LENGTH} characters")
    try:
        tree = ast.parse(expression.strip(), mode="eval")
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        raise ConditionError(getattr(exc, "msg", None) or "invalid syntax") from None
    nodes = list(ast.walk(tree))
    if len(nodes) > _MAX_NODES:
        raise ConditionError("the condition is too complex")
    for node in nodes:
        _check(node)
    return tree.body


def validate_condition(condition: Any) -> None:
    """Raise :class:`ConditionError` unless *condition* can be evaluated.

    This only parses. Names are not resolved and nothing is evaluated.
    """
    if condition is None or isinstance(condition, bool) or condition == "":
        return
    if not isinstance(condition, str):
        raise ConditionError("a condition must be text")
    _parse(condition)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float))


def _eval(node: ast.AST, names: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in names:
            return names[node.id]
        if node.id in _LITERALS:
            return _LITERALS[node.id]
        raise UndefinedNameError(f"'{node.id}' is not defined")
    if isinstance(node, ast.BoolOp):
        stop = isinstance(node.op, ast.Or)
        for item in node.values:
            value = _eval(item, names)
            if bool(value) is stop:
                break
        return value
    if isinstance(node, ast.UnaryOp):
        return _UNARY[type(node.op)](_eval(node.operand, names))
    if isinstance(node, ast.Compare):
        left = _eval(node.left, names)
        for op, item in zip(node.ops, node.comparators, strict=True):
            right = _eval(item, names)
            if not _COMPARE[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        return _eval(node.body if _eval(node.test, names) else node.orelse, names)
    if isinstance(node, ast.BinOp):
        left, right = _eval(node.left, names), _eval(node.right, names)
        if not (_is_number(left) and _is_number(right)) and not (
            isinstance(node.op, ast.Add)
            and isinstance(left, str)
            and isinstance(right, str)
            and len(left) + len(right) <= _MAX_TEXT
        ):
            raise ConditionError("arithmetic needs two numbers, or + with two short texts")
        return _ARITHMETIC[type(node.op)](left, right)
    if isinstance(node, ast.Attribute):
        value = _eval(node.value, names)
        if isinstance(value, Mapping) and node.attr in value:
            return value[node.attr]
        raise ConditionError(f"'{node.attr}' was not found")
    if isinstance(node, ast.Subscript):
        value, key = _eval(node.value, names), _eval(node.slice, names)
        if not isinstance(value, (Mapping, list, tuple, str)):
            raise ConditionError("only outputs, lists and text can be indexed")
        return value[key]
    if isinstance(node, ast.Call):
        target = _eval(node.func.value, names)
        if not isinstance(target, _METHODS[node.func.attr]):
            raise ConditionError(f"'{node.func.attr}' does not apply to this value")
        return getattr(target, node.func.attr)(*(_eval(item, names) for item in node.args))
    if isinstance(node, ast.Dict):
        return {
            _eval(key, names): _eval(value, names)
            for key, value in zip(node.keys, node.values, strict=True)
        }
    return _SEQUENCES[type(node)](_eval(item, names) for item in node.elts)


def resolve_condition(condition: Any, context: Mapping[str, Any]) -> bool:
    """Evaluate *condition*, raising :class:`ConditionError` when it cannot be."""
    if condition is None or condition == "":
        return True
    if isinstance(condition, bool):
        return condition
    validate_condition(condition)
    try:
        return bool(_eval(_parse(condition), context))
    except ConditionError:
        raise
    except Exception as exc:
        raise ConditionError(f"{type(exc).__name__}: {exc}") from exc


def condition_error(condition: Any, context: Mapping[str, Any]) -> str | None:
    """Why *condition* cannot be evaluated, or None when it can."""
    try:
        resolve_condition(condition, context)
    except ConditionError as exc:
        return str(exc)
    return None


def evaluate_condition(
    condition: str | None,
    context: Mapping[str, Any],
    *,
    default_on_error: bool = False,
) -> bool:
    """Evaluate a workflow condition expression against context.

    No condition means "always run". An expression that cannot be evaluated has
    not been met: it returns *default_on_error*, which is False.
    """
    try:
        return resolve_condition(condition, context)
    except ConditionError as exc:
        logger.warning(
            "Condition evaluation error for '%s': %s. Defaulting to %s.",
            condition,
            exc,
            default_on_error,
        )
        return default_on_error
