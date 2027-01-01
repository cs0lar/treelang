import json

import pytest
from pydantic import ValidationError

from treelang.trees.schemas.plan import MAX_PLAN_STEPS, CompositionPlan
from treelang.trees.schemas.v2 import AST, ast_v2_examples


def shipment():
    return {
        "inputs": {"order": "Parcels"},
        "steps": [
            {
                "id": "group",
                "entrypoint": "prepare",
                "inputs": {"parcels": {"contract": "Parcels", "source": "order"}},
                "outputs": {"groups": "Groups"},
            },
            {
                "id": "label",
                "entrypoint": "prepare",
                "inputs": {
                    "groups": {
                        "contract": "Groups",
                        "source": {"step": "group", "output": "groups"},
                    }
                },
                "outputs": {"labels": "Labels"},
                "cases": [
                    {
                        "inputs": {"groups": {"East": ["P1", "P2"]}},
                        "expected": {"labels": ["P1 to East", "P2 to East"]},
                    }
                ],
            },
        ],
        "outputs": {"result": {"step": "label", "output": "labels"}},
    }


def test_named_bindings_round_trip_without_requiring_declaration_order():
    data = shipment()
    data["steps"].reverse()
    plan = CompositionPlan.model_validate_json(json.dumps(data))
    assert plan.batches() == (("group",), ("label",))
    assert CompositionPlan.model_validate_json(plan.model_dump_json()) == plan
    assert plan.model_dump(exclude_unset=True) == data


def test_two_ports_can_draw_from_one_predecessor():
    data = shipment()
    group, label = data["steps"]
    group["outputs"]["note"] = "OptionalNote"
    label["inputs"]["note"] = {
        "contract": "OptionalNote",
        "source": {"step": "group", "output": "note"},
    }
    label["cases"][0]["inputs"]["note"] = None
    plan = CompositionPlan.model_validate(data)
    assert plan.batches() == (("group",), ("label",))
    assert plan.model_dump(exclude_unset=True) == data


def test_parallel_branch_and_join_have_a_stable_order():
    data = shipment()
    summary = {
        "id": "count",
        "entrypoint": "count",
        "inputs": data["steps"][1]["inputs"],
        "outputs": {"total": "Count"},
    }
    report = {
        "id": "report",
        "entrypoint": "report",
        "inputs": {
            "items": {"contract": "Labels", "source": data["outputs"]["result"]},
            "size": {
                "contract": "Count",
                "source": {"step": "count", "output": "total"},
            },
        },
        "outputs": {"value": "Report"},
    }
    data["steps"].extend([summary, report])
    data["outputs"] = {"result": {"step": "report", "output": "value"}}
    for _ in range(2):
        plan = CompositionPlan.model_validate(data)
        assert plan.batches() == (("group",), ("count", "label"), ("report",))
        data["steps"].reverse()


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        ("absent", "unknown plan input"),
        ("order", "expected 'Groups', got 'Parcels'"),
        ({"step": "absent", "output": "groups"}, "unknown step"),
        ({"step": "group", "output": "labels"}, "unknown output"),
        ({"step": "label", "output": "labels"}, "expected 'Groups', got 'Labels'"),
    ],
)
def test_invalid_bindings_identify_the_consumer(source, reason):
    data = shipment()
    data["steps"][1]["inputs"]["groups"]["source"] = source
    with pytest.raises(ValidationError, match=f"step 'label' inputs.groups: {reason}"):
        CompositionPlan.model_validate(data)


def test_missing_sources_and_duplicate_ids_have_locations():
    data = shipment()
    del data["steps"][1]["inputs"]["groups"]["source"]
    with pytest.raises(ValidationError) as error:
        CompositionPlan.model_validate(data)
    assert error.value.errors()[0]["loc"] == ("steps", 1, "inputs", "groups", "source")

    data = shipment()
    data["steps"][1]["id"] = "group"
    with pytest.raises(ValidationError, match=r"steps\[1\].id duplicates 'group'"):
        CompositionPlan.model_validate(data)


