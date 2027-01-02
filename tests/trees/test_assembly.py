"""Executable composition of independently validated v2 fragments."""

import asyncio
from copy import deepcopy

import pytest
from pydantic import ValidationError

from treelang.exceptions import ExecutionLimitError, TreeTransformationError
from treelang.testing import FakeToolProvider, ToolCall
from treelang.trees.assembly import ExpressionSource, StepFragment, compose_plan
from treelang.trees.budget import ExecutionLimits
from treelang.trees.execution_v2 import execute_v2
from treelang.trees.schemas.plan import CompositionPlan
from treelang.trees.schemas.v2 import (
    AST,
    TreeCall,
    TreeConditional,
    TreeFunctionDefinition,
    TreeLiteral,
    TreeMemo,
    TreeProgram,
    TreeToolCall,
    TreeVariable,
)
from treelang.trees.transforms import TransformationLimits, TreePath


def step(name, inputs, *outputs, entrypoint="apply"):
    return {
        "id": name,
        "entrypoint": entrypoint,
        "inputs": {
            port: {"contract": "Value", "source": source}
            for port, source in inputs.items()
        },
        "outputs": dict.fromkeys(outputs, "Value"),
    }


def ref(name, output="result"):
    return {"step": name, "output": output}


def plan(*steps, output):
    return CompositionPlan.model_validate(
        {
            "inputs": {"value": "Value"},
            "steps": list(steps),
            "outputs": {"answer": output},
        }
    )


def fragment(tool):
    return TreeProgram(
        definitions=[
            TreeFunctionDefinition(
                name="apply",
                params=["x"],
                body=TreeCall(function="inner", arguments=[TreeVariable(name="x")]),
            ),
            TreeFunctionDefinition(
                name="inner",
                params=["x"],
                body=TreeConditional(
                    condition=TreeLiteral(value=True),
                    true_branch=TreeToolCall(
                        tool=tool, arguments={"x": TreeVariable(name="x")}
                    ),
                    false_branch=TreeLiteral(value=None),
                ),
            ),
        ],
        body=[TreeCall(function="apply", arguments=[TreeLiteral(value="example")])],
    )


def provider():
    return FakeToolProvider(
        [
            {"name": "one", "properties": {"x": {}}},
            {"name": "two", "properties": {"x": {}}},
            {
                "name": "pair",
                "input_schema": {
                    "type": "object",
                    "properties": {name: {} for name in ("x", "a", "b", "tag")},
                    "additionalProperties": False,
                },
            },
        ],
        results={
            "one": lambda a: [a["x"]],
            "two": lambda a: {"two": a["x"]},
            "pair": dict,
        },
    )


