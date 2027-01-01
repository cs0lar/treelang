"""Offline wiring contracts for independently generated schema v2 programs."""

from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from treelang.trees.schemas.v1 import JsonValue
from treelang.trees.schemas.v2 import Identifier

MAX_PLAN_STEPS = 64


class _PlanModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        allow_inf_nan=False,
        revalidate_instances="always",
    )


class StepOutput(_PlanModel):
    """A named result of another step."""

    step: Identifier
    output: Identifier


class StepInput(_PlanModel):
    """Bind a port to a plan input (a name) or a step output."""

    contract: Identifier
    source: Identifier | StepOutput


class StepCase(_PlanModel):
    """One independent acceptance example, with values keyed by port name."""

    inputs: dict[Identifier, JsonValue]
    expected: dict[Identifier, JsonValue]


class PlanStep(_PlanModel):
    """The interface to generate for a single schema v2 fragment."""

    id: Identifier
    entrypoint: Identifier
    inputs: dict[Identifier, StepInput]
    outputs: dict[Identifier, Identifier] = Field(min_length=1)
    cases: list[StepCase] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_examples(self) -> PlanStep:
        for index, case in enumerate(self.cases):
            for field, values, ports in (
                ("inputs", case.inputs, self.inputs),
                ("expected", case.expected, self.outputs),
            ):
                if values.keys() != ports.keys():
                    raise ValueError(
                        f"Step {self.id!r} cases[{index}].{field} requires "
                        f"exactly {sorted(ports)}"
                    )
        return self


class _PlanGraph(_PlanModel):
    """Validate the fields and nested models before computing the schedule."""

    plan_version: Literal["1.0"] = "1.0"
    inputs: dict[Identifier, Identifier]
    steps: list[PlanStep] = Field(min_length=1, max_length=MAX_PLAN_STEPS)
    outputs: dict[Identifier, StepOutput] = Field(min_length=1)

    def _schedule(self) -> tuple[tuple[str, ...], ...]:
        steps: dict[str, PlanStep] = {}
        for index, step in enumerate(self.steps):
            if step.id in steps:
                raise ValueError(f"steps[{index}].id duplicates {step.id!r}")
            steps[step.id] = step

        def output_contract(ref: StepOutput, location: str) -> str:
            producer = steps.get(ref.step)
            if producer is None:
                raise ValueError(f"{location}: unknown step {ref.step!r}")
            if ref.output not in producer.outputs:
                raise ValueError(f"{location}: unknown output {ref.step}.{ref.output}")
            return producer.outputs[ref.output]

        graph: TopologicalSorter[str] = TopologicalSorter()
        for step in self.steps:
            graph.add(step.id)
            for name, binding in step.inputs.items():
                location = f"step {step.id!r} inputs.{name}"
                source = binding.source
                if isinstance(source, str):
                    if source not in self.inputs:
                        raise ValueError(f"{location}: unknown plan input {source!r}")
                    actual = self.inputs[source]
                else:
                    actual = output_contract(source, location)
                    graph.add(step.id, source.step)
                if actual != binding.contract:
                    raise ValueError(
                        f"{location}: expected {binding.contract!r}, got {actual!r}"
                    )
        for name, source in self.outputs.items():
            output_contract(source, f"outputs.{name}")

        try:
            graph.prepare()
        except CycleError as exc:
            cycle = " -> ".join(exc.args[1])
            raise ValueError(f"Step dependency cycle: {cycle}") from exc
        batches = []
        while graph:
            ready = tuple(sorted(graph.get_ready()))
            batches.append(ready)
            graph.done(*ready)
        return tuple(batches)


class CompositionPlan(_PlanGraph):
    """A bounded dataflow graph, separate from the executable AST."""

    @model_validator(mode="after")
    def validate_wiring(self) -> CompositionPlan:
        self._schedule()
        return self

    def batches(self) -> tuple[tuple[str, ...], ...]:
        """Revalidate the plan and group ready step IDs in deterministic order."""
        # Frozen models can still contain mutable lists and dictionaries.
        # Validate a fresh snapshot without running the graph traversal twice.
        return _PlanGraph.model_validate(self)._schedule()
