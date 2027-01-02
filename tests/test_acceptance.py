"""Caller-owned acceptance tests operate on program data and fixed tool replies."""

import asyncio
from dataclasses import replace
from unittest.mock import Mock

import pytest

from treelang import AST, ExecutionLimits
from treelang.testing import (
    AcceptanceCase,
    AcceptanceResult,
    ToolCall,
    evaluate_candidate,
)

TOOLS = [{"name": "lookup", "properties": {"key": {"type": "integer"}}}]
LOOKUP = ToolCall("lookup", {"key": 1})


def program(version, *keys):
    if version == "1.0":
        body = [
            {
                "type": "function",
                "name": "functions.lookup",
                "params": [{"type": "value", "name": "key", "value": key}],
            }
            for key in keys
        ]
    else:
        body = [
            {
                "type": "tool_call",
                "tool": "lookup",
                "arguments": {"key": {"type": "literal", "value": key}},
            }
            for key in keys
        ]
    return {
        "schema_version": version,
        "type": "program",
        "mode": "single",
        "body": body,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["1.0", "2.0"])
async def test_fresh_replies_calls_and_budgets_for_every_case(version):
    candidate = AST.parse(program(version, 1))
    payload = {"rows": [1, None]}
    case = AcceptanceCase(
        payload, results={"lookup": payload}, expected_calls=(LOOKUP,)
    )
    other = replace(case, expected_output=None, results={"lookup": None})

    results = await evaluate_candidate(
        candidate,
        [case, other, case],
        tools=TOOLS,
        limits=ExecutionLimits(max_tool_calls=1),
    )

    assert all(r.passed for r in results)
    assert [r.output for r in results] == [payload, None, payload]
    assert all(r.calls == (LOOKUP,) for r in results)
    results[0].output["rows"].clear()
    results[0].calls[0].arguments.clear()
    assert results[2].output == payload == {"rows": [1, None]}
    assert results[2].calls[0].arguments == LOOKUP.arguments == {"key": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["1.0", "2.0"])
async def test_comparison_is_typed_at_every_depth_and_counts_duplicate_calls(version):
    candidate = program(version, 1, 2, 1)
    payload = {"items": [True], "ok": 1}
    second = ToolCall("lookup", {"key": 2})
    case = AcceptanceCase(
        [{"ok": 1, "items": [True]}] * 3,
        results={"lookup": payload},
        expected_calls=(LOOKUP, LOOKUP, second),
        call_order="unordered",
    )
    cases = [
        case,
        replace(case, call_order="ordered"),
        replace(case, expected_calls=(LOOKUP, second, second)),
        replace(
            case, expected_calls=(LOOKUP, ToolCall("lookup", {"key": True}), second)
        ),
        replace(
            case, expected_calls=(LOOKUP, ToolCall("lookup", {"key": 1.0}), second)
        ),
        replace(case, expected_output=[{"ok": 1, "items": [1]}] * 3),
        replace(case, expected_calls=()),
        replace(case, expected_calls=None),
    ]
    results = await evaluate_candidate(candidate, cases, tools=TOOLS)
    assert [result.status for result in results] == [
        "passed",
        *(["assertion_failed"] * 6),
        "passed",
    ]


@pytest.mark.asyncio
async def test_candidates_cannot_replace_assertions_or_skip_validation():
    case = AcceptanceCase(False, expected_calls=())
    data = {"schema_version": "2.0", "body": [{"type": "literal", "value": True}]}
    candidate = AST.parse(data)
    candidate.body.clear()
    for invalid in (candidate, {**data, "expected_output": True}, {}, []):
        assert await evaluate_candidate(invalid, [case]) == (
            AcceptanceResult("invalid_candidate"),
        )
    assert (await evaluate_candidate(data, [case]))[0].status == "assertion_failed"
    with pytest.raises(ValueError, match="case"):
        await evaluate_candidate(data, [])


