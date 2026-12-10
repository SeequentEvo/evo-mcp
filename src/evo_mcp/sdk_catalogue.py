# SPDX-FileCopyrightText: 2026 Bentley Systems, Incorporated
#
# SPDX-License-Identifier: Apache-2.0

"""Deterministic catalogue generation from SDK-owned opt-in metadata."""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import re
from dataclasses import dataclass
from enum import Enum
from functools import partial
from importlib import import_module, metadata
from importlib.util import resolve_name
from pathlib import Path
from types import UnionType
from typing import Annotated, Any, Literal, NoReturn, TypeVar, Union, get_args, get_origin, get_type_hints
from uuid import UUID

from fastmcp import FastMCP
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, TypeAdapter, create_model
from pydantic.errors import PydanticUserError
from pydantic.json_schema import GenerateJsonSchema
from pydantic_core import core_schema, to_jsonable_python

from evo_mcp.sdk_clients import SUPPORTED_CLIENTS, WORKSPACE_CLIENTS, tool_group

SDK_PACKAGES = tuple((Path(__file__).with_name("sdk_sync") / "packages.txt").read_text().splitlines())
CATALOGUE_PATH = Path(__file__).with_name("sdk_sync") / "catalogue.json"
EXCLUSIONS_PATH = Path(__file__).with_name("sdk_sync") / "operation_exclusions.json"
DECORATOR, DECORATOR_MODULE, DECORATOR_SOURCE = "mcp_tool", "evo.common.mcp", "evo/common/mcp.py"
# AST fields that hold names, matching the SDK's own audit. kwd_attrs covers match-pattern attribute bindings.
IDENTIFIER_FIELDS = frozenset({"id", "attr", "name", "asname", "arg", "rest"})
IDENTIFIER_LIST_FIELDS = frozenset({"names", "kwd_attrs"})
Effect = Literal["read", "additive", "destructive"]
MAX_TOOL_NAME = 64


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class OperationKey(Record):
    sdk_package: str
    client: str
    operation: str

    @property
    def key(self) -> tuple[str, str, str]:
        return self.sdk_package, self.client, self.operation


class ExcludedOperation(OperationKey):
    reason: str = Field(min_length=1)


class CatalogueTool(OperationKey):
    module: str
    name: str
    description: str
    effect: Effect
    group: Literal["general", "admin", "data", "compute"]
    parameters: dict[str, Any]
    output_schema: dict[str, Any]
    parameter_kinds: dict[str, str]


class Catalogue(Record):
    schema_version: Literal[1] = 1
    sdk_versions: dict[str, str]
    tools: list[CatalogueTool]


@dataclass
class Operation:
    sdk_package: str
    module: str
    client: str
    name: str
    function: Any
    effect: str
    description: str | None

    @property
    def key(self) -> tuple[str, str, str]:
        return self.sdk_package, self.client, self.name


@dataclass
class CompiledOperation:
    entry: CatalogueTool
    inputs: TypeAdapter
    output: TypeAdapter
    inject_workspace: bool


