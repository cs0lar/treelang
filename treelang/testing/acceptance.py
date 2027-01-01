"""Offline acceptance checks for caller-supplied cases and generated programs."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Hashable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Literal

from treelang.ai.tool import ToolDefinition
from treelang.exceptions import (
    ASTValidationError,
    ExecutionLimitError,
    ToolExecutionError,
    ToolNotFoundError,
)
from treelang.testing.fakes import FakeToolProvider, ToolCall
from treelang.trees.budget import ExecutionLimits
from treelang.trees.schemas.v1 import JsonValue
from treelang.trees.tree import AST, SupportedTree


@dataclass(frozen=True, slots=True)
class AcceptanceCase:
    """Expected JSON output, fixed fake replies and optional exact call trace."""

    expected_output: JsonValue
    results: Mapping[str, JsonValue | Exception] = field(default_factory=dict)
    expected_calls: tuple[ToolCall, ...] | None = None
    call_order: Literal["ordered", "unordered"] = "ordered"


@dataclass(frozen=True, slots=True)
class AcceptanceResult:
    """Local observations for one case, without provider exception messages."""

    status: Literal[
        "passed",
        "invalid_candidate",
        "assertion_failed",
        "tool_failure",
        "limit_exceeded",
        "harness_error",
    ]
    output: JsonValue = field(default=None, repr=False)
    calls: tuple[ToolCall, ...] = field(default=(), repr=False)

    @property
    def passed(self) -> bool:
        return self.status == "passed"


def _key(value: object) -> Hashable:
    """Distinguish True, 1 and 1.0 recursively, ignoring object key order."""
    if type(value) is dict and all(type(k) is str for k in value):
        return ("dict", frozenset((k, _key(v)) for k, v in value.items()))
    if type(value) is list:
        return ("list", tuple(_key(v) for v in value))
    if value is None or type(value) is str or type(value) is bool or type(value) is int:
        return (type(value).__name__, value)
    if type(value) is float and math.isfinite(value):
        return ("float", value)
    raise TypeError("Expected a JSON value")


def _trace(calls: Sequence[ToolCall] | None, order: str) -> object:
    if order not in ("ordered", "unordered"):
        raise ValueError("Unknown call order")
    if calls is None:
        return None
    keys = tuple((call.name, _key(call.arguments)) for call in calls)
    return keys if order == "ordered" else Counter(keys)


def _provider(
    tools: Sequence[ToolDefinition], case: AcceptanceCase
) -> FakeToolProvider:
    # FakeToolProvider also accepts Python callbacks. Only fixed, local data
    # and explicit fake failures belong in an acceptance case.
    results: dict[str, JsonValue | Exception] = {}
    for name, reply in case.results.items():
        if isinstance(reply, Exception):
            results[name] = ToolExecutionError("Configured fake failure")
        else:
            _key(reply)
            results[name] = reply
    provider = FakeToolProvider(tools, results=results)
    if len(provider.tools or {}) != len(tools):
        raise ValueError("Duplicate tool names")
    return provider


async def _check(
    program: SupportedTree,
    case: AcceptanceCase,
    tools: Sequence[ToolDefinition],
    limits: ExecutionLimits,
) -> AcceptanceResult:
    try:
        expected = _key(case.expected_output)
        trace = _trace(case.expected_calls, case.call_order)
        provider = _provider(tools, case)
    except Exception:
        return AcceptanceResult("harness_error")

    try:
        output = await AST.eval(deepcopy(program), provider, limits=limits)
        calls = tuple(provider.calls)
        if _key(output) != expected or (
            trace is not None and _trace(calls, case.call_order) != trace
        ):
            return AcceptanceResult("assertion_failed", output, calls)
        return AcceptanceResult("passed", output, calls)
    except ExecutionLimitError:
        return AcceptanceResult("limit_exceeded", calls=tuple(provider.calls))
    except (ASTValidationError, TypeError):
        return AcceptanceResult("invalid_candidate", calls=tuple(provider.calls))
    except (ToolNotFoundError, ToolExecutionError):
        return AcceptanceResult("tool_failure", calls=tuple(provider.calls))
    except Exception:
        return AcceptanceResult("harness_error", calls=tuple(provider.calls))


async def evaluate_candidate(
    candidate: dict[str, Any] | SupportedTree,
    cases: Sequence[AcceptanceCase],
    *,
    tools: Sequence[ToolDefinition] = (),
    limits: ExecutionLimits | None = None,
) -> tuple[AcceptanceResult, ...]:
    """Validate a program and run each case in isolation, in the caller's order.

    Unspecified limits use finite defaults. Results are for local use and can
    contain private case data. Cancellation propagates to the caller.
    """
    cases = tuple(cases)
    if not cases:
        raise ValueError("At least one acceptance case is required")
    try:
        # Reparse even typed candidates: nested containers can change after validation.
        data = (
            candidate
            if isinstance(candidate, dict)
            else candidate.model_dump(by_alias=True, warnings="error")
        )
        _key(data)
        program = AST.parse(data)
    except (AttributeError, TypeError, ValueError, RecursionError):
        return tuple(AcceptanceResult("invalid_candidate") for _ in cases)

    limits = limits or ExecutionLimits()
    bounded = ExecutionLimits(
        max_nodes=limits.max_nodes or 10_000,
        max_depth=limits.max_depth or 100,
        max_call_depth=limits.max_call_depth or 100,
        max_tool_calls=limits.max_tool_calls or 100,
        max_concurrency=limits.max_concurrency or 1,
        timeout_seconds=limits.timeout_seconds or 5,
    )
    results = []
    for case in cases:
        results.append(await _check(program, case, tools, bounded))
    return tuple(results)
