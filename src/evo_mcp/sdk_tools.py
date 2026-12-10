# SPDX-FileCopyrightText: 2026 Bentley Systems, Incorporated
#
# SPDX-License-Identifier: Apache-2.0

"""Register the reviewed SDK catalogue on the existing FastMCP server."""

from importlib import import_module
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.tools import Tool
from fastmcp.tools.base import ToolResult
from pydantic import PrivateAttr

from evo_mcp.sdk_catalogue import (
    CATALOGUE_PATH,
    CompiledOperation,
    _operation,
    compile_operation,
    installed_versions,
    json_text,
    load_catalogue,
)
from evo_mcp.sdk_clients import get_sdk_client


def effect_annotations(effect: str) -> dict[str, bool]:
    return {
        "readOnlyHint": effect == "read",
        "destructiveHint": effect == "destructive",
        "idempotentHint": effect == "read",
        "openWorldHint": True,
    }


class SDKTool(Tool):
    _compiled: CompiledOperation = PrivateAttr()

    @classmethod
    def from_operation(cls, compiled: CompiledOperation) -> "SDKTool":
        entry = compiled.entry
        tool = cls(
            name=entry.name,
            description=entry.description,
            parameters=entry.parameters,
            output_schema=entry.output_schema,
            annotations=effect_annotations(entry.effect),
            tags={entry.group, entry.sdk_package},
        )
        tool._compiled = compiled
        return tool

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        compiled = self._compiled
        # Validate raw JSON before FastMCP/Pydantic can discard variant fields.
        inputs = compiled.inputs.validate_json(json_text(arguments), strict=True, extra="forbid")
        values = {name: getattr(inputs, name) for name in inputs.model_fields_set}
        workspace_id = values.get("workspace_id")
        if compiled.inject_workspace:
            values.pop("workspace_id")
        entry = compiled.entry
        client = await get_sdk_client(entry.module, entry.client, workspace_id)
        result = await getattr(client, entry.operation)(**values)
        output = compiled.output.validate_python({"result": result})
        payload = compiled.output.dump_python(output, mode="json", warnings="error")
        return ToolResult(structured_content=payload)


def version_mismatch_message(mismatches: dict[str, tuple[str, str]]) -> str:
    project = Path(__file__).resolve().parents[2]
    lines = [
        "SDK catalogue version mismatch. Installed SDK packages differ from the reviewed catalogue:",
        *(
            f"  {package}: reviewed {reviewed}, installed {installed}"
            for package, (reviewed, installed) in sorted(mismatches.items())
        ),
        "Start Evo MCP through uv so that it installs the versions in uv.lock first:",
        f'  uv run --locked --project "{project}" python "{project / "src" / "mcp_tools.py"}"',
        "To update an existing VS Code or Cursor configuration, run `uv run python scripts/setup_mcp.py` once"
        f' in "{project}". For Docker, rebuild the image from a reviewed checkout.',
    ]
    return "\n".join(lines)


def register_sdk_tools(mcp: FastMCP, tool_filter: str, catalogue_path: Path = CATALOGUE_PATH) -> None:
    catalogue = load_catalogue(catalogue_path)
    versions = installed_versions()
    mismatches = {
        package: (version, versions[package])
        for package, version in catalogue.sdk_versions.items()
        if versions[package] != version
    }
    if mismatches:
        raise ValueError(version_mismatch_message(mismatches))
    # Resolve approved entries only. Wheel discovery belongs in generation, never startup.
    for entry in catalogue.tools:
        module = import_module(entry.module)
        if entry.client not in module.__all__:
            raise ValueError(f"SDK client is no longer public: {entry.client}")
        client_type = getattr(module, entry.client)
        value = vars(client_type).get(entry.operation)
        operation = _operation(entry.sdk_package, entry.module, entry.client, entry.operation, value)
        if operation is None:
            raise ValueError(f"SDK operation is no longer opted in: {entry.key}")
        compiled = compile_operation(operation)
        if compiled.entry != entry:
            raise ValueError(f"SDK catalogue drift for {entry.key}. Regenerate and review the catalogue.")
        if entry.group == "general" or tool_filter in ("all", entry.group):
            mcp.add_tool(SDKTool.from_operation(compiled))