def canonical_package(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def installed_versions() -> dict[str, str]:
    return {package: metadata.version(package) for package in SDK_PACKAGES}


def _decorated_methods(source: str, location: str) -> list[str]:
    """Return ``Class.method`` opt-ins, rejecting statically detectable non-canonical spellings.

    Discovery reads wheel sources instead of importing them, so it can only see the canonical
    import and direct ``@mcp_tool(...)`` uses. Any other statically detectable reference to
    ``mcp_tool`` or ``evo.common.mcp`` fails instead of silently dropping an opt-in from the
    catalogue. Imports or decorators built at runtime, for example with ``importlib`` or
    ``getattr()`` and a constructed name, are unsupported and may not be detected.
    """
    tree = ast.parse(source, filename=location)

    def reject(node: ast.AST, problem: str) -> NoReturn:
        raise ValueError(
            f"{location}:{getattr(node, 'lineno', '?')}: {problem}. Use only "
            f"'from {DECORATOR_MODULE} import {DECORATOR}' and '@{DECORATOR}(...)' directly on an "
            "async method of a module-level class."
        )

    allowed, imported, methods = set(), False, []
    for statement in tree.body:
        if isinstance(statement, ast.ImportFrom) and statement.level == 0 and statement.module == DECORATOR_MODULE:
            for alias in statement.names:
                if alias.name == DECORATOR and alias.asname is None:
                    allowed.add(id(alias))
                    imported = True
        if not isinstance(statement, ast.ClassDef):
            continue
        for method in statement.body:
            if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            uses = [
                decorator
                for decorator in method.decorator_list
                if isinstance(decorator, ast.Call)
                and isinstance(decorator.func, ast.Name)
                and decorator.func.id == DECORATOR
            ]
            if not uses:
                continue
            qualified = f"{statement.name}.{method.name}"
            if not isinstance(method, ast.AsyncFunctionDef):
                reject(uses[0], f"{DECORATOR} decorates synchronous method {qualified}")
            if len(uses) > 1:
                reject(uses[1], f"{DECORATOR} decorates {qualified} more than once")
            allowed.add(id(uses[0].func))
            methods.append((uses[0], qualified))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name.split(".")[:3] == DECORATOR_MODULE.split(".") for alias in node.names):
                reject(node, f"Module import of {DECORATOR_MODULE}")
        elif isinstance(node, ast.ImportFrom):
            module, names = node.module or "", {alias.name for alias in node.names}
            if node.level == 0 and module == DECORATOR_MODULE and "*" in names:
                reject(node, f"Star import from {DECORATOR_MODULE}")
            if node.level == 0 and module == "evo.common" and "mcp" in names:
                reject(node, f"Module import of {DECORATOR_MODULE}")
            if node.level and (module == "mcp" or module.endswith(".mcp") or "mcp" in names):
                reject(node, f"Relative import of {DECORATOR_MODULE}")
        # A keyword label such as dict(mcp_tool=True) cannot bind or read the decorator. Its value is still walked.
        if isinstance(node, ast.keyword) or id(node) in allowed:
            continue
        if any(
            (field in IDENTIFIER_FIELDS and value == DECORATOR)
            or (field in IDENTIFIER_LIST_FIELDS and DECORATOR in value)
            for field, value in ast.iter_fields(node)
        ):
            reject(node, f"Unsupported use of {DECORATOR}")
    if methods and not imported:
        reject(methods[0][0], f"{DECORATOR} is used without the canonical import")
    return [qualified for _, qualified in methods]


def wheel_declarations(distribution) -> tuple[set[tuple[Path, str]], dict[str, Path]]:
    """Inventory decorator declarations independently of public module exports."""
    declarations, sources = set(), {}
    for file in distribution.files or ():
        relative = Path(file)
        if relative.suffix != ".py" or relative.parts[0] != "evo" or ".." in relative.parts:
            continue
        path = Path(distribution.locate_file(file)).resolve()
        parts = relative.with_suffix("").parts
        module = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
        if module in sources:
            raise ValueError(f"Duplicate installed SDK module: {distribution.name}/{module}")
        sources[module] = path
        if not path.is_file():
            raise ValueError(
                f"Recorded SDK source is missing: {distribution.name}/{relative}. Build and install a wheel."
            )
        source = path.read_text(encoding="utf-8")
        if "mcp" not in source or (
            relative.as_posix() == DECORATOR_SOURCE and canonical_package(distribution.name) == "evo-sdk-common"
        ):
            continue
        for qualified in _decorated_methods(source, f"{distribution.name}/{relative.as_posix()}"):
            if (path, qualified) in declarations:
                raise ValueError(f"Duplicate SDK decorator declaration: {module}/{qualified}")
            declarations.add((path, qualified))
    if not sources:
        raise ValueError(
            f"No recorded SDK Python sources for {distribution.name}. "
            "Build and install a wheel instead of an editable installation."
        )
    return declarations, sources


