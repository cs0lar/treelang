"""Synthetic replay fixtures for unexpected tool results and interrupted calls.

Each case documents the expected calls (name and arguments), recorded effects and
outcome, and can be driven through both :class:`ToolReplayProvider` and
:class:`FakeToolProvider`.

Adding a case:
1. Add a :class:`ToolReplayEntry` sequence and matching ``fake_results`` entry.
2. State ``expected_calls``, ``expected_effects`` and ``outcome`` (plus ``error``
   when the final call raises).
3. Add a ``pytest.mark.parametrize`` row in ``tests/test_replay.py``; the shared
   runner checks extra calls, unused entries and wrong arguments automatically.

Keep fixtures offline and synthetic: no network, no real printers, no runtime changes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from treelang.ai.tool import ToolDefinition
from treelang.replay import ToolReplayEntry
from treelang.testing.fakes import FakeToolResult, ToolCall

TOOLS: tuple[ToolDefinition, ...] = (
    {
        "name": "lookup_label",
        "properties": {"code": {"type": "string"}},
    },
    {
        "name": "print_label",
        "properties": {"code": {"type": "string"}, "text": {"type": "string"}},
    },
)


@dataclass(frozen=True, slots=True)
class ReplayCase:
    """One deterministic failure scenario with its expected calls and outcome."""

    name: str
    description: str
    entries: tuple[ToolReplayEntry, ...]
    fake_results: dict[str, FakeToolResult]
    expected_calls: tuple[ToolCall, ...]
    expected_effects: tuple[str, ...]
    outcome: str
    error: type[BaseException] | None = None
    effects: list[str] | None = None


def build_cases() -> tuple[ReplayCase, ...]:
    """Build fresh cases so each test run gets an isolated effect recorder."""
    effects: list[str] = []

    def print_then_timeout(arguments: dict[str, Any]) -> Any:
        effects.append(f"printed:{arguments['code']}")
        raise TimeoutError("printer acknowledgement timed out")

    empty_lookup = ReplayCase(
        name="empty_lookup",
        description="Lookup returns no matches; no label is printed.",
        entries=(
            ToolReplayEntry(
                name="lookup_label",
                arguments={"code": "UNKNOWN"},
                output={"matches": []},
            ),
        ),
        fake_results={"lookup_label": {"matches": []}},
        expected_calls=(ToolCall(name="lookup_label", arguments={"code": "UNKNOWN"}),),
        expected_effects=(),
        outcome="empty_result",
    )

    changed_shape = ReplayCase(
        name="changed_response_shape",
        description="Lookup returns a bare list instead of the expected matches object.",
        entries=(
            ToolReplayEntry(
                name="lookup_label",
                arguments={"code": "A-1"},
                output=["A-1"],
            ),
        ),
        fake_results={"lookup_label": ["A-1"]},
        expected_calls=(ToolCall(name="lookup_label", arguments={"code": "A-1"}),),
        expected_effects=(),
        outcome="unexpected_shape",
    )

    timeout_after_effect = ReplayCase(
        name="timeout_after_recorded_effect",
        description="Print records a label and then times out before acknowledging it.",
        entries=(
            ToolReplayEntry(
                name="lookup_label",
                arguments={"code": "A-1"},
                output={"matches": ["A-1"]},
            ),
            ToolReplayEntry(
                name="print_label",
                arguments={"code": "A-1", "text": "A-1"},
                output=TimeoutError("printer acknowledgement timed out"),
            ),
        ),
        fake_results={
            "lookup_label": {"matches": ["A-1"]},
            "print_label": print_then_timeout,
        },
        expected_calls=(
            ToolCall(name="lookup_label", arguments={"code": "A-1"}),
            ToolCall(name="print_label", arguments={"code": "A-1", "text": "A-1"}),
        ),
        expected_effects=("printed:A-1",),
        outcome="interrupted_after_effect",
        error=TimeoutError,
        effects=effects,
    )

    return (empty_lookup, changed_shape, timeout_after_effect)


__all__ = ["TOOLS", "ReplayCase", "build_cases"]
