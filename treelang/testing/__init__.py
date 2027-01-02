"""Supported deterministic fixtures and integration contract suites."""

from treelang.testing.acceptance import (
    AcceptanceCase,
    AcceptanceResult,
    evaluate_candidate,
)
from treelang.testing.contracts import (
    CompletionContract,
    ModelTransportContract,
    StreamContract,
    ToolCallContract,
    ToolProviderContract,
)
from treelang.testing.fakes import (
    FakeCompletion,
    FakeModelTransport,
    FakeStream,
    FakeToolProvider,
    FakeToolResult,
    ToolCall,
)

__all__ = [
    "AcceptanceCase",
    "AcceptanceResult",
    "CompletionContract",
    "FakeCompletion",
    "FakeModelTransport",
    "FakeStream",
    "FakeToolProvider",
    "FakeToolResult",
    "ModelTransportContract",
    "StreamContract",
    "ToolCall",
    "ToolCallContract",
    "ToolProviderContract",
    "evaluate_candidate",
]