def test_outputs_and_examples_cannot_reference_undeclared_ports():
    data = shipment()
    data["outputs"]["result"]["output"] = "typo"
    with pytest.raises(
        ValidationError, match="outputs.result: unknown output label.typo"
    ):
        CompositionPlan.model_validate(data)
    for field in ("inputs", "expected"):
        data = shipment()
        data["steps"][1]["cases"][0][field] = {"typo": None}
        with pytest.raises(ValidationError, match=rf"cases\[0\].{field}"):
            CompositionPlan.model_validate(data)


@pytest.mark.parametrize(
    ("dependency", "output", "contract"),
    [("group", "groups", "Groups"), ("label", "labels", "Labels")],
)
def test_cycles_with_matching_contracts(dependency, output, contract):
    data = shipment()
    target = data["steps"][0]["inputs"]["parcels"]
    target.update(contract=contract, source={"step": dependency, "output": output})
    with pytest.raises(ValidationError, match="cycle: group -> .*group"):
        CompositionPlan.model_validate(data)


def test_recursive_function_calls_are_not_step_dependencies():
    recursive = AST.model_validate_json(ast_v2_examples()[0]["a"])
    data = {
        "inputs": {"n": "Number"},
        "steps": [
            {
                "id": "compute",
                "entrypoint": recursive.root.definitions[0].name,
                "inputs": {"n": {"contract": "Number", "source": "n"}},
                "outputs": {"value": "Number"},
            }
        ],
        "outputs": {"result": {"step": "compute", "output": "value"}},
    }
    assert CompositionPlan.model_validate(data).batches() == (("compute",),)
    with pytest.raises(ValidationError):
        AST.model_validate(data)
    with pytest.raises(ValidationError):
        CompositionPlan.model_validate(recursive.model_dump())


def _rejects_edited_plan(plan: CompositionPlan, reason: str) -> None:
    with pytest.raises(ValidationError, match=reason):
        CompositionPlan.model_validate_json(plan.model_dump_json())
    with pytest.raises(ValidationError, match=reason):
        CompositionPlan.model_validate(plan)
    with pytest.raises(ValidationError, match=reason):
        plan.batches()


def test_step_limit_applies_after_mutation():
    plan = CompositionPlan.model_validate(shipment())
    plan.steps.extend(
        plan.steps[0].model_copy(update={"id": f"extra{i}"})
        for i in range(MAX_PLAN_STEPS - len(plan.steps))
    )
    assert len(plan.batches()[0]) == MAX_PLAN_STEPS - 1
    plan.steps.append(plan.steps[0].model_copy(update={"id": "overflow"}))
    _rejects_edited_plan(plan, "too_long")


def test_recheck_case_ports_after_mutation():
    plan = CompositionPlan.model_validate(shipment())
    plan.steps[1].cases[0].expected.clear()
    _rejects_edited_plan(plan, r"cases\[0\].expected")


def test_recheck_plan_outputs_after_mutation():
    plan = CompositionPlan.model_validate(shipment())
    plan.outputs.clear()
    _rejects_edited_plan(plan, "too_short")


def test_step_ceiling_is_inclusive():
    data = shipment()
    first, second = data["steps"]
    data["steps"] += [dict(first, id=f"group{i}") for i in range(MAX_PLAN_STEPS - 2)]
    assert len(CompositionPlan.model_validate(data).steps) == MAX_PLAN_STEPS
    data["steps"].append(dict(second, id="extra"))
    with pytest.raises(ValidationError) as error:
        CompositionPlan.model_validate(data)
    assert error.value.errors()[0]["type"] == "too_long"


@pytest.mark.parametrize(
    "change",
    [{"plan_version": "2.0"}, {"steps": []}, {"outputs": {}}, {"execute": True}],
)
def test_invalid_plan_envelopes_are_rejected(change):
    with pytest.raises(ValidationError):
        CompositionPlan.model_validate(shipment() | change)