@pytest.mark.asyncio
async def test_missing_and_failed_fakes_stay_local_and_do_not_abort_other_cases():
    callback = Mock(side_effect=AssertionError("no application tools"))
    case = AcceptanceCase(None)
    results = await evaluate_candidate(
        program("2.0", 1),
        [
            case,
            replace(case, results={"lookup": RuntimeError("private fixture")}),
            replace(case, results={"lookup": callback}),
            replace(case, results={"lookup": None}),
        ],
        tools=TOOLS,
    )
    assert [r.status for r in results] == [
        "tool_failure",
        "tool_failure",
        "harness_error",
        "passed",
    ]
    assert results[1].calls == (LOOKUP,)
    assert "private fixture" not in repr(results)
    callback.assert_not_called()
    (missing,) = await evaluate_candidate(program("1.0", 1), [case])
    assert missing.status == "tool_failure" and not missing.calls


@pytest.mark.asyncio
async def test_invalid_inputs_are_distinct_from_harness_errors():
    case = AcceptanceCase(None, results={"lookup": None})
    (invalid,) = await evaluate_candidate(program("2.0", "wrong"), [case], tools=TOOLS)
    (bad_catalog,) = await evaluate_candidate(
        program("2.0", 1), [case], tools=[{"name": ""}]
    )
    assert invalid == AcceptanceResult("invalid_candidate")
    assert bad_catalog == AcceptanceResult("harness_error")


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["1.0", "2.0"])
async def test_limits_preserve_the_calls_that_were_actually_made(version):
    (result,) = await evaluate_candidate(
        program(version, 1, 1),
        [AcceptanceCase([5, 5], results={"lookup": 5})],
        tools=TOOLS,
        limits=ExecutionLimits(max_tool_calls=1),
    )
    assert result.status == "limit_exceeded"
    assert result.calls == (LOOKUP,)


@pytest.mark.asyncio
async def test_partial_limits_still_bound_tool_free_recursion():
    loop = {"type": "call", "function": "forever"}
    candidate = {
        "schema_version": "2.0",
        "definitions": [{"name": "forever", "body": loop}],
        "body": [loop],
    }
    async with asyncio.timeout(2):
        (result,) = await evaluate_candidate(
            candidate, [AcceptanceCase(None)], limits=ExecutionLimits(max_tool_calls=1)
        )
    assert result.status == "limit_exceeded"


@pytest.mark.asyncio
async def test_invalid_runtime_operand_is_a_candidate_error():
    candidate = program("1.0", 1)
    lookup = candidate["body"][0]
    candidate["body"] = [
        {
            "type": "map",
            "function": {"type": "lambda", "params": ["key"], "body": lookup},
            "iterable": {"type": "value", "name": "items", "value": 1},
        }
    ]
    AST.parse(candidate)  # The input type is checked during execution.
    (result,) = await evaluate_candidate(candidate, [AcceptanceCase([])], tools=TOOLS)
    assert result.status == "invalid_candidate"
    assert not result.calls


@pytest.mark.asyncio
async def test_bad_case_data_cannot_disable_checks_or_invoke_a_callback():
    class CallableResult(dict):
        called = False

        def __call__(self, arguments):
            self.called = True
            return None

    callback = CallableResult()
    case = AcceptanceCase(None, results={"lookup": callback})
    (result,) = await evaluate_candidate(program("2.0", 1), [case], tools=TOOLS)
    assert not callback.called
    assert result.status == "harness_error"
    (duplicate,) = await evaluate_candidate(
        program("2.0", 1), [AcceptanceCase(None)], tools=TOOLS * 2
    )
    assert duplicate.status == "harness_error"


@pytest.mark.asyncio
async def test_unknown_call_order_and_unexpected_runner_errors_cannot_pass(monkeypatch):
    data = program("2.0", 1)
    case = AcceptanceCase(None, results={"lookup": None})
    (invalid,) = await evaluate_candidate(
        data, [replace(case, call_order="typo")], tools=TOOLS
    )
    assert invalid == AcceptanceResult("harness_error")

    async def broken(*args, **kwargs):
        raise RuntimeError("runner failed")

    monkeypatch.setattr(AST, "eval", broken)
    (failed,) = await evaluate_candidate(data, [case], tools=TOOLS)
    assert failed == AcceptanceResult("harness_error")


@pytest.mark.asyncio
async def test_cancellation_escapes_the_harness(monkeypatch):
    async def cancel(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(AST, "eval", cancel)
    with pytest.raises(asyncio.CancelledError):
        await evaluate_candidate(program("2.0", 1), [AcceptanceCase(None)], tools=TOOLS)