@pytest.mark.asyncio
async def test_nested_calls_keep_scope_and_source_paths():
    first = step("first", {"x": "value"}, "result")
    second = step("second", {"x": ref("first")}, "result")
    fragments = {"second": fragment("two"), "first": fragment("one")}
    fragments["first"].definitions.append(
        TreeFunctionDefinition(name="plan_output_0", body=TreeLiteral(value=42))
    )
    original = deepcopy(fragments)
    inputs = {"value": {"items": [None]}}
    assembly = compose_plan(
        plan(second, first, output=ref("second")), fragments, inputs
    )
    assert (
        assembly.tree
        == compose_plan(
            plan(first, second, output=ref("second")), fragments, inputs
        ).tree
    )
    inputs["value"]["items"].clear()
    fake = provider()
    results = await execute_v2(
        AST.model_validate_json(assembly.tree.model_dump_json()), fake
    )
    assert assembly.select_outputs(results) == {"answer": {"two": [{"items": [None]}]}}
    assert fake.calls == [
        ToolCall("one", {"x": {"items": [None]}}),
        ToolCall("two", {"x": [{"items": [None]}]}),
    ]
    assert assembly.sources[
        TreePath(("definitions", 4, "body", "true_branch"))
    ] == ExpressionSource("second", TreePath(("definitions", 1, "body", "true_branch")))
    assert assembly.sources[TreePath(("body", 1, "arguments", 0))] == ExpressionSource(
        "second", TreePath(("body", 0, "arguments", 0))
    )
    assert assembly.sources[
        TreePath(("definitions", 5, "body", "expression"))
    ] == ExpressionSource("first", TreePath(("body", 0)))
    with pytest.raises(ValueError, match="one result"):
        assembly.select_outputs([results[0]])
    assert fragments == original


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrency", [None, 1])
async def test_failed_producer_is_not_retried_by_its_consumer(concurrency):
    first = step("print", {"x": "value"}, "result")
    second = step("deliver", {"x": ref("print")}, "result")
    built = compose_plan(
        plan(second, first, output=ref("deliver")),
        {"print": fragment("one"), "deliver": fragment("two")},
        {"value": "label"},
    )
    fake = provider()
    timeout = TimeoutError("printer did not acknowledge the job")
    fake.results["one"] = timeout

    with pytest.raises(TimeoutError) as exc:
        await execute_v2(
            built.tree, fake, limits=ExecutionLimits(max_concurrency=concurrency)
        )

    assert exc.value is timeout
    assert fake.calls == [ToolCall("one", {"x": "label"})]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_producer_finishes_before_any_consumer_argument(fail):
    first = step("first", {"x": "value"}, "result")
    second = step("second", {"x": ref("first")}, "result", entrypoint="pair")
    # The effect comes before the wired argument, so waiting at the memo is too late.
    consumer = TreeToolCall(
        tool="pair",
        arguments={
            "tag": TreeToolCall(tool="two", arguments={"x": TreeLiteral(value=2)}),
            "x": TreeLiteral(value=None),
        },
    )
    built = compose_plan(
        plan(second, first, output=ref("second")),
        {"first": fragment("one"), "second": TreeProgram(body=[consumer])},
        {"value": 1},
    )
    fake = provider()

    async def produce(args):
        # Yield to any scheduled consumer and check the call log before returning.
        await asyncio.sleep(0)
        assert fake.calls == [ToolCall("one", {"x": 1})]
        if fail:
            raise TimeoutError("producer failed")
        return args["x"]

    fake.results["one"] = produce
    if fail:
        with pytest.raises(TimeoutError, match="producer failed"):
            await execute_v2(built.tree, fake)
        assert fake.calls == [ToolCall("one", {"x": 1})]
    else:
        assert await execute_v2(built.tree, fake) == [1, {"tag": {"two": 2}, "x": 1}]
        assert [call.name for call in fake.calls] == ["one", "two", "pair"]


@pytest.mark.asyncio
async def test_fan_out_shares_one_result_per_invocation_and_one_execution_budget():
    start = step("start", {"x": "value"}, "result")
    left = step("left", {"x": ref("start")}, "result")
    right = step("right", {"x": ref("start")}, "result")
    end = step(
        "end", {"a": ref("right"), "b": ref("left")}, "result", entrypoint="pair"
    )
    join = TreeProgram(
        body=[
            TreeToolCall(
                tool="pair",
                arguments={"b": TreeLiteral(value=0), "a": TreeLiteral(value=0)},
            )
        ]
    )
    assembly = compose_plan(
        plan(end, right, left, start, output=ref("end")),
        {
            "start": fragment("one"),
            "left": fragment("two"),
            "right": fragment("one"),
            "end": join,
        },
        {"value": 3},
    )
    fake = provider()
    for _ in range(2):
        values = await execute_v2(
            assembly.tree, fake, limits=ExecutionLimits(max_tool_calls=4)
        )
        assert assembly.select_outputs(values) == {
            "answer": {"a": [[3]], "b": {"two": [3]}}
        }
    assert [c.name for c in fake.calls] == ["one", "two", "one", "pair"] * 2
    with pytest.raises(ExecutionLimitError):
        await execute_v2(
            assembly.tree, provider(), limits=ExecutionLimits(max_tool_calls=3)
        )


@pytest.mark.asyncio
async def test_one_list_valued_result_is_not_a_list_of_step_results():
    spec = plan(step("only", {"x": "value"}, "result"), output=ref("only"))
    built = compose_plan(spec, {"only": fragment("one")}, {"value": None})
    assert built.select_outputs(await execute_v2(built.tree, provider())) == {
        "answer": [None]
    }


