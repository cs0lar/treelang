# Downstream testing kit

`treelang.testing` provides deterministic fakes and framework-neutral contract
suites for applications and third-party provider adapters. It is included in the
normal package and does not require credentials, network access, or pytest.

## Fake model transport

Queue completion and streaming responses with normalized usage:

```python
from treelang import ModelUsage
from treelang.testing import FakeCompletion, FakeModelTransport, FakeStream

transport = FakeModelTransport(
    completions=[
        FakeCompletion(
            '{"type":"program","body":[]}',
            ModelUsage(prompt_tokens=10, completion_tokens=4),
        )
    ],
    streams=[FakeStream(("first", "second"))],
)
```

The fake records deep-copied `completion_requests` and `stream_requests`.
`consume_usage()` clears usage just like supported live adapters, and
`assert_consumed()` detects unused responses.

## Fake tool provider

```python
from treelang.testing import FakeToolProvider

provider = FakeToolProvider(
    [
        {
            "name": "double",
            "properties": {"value": {"type": "number"}},
        }
    ],
    results={"double": lambda arguments: arguments["value"] * 2},
)
```

Results may be values, exceptions, synchronous callables, or asynchronous
callables. Every invocation is available in `provider.calls`.

## Check a generated program

Keep the cases in application code. Pass only the candidate program from the
generator. The same evaluator accepts a v1 or v2 program dictionary or a
parsed program. It revalidates the program before running the cases.

```python
import asyncio

from treelang.testing import AcceptanceCase, ToolCall, evaluate_candidate

candidate = {
    "schema_version": "2.0",
    "body": [
        {
            "type": "tool_call",
            "tool": "price",
            "arguments": {"item": {"type": "literal", "value": "pencil"}},
        }
    ],
}
tools = [{"name": "price", "properties": {"item": {"type": "string"}}}]
cases = [
    AcceptanceCase(
        expected_output=amount,
        results={"price": amount},
        expected_calls=(ToolCall("price", {"item": "pencil"}),),
    )
    for amount in (12, 15)
]
results = asyncio.run(evaluate_candidate(candidate, cases, tools=tools))
assert all(result.passed for result in results)
```

Changing the price between cases rules out a program that always returns 12.
Each case gets a new fake provider and execution budget. Supply fixed JSON
replies or an exception to simulate a failed call. The evaluator accepts no
live provider or callbacks. An empty suite raises `ValueError`.

Outputs and arguments compare JSON types recursively, so `true`, `1` and
`1.0` differ. Omit `expected_calls` to check only the output. Use `()` to
require zero calls. Calls match in order by default. Set
`call_order="unordered"` to ignore order while still checking duplicates.

The result at each position carries the local output and observed calls.
Its status is `passed`, `assertion_failed`, `invalid_candidate` (including
invalid arguments), `tool_failure` (including unknown tools or missing
replies), `limit_exceeded` or `harness_error` (such as bad case data).
Keep outputs and calls local. They can contain private data.

Pass `limits=ExecutionLimits(...)` to override per-case defaults. Unset
fields allow 10,000 nodes, depth 100, call depth 100, 100 tool calls, one
concurrent operation and five seconds of execution. Cancellation propagates.

## Model transport contract

Contract objects are asynchronous and test-framework neutral:

```python
from treelang import ModelUsage
from treelang.testing import (
    CompletionContract,
    ModelTransportContract,
    StreamContract,
)

contract = ModelTransportContract(
    completion=CompletionContract(
        request={"model": "test", "messages": []},
        response="complete",
        usage=ModelUsage(2, 1),
    ),
    stream=StreamContract(
        request={"model": "test", "messages": []},
        chunks=("one", "two"),
        usage=ModelUsage(3, 2),
    ),
)

await contract.verify(transport, transport)
```

The suite verifies completion and stream types, exact content, normalized usage,
and consume-once usage behavior. Treelang runs this same suite continuously
against its OpenAI and Anthropic adapters.

## Tool provider contract

`ToolProviderContract` verifies normalized discovery, direct definition lookup,
and provider-neutral `ToolOutput` values:

```python
from treelang.testing import ToolCallContract, ToolProviderContract

contract = ToolProviderContract(
    tools=(tool_definition,),
    calls=(ToolCallContract("double", {"value": 2}, 4),),
)
await contract.verify(provider)
```

Contract failures raise `AssertionError`, so they work naturally with pytest,
unittest, or a custom asynchronous test harness.