def _literal_exports(module: str, tree: ast.Module) -> list[str]:
    assignments = [
        node
        for node in tree.body
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        and any(
            isinstance(target, ast.Name) and target.id == "__all__"
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        )
    ]
    references = [node for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id == "__all__"]
    if not assignments and not references:
        return []
    if len(assignments) != 1 or len(references) != 1:
        raise ValueError(f"Unsupported public exports in {module}: use one literal __all__ list or tuple.")
    try:
        exports = ast.literal_eval(assignments[0].value)
    except (ValueError, TypeError) as error:
        raise ValueError(f"Unsupported public exports in {module}: __all__ must be a literal list or tuple.") from error
    if not isinstance(exports, (list, tuple)) or not all(isinstance(name, str) for name in exports):
        raise ValueError(f"Unsupported public exports in {module}: __all__ must contain names.")
    if len(set(exports)) != len(exports):
        raise ValueError(f"Ambiguous duplicate public exports in {module}.")
    return list(exports)


def _public_clients(
    sources: dict[str, tuple[str, Path]], classes: set[tuple[str, str]]
) -> dict[tuple[str, str], tuple[str, str]]:
    """Follow only static package re-exports, without importing optional modules."""
    trees, bindings = {}, {}

    def read_bindings(module):
        if module in bindings:
            return bindings[module]
        path = sources[module][1]
        tree = trees[module] = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        names = {}

        def bind(name, target):
            names[name] = None if name in names else target

        for node in tree.body:
            if isinstance(node, ast.ImportFrom):
                package = module if path.name == "__init__.py" else module.rpartition(".")[0]
                target_module = (
                    resolve_name("." * node.level + (node.module or ""), package) if node.level else node.module
                )
                for alias in node.names:
                    bind(alias.asname or alias.name, (target_module, alias.name))
            elif isinstance(node, ast.ClassDef):
                bind(node.name, (module, node.name))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                bind(node.name, None)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    bind(alias.asname or alias.name.split(".")[0], None)
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    for name in ast.walk(target):
                        if isinstance(name, ast.Name):
                            bind(name.id, None)
        bindings[module] = names
        return names

    def resolve(symbol, trail=()):
        if symbol in trail or symbol[0] not in sources:
            return None
        target = read_bindings(symbol[0]).get(symbol[1])
        if target == symbol and symbol in classes:
            return symbol, (*trail, symbol)
        if target is None or target == symbol:
            return None
        return resolve(target, (*trail, symbol))

    candidates = {definition: {} for definition in classes}
    for module, (_, path) in sorted(sources.items()):
        if path.name != "__init__.py" or not module.startswith("evo."):
            continue
        resolved = {
            name: resolution for name in read_bindings(module) if (resolution := resolve((module, name))) is not None
        }
        if not resolved:
            continue
        for name in _literal_exports(module, trees[module]):
            if name not in resolved:
                continue
            definition, trail = resolved[name]
            owner = sources[definition[0]][0]
            if any(sources[symbol[0]][0] != owner for symbol in trail):
                raise ValueError(f"Cross-distribution SDK re-export: {module}/{name} belongs to {owner}.")
            candidates[definition][(module, name)] = trail

    result = {}
    for definition, exports in sorted(candidates.items()):
        outermost = {symbol for symbol in exports if not any(symbol in trail[1:] for trail in exports.values())}
        if not outermost:
            raise ValueError(
                f"Missing or unsupported public export for {definition}. "
                "Use explicit imports and a literal __all__ in the public package __init__.py."
            )
        if len(outermost) != 1:
            raise ValueError(f"Ambiguous public exports for {definition}: {sorted(outermost)}")
        result[definition] = outermost.pop()
    return result


