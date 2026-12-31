"""Compile supported AST programs into async Python callables."""

from collections.abc import Awaitable, Callable
from copy import deepcopy
from inspect import Parameter, Signature
from typing import Any, TypedDict

from treelang.ai.provider import ToolProvider
from treelang.ai.tool import normalize_tool_definition
from treelang.exceptions import (
    ASTCompilationError,
    ASTExecutionError,
    ExecutionLimitError,
)
from treelang.trees.budget import ExecutionLimits
from treelang.trees.execution import ExecutionContext, execute
from treelang.trees.execution_v2 import execute_v2
from treelang.trees.policy import ExecutionPolicy
from treelang.trees.schemas.v1 import (
    TreeConditional,
    TreeFilter,
    TreeFunction,
    TreeLambda,
    TreeMap,
    TreeNode,
    TreeProgram,
    TreeReduce,
    TreeValue,
)
from treelang.trees.schemas.v2 import (
    Expression,
    TreeCall,
    TreeLiteral,
    TreeMemo,
    TreeToolCall,
)
from treelang.trees.schemas.v2 import (
    TreeConditional as TreeConditionalV2,
)
from treelang.trees.schemas.v2 import (
    TreeProgram as TreeProgramV2,
)
from treelang.trees.transforms import TreePath
from treelang.trees.traversal import avisit

CompiledTool = Callable[..., Awaitable[Any]]


class CompiledParameterSource(TypedDict):
    """Origin metadata for one parameter on a compiled Treelang callable."""

    argument_name: str
    tool_name: str | None
    function_name: str | None
    property_schema: dict[str, Any] | None


_PARAMETER_SOURCES_ATTRIBUTE = "__treelang_parameters__"

JSON_TYPE_ANNOTATIONS: dict[str, object] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}


def compiled_parameter_sources(
    compiled: Callable[..., Any],
) -> dict[str, CompiledParameterSource]:
    """Return an isolated parameter-to-origin mapping for a compiled tool.

    Raises:
        ValueError: If ``compiled`` was not created by a supporting Treelang
            compiler.
    """
    sources = getattr(compiled, _PARAMETER_SOURCES_ATTRIBUTE, None)
    if not isinstance(sources, dict):
        raise ValueError("Callable has no Treelang compiled parameter metadata")
    return deepcopy(sources)


async def compile_tool(
    ast: TreeNode | TreeProgramV2,
    provider: ToolProvider,
    limits: ExecutionLimits | None = None,
    policy: ExecutionPolicy | None = None,
) -> CompiledTool:
    """Compile a supported program AST into a keyword-only async callable."""
    if isinstance(ast, TreeProgramV2):
        return await _compile_v2_tool(ast, provider, limits, policy)
    return await _compile_v1_tool(ast, provider, limits, policy)


def _check_v1_compilation(node: TreeNode, path: TreePath) -> None:
    """Report the outermost unsupported operation before looking up any tools."""
    if isinstance(node, (TreeMap, TreeFilter, TreeReduce, TreeLambda)):
        raise ASTCompilationError(
            f"Cannot compile v1 node '{node.type}' at {path}. "
            "Supported nodes: program, function, conditional, value. "
            "See docs/index.md#v1-tool-compilation."
        )
    if isinstance(node, TreeProgram):
        for index, statement in enumerate(node.body):
            _check_v1_compilation(statement, path.child("body").child(index))
    elif isinstance(node, TreeFunction):
        for index, param in enumerate(node.params):
            _check_v1_compilation(param, path.child("params").child(index))
    elif isinstance(node, TreeConditional):
        _check_v1_compilation(node.condition, path.child("condition"))
        _check_v1_compilation(node.true_branch, path.child("true_branch"))
        if node.false_branch is not None:
            _check_v1_compilation(node.false_branch, path.child("false_branch"))


