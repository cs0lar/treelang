import asyncio
import unittest
from inspect import Parameter, signature
from unittest.mock import AsyncMock

import mcp.types as types

from treelang.ai.provider import ToolOutput, ToolProvider
from treelang.exceptions import ASTCompilationError
from treelang.testing import FakeToolProvider
from treelang.trees.compilation import compiled_parameter_sources
from treelang.trees.schemas.v1 import (
    TreeConditional,
    TreeFilter,
    TreeFunction,
    TreeLambda,
    TreeMap,
    TreeProgram,
    TreeReduce,
    TreeValue,
)
from treelang.trees.schemas.v2 import (
    TreeCall as TreeCallV2,
)
from treelang.trees.schemas.v2 import (
    TreeFunctionDefinition,
    TreeLiteral,
    TreeToolCall,
    TreeVariable,
)
from treelang.trees.schemas.v2 import (
    TreeProgram as TreeProgramV2,
)
from treelang.trees.tree import AST


class TestToolMethod(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ast = TreeProgram(
            body=[
                TreeFunction(
                    name="add",
                    params=[
                        TreeValue(name="a", value=None),
                        TreeValue(name="b", value=None),
                    ],
                )
            ],
            mode="single",
            name="add_tool",
            description="Adds two numbers",
        )

    async def test_tool_creation(self):
        provider = AsyncMock(spec=ToolProvider)
        provider.list_tools.return_value = [
            {
                "name": "add",
                "description": "Adds two numbers",
                "properties": {
                    "a": {"type": "integer"},
                    "b": {"type": "integer"},
                },
            }
        ]

        provider.get_tool_definition.return_value = {
            "name": "add",
            "description": "Adds two numbers",
            "properties": {
                "a": {"type": "integer"},
                "b": {"type": "integer"},
            },
        }

        tool_function = await AST.tool(self.ast, provider)

        self.assertEqual(tool_function.__name__, "add_tool")
        self.assertEqual(tool_function.__doc__, "Adds two numbers")
        self.assertTrue(callable(tool_function))
        self.assertIn("a", tool_function.__signature__.parameters)
        self.assertIn("b", tool_function.__signature__.parameters)

    async def test_v2_tool_uses_named_literal_arguments_as_defaults(self):
        program = TreeProgramV2(
            body=[
                TreeToolCall(
                    tool="subtract",
                    arguments={
                        "minuend": TreeLiteral(value=10),
                        "subtrahend": TreeLiteral(value=3),
                    },
                )
            ],
            name="subtract_values",
            description="Subtract two values.",
        )
        provider = AsyncMock(spec=ToolProvider)
        provider.get_tool_definition.return_value = {
            "name": "subtract",
            "properties": {
                "minuend": {"type": "integer"},
                "subtrahend": {"type": "integer"},
            },
        }
        provider.call_tool.side_effect = lambda _, arguments: ToolOutput(
            content=arguments["minuend"] - arguments["subtrahend"]
        )

        tool_function = await AST.tool(program, provider)

        self.assertEqual(
            list(signature(tool_function).parameters), ["minuend", "subtrahend"]
        )
        self.assertEqual(await tool_function(), 7)
        self.assertEqual(await tool_function(subtrahend=4, minuend=20), 16)
        self.assertEqual(program.body[0].arguments["minuend"].value, 10)

    async def test_v2_root_user_call_uses_definition_parameter_names(self):
        program = TreeProgramV2(
            definitions=[
                TreeFunctionDefinition(
                    name="identity",
                    params=["payload"],
                    body=TreeToolCall(
                        tool="echo",
                        arguments={"value": TreeVariable(name="payload")},
                    ),
                )
            ],
            body=[
                TreeCallV2(
                    function="identity",
                    arguments=[TreeLiteral(value="default")],
                )
            ],
            name="echo_value",
            description="Echo a value.",
        )
        provider = AsyncMock(spec=ToolProvider)
        provider.get_tool_definition.return_value = {
            "name": "echo",
            "properties": {"value": {"type": "string"}},
        }
        provider.call_tool.side_effect = lambda _, arguments: ToolOutput(
            content=arguments["value"]
        )

        tool_function = await AST.tool(program, provider)

        self.assertEqual(list(signature(tool_function).parameters), ["payload"])
        self.assertEqual(await tool_function(), "default")
        self.assertEqual(await tool_function(payload="override"), "override")

    async def test_v2_mutable_literal_default_is_isolated_per_invocation(self):
        tags_literal = TreeLiteral(value=["a", "b"])
        program = TreeProgramV2(
            body=[
                TreeToolCall(
                    tool="tag",
                    arguments={"tags": tags_literal},
                )
            ],
            name="tag_values",
            description="Tag values.",
        )

        class MutatingProvider(ToolProvider):
            async def list_tools(self):
                return []

            async def get_tool_definition(self, name):
                return {"name": name, "properties": {"tags": {"type": "array"}}}

            async def call_tool(self, name, arguments):
                arguments["tags"].append("called")
                return ToolOutput(content=arguments["tags"])

        tool_function = await AST.tool(program, MutatingProvider())

        self.assertEqual(await tool_function(), ["a", "b", "called"])
        self.assertEqual(await tool_function(), ["a", "b", "called"])
        self.assertEqual(tags_literal.value, ["a", "b"])

    async def test_v1_compiled_parameter_sources_preserve_provider_schema(self):
        provider = AsyncMock(spec=ToolProvider)
        provider.get_tool_definition.return_value = {
            "name": "add",
            "properties": {
                "a": {"type": "integer", "description": "First value."},
                "b": {"type": "integer", "description": "Second value."},
            },
        }

        tool_function = await AST.tool(self.ast, provider)
        sources = compiled_parameter_sources(tool_function)

        self.assertEqual(list(sources), list(signature(tool_function).parameters))
        self.assertEqual(
            sources["a"],
            {
                "argument_name": "a",
                "tool_name": "add",
                "function_name": None,
                "property_schema": {
                    "type": "integer",
                    "description": "First value.",
                },
            },
        )
        self.assertEqual(getattr(tool_function, "__treelang_parameters__"), sources)
        property_schema = sources["a"]["property_schema"]
        self.assertIsNotNone(property_schema)
        assert property_schema is not None
        property_schema["description"] = "changed"
        fresh_property_schema = compiled_parameter_sources(tool_function)["a"][
            "property_schema"
        ]
        self.assertIsNotNone(fresh_property_schema)
        assert fresh_property_schema is not None
        self.assertEqual(
            fresh_property_schema["description"],
            "First value.",
        )

    async def test_v1_values_after_sibling_nested_calls_restore_enclosing_tool(self):
        ast = TreeProgram(
            body=[
                TreeFunction(
                    name="merge_entities",
                    params=[
                        TreeFunction(
                            name="find_entity",
                            params=[TreeValue(name="name", value="Acme")],
                        ),
                        TreeFunction(
                            name="intern_entity",
                            params=[TreeValue(name="name", value="Acme Corporation")],
                        ),
                        TreeValue(name="merged_at", value=1_700_000_000),
                    ],
                )
            ],
            mode="single",
            name="merge_entities_workflow",
            description="Merge two entities.",
        )
        definitions = {
            "find_entity": {
                "name": "find_entity",
                "properties": {"name": {"type": "string"}},
            },
            "intern_entity": {
                "name": "intern_entity",
                "properties": {"name": {"type": "string"}},
            },
            "merge_entities": {
                "name": "merge_entities",
                "properties": {
                    "absorb": {"type": "integer"},
                    "keep": {"type": "integer"},
                    "merged_at": {"type": "integer", "description": "When."},
                },
            },
        }
        provider = AsyncMock(spec=ToolProvider)
        provider.get_tool_definition.side_effect = definitions.__getitem__

        tool_function = await AST.tool(ast, provider)
        sources = compiled_parameter_sources(tool_function)

        self.assertEqual(
            list(signature(tool_function).parameters),
            ["name", "name_2", "merged_at"],
        )
        self.assertEqual(sources["name"]["tool_name"], "find_entity")
        self.assertEqual(sources["name_2"]["tool_name"], "intern_entity")
        self.assertEqual(sources["merged_at"]["tool_name"], "merge_entities")
        self.assertEqual(
            sources["merged_at"]["property_schema"],
            {"type": "integer", "description": "When."},
        )

    async def test_v1_unknown_value_parameter_has_contextual_compilation_error(self):
        ast = TreeProgram(
            body=[
                TreeFunction(
                    name="add",
                    params=[TreeValue(name="unknown", value=1)],
                )
            ],
            mode="single",
            name="invalid_tool",
            description="Invalid tool.",
        )
        provider = AsyncMock(spec=ToolProvider)
        provider.get_tool_definition.return_value = {
            "name": "add",
            "properties": {"a": {"type": "integer"}},
        }

        with self.assertRaisesRegex(
            ASTCompilationError,
            "Value 'unknown' does not name a parameter of any enclosing tool",
        ):
            await AST.tool(ast, provider)

    async def test_v2_parameter_sources_match_compiler_filter_and_order(self):
        program = TreeProgramV2(
            definitions=[
                TreeFunctionDefinition(
                    name="helper",
                    params=["unused"],
                    body=TreeToolCall(
                        tool="intern_entity",
                        arguments={"name": TreeLiteral(value="inside_definition")},
                    ),
                )
            ],
            body=[
                TreeLiteral(value="never_a_parameter"),
                TreeToolCall(
                    tool="intern_entity",
                    arguments={"name": TreeLiteral(value="in_body")},
                ),
                TreeCallV2(
                    function="helper",
                    arguments=[TreeLiteral(value="at_call_site")],
                ),
            ],
            name="intern_entities",
            description="Intern entities.",
        )
        provider = AsyncMock(spec=ToolProvider)
        provider.get_tool_definition.return_value = {
            "name": "intern_entity",
            "properties": {"name": {"type": "string", "description": "Entity name."}},
        }

        tool_function = await AST.tool(program, provider)
        sources = compiled_parameter_sources(tool_function)

        self.assertEqual(
            list(sources),
            ["name", "unused", "name_2"],
        )
        self.assertEqual(list(sources), list(signature(tool_function).parameters))
        self.assertEqual(
            sources["name"],
            {
                "argument_name": "name",
                "tool_name": "intern_entity",
                "function_name": None,
                "property_schema": {
                    "type": "string",
                    "description": "Entity name.",
                },
            },
        )
        self.assertEqual(
            sources["unused"],
            {
                "argument_name": "unused",
                "tool_name": None,
                "function_name": "helper",
                "property_schema": None,
            },
        )
        self.assertEqual(sources["name_2"]["tool_name"], "intern_entity")
        self.assertEqual(sources["name_2"]["argument_name"], "name")

    def test_parameter_sources_reject_non_treelang_callable(self):
        with self.assertRaisesRegex(ValueError, "no Treelang compiled parameter"):
            compiled_parameter_sources(lambda: None)

    async def test_duplicate_parameters_are_stable_without_mutating_ast(self):
        ast = TreeProgram(
            body=[
                TreeFunction(
                    name="subtract",
                    params=[
                        TreeValue(name="value", value=None),
                        TreeValue(name="value", value=None),
                    ],
                )
            ],
            mode="single",
            name="subtract_tool",
            description="Subtracts two values",
        )
        provider = AsyncMock(spec=ToolProvider)
        provider.get_tool_definition.return_value = {
            "name": "subtract",
            "properties": {"value": {"type": "integer"}},
        }
        provider.call_tool.side_effect = lambda _, arguments: ToolOutput(
            content=arguments["value"]
        )

        first = await AST.tool(ast, provider)
        second = await AST.tool(ast, provider)

        self.assertEqual(list(first.__signature__.parameters), ["value", "value_2"])
        self.assertEqual(list(second.__signature__.parameters), ["value", "value_2"])
        self.assertEqual([node.name for node in ast.body[0].params], ["value", "value"])

    async def test_explicit_and_generated_suffixes_are_unique_per_compilation(self):
        names = ["value", "value", "value_3", "value", "value_2", "value"]
        expected = ["value", "value_2", "value_3", "value_4", "value_2_2", "value_5"]
        provider = FakeToolProvider(
            [
                {"name": key, "properties": {key: {"type": "integer"}}}
                for key in set(names)
            ]
        )
        v1 = TreeProgram(
            name="batch",
            description="Collect values.",
            mode="parallel",
            body=[
                TreeFunction(name=key, params=[TreeValue(name=key, value=i)])
                for i, key in enumerate(names)
            ],
        )
        v2 = TreeProgramV2(
            name="batch",
            description="Collect values.",
            body=[
                TreeToolCall(tool=key, arguments={key: TreeLiteral(value=i)})
                for i, key in enumerate(names)
            ],
        )

        for program in (v1, v2):
            with self.subTest(version=program.schema_version):
                for _ in range(2):
                    compiled = await AST.tool(program, provider)
                    params = signature(compiled).parameters
                    sources = compiled_parameter_sources(compiled)
                    self.assertEqual(list(params), expected)
                    self.assertEqual(
                        [p.default for p in params.values()], list(range(len(names)))
                    )
                    self.assertEqual(
                        [sources[k]["argument_name"] for k in expected], names
                    )

    async def test_tool_with_conditional_creation(self):
        provider = AsyncMock(spec=ToolProvider)

        ast = TreeProgram(
            body=[
                TreeConditional(
                    condition=TreeFunction(
                        name="isPositive",
                        params=[TreeValue(name="x", value=None)],
                    ),
                    true_branch=TreeFunction(
                        name="print",
                        params=[TreeValue(name="message", value="Positive")],
                    ),
                    false_branch=TreeFunction(
                        name="print",
                        params=[TreeValue(name="message", value="Negative")],
                    ),
                )
            ],
            mode="single",
            name="is_positive_tool",
            description="Checks if a number is positive",
        )

        provider.list_tools.return_value = [
            {
                "name": "isPositive",
                "description": "Checks if a number is positive",
                "properties": {"x": {"type": "integer"}},
            },
            {
                "name": "print",
                "description": "Prints a message",
                "properties": {"message": {"type": "string"}},
            },
        ]

        def mock_get_tool_definition(name):
            if name == "isPositive":
                return {
                    "name": "isPositive",
                    "description": "Checks if a number is positive",
                    "properties": {"x": {"type": "integer"}},
                }
            elif name == "print":
                return {
                    "name": "print",
                    "description": "Prints a message",
                    "properties": {"message": {"type": "string"}},
                }
            else:
                raise ValueError(f"Tool {name} not found")

        provider.get_tool_definition.side_effect = mock_get_tool_definition

        tool_function = await AST.tool(ast, provider)

        self.assertEqual(tool_function.__name__, "is_positive_tool")
        self.assertEqual(tool_function.__doc__, "Checks if a number is positive")
        self.assertTrue(callable(tool_function))
        self.assertIn("x", tool_function.__signature__.parameters)
        self.assertIn("message", tool_function.__signature__.parameters)

    async def test_tool_execution(self):
        async def mock_call_tool(name, arguments):
            if name == "add":
                return ToolOutput(content=arguments["a"] + arguments["b"])

        provider = AsyncMock(spec=ToolProvider)
        provider.list_tools.return_value = types.ListToolsResult(
            tools=[
                types.Tool(
                    name="add",
                    description="Adds two numbers",
                    inputSchema={
                        "properties": {
                            "a": {"type": "integer"},
                            "b": {"type": "integer"},
                        }
                    },
                )
            ]
        )

        provider.get_tool_definition.return_value = {
            "name": "add",
            "description": "Adds two numbers",
            "properties": {
                "a": {"type": "integer"},
                "b": {"type": "integer"},
            },
        }

        provider.call_tool = mock_call_tool

        tool_function = await AST.tool(self.ast, provider)
        result = await tool_function(a=5, b=10)
        self.assertEqual(result, 15)

    async def test_concurrent_tool_calls_have_isolated_bindings(self):
        values = self.ast.body[0].params

        class OverlappingProvider(ToolProvider):
            async def list_tools(self):
                return []

            async def get_tool_definition(self, name):
                await asyncio.sleep(0)
                return {"name": name, "properties": {"a": {}, "b": {}}}

            async def call_tool(self, name, arguments):
                await asyncio.sleep(0)
                return ToolOutput(content=(arguments["a"], arguments["b"]))

        tool_function = await AST.tool(self.ast, OverlappingProvider())
        results = await asyncio.gather(tool_function(a=1, b=2), tool_function(a=3, b=4))

        self.assertEqual(results, [(1, 2), (3, 4)])
        self.assertEqual([node.value for node in values], [None, None])

    async def test_tool_with_conditional_execution(self):
        async def mock_call_tool(name, arguments):
            if name == "isPositive":
                return ToolOutput(content=arguments["x"] > 0)
            elif name == "print":
                return ToolOutput(content=f"Message: {arguments['message']}")
            raise ValueError(f"Unknown tool: {name}")

        provider = AsyncMock(spec=ToolProvider)
        provider.list_tools.return_value = [
            {
                "name": "isPositive",
                "description": "Checks if a number is positive",
                "properties": {"x": {"type": "integer"}},
            },
            {
                "name": "print",
                "description": "Prints a message",
                "properties": {"message": {"type": "string"}},
            },
        ]

        provider.get_tool_definition.side_effect = lambda name: {
            "name": name,
            "description": f"{name} description",
            "properties": (
                {"x": {"type": "integer"}}
                if name == "isPositive"
                else {"message": {"type": "string"}}
            ),
        }

        provider.call_tool = mock_call_tool

        ast = TreeProgram(
            body=[
                TreeConditional(
                    condition=TreeFunction(
                        name="isPositive",
                        params=[TreeValue(name="x", value=None)],
                    ),
                    true_branch=TreeFunction(
                        name="print",
                        params=[TreeValue(name="message", value="True")],
                    ),
                    false_branch=TreeFunction(
                        name="print",
                        params=[TreeValue(name="message", value="False")],
                    ),
                )
            ],
            mode="single",
            name="is_positive_tool",
            description="Checks if a number is positive",
        )

        tool_function = await AST.tool(ast, provider)
        params = tool_function.__signature__.parameters.keys()
        args = zip(params, [-5, "Pos", "Neg"])
        result = await tool_function(**dict(args))
        self.assertEqual(result, "Message: Neg")
        args = zip(params, [5, "Positive", "Negative"])
        result = await tool_function(**dict(args))
        self.assertEqual(result, "Message: Positive")

    async def test_tool_missing_parameters(self):
        provider = AsyncMock(spec=ToolProvider)
        provider.list_tools.return_value = [
            {
                "name": "add",
                "description": "Adds two numbers",
                "properties": {
                    "a": {"type": "integer"},
                    "b": {"type": "integer"},
                },
            }
        ]

        provider.get_tool_definition.return_value = {
            "name": "add",
            "description": "Adds two numbers",
            "properties": {
                "a": {"type": "integer"},
                "b": {"type": "integer"},
            },
        }

        tool_function = await AST.tool(self.ast, provider)

        with self.assertRaises(TypeError):
            await tool_function(a=5)

    async def test_tool_invalid_ast(self):
        invalid_ast = TreeValue(name="invalid", value=42)
        provider = AsyncMock(spec=ToolProvider)

        with self.assertRaises(ValueError):
            await AST.tool(invalid_ast, provider)

    async def test_tool_requires_program_metadata(self):
        provider = AsyncMock(spec=ToolProvider)
        missing_name = self.ast.model_copy(update={"name": None})
        missing_description = self.ast.model_copy(update={"description": None})

        with self.assertRaisesRegex(ValueError, "must have a name"):
            await AST.tool(missing_name, provider)
        with self.assertRaisesRegex(ValueError, "must have a description"):
            await AST.tool(missing_description, provider)

    async def test_tool_rejects_higher_order_programs(self):
        item = TreeValue(name="x", value=None)
        fn = TreeLambda(params=["x"], body=TreeFunction(name="identity", params=[item]))
        combine = TreeLambda(
            params=["acc", "x"],
            body=TreeFunction(
                name="add", params=[TreeValue(name="acc", value=None), item]
            ),
        )
        items = TreeValue(name="items", value=[1, 2])
        for node in (
            fn,
            TreeMap(function=fn, iterable=items),
            TreeFilter(function=fn, iterable=items),
            TreeReduce(function=combine, iterable=items),
        ):
            with self.subTest(node=node.type):
                ast = TreeProgram(
                    body=[node], mode="single", name="higher_order", description="Test"
                )
                with self.assertRaises(ASTCompilationError) as error:
                    await AST.tool(ast, AsyncMock(spec=ToolProvider))
                message = str(error.exception)
                self.assertIn(f"'{node.type}' at /body/0", message)
                self.assertIn("program, function, conditional, value", message)
                self.assertIn("docs/index.md#v1-tool-compilation", message)

    async def test_tool_locates_nested_filter_before_provider_lookup(self):
        provider = AsyncMock(spec=ToolProvider)
        predicate = TreeLambda(
            params=["x"],
            body=TreeFunction(
                name="positive", params=[TreeValue(name="x", value=None)]
            ),
        )
        filtered = TreeFilter(
            function=predicate, iterable=TreeValue(name="items", value=[1, 2])
        )
        ast = TreeProgram(
            name="nested",
            description="Test",
            mode="single",
            body=[
                TreeConditional(
                    condition=TreeFunction(name="enabled", params=[]),
                    true_branch=TreeFunction(name="collect", params=[filtered]),
                )
            ],
        )
        with self.assertRaisesRegex(
            ASTCompilationError, "'filter' at /body/0/true_branch/params/0"
        ):
            await AST.tool(ast, provider)
        provider.get_tool_definition.assert_not_awaited()

    async def test_tool_wraps_invalid_python_signature(self):
        ast = TreeProgram(
            body=[
                TreeFunction(
                    name="identity",
                    params=[TreeValue(name="not valid", value=None)],
                )
            ],
            mode="single",
            name="invalid_signature",
            description="Contains an invalid Python parameter name",
        )
        provider = AsyncMock(spec=ToolProvider)
        provider.get_tool_definition.return_value = {
            "name": "identity",
            "properties": {"not valid": {"type": "string"}},
        }

        with self.assertRaisesRegex(ASTCompilationError, "Invalid function signature"):
            await AST.tool(ast, provider)

    async def test_tool_runtime_error(self):
        async def mock_call_tool(name, arguments):
            if name == "add":
                raise RuntimeError("Tool execution failed")
            return ToolOutput(content=arguments["a"] + arguments["b"])

        provider = AsyncMock(spec=ToolProvider)
        provider.list_tools.return_value = [
            {
                "name": "add",
                "description": "Adds two numbers",
                "properties": {
                    "a": {"type": "integer"},
                    "b": {"type": "integer"},
                },
            }
        ]

        provider.get_tool_definition.return_value = {
            "name": "add",
            "description": "Adds two numbers",
            "properties": {
                "a": {"type": "integer"},
                "b": {"type": "integer"},
            },
        }

        provider.call_tool = mock_call_tool

        tool_function = await AST.tool(self.ast, provider)

        with self.assertRaises(RuntimeError):
            await tool_function(a=5, b=10)


class TestToolLiteralDefaults(unittest.IsolatedAsyncioTestCase):
    def _provider(self, tool_name: str, properties: dict[str, dict[str, str]]):
        provider = AsyncMock(spec=ToolProvider)
        provider.get_tool_definition.return_value = {
            "name": tool_name,
            "properties": properties,
        }
        provider.call_tool.side_effect = lambda _, arguments: ToolOutput(
            content=arguments
        )
        return provider

    async def test_signature_required_and_default_parameters(self):
        ast = TreeProgram(
            body=[
                TreeFunction(
                    name="configure",
                    params=[
                        TreeValue(name="temperature", value=None),
                        TreeValue(name="scale", value=0.5),
                    ],
                )
            ],
            mode="single",
            name="configure_tool",
            description="Configures a model",
        )
        tool_function = await AST.tool(
            ast,
            self._provider(
                "configure",
                {
                    "temperature": {"type": "number"},
                    "scale": {"type": "number"},
                },
            ),
        )
        tool_signature = signature(tool_function)
        temperature = tool_signature.parameters["temperature"]
        scale = tool_signature.parameters["scale"]

        self.assertEqual(temperature.default, Parameter.empty)
        self.assertEqual(scale.default, 0.5)
        self.assertEqual(temperature.kind, Parameter.KEYWORD_ONLY)
        self.assertEqual(scale.kind, Parameter.KEYWORD_ONLY)

    async def test_falsey_literal_defaults_are_optional(self):
        ast = TreeProgram(
            body=[
                TreeFunction(
                    name="flags",
                    params=[
                        TreeValue(name="count", value=0),
                        TreeValue(name="enabled", value=False),
                        TreeValue(name="label", value=""),
                    ],
                )
            ],
            mode="single",
            name="flags_tool",
            description="Reports flag values",
        )
        tool_function = await AST.tool(
            ast,
            self._provider(
                "flags",
                {
                    "count": {"type": "integer"},
                    "enabled": {"type": "boolean"},
                    "label": {"type": "string"},
                },
            ),
        )
        parameters = signature(tool_function).parameters
        self.assertEqual(parameters["count"].default, 0)
        self.assertEqual(parameters["enabled"].default, False)
        self.assertEqual(parameters["label"].default, "")

        result = await tool_function()
        self.assertEqual(result, {"count": 0, "enabled": False, "label": ""})

    async def test_explicit_argument_overrides_literal_default(self):
        ast = TreeProgram(
            body=[
                TreeFunction(
                    name="configure",
                    params=[TreeValue(name="scale", value=0.5)],
                )
            ],
            mode="single",
            name="configure_tool",
            description="Configures a model",
        )
        tool_function = await AST.tool(
            ast,
            self._provider("configure", {"scale": {"type": "number"}}),
        )

        result = await tool_function(scale=2.0)
        self.assertEqual(result, {"scale": 2.0})

    async def test_json_type_annotations_are_preserved(self):
        ast = TreeProgram(
            body=[
                TreeFunction(
                    name="typed",
                    params=[
                        TreeValue(name="count", value=1),
                        TreeValue(name="label", value="x"),
                        TreeValue(name="enabled", value=True),
                        TreeValue(name="ratio", value=0.5),
                        TreeValue(name="tags", value=["a"]),
                        TreeValue(name="options", value={"mode": "safe"}),
                    ],
                )
            ],
            mode="single",
            name="typed_tool",
            description="Typed defaults",
        )
        tool_function = await AST.tool(
            ast,
            self._provider(
                "typed",
                {
                    "count": {"type": "integer"},
                    "label": {"type": "string"},
                    "enabled": {"type": "boolean"},
                    "ratio": {"type": "number"},
                    "tags": {"type": "array"},
                    "options": {"type": "object"},
                },
            ),
        )
        parameters = signature(tool_function).parameters
        self.assertIs(parameters["count"].annotation, int)
        self.assertIs(parameters["label"].annotation, str)
        self.assertIs(parameters["enabled"].annotation, bool)
        self.assertIs(parameters["ratio"].annotation, float)
        self.assertIs(parameters["tags"].annotation, list)
        self.assertIs(parameters["options"].annotation, dict)

    async def test_duplicate_names_keep_deterministic_defaults(self):
        ast = TreeProgram(
            body=[
                TreeFunction(
                    name="duplicate",
                    params=[
                        TreeValue(name="value", value=None),
                        TreeValue(name="value", value=2),
                    ],
                )
            ],
            mode="single",
            name="duplicate_tool",
            description="Duplicate names",
        )
        tool_function = await AST.tool(
            ast,
            self._provider("duplicate", {"value": {"type": "integer"}}),
        )
        parameters = signature(tool_function).parameters
        self.assertEqual(list(parameters), ["value", "value_2"])
        self.assertEqual(parameters["value"].default, Parameter.empty)
        self.assertEqual(parameters["value_2"].default, 2)

        bound = signature(tool_function).bind(value=1)
        bound.apply_defaults()
        self.assertEqual(bound.arguments["value"], 1)
        self.assertEqual(bound.arguments["value_2"], 2)

        bound = signature(tool_function).bind(value=1, value_2=9)
        self.assertEqual(bound.arguments["value_2"], 9)

        with self.assertRaises(TypeError):
            signature(tool_function).bind()

    async def test_missing_required_parameter_preserves_binding_error(self):
        ast = TreeProgram(
            body=[
                TreeFunction(
                    name="configure",
                    params=[
                        TreeValue(name="temperature", value=None),
                        TreeValue(name="scale", value=0.5),
                    ],
                )
            ],
            mode="single",
            name="configure_tool",
            description="Configures a model",
        )
        tool_function = await AST.tool(
            ast,
            self._provider(
                "configure",
                {
                    "temperature": {"type": "number"},
                    "scale": {"type": "number"},
                },
            ),
        )

        with self.assertRaisesRegex(
            TypeError, "Argument binding failed for configure_tool\\(\\):"
        ):
            await tool_function(scale=0.5)

    async def test_mutable_default_is_isolated_across_sequential_invocations(self):
        default_tags = ["a", "b"]
        nested_default = {"options": {"tags": ["a", "b"]}}
        ast = TreeProgram(
            body=[
                TreeFunction(
                    name="tag",
                    params=[
                        TreeValue(name="tags", value=default_tags),
                        TreeValue(name="payload", value=nested_default),
                    ],
                )
            ],
            mode="single",
            name="tag_tool",
            description="Tags values",
        )
        source_tags = ast.body[0].params[0]
        source_payload = ast.body[0].params[1]
        tool_function = await AST.tool(
            ast,
            self._provider(
                "tag",
                {
                    "tags": {"type": "array"},
                    "payload": {"type": "object"},
                },
            ),
        )

        first = await tool_function()
        first["tags"].append("c")
        first["payload"]["options"]["tags"].append("c")

        second = await tool_function()
        self.assertEqual(second["tags"], ["a", "b"])
        self.assertEqual(second["payload"], {"options": {"tags": ["a", "b"]}})
        self.assertEqual(source_tags.value, ["a", "b"])
        self.assertEqual(source_payload.value, {"options": {"tags": ["a", "b"]}})

    async def test_compilation_does_not_mutate_source_ast(self):
        default_tags = ["a", "b"]
        ast = TreeProgram(
            body=[
                TreeFunction(
                    name="tag",
                    params=[TreeValue(name="tags", value=default_tags)],
                )
            ],
            mode="single",
            name="tag_tool",
            description="Tags values",
        )
        source_tags = ast.body[0].params[0]

        await AST.tool(
            ast,
            self._provider("tag", {"tags": {"type": "array"}}),
        )

        self.assertEqual(source_tags.value, ["a", "b"])

    async def test_concurrent_invocations_do_not_share_mutable_defaults(self):
        default_tags = ["a", "b"]
        ast = TreeProgram(
            body=[
                TreeFunction(
                    name="tag",
                    params=[TreeValue(name="tags", value=default_tags)],
                )
            ],
            mode="single",
            name="tag_tool",
            description="Tags values",
        )
        source_tags = ast.body[0].params[0]
        first_ready = asyncio.Event()
        second_ready = asyncio.Event()
        observed: list[list[str]] = []

        class MutableDefaultProvider(ToolProvider):
            async def list_tools(self):
                return []

            async def get_tool_definition(self, name):
                return {"name": name, "properties": {"tags": {"type": "array"}}}

            async def call_tool(self, name, arguments):
                tags = arguments["tags"]
                observed.append(tags)
                if len(observed) == 1:
                    first_ready.set()
                    await second_ready.wait()
                    tags.append("first")
                    return ToolOutput(content=tags)
                second_ready.set()
                await first_ready.wait()
                tags.append("second")
                return ToolOutput(content=tags)

        tool_function = await AST.tool(ast, MutableDefaultProvider())
        first, second = await asyncio.gather(tool_function(), tool_function())

        self.assertEqual(first, ["a", "b", "first"])
        self.assertEqual(second, ["a", "b", "second"])
        self.assertEqual(source_tags.value, ["a", "b"])
        self.assertNotEqual(observed[0], observed[1])