def _operation(package: str, module: str, client: str, name: str, value: Any) -> Operation | None:
    accessor = import_module("evo.common.mcp").get_mcp_tool_metadata
    function = value.__func__ if isinstance(value, (staticmethod, classmethod)) else value
    info = accessor(function)
    if info is None:
        return None
    return Operation(package, module, client, name, value, info.effect, info.description)


def discover_operations() -> list[Operation]:
    """Inspect exported classes without instantiating clients or calling services."""
    declarations, sources = set(), {}
    for package in SDK_PACKAGES:
        distribution = metadata.distribution(package)
        owned_declarations, owned_sources = wheel_declarations(distribution)
        declarations.update(owned_declarations)
        for module, path in owned_sources.items():
            if module in sources:
                raise ValueError(f"Ambiguous SDK module ownership: {module}")
            sources[module] = (package, path)
    if not declarations:
        return []
    modules_by_path = {path: module for module, (_, path) in sources.items()}
    classes = set()
    for path, qualified in declarations:
        if qualified.count(".") != 1:
            raise ValueError(f"Unsupported SDK declaration: {path.name}:{qualified}. Decorate a class's own method.")
        classes.add((modules_by_path[path], qualified.split(".")[0]))
    public_clients = _public_clients(sources, classes)
    operations, discovered, loaded_modules = {}, set(), {}
    for definition, (public_module, client) in public_clients.items():
        package, class_path = sources[definition[0]]
        if public_module not in loaded_modules:
            loaded_modules[public_module] = import_module(public_module)
        module = loaded_modules[public_module]
        if Path(module.__file__).resolve() != sources[public_module][1] or client not in module.__all__:
            raise ValueError(f"SDK public export does not match its installed wheel: {public_module}/{client}")
        client_type = getattr(module, client, None)
        if (
            not inspect.isclass(client_type)
            or Path(inspect.getfile(client_type)).resolve() != class_path
            or client_type.__module__ != definition[0]
            or client_type.__qualname__ != definition[1]
        ):
            raise ValueError(f"SDK class ownership does not match its declaration: {public_module}/{client}")
        for name, value in sorted(vars(client_type).items()):
            operation = _operation(package, public_module, client, name, value)
            if operation is None:
                continue
            function = value.__func__ if isinstance(value, (staticmethod, classmethod)) else value
            source_path = Path(inspect.getfile(function)).resolve()
            declaration = (source_path, function.__qualname__)
            if (
                source_path != class_path
                or declaration not in declarations
                or function.__qualname__ != f"{definition[1]}.{name}"
            ):
                raise ValueError(f"SDK opt-in has no owned wheel decorator declaration: {operation.key}")
            discovered.add(declaration)
            if operation.key in operations:
                raise ValueError(f"Duplicate opted-in operation: {operation.key}")
            operations[operation.key] = operation
    for public_module, module in loaded_modules.items():
        package = sources[public_module][0]
        for client in module.__all__:
            if (public_module, client) in public_clients.values():
                continue
            client_type = getattr(module, client, None)
            if inspect.isclass(client_type):
                for name, value in vars(client_type).items():
                    if _operation(package, public_module, client, name, value) is not None:
                        raise ValueError(f"SDK opt-in has no owned wheel declaration: {public_module}/{client}/{name}")
    if declarations != discovered:
        missing = sorted(f"{path.name}:{name}" for path, name in declarations - discovered)
        raise ValueError(f"SDK declarations are missing their own public method metadata: {missing}")
    return [operations[key] for key in sorted(operations)]


def load_exclusions(path: Path = EXCLUSIONS_PATH) -> list[ExcludedOperation]:
    entries = TypeAdapter(list[ExcludedOperation]).validate_json(path.read_text())
    keys = set()
    for entry in entries:
        if entry.sdk_package not in SDK_PACKAGES:
            raise ValueError(f"Unknown exclusion package: {entry.sdk_package}")
        if not entry.reason.strip():
            raise ValueError(f"Missing exclusion reason: {entry.key}")
        if entry.key in keys:
            raise ValueError(f"Duplicate exclusion key: {entry.key}")
        keys.add(entry.key)
    return entries


