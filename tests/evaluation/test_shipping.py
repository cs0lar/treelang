import json
from pathlib import Path

import pytest

from evaluation.shipping import (
    format_labels,
    group_parcels,
    print_labels,
    shipment,
    shipping_provider,
)
from treelang.testing import ToolCall
from treelang.trees.assembly import compose_plan
from treelang.trees.composition import compose_programs
from treelang.trees.execution_v2 import execute_v2
from treelang.trees.schemas.plan import CompositionPlan
from treelang.trees.schemas.v2 import AST

DATA = Path(__file__).parents[2] / "evaluation" / "data" / "v1" / "shipping.json"
FIXTURES = json.loads(DATA.read_text(encoding="utf-8"))


def print_jobs(labels):
    return [ToolCall("print_label", {"label": label}) for label in labels]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", FIXTURES["cases"], ids=lambda case: case["id"])
async def test_shipping_fragments(case):
    provider = shipping_provider()
    groups = group_parcels(case["parcels"])
    labels = format_labels(case["groups"])
    printing = print_labels(case["labels"])

    # Each fragment accepts the recorded input even if an earlier step is broken.
    for fragment, expected in [(groups, case["groups"]), (labels, case["labels"])]:
        ast = AST.model_validate_json(fragment.model_dump_json())
        assert await execute_v2(ast, provider) == expected

    await execute_v2(AST.model_validate_json(printing.model_dump_json()), provider)
    assert provider.calls == [
        ToolCall("group_parcels", {"parcels": case["parcels"]}),
        ToolCall("format_labels", {"groups": case["groups"]}),
        *print_jobs(case["labels"]),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", FIXTURES["cases"], ids=lambda case: case["id"])
async def test_one_print_per_parcel(case):
    provider = shipping_provider()
    groups = await execute_v2(group_parcels(case["parcels"]), provider)
    labels = await execute_v2(format_labels(groups), provider)
    await execute_v2(print_labels(labels), provider)

    jobs = [call for call in provider.calls if call.name == "print_label"]
    assert len(jobs) == len(case["parcels"])
    assert jobs == print_jobs(case["labels"])


@pytest.mark.asyncio
@pytest.mark.parametrize("case", FIXTURES["cases"], ids=lambda case: case["id"])
async def test_shipment_from_assembled_fragments(case):
    plan = CompositionPlan.model_validate(shipment())
    fragments = {"group": group_parcels([]), "label": format_labels({})}
    before = {step: part.model_dump_json() for step, part in fragments.items()}
    provider = shipping_provider()
    assembled = compose_plan(plan, fragments, {"order": case["parcels"]})
    assert provider.calls == []

    results = await execute_v2(assembled.tree, provider)
    labels = assembled.select_outputs(results)["result"]
    assert labels == case["labels"]
    await execute_v2(print_labels(labels), provider)
    assert provider.calls == [
        ToolCall("group_parcels", {"parcels": case["parcels"]}),
        ToolCall("format_labels", {"groups": case["groups"]}),
        *print_jobs(case["labels"]),
    ]
    assert {step: part.model_dump_json() for step, part in fragments.items()} == before


@pytest.mark.asyncio
async def test_preparation_functions_keep_their_own_bindings():
    case = next(c for c in FIXTURES["cases"] if c["id"] == "split-destinations")
    group = group_parcels(case["parcels"])
    format_step = format_labels(case["groups"])
    assert group.definitions[0].name == format_step.definitions[0].name
    combined = compose_programs([group, format_step]).tree
    assert await execute_v2(combined, shipping_provider()) == [
        case["groups"],
        case["labels"],
    ]


@pytest.mark.asyncio
async def test_reprinting_one_label_loses_another_even_when_counts_match():
    broken = FIXTURES["broken_print"]
    case = next(c for c in FIXTURES["cases"] if c["id"] == broken["case"])
    provider = shipping_provider()
    await execute_v2(AST.model_validate(broken["program"]), provider)

    expected = print_jobs(case["labels"])
    assert len(provider.calls) == len(expected)
    assert provider.calls == [expected[0], expected[0]]
    assert provider.calls != expected
