# SPDX-FileCopyrightText: 2026 Bentley Systems, Incorporated
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from evo.colormaps import ColormapAPIClient
from evo.colormaps.data import CategoryColormap, ContinuousColormap, DiscreteColormap
from evo.workspaces.data import UserRole, WorkspaceRole
from fastmcp import FastMCP
from pydantic import ValidationError

import evo_mcp.sdk_catalogue as catalogue_module
import evo_mcp.sdk_clients as clients
import evo_mcp.sdk_tools as runtime
from evo_mcp.sdk_catalogue import (
    Catalogue,
    ExcludedOperation,
    Operation,
    build_catalogue,
    compile_operation,
    discover_operations,
    exclusion_coverage,
    json_text,
    load_exclusions,
    tool_name,
)
from evo_mcp.sdk_tools import SDKTool
from evo_mcp.tool_strategy import SearchEngine, ToolStrategy, apply_strategy

FILE_ID = UUID("00000000-0000-0000-0000-000000000001")
WORKSPACE_ID = UUID("00000000-0000-0000-0000-000000000002")


def test_sdk_requirements_lock_and_reviewed_catalogue_agree():
    from packaging.requirements import Requirement

    root = Path(__file__).resolve().parents[1]
    manifest = tomllib.loads((root / "pyproject.toml").read_text())
    requirements = {
        catalogue_module.canonical_package(requirement.name): str(requirement.specifier)
        for text in manifest["project"]["dependencies"]
        for requirement in [Requirement(text)]
    }
    reviewed = catalogue_module.load_catalogue().sdk_versions
    lock = tomllib.loads((root / "uv.lock").read_text())
    locked = {item["name"]: item["version"] for item in lock["package"]}
    assert set(reviewed) == set(catalogue_module.SDK_PACKAGES)
    for package, version in reviewed.items():
        assert requirements[package] == f"=={version}"
        assert locked[package] == version


@dataclass
class FileResult:
    id: UUID
    created: datetime


async def read_file(self, file_id: UUID, *, version: str | None = None) -> FileResult:
    """Read the requested file metadata."""
    raise NotImplementedError


def operation(
    function=read_file,
    *,
    effect="read",
    client="FileAPIClient",
    package="evo-files",
    module="evo.files",
    description=None,
):
    return Operation(package, module, client, function.__name__, function, effect, description)


@pytest.fixture
def metadata_module(monkeypatch):
    module = ModuleType("evo.common.mcp")
    module.get_mcp_tool_metadata = lambda obj: getattr(obj, "__test_metadata__", None)

    def mcp_tool(*, effect):
        def decorate(function):
            function.__test_metadata__ = SimpleNamespace(effect=effect, description=None)
            return function

        return decorate

    module.mcp_tool = mcp_tool
    monkeypatch.setitem(sys.modules, "evo.common.mcp", module)
    return module


@pytest.fixture
def wheel_layout(monkeypatch, tmp_path, metadata_module):
    distributions, imported, runtime_modules = {}, [], {}

    def install(package, files):
        root = tmp_path / package
        for name, source in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source)
        distributions[package] = SimpleNamespace(name=package, files=list(files), locate_file=lambda file: root / file)
        return root

    for package in catalogue_module.SDK_PACKAGES:
        install(package, {f"evo/{package.replace('-', '_')}/__init__.py": ""})

    def import_module(name):
        if name == "evo.common.mcp":
            return metadata_module
        imported.append(name)
        return runtime_modules[name]

    monkeypatch.setattr(catalogue_module.metadata, "distribution", distributions.__getitem__)
    monkeypatch.setattr(catalogue_module, "import_module", import_module)
    return SimpleNamespace(install=install, distributions=distributions, imported=imported, modules=runtime_modules)


def sdk_client_source(client="FileAPIClient", method="inspect_file"):
    return (
        "from evo.common.mcp import mcp_tool\n"
        "class Base:\n"
        "    async def inherited(self) -> str:\n"
        "        return 'base'\n"
        f"class {client}(Base):\n"
        "    @mcp_tool(effect='read')\n"
        f"    async def {method}(self) -> str:\n"
        "        '''Read SDK metadata.'''\n"
        "        return 'file'\n"
    )