def exclusion_coverage(exclusions: list[ExcludedOperation], operations: list[Operation]) -> list[ExcludedOperation]:
    """Return exclusions that match no opted-in operation in the installed SDKs."""
    opted_in = {operation.key for operation in operations}
    return [entry for entry in exclusions if entry.key not in opted_in]


def load_catalogue(path: Path = CATALOGUE_PATH) -> Catalogue:
    catalogue = Catalogue.model_validate_json(path.read_text())
    if set(catalogue.sdk_versions) - set(SDK_PACKAGES):
        raise ValueError("Catalogue contains unknown SDK distributions.")
    keys, names = set(), set()
    for entry in catalogue.tools:
        if entry.key in keys or entry.name in names:
            raise ValueError(f"Duplicate catalogue operation or tool name: {entry.key}")
        if entry.sdk_package not in catalogue.sdk_versions:
            raise ValueError(f"Catalogue has no SDK version for {entry.key}")
        keys.add(entry.key)
        names.add(entry.name)
    return catalogue


def _check_type(annotation: Any) -> None:
    if isinstance(annotation, TypeVar):
        raise ValueError(f"Unresolved generic type: {annotation}")
    for argument in get_args(annotation):
        _check_type(argument)


def _forbid_extra_fields(schema: Any) -> None:
    if isinstance(schema, dict):
        if "properties" in schema:
            schema["additionalProperties"] = False
        for value in schema.values():
            _forbid_extra_fields(value)
    elif isinstance(schema, list):
        for value in schema:
            _forbid_extra_fields(value)


class CatalogueJsonSchema(GenerateJsonSchema):
    """Name numeric enum values, for example ``1 = viewer``, which the JSON value alone does not explain."""

    _names_key = "x-evo-mcp-value-names"

    def enum_schema(self, schema: core_schema.EnumSchema) -> dict[str, Any]:
        result = super().enum_schema(schema)
        named = [
            f"{json.dumps(to_jsonable_python(member.value))} = {member.name}"
            for member in schema["members"]
            if not isinstance(member.value, str)
        ]
        if named:
            # Pydantic replaces the description with the enum docstring after this method returns.
            result[self._names_key] = f"Values: {', '.join(named)}."
        return result

    def generate(self, schema: core_schema.CoreSchema, mode: Any = "validation") -> dict[str, Any]:
        result = super().generate(schema, mode)
        pending = [result]
        while pending:
            node = pending.pop()
            if isinstance(node, dict):
                if values := node.pop(self._names_key, None):
                    node["description"] = f"{node['description']}\n\n{values}" if "description" in node else values
                pending.extend(node.values())
            elif isinstance(node, list):
                pending.extend(node)
        return result


def _exact_choice(choices: tuple[tuple[Any, Any], ...], value: Any) -> Any:
    for raw, choice in choices:
        if value is choice or (type(value) is type(raw) and value == raw):
            return choice
    raise ValueError(f"Input should be one of {json.dumps([raw for raw, _ in choices])}")


def _has_non_string_choices(schema: Any) -> bool:
    if isinstance(schema, dict):
        choices = [*schema.get("enum", ()), *([schema["const"]] if "const" in schema else [])]
        return any(not isinstance(choice, str) for choice in choices) or any(
            _has_non_string_choices(value) for value in schema.values()
        )
    return isinstance(schema, list) and any(_has_non_string_choices(value) for value in schema)


