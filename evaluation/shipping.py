"""Independently executable schema v2 fragments for the offline shipping cases."""

from typing import Any

from treelang.testing import FakeToolProvider
from treelang.trees.schemas.v1 import JsonValue
from treelang.trees.schemas.v2 import (
    TreeCall,
    TreeFunctionDefinition,
    TreeLiteral,
    TreeProgram,
    TreeToolCall,
    TreeVariable,
)


def _group(arguments: dict[str, Any]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for parcel in arguments["parcels"]:
        groups.setdefault(parcel["destination"], []).append(parcel["id"])
    return groups


def _format(arguments: dict[str, Any]) -> list[str]:
    return [
        f"{parcel} to {destination}"
        for destination, parcels in arguments["groups"].items()
        for parcel in parcels
    ]


def shipping_provider() -> FakeToolProvider:
    """Return a fresh catalog and print log for one run."""
    return FakeToolProvider(
        [
            {
                "name": "group_parcels",
                "properties": {"parcels": {"type": "array"}},
            },
            {
                "name": "format_labels",
                "properties": {"groups": {"type": "object"}},
            },
            {
                "name": "print_label",
                "properties": {"label": {"type": "string"}},
                "effects": {"pure": False, "idempotent": False},
            },
        ],
        results={
            "group_parcels": _group,
            "format_labels": _format,
            "print_label": "printed",
        },
    )


def shipment() -> dict[str, Any]:
    """Return fresh plan data for the two steps before printing."""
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


def _stage(tool: str, parameter: str, value: JsonValue) -> TreeProgram:
    # Intentional collision. A composer must keep each call bound to its own step.
    return TreeProgram(
        definitions=[
            TreeFunctionDefinition(
                name="prepare",
                params=[parameter],
                body=TreeToolCall(
                    tool=tool, arguments={parameter: TreeVariable(name=parameter)}
                ),
            )
        ],
        body=[TreeCall(function="prepare", arguments=[TreeLiteral(value=value)])],
    )


def group_parcels(parcels: list[JsonValue]) -> TreeProgram:
    return _stage("group_parcels", "parcels", parcels)


def format_labels(groups: dict[str, JsonValue]) -> TreeProgram:
    return _stage("format_labels", "groups", groups)


def print_labels(labels: list[str]) -> TreeProgram:
    return TreeProgram(
        mode="single",
        body=[
            TreeToolCall(
                tool="print_label", arguments={"label": TreeLiteral(value=label)}
            )
            for label in labels
        ],
    )