@pytest.mark.asyncio
async def test_bind_multi_output_roots_by_name_and_preserve_static_arguments():
    source = step("pair", {"x": "value"}, "left", "right", entrypoint="pair")
    sink = step("use", {"x": ref("pair", "left")}, "result")
    spec = plan(sink, source, output=ref("use"))
    pair = TreeProgram(
        body=[
            TreeToolCall(
                tool="pair",
                arguments={"x": TreeLiteral(value=None), "tag": TreeLiteral(value=tag)},
            )
            for tag in ["R", "L"]
        ]
    )
    for invalid in [
        pair,
        StepFragment(pair, ("right", "right")),
        StepFragment(pair, ("bad", "left")),
    ]:
        with pytest.raises(TreeTransformationError, match="pair"):
            compose_plan(spec, {"pair": invalid, "use": fragment("one")}, {"value": 5})
    built = compose_plan(
        spec,
        {"pair": StepFragment(pair, ("right", "left")), "use": fragment("one")},
        {"value": 5},
    )
    assert built.select_outputs(await execute_v2(built.tree, provider())) == {
        "answer": [{"x": 5, "tag": "L"}]
    }


def test_checked_before_execution():
    spec = plan(step("only", {"x": "value"}, "result"), output=ref("only"))
    program = fragment("one")
    for fragments, values in [
        ({}, {"value": 0}),
        ({"only": program, "extra": program}, {"value": 0}),
        ({"only": program}, {}),
        ({"only": program}, {"value": None, "extra": 0}),
    ]:
        with pytest.raises(TreeTransformationError):
            compose_plan(spec, fragments, values)
    for bad in [
        step("only", {"x": "value"}, "result", entrypoint="inner"),
        step("only", {"missing": "value"}, "result"),
    ]:
        with pytest.raises(TreeTransformationError, match="only"):
            compose_plan(
                plan(bad, output=ref("only")), {"only": program}, {"value": None}
            )
    program.body[0].arguments[0] = TreeToolCall(tool="effect")
    with pytest.raises(TreeTransformationError, match="literal"):
        compose_plan(spec, {"only": program}, {"value": 0})


@pytest.mark.parametrize("value", [float("nan"), float("inf"), (1, 2)])
def test_only_json_values_can_be_grafted(value):
    spec = plan(step("only", {"x": "value"}, "result"), output=ref("only"))
    with pytest.raises(ValidationError):
        compose_plan(spec, {"only": fragment("one")}, {"value": value})


def test_recheck_mutable_program_and_plan_containers():
    spec = plan(step("only", {"x": "value"}, "result"), output=ref("only"))
    program = fragment("one")
    program.definitions.pop()
    with pytest.raises((TreeTransformationError, ValidationError), match="inner"):
        compose_plan(spec, {"only": program}, {"value": 1})
    spec.steps.clear()
    with pytest.raises(ValidationError):
        compose_plan(spec, {"only": fragment("one")}, {"value": 1})


@pytest.mark.parametrize(
    "limits", [TransformationLimits(max_nodes=7), TransformationLimits(max_depth=3)]
)
def test_final_wiring_must_fit_structural_limits(limits):
    spec = plan(
        step("a", {"x": "value"}, "result", entrypoint="one"),
        step("b", {"x": ref("a")}, "result", entrypoint="one"),
        output=ref("b"),
    )
    root = TreeToolCall(tool="one", arguments={"x": TreeLiteral(value=None)})
    same = TreeProgram(body=[root])
    with pytest.raises(TreeTransformationError, match="max_"):
        compose_plan(spec, {"a": same, "b": same}, {"value": 0}, limits=limits)


@pytest.mark.asyncio
async def test_same_memo_key_in_two_steps_does_not_merge_distinct_calls():
    spec = plan(
        step("a", {"x": "value"}, "result", entrypoint="pair"),
        step("b", {"x": "value"}, "result", entrypoint="pair"),
        output=ref("b"),
    )
    memo = TreeMemo(
        key="local",
        expression=TreeToolCall(tool="one", arguments={"x": TreeLiteral(value=42)}),
    )
    shared = TreeProgram(
        body=[
            TreeToolCall(
                tool="pair", arguments={"x": TreeLiteral(value=0), "a": memo, "b": memo}
            )
        ]
    )
    fake = provider()
    built = compose_plan(spec, {"a": shared, "b": shared}, {"value": 0})
    await execute_v2(built.tree, fake)
    assert [call.name for call in fake.calls] == ["one", "pair", "one", "pair"]
    assert shared.body[0].arguments["a"].key == "local"