async def _compile_v1_tool(
    ast: TreeNode,
    provider: ToolProvider,
    limits: ExecutionLimits | None,
    policy: ExecutionPolicy | None,
) -> CompiledTool:
    """Compile a version 1 program using its legacy value-node convention."""
    if not isinstance(ast, TreeProgram):
        raise ValueError("AST root must be a TreeProgram")
    if not ast.name:
        raise ValueError("AST program must have a name")
    if not ast.description:
        raise ValueError("AST program must have a description")

    _check_v1_compilation(ast, TreePath())
    program_name = ast.name
    program_description = ast.description
    parameters: list[Parameter] = []
    bindings: list[tuple[str, TreeValue]] = []
    default_templates: dict[str, Any] = {}
    tool_stack: list[tuple[str, dict[str, Any]]] = []
    next_suffix: dict[str, int] = {}
    parameter_sources: dict[str, CompiledParameterSource] = {}

    async def collect_parameter(node: TreeNode) -> None:
        if isinstance(node, TreeFunction):
            definition = normalize_tool_definition(
                await provider.get_tool_definition(node.name), expected_name=node.name
            )
            properties = definition["properties"]
            tool_stack.append((node.name, properties))

        if not isinstance(node, TreeValue):
            return

        while len(tool_stack) > 1 and node.name not in tool_stack[-1][1]:
            tool_stack.pop()
        if not tool_stack or node.name not in tool_stack[-1][1]:
            raise ASTCompilationError(
                f"Value '{node.name}' does not name a parameter of any enclosing tool"
            )

        tool_name, properties = tool_stack[-1]
        parameter_name = _unique_name(node.name, next_suffix)
        property_type = properties[node.name].get("type")
        bindings.append((parameter_name, node))
        parameter_sources[parameter_name] = {
            "argument_name": node.name,
            "tool_name": tool_name,
            "function_name": None,
            "property_schema": deepcopy(dict(properties[node.name])),
        }
        annotation = (
            JSON_TYPE_ANNOTATIONS.get(property_type, Any)
            if isinstance(property_type, str)
            else Any
        )
        parameter_kwargs: dict[str, Any] = {
            "name": parameter_name,
            "kind": Parameter.KEYWORD_ONLY,
            "annotation": annotation,
        }
        if node.value is not None:
            snapshot = deepcopy(node.value)
            default_templates[parameter_name] = snapshot
            parameter_kwargs["default"] = deepcopy(snapshot)
        try:
            parameter = Parameter(**parameter_kwargs)
        except ValueError as error:
            raise ASTCompilationError(
                f"Invalid function signature for {program_name}"
            ) from error
        parameters.append(parameter)

    await avisit(ast, collect_parameter)

    try:
        signature = Signature(parameters=parameters)
    except ValueError as error:
        raise ASTCompilationError(
            f"Invalid function signature for {program_name}"
        ) from error

    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            bound_args = signature.bind(*args, **kwargs)
            bound_args.apply_defaults()
            for parameter_name, template in default_templates.items():
                if parameter_name not in kwargs:
                    bound_args.arguments[parameter_name] = deepcopy(template)
        except TypeError as error:
            raise TypeError(
                f"Argument binding failed for {program_name}(): {error}"
            ) from error

        try:
            context = ExecutionContext.with_limits(limits, policy).bind_nodes(
                {
                    id(node): bound_args.arguments[parameter_name]
                    for parameter_name, node in bindings
                }
            )
            return await execute(ast, provider, context=context)
        except ExecutionLimitError:
            raise
        except Exception as error:
            raise ASTExecutionError(
                f"Error executing {program_name}(): {error}"
            ) from error

    wrapper.__name__ = program_name
    wrapper.__doc__ = program_description
    setattr(wrapper, "__signature__", signature)
    setattr(wrapper, _PARAMETER_SOURCES_ATTRIBUTE, deepcopy(parameter_sources))
    return wrapper