def _exact_choices(annotation: Any) -> Any:
    """Accept only the exact JSON value of each enum or literal choice.

    Strict Pydantic still converts ``true`` or ``7.0`` to the choice ``1`` or ``7``, and ``enum.Flag`` also
    accepts unnamed values such as ``-1``. This guard runs before that conversion and before the SDK call.
    """
    origin = get_origin(annotation)
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        choices = tuple((to_jsonable_python(member.value), member) for member in annotation.__members__.values())
    elif origin is Literal:
        choices = tuple((to_jsonable_python(choice), choice) for choice in get_args(annotation))
    elif origin is Annotated:
        inner, *metadata = get_args(annotation)
        return Annotated[(_exact_choices(inner), *metadata)]
    elif origin in (Union, UnionType):
        return Union[tuple(_exact_choices(argument) for argument in get_args(annotation))]
    elif origin is not None:
        return origin[tuple(_exact_choices(argument) for argument in get_args(annotation))]
    elif annotation is Ellipsis or not _has_non_string_choices(TypeAdapter(annotation).json_schema()):
        return annotation
    else:
        raise ValueError(f"Numeric or boolean choices inside {annotation} cannot be validated exactly.")
    return Annotated[annotation, BeforeValidator(partial(_exact_choice, choices))]


def tool_name(operation: Operation) -> str:
    """Return a readable tool name of at most 64 characters, the OpenAI function-name limit."""
    client = re.sub(r"(API)?Client$", "", operation.client)
    client = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", client)
    name = re.sub(r"[^a-z0-9_]", "_", f"sdk_{client}_{operation.name}".lower())
    if len(name) <= MAX_TOOL_NAME:
        return name
    digest = hashlib.sha256("/".join(operation.key).encode()).hexdigest()[:8]
    return f"{name[: MAX_TOOL_NAME - len(digest) - 1]}_{digest}"


def compile_operation(operation: Operation) -> CompiledOperation:
    if operation.sdk_package not in SDK_PACKAGES or operation.client not in SUPPORTED_CLIENTS:
        raise ValueError(f"No public client adapter for {operation.sdk_package}/{operation.client}/{operation.module}")
    function = operation.function
    if not inspect.iscoroutinefunction(function):
        raise ValueError("Only async instance methods are supported.")
    if operation.effect not in ("read", "additive", "destructive"):
        raise ValueError(f"Invalid SDK effect: {operation.effect}")
    description = operation.description if operation.description is not None else inspect.getdoc(function)
    if not description or not description.strip():
        raise ValueError("An agent description or method docstring is required.")
    signature = inspect.signature(function)
    parameters = list(signature.parameters.values())
    if not parameters or parameters[0].name != "self":
        raise ValueError("Expected an instance method with self.")
    hints = get_type_hints(function, include_extras=True)
    fields, kinds = {}, {}
    for parameter in parameters[1:]:
        if parameter.name == "session_id":
            raise ValueError("session_id is reserved for authenticated MCP conversations.")
        if parameter.kind not in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
            raise ValueError(f"Unsupported parameter kind: {parameter.name} ({parameter.kind.name})")
        if parameter.name not in hints or parameter.name.startswith("_"):
            raise ValueError(f"Unsupported or unannotated parameter: {parameter.name}")
        _check_type(hints[parameter.name])
        annotation = _exact_choices(hints[parameter.name])
        adapter = TypeAdapter(annotation)
        adapter.json_schema()
        default = parameter.default
        if default is inspect.Parameter.empty:
            default = ...
        else:
            adapter.validate_python(default)
            # Reject defaults that would silently disappear or stringify in JSON.
            json_text(adapter.dump_python(default, mode="json", warnings="error"))
        fields[parameter.name] = (annotation, default)
        kinds[parameter.name] = parameter.kind.name
    inject_workspace = operation.client in WORKSPACE_CLIENTS and "workspace_id" not in fields
    if inject_workspace:
        fields["workspace_id"] = (
            Annotated[UUID, Field(description="Workspace UUID in the currently selected Evo instance.")],
            ...,
        )
    if "return" not in hints:
        raise ValueError("A return annotation is required.")
    _check_type(hints["return"])
    name = tool_name(operation)
    inputs = TypeAdapter(create_model(name, __config__=ConfigDict(extra="forbid", validate_default=True), **fields))
    output = TypeAdapter(create_model(f"{name}_result", result=(hints["return"], ...)))
    input_schema = inputs.json_schema(schema_generator=CatalogueJsonSchema)
    output_schema = output.json_schema(mode="serialization", schema_generator=CatalogueJsonSchema)
    _forbid_extra_fields(input_schema)
    entry = CatalogueTool(
        sdk_package=operation.sdk_package,
        client=operation.client,
        operation=operation.name,
        module=operation.module,
        name=name,
        description=description.strip(),
        effect=operation.effect,
        group=tool_group(operation.client, operation.name),
        parameters=input_schema,
        output_schema=output_schema,
        parameter_kinds=kinds,
    )
    return CompiledOperation(entry, inputs, output, inject_workspace)