def load_public_client(
    monkeypatch, layout, root, *, public="evo.files", definition="client.py", client="FileAPIClient"
):
    public_path = root / public.replace(".", "/") / "__init__.py"
    definition_path = public_path.parent / definition
    module_name = ".".join(definition_path.relative_to(root).with_suffix("").parts)
    spec = importlib.util.spec_from_file_location(module_name, definition_path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    layout.modules[public] = SimpleNamespace(
        __file__=str(public_path), __all__=[client], **{client: getattr(module, client)}
    )
    return module


def test_discovery_uses_owned_declarations_without_optional_imports(monkeypatch, wheel_layout):
    root = wheel_layout.install(
        "evo-files",
        {
            "evo/files/client.py": sdk_client_source(),
            "evo/files/__init__.py": "from .client import FileAPIClient\n__all__ = ['FileAPIClient']\n",
            "evo/files/optional/__init__.py": "raise AssertionError('Do not import optional dependencies')\n",
        },
    )
    module = load_public_client(monkeypatch, wheel_layout, root)
    module.Base.inherited.__test_metadata__ = SimpleNamespace(effect="read", description=None)
    found = discover_operations()
    assert [item.key for item in found] == [("evo-files", "FileAPIClient", "inspect_file")]
    assert found[0].module == "evo.files"
    assert wheel_layout.imported == ["evo.files"]


def test_two_hop_object_export_uses_outermost_public_identity(monkeypatch, wheel_layout):
    root = wheel_layout.install(
        "evo-objects",
        {
            "evo/objects/client/api_client.py": sdk_client_source("ObjectAPIClient", "list_stages"),
            "evo/objects/client/__init__.py": "from .api_client import ObjectAPIClient\n__all__ = ['ObjectAPIClient']\n",
            "evo/objects/__init__.py": "from .client import ObjectAPIClient\n__all__ = ['ObjectAPIClient']\n",
        },
    )
    load_public_client(
        monkeypatch,
        wheel_layout,
        root,
        public="evo.objects",
        definition="client/api_client.py",
        client="ObjectAPIClient",
    )
    found = discover_operations()
    assert [(item.key, item.module) for item in found] == [
        (("evo-objects", "ObjectAPIClient", "list_stages"), "evo.objects")
    ]
    assert wheel_layout.imported == ["evo.objects"]


def test_supported_client_module_follows_installed_public_export(monkeypatch, wheel_layout):
    root = wheel_layout.install(
        "evo-files",
        {
            "evo/storage/client.py": sdk_client_source(),
            "evo/storage/__init__.py": "from .client import FileAPIClient\n__all__ = ['FileAPIClient']\n",
        },
    )
    load_public_client(monkeypatch, wheel_layout, root, public="evo.storage")
    (found,) = discover_operations()
    compiled = compile_operation(found)
    assert compiled.entry.module == "evo.storage"
    assert compiled.inject_workspace


def test_public_alias_can_follow_a_nonpackage_reexport(monkeypatch, wheel_layout):
    root = wheel_layout.install(
        "evo-files",
        {
            "evo/files/client.py": sdk_client_source(),
            "evo/files/exported.py": "from .client import FileAPIClient as PublicClient",
            "evo/files/__init__.py": "from .exported import PublicClient\n__all__ = ['PublicClient', 'Unbound']",
        },
    )
    module = load_public_client(monkeypatch, wheel_layout, root)
    public = wheel_layout.modules["evo.files"]
    public.__all__ = ["PublicClient", "Unbound"]
    public.PublicClient = module.FileAPIClient
    found = discover_operations()
    assert [item.key for item in found] == [("evo-files", "PublicClient", "inspect_file")]
    catalogue, proposals = build_catalogue(found, {"evo-files": "1"}, [], set())
    assert catalogue.tools == []
    assert "No public client adapter" in proposals[0].reason


@pytest.mark.parametrize(
    "exports,reason",
    [
        ("__all__ = []", "Missing or unsupported public export"),
        ("__all__ = sorted(['FileAPIClient'])", "Unsupported public exports"),
        ("__all__ = ['FileAPIClient', 'FileAPIClient']", "Ambiguous duplicate public exports"),
        ("__all__ = ['FileAPIClient']\n__all__.append('Alias')", "Unsupported public exports"),
        (
            "from .client import FileAPIClient as Alias\n__all__ = ['FileAPIClient', 'Alias']",
            "Ambiguous public exports",
        ),
    ],
)
def test_missing_or_ambiguous_public_exports_fail_before_import(wheel_layout, exports, reason):
    wheel_layout.install(
        "evo-files",
        {
            "evo/files/client.py": sdk_client_source(),
            "evo/files/__init__.py": "from .client import FileAPIClient\n" + exports,
        },
    )
    with pytest.raises(ValueError, match=reason):
        discover_operations()
    assert wheel_layout.imported == []


@pytest.mark.parametrize("alias_package", ["evo/other", "evo/files/alternate"])
def test_unrelated_public_alias_is_ambiguous(wheel_layout, alias_package):
    wheel_layout.install(
        "evo-files",
        {
            "evo/files/client.py": sdk_client_source(),
            "evo/files/__init__.py": "from .client import FileAPIClient\n__all__ = ['FileAPIClient']",
            f"{alias_package}/__init__.py": "from evo.files.client import FileAPIClient\n__all__ = ['FileAPIClient']",
        },
    )
    with pytest.raises(ValueError, match="Ambiguous public exports"):
        discover_operations()


@pytest.mark.parametrize(
    "source",
    [
        "from .client import FileAPIClient\nFileAPIClient = object()\n__all__ = ['FileAPIClient']",
        "from .loop import FileAPIClient\n__all__ = ['FileAPIClient']",
        "from .client import *\n__all__ = ['FileAPIClient']",
    ],
)
def test_rebound_cyclic_or_star_exports_fail_without_import(wheel_layout, source):
    wheel_layout.install(
        "evo-files",
        {
            "evo/files/client.py": sdk_client_source(),
            "evo/files/__init__.py": source,
            "evo/files/loop.py": "from . import FileAPIClient",
        },
    )
    with pytest.raises(ValueError, match="Missing or unsupported public export"):
        discover_operations()
    assert wheel_layout.imported == []


def test_cross_distribution_reexport_is_rejected_without_import(wheel_layout):
    wheel_layout.install("evo-files", {"evo/files/client.py": sdk_client_source()})
    wheel_layout.install(
        "evo-objects",
        {"evo/objects/__init__.py": "from evo.files.client import FileAPIClient\n__all__ = ['FileAPIClient']"},
    )
    with pytest.raises(ValueError, match="Cross-distribution SDK re-export"):
        discover_operations()
    assert wheel_layout.imported == []


def test_runtime_class_and_metadata_must_match_wheel_declarations(monkeypatch, wheel_layout):
    root = wheel_layout.install(
        "evo-files",
        {
            "evo/files/client.py": sdk_client_source(),
            "evo/files/__init__.py": "from .client import FileAPIClient\n__all__ = ['FileAPIClient']",
        },
    )
    module = load_public_client(monkeypatch, wheel_layout, root)
    del module.FileAPIClient.inspect_file.__test_metadata__
    with pytest.raises(ValueError, match="missing their own public method metadata"):
        discover_operations()
    wheel_layout.modules["evo.files"].FileAPIClient = ColormapAPIClient
    with pytest.raises(ValueError, match="class ownership"):
        discover_operations()


def test_duplicate_declarations_and_method_aliases_fail(monkeypatch, wheel_layout):
    source = sdk_client_source()
    files = {
        "evo/files/client.py": source + "    inspect_alias = inspect_file\n",
        "evo/files/__init__.py": "from .client import FileAPIClient\n__all__ = ['FileAPIClient']",
    }
    root = wheel_layout.install("evo-files", files)
    load_public_client(monkeypatch, wheel_layout, root)
    with pytest.raises(ValueError, match="no owned wheel decorator declaration"):
        discover_operations()
    files["evo/files/client.py"] = source + source
    wheel_layout.install("evo-files", files)
    with pytest.raises(ValueError, match="Duplicate SDK decorator declaration"):
        discover_operations()


METHOD = "    async def inspect_file(self) -> str:\n        return 'file'\n"
CANONICAL = "from evo.common.mcp import mcp_tool\n"


@pytest.mark.parametrize(
    ("source", "line"),
    [
        pytest.param(
            "from evo.common.mcp import mcp_tool as expose\nclass FileAPIClient:\n    @expose(effect='read')\n"
            + METHOD,
            1,
            id="import-alias",
        ),
        pytest.param(
            CANONICAL + "read_tool = mcp_tool(effect='read')\nclass FileAPIClient:\n    @read_tool\n" + METHOD,
            2,
            id="pre-bound-alias",
        ),
        pytest.param(
            "from ..common.mcp import mcp_tool\nclass FileAPIClient:\n    @mcp_tool(effect='read')\n" + METHOD,
            1,
            id="relative-import",
        ),
        pytest.param(
            "import evo.common\nclass FileAPIClient:\n    @evo.common.mcp.mcp_tool(effect='read')\n" + METHOD,
            3,
            id="attribute",
        ),
        pytest.param("from evo.common import mcp\n", 1, id="module-from-import"),
        pytest.param(
            "from functools import partial\n" + CANONICAL + "read = partial(mcp_tool, effect='read')\n",
            3,
            id="partial",
        ),
        pytest.param(
            CANONICAL + "if True:\n    class FileAPIClient:\n        @mcp_tool(effect='read')\n"
            "        async def inspect_file(self):\n            pass\n",
            4,
            id="guarded-class",
        ),
        pytest.param(
            CANONICAL
            + "class FileAPIClient:\n    @mcp_tool(effect='read')\n    def inspect_file(self):\n        pass\n",
            3,
            id="sync-method",
        ),
        pytest.param(
            CANONICAL + "import sys\nmatch sys.modules[__name__]:\n    case object(mcp_tool=read_tool):\n        pass\n"
            "class FileAPIClient:\n    @read_tool(effect='read')\n" + METHOD + "__all__ = ['FileAPIClient']\n",
            4,
            id="match-class-attribute",
        ),
        pytest.param(CANONICAL + "options = dict(decorator=mcp_tool)\n", 2, id="keyword-value"),
    ],
)
def test_unsupported_decorator_spellings_fail_closed(wheel_layout, source, line):
    wheel_layout.install("evo-files", {"evo/files/client.py": source, "evo/files/__init__.py": ""})
    with pytest.raises(ValueError, match=rf"^evo-files/evo/files/client\.py:{line}: "):
        discover_operations()
    assert wheel_layout.imported == []


def test_decorator_definition_module_is_exempt(wheel_layout):
    wheel_layout.install(
        "evo-sdk-common",
        {"evo/common/mcp.py": "def mcp_tool(*, effect):\n    return lambda function: function\n"},
    )
    assert discover_operations() == []


def test_keyword_labels_are_not_decorator_references(wheel_layout):
    wheel_layout.install("evo-files", {"evo/files/client.py": "settings = dict(mcp_tool=True)\n"})
    assert discover_operations() == []
    assert wheel_layout.imported == []


def test_undeclared_metadata_on_other_public_class_is_not_silently_dropped(monkeypatch, wheel_layout):
    root = wheel_layout.install(
        "evo-files",
        {
            "evo/files/client.py": sdk_client_source(),
            "evo/files/__init__.py": "from .client import FileAPIClient, Base\n__all__ = ['FileAPIClient', 'Base']",
        },
    )
    module = load_public_client(monkeypatch, wheel_layout, root)
    public = wheel_layout.modules["evo.files"]
    public.__all__.append("Base")
    public.Base = module.Base
    module.Base.inherited.__test_metadata__ = SimpleNamespace(effect="read", description=None)
    with pytest.raises(ValueError, match="no owned wheel declaration"):
        discover_operations()


def test_metadata_free_releases_need_no_metadata_module_or_imports(monkeypatch, wheel_layout):
    monkeypatch.delitem(sys.modules, "evo.common.mcp")
    assert discover_operations() == []
    assert wheel_layout.imported == []


@pytest.mark.parametrize("files", [None, [], ["__editable___sdk_finder.py"]])
def test_missing_recorded_sources_require_wheel_installation(wheel_layout, files):
    wheel_layout.distributions["evo-files"].files = files
    with pytest.raises(ValueError, match="Build and install a wheel instead of an editable"):
        discover_operations()


def test_missing_required_sdk_distribution_fails(monkeypatch):
    def missing(package):
        raise catalogue_module.metadata.PackageNotFoundError(package)

    monkeypatch.setattr(catalogue_module.metadata, "version", missing)
    with pytest.raises(catalogue_module.metadata.PackageNotFoundError):
        catalogue_module.installed_versions()


def test_deterministic_generation_and_exclusion_coverage():
    first = operation()
    second = operation(effect="additive")
    second.name = "write_file"
    blocked = [
        ExcludedOperation(sdk_package="evo-files", client="FileAPIClient", operation="write_file", reason="covered")
    ]
    left, proposals = build_catalogue([first, second], {"evo-files": "1.0"}, blocked, set())
    right, _ = build_catalogue([second, first], {"evo-files": "1.0"}, blocked, set())
    assert left == right
    assert len(left.tools) == 1
    assert proposals == []
    assert left.tools[0].description == "Read the requested file metadata."
    assert left.tools[0].parameters["required"] == ["file_id", "workspace_id"]
    assert left.tools[0].parameter_kinds["version"] == "KEYWORD_ONLY"


async def session_conflict(self, session_id: str) -> str:
    """Reserved argument."""


async def variadic(self, **kwargs: str) -> str:
    """Unbounded input."""


async def positional(self, value: str, /) -> str:
    """Positional-only input."""


async def opaque_output(self) -> bytearray:
    """Binary output."""


async def no_annotation(self, value) -> str:
    """Missing input contract."""


async def unresolved(self, value: MissingType) -> str:  # noqa: F821
    """Unresolved annotation."""


@dataclass
class NestedChoice:
    level: Literal[1, 2]


async def nested_choice(self, options: NestedChoice) -> str:
    """Numeric choice inside a model."""


@pytest.mark.parametrize(
    ("function", "reason"),
    [
        (session_conflict, "session_id is reserved"),
        (variadic, "Unsupported parameter kind"),
        (positional, "Unsupported parameter kind"),
        (opaque_output, "PydanticSchemaGenerationError"),
        (no_annotation, "unannotated parameter"),
        (unresolved, "MissingType"),
        (nested_choice, "cannot be validated exactly"),
    ],
)
def test_generation_reports_unsupported_operations(function, reason):
    result, proposals = build_catalogue([operation(function)], {"evo-files": "1"}, [], set())
    assert result.tools == []
    assert reason in proposals[0].reason
    assert proposals[0].operation == function.__name__


@pytest.mark.parametrize(
    ("client", "expected"),
    [
        ("FileAPIClient", "sdk_file_read_file"),
        ("BlockModelAPIClient", "sdk_block_model_read_file"),
        ("ColormapAPIClient", "sdk_colormap_read_file"),
        ("WorkspaceAPIClient", "sdk_workspace_read_file"),
    ],
)
def test_tool_names_use_client_and_operation(client, expected):
    assert tool_name(operation(client=client)) == expected


def test_long_tool_names_keep_a_readable_prefix_and_identity_suffix():
    first, second = operation(), operation()
    first.name = f"list_{'long_words_' * 6}first"
    second.name = f"list_{'long_words_' * 6}second"
    names = [tool_name(first), tool_name(second)]
    assert [len(name) for name in names] == [64, 64]
    assert all(name.startswith("sdk_file_list_long_words_") for name in names)
    assert names[0] != names[1]
    assert tool_name(first) == names[0]


def test_tool_name_collision_is_uncovered():
    compiled = compile_operation(operation())
    result, proposals = build_catalogue([operation()], {"evo-files": "1"}, [], {compiled.entry.name})
    assert result.tools == []
    assert "collision" in proposals[0].reason


@pytest.mark.parametrize(
    "entries",
    [
        [{"sdk_package": "evo-files", "client": "FileAPIClient", "operation": "read_file", "reason": " "}],
        [{"sdk_package": "evo-files", "client": "FileAPIClient", "operation": "read_file"}],
        [{"sdk_package": "evo-files", "client": "FileAPIClient", "operation": "read_file", "reason": "covered"}] * 2,
        [
            {
                "sdk_package": "unknown-sdk",
                "client": "FileAPIClient",
                "operation": "read_file",
                "reason": "covered",
            }
        ],
    ],
)
def test_invalid_exclusions_are_rejected(tmp_path, entries):
    path = tmp_path / "operation_exclusions.json"
    path.write_text(json.dumps(entries))
    with pytest.raises(ValueError):
        load_exclusions(path)


def test_unmatched_exclusions_are_unused():
    def excluded(name):
        return ExcludedOperation(
            sdk_package="evo-files",
            client="FileAPIClient",
            operation=name,
            reason="covered",
        )

    exclusions = [
        excluded("read_file"),
        excluded("read_file_typo"),
        excluded("released_without_opt_in"),
    ]
    unused = exclusion_coverage(exclusions, [operation()])
    assert [entry.operation for entry in unused] == ["read_file_typo", "released_without_opt_in"]


@pytest.mark.asyncio
async def test_registered_tool_uses_current_context_and_preserves_omission(monkeypatch):
    compiled = compile_operation(operation())
    sdk = SimpleNamespace(
        read_file=AsyncMock(return_value=FileResult(FILE_ID, datetime(2026, 1, 1, tzinfo=timezone.utc)))
    )
    lookup = AsyncMock(return_value=sdk)
    monkeypatch.setattr(runtime, "get_sdk_client", lookup)
    server = FastMCP("sdk-test")
    server.add_tool(SDKTool.from_operation(compiled))
    result = await server.call_tool(compiled.entry.name, {"workspace_id": str(WORKSPACE_ID), "file_id": str(FILE_ID)})
    assert result.structured_content == {"result": {"id": str(FILE_ID), "created": "2026-01-01T00:00:00Z"}}
    sdk.read_file.assert_awaited_once_with(file_id=FILE_ID)
    lookup.assert_awaited_once_with("evo.files", "FileAPIClient", WORKSPACE_ID)
    await server.call_tool(
        compiled.entry.name, {"workspace_id": str(WORKSPACE_ID), "file_id": str(FILE_ID), "version": None}
    )
    assert sdk.read_file.await_args.kwargs == {"file_id": FILE_ID, "version": None}
    assert lookup.await_count == 2


@pytest.mark.parametrize("engine", [SearchEngine.BM25, SearchEngine.REGEX])
@pytest.mark.asyncio
async def test_generated_tool_is_searchable_and_invocable(monkeypatch, engine):
    compiled = compile_operation(operation())
    server = FastMCP("sdk-search")
    server.add_tool(SDKTool.from_operation(compiled))
    monkeypatch.setattr(
        runtime,
        "get_sdk_client",
        AsyncMock(
            return_value=SimpleNamespace(read_file=AsyncMock(return_value=FileResult(FILE_ID, datetime(2026, 1, 1))))
        ),
    )
    apply_strategy(server, ToolStrategy.TOOL_SEARCH, search_engine=engine)
    assert compiled.entry.name not in {tool.name for tool in await server.list_tools()}
    query = {"query": "requested file metadata"} if engine is SearchEngine.BM25 else {"pattern": "read_file"}
    result = await server.call_tool("search_tools", query)
    assert compiled.entry.name in {tool["name"] for tool in result.structured_content["result"]}
    called = await server.call_tool(
        "call_tool",
        {"name": compiled.entry.name, "arguments": {"workspace_id": str(WORKSPACE_ID), "file_id": str(FILE_ID)}},
    )
    assert called.is_error is False


@pytest.mark.asyncio
async def test_workspace_role_flag_has_json_output(monkeypatch):
    from evo.workspaces import WorkspaceAPIClient

    compiled = compile_operation(
        operation(
            WorkspaceAPIClient.get_current_user_role,
            package="evo-sdk-common",
            client="WorkspaceAPIClient",
            module="evo.workspaces",
            description="Get the current user's workspace role.",
        )
    )
    sdk = SimpleNamespace(
        get_current_user_role=AsyncMock(return_value=UserRole(user_id=FILE_ID, role=WorkspaceRole.editor))
    )
    monkeypatch.setattr(runtime, "get_sdk_client", AsyncMock(return_value=sdk))
    result = await SDKTool.from_operation(compiled).run({"workspace_id": str(WORKSPACE_ID)})
    assert result.structured_content["result"] == {"user_id": str(FILE_ID), "role": WorkspaceRole.editor.value}
    sdk.get_current_user_role.assert_awaited_once_with(workspace_id=WORKSPACE_ID)


@pytest.mark.parametrize(
    ("method", "arguments"),
    [
        ("assign_user_role", {"user_id": str(FILE_ID)}),
        ("assign_user_role_by_email", {"email": "user@example.com"}),
    ],
)
@pytest.mark.asyncio
async def test_role_writes_accept_only_named_role_values(monkeypatch, method, arguments):
    from evo.workspaces import WorkspaceAPIClient

    compiled = compile_operation(
        operation(
            getattr(WorkspaceAPIClient, method),
            effect="destructive",
            package="evo-sdk-common",
            client="WorkspaceAPIClient",
            module="evo.workspaces",
            description="Assign a workspace role.",
        )
    )
    role = compiled.entry.parameters["$defs"]["WorkspaceRole"]
    assert role["enum"] == [1, 3, 7]
    assert role["description"].endswith("\n\nValues: 1 = viewer, 3 = editor, 7 = owner.")
    write = AsyncMock(side_effect=lambda **kwargs: UserRole(user_id=FILE_ID, role=kwargs["role"]))
    lookup = AsyncMock(return_value=SimpleNamespace(**{method: write}))
    monkeypatch.setattr(runtime, "get_sdk_client", lookup)
    tool = SDKTool.from_operation(compiled)
    base = {"workspace_id": str(WORKSPACE_ID), **arguments}
    for value in (-1, True, False, 0, 2, 4, 5, 6, 8, 7.0, 1.0, "7", "owner", None):
        with pytest.raises(ValidationError, match=r"Input should be one of \[1, 3, 7\]"):
            await tool.run({**base, "role": value})
    lookup.assert_not_awaited()
    for value in (1, 3, 7):
        await tool.run({**base, "role": value})
        assert write.await_args.kwargs["role"] is WorkspaceRole(value)
    assert write.await_count == 3


async def numeric_literal(self, level: Literal[1, 2] = 1) -> int:
    """Read a numeric level."""


def test_numeric_literals_accept_only_exact_json_values():
    compiled = compile_operation(operation(numeric_literal))
    base = {"workspace_id": str(WORKSPACE_ID)}
    for value in (True, 1.0, 2.0, "2", 3):
        with pytest.raises(ValidationError, match=r"Input should be one of \[1, 2\]"):
            compiled.inputs.validate_json(json_text({**base, "level": value}), strict=True)
    assert compiled.inputs.validate_json(json_text({**base, "level": 2}), strict=True).level == 2
    assert compiled.inputs.validate_json(json_text(base), strict=True).level == 1
    assert compiled.entry.parameters["properties"]["level"]["enum"] == [1, 2]


@pytest.fixture
def initial_results():
    from evo.blockmodels import BlockModelAPIClient
    from evo.blockmodels.data import ListingVersion
    from evo.blockmodels.endpoints.models import DataType, ListingColumn
    from evo.common import Environment, ServiceUser
    from evo.files import FileAPIClient
    from evo.files.data import FileMetadata
    from evo.objects import ObjectAPIClient
    from evo.objects.data import Stage
    from evo.workspaces import WorkspaceAPIClient

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    environment = Environment(hub_url="https://example.invalid", org_id=FILE_ID, workspace_id=WORKSPACE_ID)
    user = ServiceUser(id=FILE_ID, name="Test", email=None)
    common = dict(environment=environment, id=FILE_ID, name="Grade", created_at=now, created_by=user)
    colormap = CategoryColormap(colors=[[0, 0, 0]], map=["A"])
    from evo.colormaps.data import ColormapMetadata

    metadata = ColormapMetadata(
        **common, modified_at=now, modified_by=user, colormap=colormap, self_link="https://example.invalid/colormaps/1"
    )
    version = ListingVersion(
        bm_uuid=FILE_ID,
        version_id=1,
        version_uuid=WORKSPACE_ID,
        parent_version_id=0,
        base_version_id=None,
        geoscience_version_id=None,
        created_at=now,
        created_by=user,
        comment="Initial",
        groups=[],
        columns=[ListingColumn(col_id=str(FILE_ID), title="Grade", data_type=next(iter(DataType)))],
    )
    return [
        (
            "evo-sdk-common",
            WorkspaceAPIClient,
            "get_current_user_role",
            {},
            UserRole(user_id=FILE_ID, role=WorkspaceRole.viewer),
        ),
        (
            "evo-files",
            FileAPIClient,
            "get_file_by_id",
            {"file_id": str(FILE_ID)},
            FileMetadata(**common, parent="/", version_id="1", size=1, modified_at=now),
        ),
        ("evo-objects", ObjectAPIClient, "list_stages", {}, [Stage(id=FILE_ID, name="Reviewed")]),
        ("evo-blockmodels", BlockModelAPIClient, "list_versions", {"bm_id": str(FILE_ID)}, [version]),
        ("evo-colormaps", ColormapAPIClient, "get_colormap_collection", {}, [metadata]),
        ("evo-colormaps", ColormapAPIClient, "get_colormap_by_id", {"colormap_id": str(FILE_ID)}, metadata),
        (
            "evo-colormaps",
            ColormapAPIClient,
            "create_colormap",
            {"name": "Grade", "colormap": {"colors": [[0, 0, 0]], "map": ["A"]}},
            metadata,
        ),
    ]


@pytest.mark.asyncio
async def test_initial_sdk_operations_return_json_through_fastmcp(monkeypatch, initial_results):
    public_modules = {(item.sdk_package, item.client): item.module for item in discover_operations()}
    for package, client, name, arguments, result in initial_results:
        compiled = compile_operation(
            operation(
                getattr(client, name),
                package=package,
                client=client.__name__,
                module=public_modules[(package, client.__name__)],
                effect="additive" if name == "create_colormap" else "read",
                description=f"SDK operation {name}.",
            )
        )
        method = AsyncMock(return_value=result)
        monkeypatch.setattr(runtime, "get_sdk_client", AsyncMock(return_value=SimpleNamespace(**{name: method})))
        server = FastMCP(name)
        server.add_tool(SDKTool.from_operation(compiled))
        response = await server.call_tool(compiled.entry.name, {"workspace_id": str(WORKSPACE_ID), **arguments})
        payload = response.structured_content["result"]
        assert json.loads(json.dumps(payload, allow_nan=False)) == payload
        assert method.await_count == 1
        if name == "get_current_user_role":
            assert payload == {"user_id": str(FILE_ID), "role": WorkspaceRole.viewer.value}
        elif name == "list_stages":
            assert payload == [{"id": str(FILE_ID), "name": "Reviewed"}]
        elif name == "list_versions":
            assert payload[0]["version_uuid"] == str(WORKSPACE_ID)
            assert payload[0]["columns"][0]["data_type"] == result[0].columns[0].data_type.value
        else:
            item = payload[0] if isinstance(payload, list) else payload
            assert item["id"] == str(FILE_ID) and item["created_at"] == "2026-01-01T00:00:00Z"
            if "colormap" in item:
                assert item["colormap"] == {"colors": [[0, 0, 0]], "map": ["A"]}


@pytest.mark.parametrize(
    "value,expected",
    [
        (
            {"colors": [[0, 0, 0], [255, 255, 255]], "attribute_controls": [0.0, 1.0], "gradient_controls": [0.0, 1.0]},
            ContinuousColormap,
        ),
        ({"colors": [[0, 0, 0]], "end_inclusive": [True], "end_points": [1.0]}, DiscreteColormap),
        ({"colors": [[0, 0, 0]], "map": ["A"]}, CategoryColormap),
    ],
)
def test_real_colormap_inputs_preserve_variant(value, expected):
    compiled = compile_operation(
        operation(
            ColormapAPIClient.create_colormap,
            effect="additive",
            package="evo-colormaps",
            client="ColormapAPIClient",
            module="evo.colormaps",
        )
    )
    inputs = compiled.inputs.validate_json(
        json_text({"workspace_id": str(WORKSPACE_ID), "name": "Grade", "colormap": value}), strict=True, extra="forbid"
    )
    assert isinstance(inputs.colormap, expected)


@pytest.mark.parametrize("extra", [{"map": ["A"]}, {"dtype": "category"}, {"unexpected": 1}])
@pytest.mark.asyncio
async def test_mixed_or_unknown_colormap_fields_fail_before_sdk_call(monkeypatch, extra):
    compiled = compile_operation(
        operation(
            ColormapAPIClient.create_colormap,
            effect="additive",
            package="evo-colormaps",
            client="ColormapAPIClient",
            module="evo.colormaps",
        )
    )
    lookup = AsyncMock()
    monkeypatch.setattr(runtime, "get_sdk_client", lookup)
    server = FastMCP("colormap-validation")
    server.add_tool(SDKTool.from_operation(compiled))
    with pytest.raises(ValidationError, match="Unexpected keyword argument"):
        await server.call_tool(
            compiled.entry.name,
            {
                "workspace_id": str(WORKSPACE_ID),
                "name": "Grade",
                "colormap": {
                    "colors": [[0, 0, 0]],
                    "end_inclusive": [True],
                    "end_points": [1.0],
                    **extra,
                },
            },
        )
    lookup.assert_not_awaited()


@pytest.mark.parametrize("effect", ["read", "additive", "destructive"])
def test_annotations_follow_sdk_effect(effect):
    tool = SDKTool.from_operation(compile_operation(operation(effect=effect)))
    assert tool.annotations.model_dump(exclude_none=True, by_alias=True) == {
        "readOnlyHint": effect == "read",
        "destructiveHint": effect == "destructive",
        "idempotentHint": effect == "read",
        "openWorldHint": True,
    }


@pytest.mark.asyncio
async def test_additive_failure_is_propagated_without_retry(monkeypatch):
    compiled = compile_operation(operation(effect="additive"))
    method = AsyncMock(side_effect=RuntimeError("SDK write failed"))
    monkeypatch.setattr(runtime, "get_sdk_client", AsyncMock(return_value=SimpleNamespace(read_file=method)))
    with pytest.raises(RuntimeError, match="SDK write failed"):
        await SDKTool.from_operation(compiled).run({"workspace_id": str(WORKSPACE_ID), "file_id": str(FILE_ID)})
    assert method.await_count == 1


def test_runtime_uses_only_approved_catalogue(monkeypatch, tmp_path, metadata_module):
    compiled = compile_operation(operation())
    read_file.__test_metadata__ = SimpleNamespace(effect="read", description=None)
    module = SimpleNamespace(
        __all__=["FileAPIClient"], FileAPIClient=type("FileAPIClient", (), {"read_file": read_file})
    )
    monkeypatch.setattr(runtime, "import_module", lambda name: module)
    monkeypatch.setattr(runtime, "installed_versions", lambda: {"evo-files": "1"})
    monkeypatch.setattr(catalogue_module, "discover_operations", lambda: pytest.fail("runtime must not discover"))
    path = tmp_path / "catalogue.json"
    path.write_text(json_text(Catalogue(sdk_versions={"evo-files": "1"}, tools=[compiled.entry]).model_dump()))
    server = FastMCP("approved")
    runtime.register_sdk_tools(server, "data", path)
    assert [tool.name for tool in asyncio.run(server.list_tools())] == [compiled.entry.name]
    asyncio.run(catalogue_module.validate_catalogue_registration(path))
    filtered = FastMCP("filtered")
    runtime.register_sdk_tools(filtered, "admin", path)
    assert asyncio.run(filtered.list_tools()) == []
    monkeypatch.setattr(runtime, "installed_versions", lambda: {"evo-files": "2"})
    with pytest.raises(ValueError, match="version mismatch") as mismatch:
        runtime.register_sdk_tools(FastMCP("mismatch"), "all", path)
    assert "evo-files: reviewed 1, installed 2" in str(mismatch.value)
    assert "uv run --locked --project" in str(mismatch.value)
    monkeypatch.setattr(runtime, "installed_versions", lambda: {"evo-files": "1"})
    read_file.__test_metadata__ = SimpleNamespace(effect="additive", description=None)
    with pytest.raises(ValueError, match="catalogue drift"):
        runtime.register_sdk_tools(FastMCP("drift"), "all", path)


@pytest.mark.parametrize("tool_filter", ["all", "admin", "data", "compute"])
@pytest.mark.asyncio
async def test_only_allowlisted_workspace_reads_are_always_included(
    monkeypatch, tmp_path, metadata_module, tool_filter
):
    admin_reads = {
        ("DiscoveryAPIClient", "list_organizations"),
        ("WorkspaceAPIClient", "get_workspace"),
        ("WorkspaceAPIClient", "list_ims_groups"),
        ("WorkspaceAPIClient", "list_user_roles"),
        ("WorkspaceAPIClient", "list_future_reads"),
    }
    general_reads = {("WorkspaceAPIClient", "get_current_user_role")}
    monkeypatch.setattr(read_file, "__test_metadata__", SimpleNamespace(effect="read", description=None), raising=False)
    operations = sorted(admin_reads | general_reads)
    module = SimpleNamespace(
        __all__=["DiscoveryAPIClient", "WorkspaceAPIClient"],
        **{
            client: type(client, (), {name: read_file for owner, name in operations if owner == client})
            for client in ("DiscoveryAPIClient", "WorkspaceAPIClient")
        },
    )
    monkeypatch.setattr(runtime, "import_module", lambda name: module)
    monkeypatch.setattr(runtime, "installed_versions", lambda: {"evo-sdk-common": "1"})
    entries = [
        compile_operation(
            Operation(
                "evo-sdk-common",
                "evo.discovery" if client == "DiscoveryAPIClient" else "evo.workspaces",
                client,
                name,
                read_file,
                "read",
                None,
            )
        ).entry
        for client, name in operations
    ]
    assert {(entry.client, entry.operation) for entry in entries if entry.group == "general"} == general_reads
    path = tmp_path / "catalogue.json"
    path.write_text(json_text(Catalogue(sdk_versions={"evo-sdk-common": "1"}, tools=entries).model_dump()))
    server = FastMCP("workspace-filter")
    runtime.register_sdk_tools(server, tool_filter, path)
    expected = general_reads | admin_reads if tool_filter in ("all", "admin") else general_reads
    assert {tool.name for tool in await server.list_tools()} == {
        entry.name for entry in entries if (entry.client, entry.operation) in expected
    }


@pytest.mark.parametrize("client_name", ["WorkspaceAPIClient", "ObjectAPIClient"])
@pytest.mark.asyncio
async def test_mutations_use_current_context_and_workspace(monkeypatch, client_name):
    from evo.objects import ObjectAPIClient
    from evo.workspaces import WorkspaceAPIClient

    if client_name == "WorkspaceAPIClient":
        function = WorkspaceAPIClient.delete_user_role
        package, module = "evo-sdk-common", "evo.workspaces"
        arguments = {"user_id": FILE_ID}
    else:
        function = ObjectAPIClient.set_stage
        package, module = "evo-objects", "evo.objects"
        arguments = {"object_id": FILE_ID, "version_id": 7, "stage_id": WORKSPACE_ID}
    compiled = compile_operation(
        operation(
            function,
            package=package,
            client=client_name,
            module=module,
            effect="destructive",
            description="Modify the selected workspace's data.",
        )
    )
    methods = [AsyncMock(return_value=None), AsyncMock(return_value=None)]
    contexts = [
        SimpleNamespace(
            workspace_client=SimpleNamespace(**{function.__name__: method}),
            get_object_client=AsyncMock(return_value=SimpleNamespace(**{function.__name__: method})),
        )
        for method in methods
    ]
    context_lookup = AsyncMock(side_effect=contexts)
    monkeypatch.setattr(clients, "get_evo_context", context_lookup)
    server = FastMCP("sdk-mutations")
    tool = SDKTool.from_operation(compiled)
    server.add_tool(tool)
    assert tool.annotations.model_dump(by_alias=True)["destructiveHint"] is True
    assert compiled.entry.group == ("admin" if client_name == "WorkspaceAPIClient" else "data")
    json_arguments = {name: str(value) if isinstance(value, UUID) else value for name, value in arguments.items()}
    for workspace_id, context, method in zip((WORKSPACE_ID, FILE_ID), contexts, methods):
        response = await server.call_tool(compiled.entry.name, {"workspace_id": str(workspace_id), **json_arguments})
        assert response.structured_content == {"result": None}
        if client_name == "WorkspaceAPIClient":
            method.assert_awaited_once_with(workspace_id=workspace_id, **arguments)
            context.get_object_client.assert_not_awaited()
        else:
            context.get_object_client.assert_awaited_once_with(workspace_id)
            method.assert_awaited_once_with(**arguments)
    assert context_lookup.await_count == 2


@pytest.mark.asyncio
async def test_client_factory_uses_current_selected_context(monkeypatch):
    contexts = [
        SimpleNamespace(get_file_client=AsyncMock(return_value=object())),
        SimpleNamespace(get_file_client=AsyncMock(return_value=object())),
    ]
    monkeypatch.setattr(clients, "get_evo_context", AsyncMock(side_effect=contexts))
    first = await clients.get_sdk_client("evo.files", "FileAPIClient", WORKSPACE_ID)
    second = await clients.get_sdk_client("evo.files", "FileAPIClient", WORKSPACE_ID)
    assert first is not second
    for context in contexts:
        context.get_file_client.assert_awaited_once_with(WORKSPACE_ID)


@pytest.mark.parametrize(
    "module,client", [("evo.blockmodels", "BlockModelAPIClient"), ("evo.colormaps", "ColormapAPIClient")]
)
@pytest.mark.asyncio
async def test_workspace_adapters_use_current_connector_and_environment(monkeypatch, tmp_path, module, client):
    from evo.common import APIConnector, Environment

    environment = Environment(hub_url="https://example.invalid/", org_id=FILE_ID, workspace_id=WORKSPACE_ID)
    connector = APIConnector(environment.hub_url, object(), object())
    context = SimpleNamespace(
        connector=connector,
        cache_path=tmp_path,
        workspace_client=SimpleNamespace(
            get_workspace=AsyncMock(return_value=SimpleNamespace(get_environment=lambda: environment))
        ),
    )
    monkeypatch.setattr(clients, "get_evo_context", AsyncMock(return_value=context))
    result = await clients.get_sdk_client(module, client, WORKSPACE_ID)
    assert result._connector is connector
    assert result._environment == environment
    context.workspace_client.get_workspace.assert_awaited_once_with(WORKSPACE_ID)


def test_cli_removes_ungeneratable_tool_and_proposes_exclusion(monkeypatch, tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts/generate_sdk_catalogue.py"
    spec = importlib.util.spec_from_file_location("generate_sdk_catalogue_test", script)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    path, excluded = tmp_path / "catalogue.json", tmp_path / "operation_exclusions.json"
    path.write_text(
        json_text(Catalogue(sdk_versions={"evo-files": "1"}, tools=[compile_operation(operation()).entry]).model_dump())
    )
    excluded.write_text("[]")
    monkeypatch.setattr(cli, "discover_operations", lambda: [operation(opaque_output)])
    monkeypatch.setattr(cli, "installed_versions", lambda: {"evo-files": "1"})
    monkeypatch.setattr(cli, "hand_authored_tool_names", AsyncMock(return_value=set()))
    registration = AsyncMock()
    monkeypatch.setattr(cli, "validate_catalogue_registration", registration)
    arguments = ["generate"]

    def main():
        return cli.main(catalogue_path=path, exclusions_path=excluded)

    monkeypatch.setattr(sys, "argv", [*arguments, "--update"])
    assert main() == 1
    assert json.loads(path.read_text())["tools"] == []
    monkeypatch.setattr(sys, "argv", [*arguments, "--update", "--propose-exclusions"])
    assert main() == 0
    assert len(load_exclusions(excluded)) == 1
    monkeypatch.setattr(sys, "argv", [*arguments, "--check"])
    assert main() == 0
    registration.assert_awaited_once_with(path)
    registration.side_effect = ValueError("Combined registration failed")
    with pytest.raises(ValueError, match="Combined registration failed"):
        main()


@pytest.mark.parametrize("option", ["--catalogue", "--exclusions"])
def test_generator_rejects_path_overrides(monkeypatch, option, tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts/generate_sdk_catalogue.py"
    spec = importlib.util.spec_from_file_location("generate_fixed_paths", script)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    discover = Mock()
    monkeypatch.setattr(cli, "discover_operations", discover)
    monkeypatch.setattr(sys, "argv", ["generate", "--check", option, str(tmp_path / "unused.json")])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
    discover.assert_not_called()


def test_cli_fails_on_unused_exclusions(monkeypatch, tmp_path, capsys):
    script = Path(__file__).resolve().parents[1] / "scripts/generate_sdk_catalogue.py"
    spec = importlib.util.spec_from_file_location("generate_sdk_catalogue_lifecycle", script)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    path, excluded, report = (tmp_path / name for name in ("catalogue.json", "exclusions.json", "report.json"))
    path.write_text(json_text(Catalogue(sdk_versions={"evo-files": "0.3.1"}, tools=[]).model_dump()))
    unused = {"sdk_package": "evo-files", "client": "FileAPIClient", "operation": "typo", "reason": "covered"}
    excluded.write_text(json.dumps([unused]))
    monkeypatch.setattr(cli, "discover_operations", lambda: [])
    monkeypatch.setattr(cli, "installed_versions", lambda: {"evo-files": "0.3.1"})
    monkeypatch.setattr(cli, "hand_authored_tool_names", AsyncMock(return_value=set()))
    monkeypatch.setattr(cli, "validate_catalogue_registration", AsyncMock())
    arguments = ["generate", "--report", str(report)]
    monkeypatch.setattr(sys, "argv", [*arguments, "--check"])
    assert cli.main(catalogue_path=path, exclusions_path=excluded) == 1
    assert json.loads(report.read_text())["unused_exclusions"] == [unused]
    assert "match no opted-in SDK operation" in capsys.readouterr().err


@pytest.mark.parametrize("change", ["removed", "renamed", "mixed", "no-op"])
def test_cli_proposes_exclusion_lifecycle_changes(monkeypatch, tmp_path, change):
    script = Path(__file__).resolve().parents[1] / "scripts/generate_sdk_catalogue.py"
    spec = importlib.util.spec_from_file_location("generate_sdk_catalogue_proposal", script)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    path, excluded, report = (tmp_path / name for name in ("catalogue.json", "exclusions.json", "report.json"))
    previous = ExcludedOperation(
        sdk_package="evo-files", client="FileAPIClient", operation="read_file", reason="Already covered."
    )
    operations = {
        "removed": [],
        "renamed": [operation()],
        "mixed": [operation(opaque_output)],
        "no-op": [operation()],
    }[change]
    if change == "renamed":
        operations[0].name = "renamed_read_file"
    entries = [previous]
    excluded.write_text(json_text([entry.model_dump(exclude_none=True) for entry in entries]))
    original = excluded.read_bytes()
    monkeypatch.setattr(cli, "discover_operations", lambda: operations)
    monkeypatch.setattr(cli, "installed_versions", lambda: {"evo-files": "1"})
    monkeypatch.setattr(cli, "hand_authored_tool_names", AsyncMock(return_value=set()))
    monkeypatch.setattr(cli, "validate_catalogue_registration", AsyncMock())
    arguments = ["generate", "--report", str(report)]
    monkeypatch.setattr(sys, "argv", [*arguments, "--update", "--propose-exclusions"])
    assert cli.main(catalogue_path=path, exclusions_path=excluded) == 0
    result = json.loads(report.read_text())
    removed = change in {"removed", "renamed", "mixed"}
    assert result["removed_exclusions"] == ([previous.model_dump(exclude_none=True)] if removed else [])
    assert len(result["proposed_exclusions"]) == (1 if change == "mixed" else 0)
    assert len(json.loads(path.read_text())["tools"]) == (1 if change == "renamed" else 0)
    if change == "no-op":
        assert excluded.read_bytes() == original
    monkeypatch.setattr(sys, "argv", [*arguments, "--check"])
    assert cli.main(catalogue_path=path, exclusions_path=excluded) == 0
    assert json.loads(report.read_text())["unused_exclusions"] == []


@pytest.mark.asyncio
async def test_nullable_latest_versions_preserves_deleted_results(monkeypatch):
    async def get_latest_object_versions(self, object_ids: list[UUID]) -> dict[UUID, str | None]:
        """Read latest versions, preserving missing objects."""

    compiled = compile_operation(
        operation(get_latest_object_versions, client="ObjectAPIClient", package="evo-objects", module="evo.objects")
    )
    sdk = SimpleNamespace(get_latest_object_versions=AsyncMock(return_value={FILE_ID: "version-1", WORKSPACE_ID: None}))
    monkeypatch.setattr(runtime, "get_sdk_client", AsyncMock(return_value=sdk))
    result = await SDKTool.from_operation(compiled).run(
        {"workspace_id": str(WORKSPACE_ID), "object_ids": [str(FILE_ID), str(WORKSPACE_ID)]}
    )
    assert result.structured_content == {"result": {str(FILE_ID): "version-1", str(WORKSPACE_ID): None}}
    sdk.get_latest_object_versions.assert_awaited_once_with(object_ids=[FILE_ID, WORKSPACE_ID])


@pytest.mark.parametrize("public_url", [None, "https://mcp.example.com/instance/"])
@pytest.mark.asyncio
async def test_combined_registration_uses_server_upload_url(monkeypatch, public_url):
    from evo_mcp.tools import remote_file_tools

    monkeypatch.setenv("MCP_HTTP_HOST", "127.0.0.1")
    monkeypatch.setenv("MCP_HTTP_PORT", "5012")
    if public_url:
        monkeypatch.setenv("MCP_PUBLIC_BASE_URL", public_url)
    else:
        monkeypatch.delenv("MCP_PUBLIC_BASE_URL", raising=False)
    context = SimpleNamespace(file_transfers=SimpleNamespace(prepare=Mock(return_value={"status": "prepared"})))
    monkeypatch.setattr(remote_file_tools, "get_evo_context", AsyncMock(return_value=context))
    local, hosted = catalogue_module._hand_authored_servers()
    assert "prepare_file_upload" not in {tool.name for tool in await local.list_tools()}
    result = await hosted.call_tool(
        "prepare_file_upload", {"file_name": "data.csv", "size_bytes": 1, "sha256": "0" * 64}
    )
    assert result.structured_content["url"] == (public_url or "http://127.0.0.1:5012").rstrip("/") + "/file-transfer"


async def create_colormap(
    self, colormap: ContinuousColormap | DiscreteColormap | CategoryColormap, name: str
) -> dict[str, str]:
    """Create a colormap in the current conversation."""


@pytest.mark.asyncio
async def test_stateless_generated_calls_keep_session_and_raw_variant_validation(monkeypatch):
    sessions = pytest.importorskip("evo_mcp.session_support", reason="Stateless transport is introduced by PR 80.")
    import httpx
    from fastmcp.server.auth.providers.debug import DebugTokenVerifier
    from fastmcp.server.transforms.search import BM25SearchTransform
    from test_session_isolation import _invoke_tool, _make_mock_token

    import evo_mcp.context as context_module
    from evo_mcp.contexts.delegated import DelegatedAuthContext

    alice, bob = _make_mock_token("alice"), _make_mock_token("bob")
    server = FastMCP("generated-sessions", auth=DebugTokenVerifier(validate=lambda token: token in {alice, bob}))
    server.add_provider(sessions.ConversationSessionProvider())
    server.add_transform(sessions.ConversationSessionArguments())
    server.add_middleware(sessions.StatelessProtocolMiddleware())
    server.add_middleware(sessions.ConversationSessionMiddleware())
    compiled = compile_operation(
        operation(
            create_colormap,
            package="evo-colormaps",
            client="ColormapAPIClient",
            module="evo.colormaps",
            effect="additive",
        )
    )
    server.add_tool(SDKTool.from_operation(compiled))
    server.add_transform(BM25SearchTransform(always_visible=["create_session", "end_session"]))
    transformed = await server.get_tool(compiled.entry.name)
    assert isinstance(transformed, SDKTool)
    assert set(transformed.parameters["required"]) == {"colormap", "name", "workspace_id", "session_id"}
    seen = []

    async def client_factory(package, client, workspace):
        context = await context_module.get_evo_context()

        async def create(colormap, name):
            seen.append(type(colormap))
            return {"conversation": context.client_session_id, "name": name}

        return SimpleNamespace(create_colormap=create)

    monkeypatch.setattr(runtime, "get_sdk_client", client_factory)
    monkeypatch.setattr(context_module, "delegated_mode", True)
    monkeypatch.setattr(DelegatedAuthContext, "discover_and_build", AsyncMock())
    context_module.delegated_contexts.clear()
    application = server.http_app(stateless_http=True)
    try:
        async with application.lifespan(application):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application), base_url="https://test"
            ) as client:
                first = await _invoke_tool(client, alice, "create_session", {})
                second = await _invoke_tool(client, alice, "create_session", {})
                first_id, second_id = first["content"][0]["text"], second["content"][0]["text"]
                arguments = {
                    "session_id": first_id,
                    "workspace_id": str(WORKSPACE_ID),
                    "name": "Grade",
                    "colormap": {"colors": [[0, 0, 0]], "map": ["A"]},
                }
                direct = await _invoke_tool(client, alice, compiled.entry.name, arguments)
                proxy = await _invoke_tool(
                    client, alice, "call_tool", {"name": compiled.entry.name, "arguments": arguments}
                )
                other = await _invoke_tool(client, alice, compiled.entry.name, {**arguments, "session_id": second_id})
                assert not direct["isError"] and not proxy["isError"] and not other["isError"]
                assert direct["content"] == proxy["content"]
                assert direct["content"] != other["content"]
                assert seen == [CategoryColormap] * 3
                assert (await _invoke_tool(client, bob, compiled.entry.name, arguments))["isError"]
                invalid = {**arguments, "colormap": {**arguments["colormap"], "end_points": [1.0]}}
                for name, invalid_arguments in (
                    (compiled.entry.name, invalid),
                    ("call_tool", {"name": compiled.entry.name, "arguments": invalid}),
                ):
                    try:
                        rejected = await _invoke_tool(client, alice, name, invalid_arguments)
                    except httpx.HTTPStatusError as error:
                        assert error.response.status_code == 400
                    else:
                        assert rejected["isError"]
                assert seen == [CategoryColormap] * 3
                await _invoke_tool(client, alice, "end_session", {"session_id": first_id})
                assert (await _invoke_tool(client, alice, compiled.entry.name, arguments))["isError"]
    finally:
        context_module.delegated_contexts.clear()
