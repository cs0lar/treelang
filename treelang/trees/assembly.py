"""Connect a validated plan's named ports in one schema v2 program."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from pydantic import ConfigDict, TypeAdapter

from treelang.exceptions import TreeTransformationError
from treelang.trees.composition import compose_programs
from treelang.trees.grafting import _replace_expression
from treelang.trees.schemas.plan import CompositionPlan, PlanStep
from treelang.trees.schemas.v1 import JsonValue
from treelang.trees.schemas.v2 import (
    AST,
    Expression,
    TreeCall,
    TreeConditional,
    TreeFunctionDefinition,
    TreeLiteral,
    TreeMemo,
    TreeProgram,
    TreeToolCall,
)
from treelang.trees.transformation_validation import validate_transformed_program
from treelang.trees.transforms import TransformationLimits, TreePath


@dataclass(frozen=True, slots=True)
class StepFragment:
    """Explicit names in body order for a step with multiple outputs."""

    program: TreeProgram
    outputs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ExpressionSource:
    """A path in the original fragment, before composition and grafting."""

    step_id: str
    path: TreePath


@dataclass(frozen=True, slots=True)
class AssembledPlan:
    """A serial v2 program and the provenance and output positions for this tree."""

    tree: TreeProgram
    sources: Mapping[TreePath, ExpressionSource]
    output_indices: Mapping[str, int]

    def select_outputs(self, result: Any) -> dict[str, Any]:
        """Name the outputs of execute_v2 with its default failure policy."""
        values = [result] if len(self.tree.body) == 1 else result
        if not isinstance(values, list) or len(values) != len(self.tree.body):
            raise ValueError("Expected one result per assembled body expression")
        return {name: values[index] for name, index in self.output_indices.items()}


def _expressions(
    node: Expression, path: TreePath
) -> Iterator[tuple[TreePath, Expression]]:
    yield path, node
    if isinstance(node, TreeCall):
        for index, child in enumerate(node.arguments):
            yield from _expressions(child, path.child("arguments").child(index))
    elif isinstance(node, TreeToolCall):
        for name, child in node.arguments.items():
            yield from _expressions(child, path.child("arguments").child(name))
    elif isinstance(node, TreeConditional):
        for field in ("condition", "true_branch", "false_branch"):
            yield from _expressions(getattr(node, field), path.child(field))
    elif isinstance(node, TreeMemo):
        yield from _expressions(node.expression, path.child("expression"))


def _snapshot(
    step: PlanStep, fragment: StepFragment | TreeProgram, index: int
) -> StepFragment:
    if isinstance(fragment, TreeProgram):
        if len(step.outputs) != 1:
            raise TreeTransformationError(
                f"Step {step.id!r} needs explicit output names"
            )
        fragment = StepFragment(fragment, tuple(step.outputs))
    if (
        len(fragment.outputs) != len(fragment.program.body)
        or len(fragment.outputs) != len(step.outputs)
        or set(fragment.outputs) != step.outputs.keys()
    ):
        raise TreeTransformationError(
            f"Step {step.id!r} needs one body expression per output"
        )

    # Independent programs have independent memo tables. Rewrite only memo
    # nodes, never a literal JSON object that happens to look like a node.
    data = fragment.program.model_dump()
    for i, definition in enumerate(fragment.program.definitions):
        _scope_memos(definition.body, data["definitions"][i]["body"], index)
    for i, root in enumerate(fragment.program.body):
        _scope_memos(root, data["body"][i], index)
    return StepFragment(AST.model_validate(data).root, fragment.outputs)


def _scope_memos(root: Expression, data: dict[str, Any], index: int) -> None:
    for path, node in _expressions(root, TreePath()):
        if isinstance(node, TreeMemo):
            target: Any = data
            for segment in path.segments:
                target = target[segment]
            target["key"] = f"step_{index}_{node.key}"


def _slots(
    step: PlanStep, program: TreeProgram, root: Expression
) -> dict[str, str | int]:
    """Only replace literal examples. A nested call may have effects."""
    slots: dict[str, str | int] = {}
    if isinstance(root, TreeCall) and root.function == step.entrypoint:
        definition = next(d for d in program.definitions if d.name == root.function)
        for i, name in enumerate(definition.params):
            if isinstance(root.arguments[i], TreeLiteral):
                slots[name] = i
    elif isinstance(root, TreeToolCall) and root.tool == step.entrypoint:
        for name, argument in root.arguments.items():
            if isinstance(argument, TreeLiteral):
                slots[name] = name
    else:
        raise TreeTransformationError(
            f"Step {step.id!r} must call entrypoint {step.entrypoint!r}"
        )
    missing = step.inputs.keys() - slots.keys()
    if missing:
        raise TreeTransformationError(
            f"Step {step.id!r} needs literal arguments for {sorted(missing)}"
        )
    return slots


def _record(
    sources: dict[TreePath, ExpressionSource],
    node: Expression,
    target: TreePath,
    origin: ExpressionSource,
) -> None:
    for suffix, _ in _expressions(node, TreePath()):
        path = TreePath(target.segments + suffix.segments)
        sources[path] = ExpressionSource(
            origin.step_id, TreePath(origin.path.segments + suffix.segments)
        )


def compose_plan(
    plan: CompositionPlan,
    fragments: Mapping[str, TreeProgram | StepFragment],
    inputs: Mapping[str, JsonValue],
    *,
    limits: TransformationLimits | None = None,
) -> AssembledPlan:
    """Wire examples into one program without executing any tools.

    Each root calls its step's entrypoint. Function parameters or tool arguments
    name the input slots. Multiple outputs require an explicit name per root.
    """
    plan = CompositionPlan.model_validate(plan)
    steps = {step.id: step for step in plan.steps}
    if fragments.keys() != steps.keys() or inputs.keys() != plan.inputs.keys():
        raise TreeTransformationError(
            "Supply exactly the plan's step IDs and input names"
        )
    values = TypeAdapter(
        dict[str, JsonValue], config=ConfigDict(strict=True, allow_inf_nan=False)
    ).validate_python(dict(inputs))
    ordered = [steps[name] for batch in plan.batches() for name in batch]
    parts = [_snapshot(step, fragments[step.id], i) for i, step in enumerate(ordered)]
    programs = [part.program for part in parts]
    if len(programs) == 1:
        tree = programs[0].model_copy(update={"mode": "single"})
    else:
        tree = compose_programs(programs, limits=limits).tree

    sources: dict[TreePath, ExpressionSource] = {}
    positions: dict[tuple[str, str], int] = {}
    consumers = {
        (port.source.step, port.source.output)
        for step in ordered
        for port in step.inputs.values()
        if not isinstance(port.source, str)
    }
    # Graft only into the consumer root. Validate the complete program once
    # the generated functions are in scope, instead of after every argument.
    definitions = list(tree.definitions)
    body: list[Expression] = []
    names = {d.name for d in definitions}
    definition_offset = 0
    for step, part in zip(ordered, parts, strict=True):
        for i, definition in enumerate(part.program.definitions):
            _record(
                sources,
                definition.body,
                TreePath(("definitions", definition_offset + i, "body")),
                ExpressionSource(step.id, TreePath(("definitions", i, "body"))),
            )
        definition_offset += len(part.program.definitions)
        for i, output in enumerate(part.outputs):
            position = len(body)
            target = TreePath(("body", position))
            root = tree.body[position]
            slots = _slots(step, part.program, part.program.body[i])
            for name, port in step.inputs.items():
                ref = port.source
                graft = (
                    TreeLiteral(value=values[ref])
                    if isinstance(ref, str)
                    else body[positions[ref.step, ref.output]]
                )
                at = target.child("arguments").child(slots[name])
                root, found = _replace_expression(root, target, at, graft)
                if not found:
                    raise TreeTransformationError(
                        f"Step {step.id!r} has no slot at {at}"
                    )

            origin = ExpressionSource(step.id, TreePath(("body", i)))
            positions[step.id, output] = position
            if (step.id, output) in consumers:
                # One declared output is one computation, even across a diamond.
                # Call a closed memo instead of copying the producer into every use.
                name = f"plan_output_{position}"
                while name in names:
                    name += "_"
                names.add(name)
                wrapper = TreeFunctionDefinition(
                    name=name, body=TreeMemo(key=name, expression=root)
                )
                body.append(TreeCall(function=name))
                sources[target] = origin
                target = TreePath(("definitions", len(definitions), "body"))
                sources[target] = origin
                target = target.child("expression")
                definitions.append(wrapper)
            else:
                body.append(root)
            _record(sources, root, target, origin)

    tree = tree.model_copy(update={"definitions": definitions, "body": body})
    indices = {
        name: positions[ref.step, ref.output] for name, ref in plan.outputs.items()
    }
    return AssembledPlan(
        validate_transformed_program(tree, limits),
        MappingProxyType(sources),
        MappingProxyType(indices),
    )
