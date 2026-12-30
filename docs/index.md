# Treelang

Treelang turns natural-language requests into validated abstract syntax tree
programs that execute against your tools. It keeps model generation separate
from deterministic program execution and supports OpenAI and Anthropic model
transports.

## Install

```sh
pip install treelang
```

Install the optional Anthropic adapter with:

```sh
pip install "treelang[anthropic]"
```

Python 3.12 or newer is required.

## Start here

- Use the [supported API reference](api.md) to see the stable root exports.
- Use the [command-line interface](cli.md) to validate, inspect, execute, replay,
  and generate programs.
- Test integrations with [deterministic fakes and provider contracts](testing.md).
- Configure editors with the [canonical JSON Schema artifacts](json-schema.md).
- Follow the [end-to-end cookbook learning path](cookbooks.md).
- Build integrations with the [extension and provider guide](extensions.md).
- Simplify programs with [conservative tree transformations](tree-transformations.md).
- Learn the [execution and replay semantics](execution-resilience.md).
- Compare model integrations in the [provider compatibility matrix](provider-matrix.md).
- Follow the [1.0 migration guide](migration-1.0.md) when upgrading.
- Read the [architecture decisions](adr/0001-schema-versioning.md) for the
  rationale behind schema and runtime contracts.

## V1 tool compilation

`await AST.tool(program, provider)` compiles a named, described schema v1
program into a callable. It supports `program`, `function`, `conditional`, and
`value` nodes. Use `AST.eval()` to execute programs containing `map`, `filter`,
`reduce`, or `lambda` directly.

The compiler raises `ASTCompilationError` before querying the provider when
it encounters an unsupported operation. For example, `'filter' at
/body/0/true_branch/params/0` identifies a filter in the first argument of
the true branch of the program's first statement. Paths use zero-based
indexes and follow the fields in the serialized program.

## Versioned documentation

Each tagged release publishes an immutable documentation version. The `latest`
alias points to the most recently published release; use the version selector in
the header when working with an older package version.

For source development, install the locked environment and preview the site:

```sh
uv sync --frozen --all-groups
uv run mkdocs serve
```
