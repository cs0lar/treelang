import pytest

from tests.replay_fixtures import TOOLS as TOOLS_FIXTURE
from tests.replay_fixtures import build_cases
from treelang.exceptions import ReplayMismatchError
from treelang.replay import (
    ModelReplayEntry,
    ModelReplayTransport,
    ToolReplayEntry,
    ToolReplayProvider,
)

TOOL = {
    "name": "add",
    "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
}


@pytest.mark.asyncio
async def test_tool_replay_validates_order_and_arguments():
    replay = ToolReplayProvider(
        [TOOL],
        [ToolReplayEntry(name="add", arguments={"a": 2, "b": 3}, output=5)],
    )

    assert (await replay.call_tool("add", {"a": 2, "b": 3})).content == 5
    replay.assert_consumed()


@pytest.mark.asyncio
async def test_tool_replay_rejects_drift_and_unconsumed_entries():
    replay = ToolReplayProvider(
        [TOOL],
        [ToolReplayEntry(name="add", arguments={"a": 2, "b": 3}, output=5)],
    )

    with pytest.raises(ReplayMismatchError, match="did not match"):
        await replay.call_tool("add", {"a": 3, "b": 2})

    replay = ToolReplayProvider(
        [TOOL],
        [ToolReplayEntry(name="add", arguments={"a": 2, "b": 3}, output=5)],
    )
    with pytest.raises(ReplayMismatchError, match="unconsumed"):
        replay.assert_consumed()


@pytest.mark.asyncio
async def test_model_replay_supports_completions_and_streams():
    request = {"model": "test", "messages": []}
    replay = ModelReplayTransport(
        [
            ModelReplayEntry(request=request, response="complete"),
            ModelReplayEntry(
                request=request,
                response=("one", "two"),
                kind="stream",
            ),
        ]
    )

    assert await replay.complete(request) == "complete"
    assert [chunk async for chunk in replay.stream(request)] == ["one", "two"]
    replay.assert_consumed()


@pytest.mark.asyncio
async def test_model_replay_rejects_request_drift():
    replay = ModelReplayTransport(
        [ModelReplayEntry(request={"model": "expected"}, response="response")]
    )

    with pytest.raises(ReplayMismatchError, match="did not match"):
        await replay.complete({"model": "different"})


async def _run_replay_case(case):
    """Drive one fixture through ToolReplayProvider and check drift, extras and unused entries."""
    replay = ToolReplayProvider(TOOLS_FIXTURE, case.entries)
    results = [
        await replay.call_tool(call.name, call.arguments)
        for call in case.expected_calls
    ]
    replay.assert_consumed()
    expected_output = case.entries[-1].output
    actual_output = results[-1].content
    if isinstance(expected_output, BaseException):
        assert type(actual_output) is type(expected_output)
        assert actual_output.args == expected_output.args
    else:
        assert actual_output == expected_output

    # An extra call past the fixture is rejected.
    with pytest.raises(ReplayMismatchError, match="Unexpected tool call"):
        await replay.call_tool("print_label", {"code": "EXTRA", "text": "extra"})

    # Wrong arguments are rejected on the first call.
    wrong = ToolReplayProvider(TOOLS_FIXTURE, case.entries)
    first = case.expected_calls[0]
    with pytest.raises(ReplayMismatchError, match="did not match"):
        await wrong.call_tool(first.name, {**first.arguments, "unexpected": True})


async def _run_fake_case(case):
    """Drive the same fixture through FakeToolProvider and check recorded calls and effects."""
    from treelang.testing.fakes import FakeToolProvider

    fake = FakeToolProvider(TOOLS_FIXTURE, results=case.fake_results)
    last = None
    caught = None
    for call in case.expected_calls:
        try:
            last = await fake.call_tool(call.name, call.arguments)
        except BaseException as error:  # noqa: BLE001  # the fixture models an interrupted call
            caught = error
            break
    assert fake.calls == list(case.expected_calls)
    assert (case.effects or []) == list(case.expected_effects)
    if case.error is not None:
        assert isinstance(caught, case.error)
    else:
        assert caught is None and last is not None


@pytest.mark.parametrize("case", build_cases(), ids=lambda case: case.name)
@pytest.mark.asyncio
async def test_replay_fixtures_exercise_both_providers(case):
    assert case.expected_calls
    assert len(case.entries) == len(case.expected_calls)
    await _run_replay_case(case)
    await _run_fake_case(case)


@pytest.mark.parametrize("case", build_cases(), ids=lambda case: case.name)
def test_replay_fixtures_have_documented_outcomes(case):
    assert case.description
    assert case.outcome