def build_catalogue(
    operations: list[Operation], versions: dict[str, str], exclusions: list[ExcludedOperation], existing_names: set[str]
) -> tuple[Catalogue, list[ExcludedOperation]]:
    excluded_keys = {entry.key for entry in exclusions}
    tools, proposals = [], []
    names = set(existing_names)
    keys = set()
    for operation in sorted(operations, key=lambda item: item.key):
        if operation.key in keys:
            raise ValueError(f"Duplicate opted-in operation: {operation.key}")
        keys.add(operation.key)
        if operation.key in excluded_keys:
            continue
        try:
            entry = compile_operation(operation).entry
            if entry.name in names:
                raise ValueError(f"Tool name collision: {entry.name}")
        except (ValueError, TypeError, NameError, PydanticUserError) as error:
            proposals.append(
                ExcludedOperation(
                    sdk_package=operation.sdk_package,
                    client=operation.client,
                    operation=operation.name,
                    reason=f"{type(error).__name__}: {str(error).splitlines()[0]}",
                )
            )
            continue
        names.add(entry.name)
        tools.append(entry)
    return Catalogue(sdk_versions=versions, tools=tools), proposals


def _hand_authored_servers() -> tuple[FastMCP, FastMCP]:
    from evo_mcp.tools import (
        register_admin_tools,
        register_compute_tools,
        register_file_tools,
        register_filesystem_tools,
        register_general_tools,
        register_instance_users_admin_tools,
        register_object_builder_tools,
        register_object_staging_tools,
        register_remote_file_tools,
    )
    from evo_mcp.tools.remote_file_tools import get_public_base_url, register_remote_input_tools

    local = FastMCP("SDK catalogue coverage")
    hosted = FastMCP("Hosted SDK catalogue coverage")
    for server in (local, hosted):
        for register in (
            register_general_tools,
            register_admin_tools,
            register_compute_tools,
            register_instance_users_admin_tools,
            register_object_builder_tools,
            register_object_staging_tools,
        ):
            register(server)
    register_file_tools(local)
    register_filesystem_tools(local)
    register_remote_input_tools(hosted, get_public_base_url())
    register_remote_file_tools(hosted)
    return local, hosted


async def hand_authored_tool_names() -> set[str]:
    return {tool.name for server in _hand_authored_servers() for tool in await server.list_tools()}


async def validate_catalogue_registration(catalogue_path: Path) -> None:
    from evo_mcp.sdk_tools import register_sdk_tools

    expected = {entry.name for entry in load_catalogue(catalogue_path).tools}
    for server in _hand_authored_servers():
        existing = {tool.name for tool in await server.list_tools()}
        if collisions := expected & existing:
            raise ValueError(f"SDK tools collide with hand-authored tools: {sorted(collisions)}")
        register_sdk_tools(server, "all", catalogue_path)
        if {tool.name for tool in await server.list_tools()} != existing | expected:
            raise ValueError("SDK tools did not register alongside the hand-authored tools.")


def json_text(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"
