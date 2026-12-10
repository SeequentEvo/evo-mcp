# SPDX-FileCopyrightText: 2026 Bentley Systems, Incorporated
#
# SPDX-License-Identifier: Apache-2.0

"""Client construction for approved SDK tools, using the current request's context."""

from importlib import import_module
from typing import Any
from uuid import UUID

from evo.common import StaticContext
from evo.common.utils import Cache

from evo_mcp.context import get_evo_context

WORKSPACE_CLIENTS = frozenset({"FileAPIClient", "ObjectAPIClient", "BlockModelAPIClient", "ColormapAPIClient"})
SUPPORTED_CLIENTS = WORKSPACE_CLIENTS | {"DiscoveryAPIClient", "WorkspaceAPIClient"}
# Always-included SDK tools. Other Discovery and Workspace operations, including reads, use admin.
GENERAL_OPERATIONS = frozenset({("WorkspaceAPIClient", "get_current_user_role")})


def tool_group(client: str, operation: str) -> str:
    if (client, operation) in GENERAL_OPERATIONS:
        return "general"
    if client in ("DiscoveryAPIClient", "WorkspaceAPIClient"):
        return "admin"
    return "data"


async def get_sdk_client(module: str, client: str, workspace_id: UUID | None) -> Any:
    if client not in SUPPORTED_CLIENTS:
        raise ValueError(f"No client construction adapter for {client}.")
    context = await get_evo_context()
    if client == "DiscoveryAPIClient":
        return context.discovery_client
    if client == "WorkspaceAPIClient":
        return context.workspace_client
    if workspace_id is None:
        raise ValueError(f"{client} requires workspace_id.")
    if client == "FileAPIClient":
        return await context.get_file_client(workspace_id)
    if client == "ObjectAPIClient":
        return await context.get_object_client(workspace_id)
    workspace = await context.workspace_client.get_workspace(workspace_id)
    sdk_context = StaticContext.from_environment(
        workspace.get_environment(), context.connector, Cache(context.cache_path)
    )
    client_type = getattr(import_module(module), client)
    return client_type.from_context(sdk_context)