async def _compile_v2_tool(
    ast: TreeProgramV2,
    provider: ToolProvider,
    limits: ExecutionLimits | None,
    policy: ExecutionPolicy | None,
) -> CompiledTool:
    """Compile named v2 argument literals as overridable callable defaults."""
    if not ast.name:
        raise ValueError("AST program must have a name")
    if not ast.description:
        raise ValueError("AST program must have a description")

    program_name = ast.name
    parameters: list[Parameter] = []
    bindings: list[tuple[str, TreeLiteral]] = []
    default_templates: dict[str, Any] = {}
    next_suffix: dict[str, int] = {}
    collected_literals: set[int] = set()
    definitions = {definition.name: definition for definition in ast.definitions}
    tool_properties: dict[str, dict[str, Any]] = {}
    parameter_sources: dict[str, CompiledParameterSource] = {}

    async def properties_for(tool_name: str) -> dict[str, Any]:
        properties = tool_properties.get(tool_name)
        if properties is None:
            definition = normalize_tool_definition(
                await provider.get_tool_definition(tool_name),
                expected_name=tool_name,
            )
            properties = definition["properties"]
            tool_properties[tool_name] = properties
        return properties

    def add_parameter(
        name: str,
        literal: TreeLiteral,
        property_metadata: dict[str, Any] | None,
        *,
        tool_name: str | None,
        function_name: str | None,
    ) -> None:
        if id(literal) in collected_literals:
            return
        collected_literals.add(id(literal))
        parameter_name = _unique_name(name, next_suffix)
        property_type = (
            property_metadata.get("type") if property_metadata is not None else None
        )
        annotation = (
            JSON_TYPE_ANNOTATIONS.get(property_type, Any)
            if isinstance(property_type, str)
            else Any
        )
        snapshot = deepcopy(literal.value)
        try:
            parameter = Parameter(
                name=parameter_name,
                kind=Parameter.KEYWORD_ONLY,
                default=deepcopy(snapshot),
                annotation=annotation,
            )
        except ValueError as error:
            raise ASTCompilationError(
                f"Invalid function signature for {program_name}"
            ) from error
        parameters.append(parameter)
        bindings.append((parameter_name, literal))
        default_templates[parameter_name] = snapshot
        parameter_sources[parameter_name] = {
            "argument_name": name,
            "tool_name": tool_name,
            "function_name": function_name,
            "property_schema": deepcopy(property_metadata),
        }

    async def collect_expression(
        expression: Expression,
        *,
        slot_name: str | None = None,
        property_metadata: dict[str, Any] | None = None,
        tool_name: str | None = None,
        function_name: str | None = None,
    ) -> None:
        if isinstance(expression, TreeLiteral):
            if slot_name is not None:
                add_parameter(
                    slot_name,
                    expression,
                    property_metadata,
                    tool_name=tool_name,
                    function_name=function_name,
                )
            return
        if isinstance(expression, TreeToolCall):
            properties = await properties_for(expression.tool)
            for name, argument in expression.arguments.items():
                await collect_expression(
                    argument,
                    slot_name=name,
                    property_metadata=properties.get(name),
                    tool_name=expression.tool,
                )
            return
        if isinstance(expression, TreeCall):
            definition = definitions[expression.function]
            for name, argument in zip(
                definition.params, expression.arguments, strict=True
            ):
                await collect_expression(
                    argument,
                    slot_name=name,
                    function_name=expression.function,
                )
            return
        if isinstance(expression, TreeConditionalV2):
            await collect_expression(expression.condition)
            await collect_expression(expression.true_branch)
            await collect_expression(expression.false_branch)
            return
        if isinstance(expression, TreeMemo):
            await collect_expression(expression.expression)

    # Root call inputs are the primary public inputs, so collect them before
    # implementation literals inside function definitions.
    for expression in ast.body:
        await collect_expression(expression)
    for definition in ast.definitions:
        await collect_expression(definition.body)

    try:
        signature = Signature(parameters=parameters)
    except ValueError as error:
        raise ASTCompilationError(
            f"Invalid function signature for {program_name}"
        ) from error

    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            bound_args = signature.bind(*args, **kwargs)
            bound_args.apply_defaults()
            for parameter_name, template in default_templates.items():
                if parameter_name not in kwargs:
                    bound_args.arguments[parameter_name] = deepcopy(template)
        except TypeError as error:
            raise TypeError(
                f"Argument binding failed for {program_name}(): {error}"
            ) from error

        try:
            literal_bindings = {
                id(literal): bound_args.arguments[parameter_name]
                for parameter_name, literal in bindings
            }
            return await execute_v2(
                ast,
                provider,
                limits=limits,
                policy=policy,
                literal_bindings=literal_bindings,
            )
        except ExecutionLimitError:
            raise
        except Exception as error:
            raise ASTExecutionError(
                f"Error executing {program_name}(): {error}"
            ) from error

    wrapper.__name__ = program_name
    wrapper.__doc__ = ast.description
    setattr(wrapper, "__signature__", signature)
    setattr(wrapper, _PARAMETER_SOURCES_ATTRIBUTE, deepcopy(parameter_sources))
    return wrapper


def _unique_name(name: str, next_suffix: dict[str, int]) -> str:
    """Reserve a name and remember where to resume its suffix search."""
    suffix = next_suffix.get(name)
    if suffix is None:
        next_suffix[name] = 2
        return name

    while (candidate := f"{name}_{suffix}") in next_suffix:
        suffix += 1
    next_suffix[name] = suffix + 1
    # A generated name like "value_2" can itself be a later argument name.
    next_suffix[candidate] = 2
    return candidate


__all__ = [
    "CompiledParameterSource",
    "CompiledTool",
    "compile_tool",
    "compiled_parameter_sources",
]
