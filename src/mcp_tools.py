# SPDX-FileCopyrightText: 2026 Bentley Systems, Incorporated
#
# SPDX-License-Identifier: Apache-2.0

"""
A FastMCP server that provides tools for interacting with the Evo platform,
including workspace management, object ops, and data transfer.

Configuration:
    Set MCP_TOOL_FILTER environment variable to filter tools and prompts:
    - "admin"   : Workspace management tools
    - "data"    : Object query, file operations, and management tools
    - "compute" : Compute and geostatistics tools
    - "all"     : All tools (default)

    Set MCP_TRANSPORT environment variable to choose transport mode:
    - "stdio" (default): Standard input/output, used by VS Code, Cursor, Claude Desktop
    - "http": Streamable HTTP, accessible via HTTP requests

    For HTTP transport, configure:
    - MCP_HTTP_HOST: Host to bind to (default: localhost)
    - MCP_HTTP_PORT: Port to listen on (default: 5000)

The environment variables can be set in a .env file or
passed directly to the MCP server as input parameters.
"""

import logging
import os
import sys
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.utilities.logging import configure_logging
from key_value.aio.stores.memory import MemoryStore
from key_value.aio.wrappers.ttl_clamp import TTLClampWrapper
from starlette.requests import Request
from starlette.responses import JSONResponse

from evo_mcp.client_auth import create_auth_provider
from evo_mcp.context import SESSION_TTL_SECONDS
from evo_mcp.file_transfer import file_transfer_lifespan
from evo_mcp.session_support import StatelessProtocolMiddleware
from evo_mcp.tool_strategy import BOOTSTRAP_TOOLS, SearchEngine, ToolStrategy, apply_strategy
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
    register_sdk_tools,
)
from evo_mcp.tools.remote_file_tools import FILE_TRANSFER_INSTRUCTIONS, get_public_base_url, register_remote_input_tools

logger = logging.getLogger(__name__)
OBJECTS_REFERENCE_UNAVAILABLE = "Objects reference information is currently unavailable."

# Get transport mode from environment variable
TRANSPORT = os.getenv("MCP_TRANSPORT", "stdio").lower()
VALID_TRANSPORTS = ["stdio", "http"]

if TRANSPORT not in VALID_TRANSPORTS:
    logging.warning("Invalid MCP_TRANSPORT '%s', defaulting to 'stdio'", TRANSPORT)
    TRANSPORT = "stdio"


def print_status(message: str) -> None:
    """Print a startup message. In STDIO mode, stdout carries MCP messages, so use stderr."""
    print(message, file=sys.stderr if TRANSPORT == "stdio" else sys.stdout, flush=True)


# Get HTTP configuration if using HTTP transport
HTTP_HOST = os.getenv("MCP_HTTP_HOST", "localhost")
HTTP_PORT = int(os.getenv("MCP_HTTP_PORT", "5000"))

# Whether to enable OAuth authentication for HTTP transport.
# When enabled, the server acts as an OIDC proxy: MCP clients authenticate
# via an OAuth browser flow (Dynamic Client Registration + Authorization Code), and the
# server validates each request's token before forwarding it to Evo APIs.
# This enables client-delegated auth — each connected client authenticates
# independently and sees only the instances/workspaces their account has access to.
#
# Disable if:
#   - The server is behind a reverse proxy that already enforces auth
#   - You are doing local development and don't want to deal with OAuth
#   - You want server-managed auth (set AUTH_METHOD=client_credentials or
#     native_app and let the server handle authentication)
#
# Defaults to False. Set to true only when MCP_TRANSPORT=http.

CLIENT_DELEGATED_AUTH = os.getenv("CLIENT_DELEGATED_AUTH", "").lower() in ("1", "true")

if CLIENT_DELEGATED_AUTH and TRANSPORT != "http":
    logging.warning(
        "CLIENT_DELEGATED_AUTH=true has no effect with MCP_TRANSPORT='%s' — "
        "OAuth authentication is only supported with HTTP transport. Ignoring.",
        TRANSPORT,
    )
    CLIENT_DELEGATED_AUTH = False

# Get agent type from environment variable
# This can either be set via MCP inputs, or the .env file used by the agent example
TOOL_FILTER = os.getenv(
    "MCP_TOOL_FILTER",
    os.getenv(
        "MCP_AGENT_TYPE",  # Kept for backwards compatibility
        "all",
    ),
).lower()
VALID_TOOL_FILTERS = ["admin", "data", "compute", "all"]
REMOTE_FILE_TRANSFER = os.getenv("EVO_MCP_REMOTE_FILE_TRANSFER", "").lower() in ("1", "true")

if REMOTE_FILE_TRANSFER and TRANSPORT != "http":
    raise ValueError("EVO_MCP_REMOTE_FILE_TRANSFER requires MCP_TRANSPORT=http.")

if TOOL_FILTER not in VALID_TOOL_FILTERS:
    logging.warning("Invalid MCP_TOOL_FILTER '%s', defaulting to 'all'", TOOL_FILTER)
    TOOL_FILTER = "all"


# Initialize FastMCP server with agent type in name for clarity
server_name = "Evo MCP Server" if TOOL_FILTER == "all" else f"Evo MCP Server ({TOOL_FILTER})"

# Server instructions are sent to clients in the MCP `server/discover` response and are
# surfaced to the model as connection context. They teach the Evo data hierarchy and
# the instance-selection precondition so the model does not confuse instances with
# workspaces — especially important under the tool-search strategy, where the full
# catalog is hidden and only the bootstrap tools are directly visible.
SERVER_INSTRUCTIONS = """\
Evo organizes data as a hierarchy: Instances -> Workspaces -> Data (Objects, Files, Block models, etc.)

A user can have access to multiple Evo instances, and within each, multiple workspaces.
Evo instances are organizations or tenants, and workspaces are projects within those instances.

Workflow rules:
- An Evo Instance must be selected with `select_instance` before any workspace or object
  operation. If none is selected yet, call `list_my_instances` and ask the user which
  instance to use, then `select_instance`.
- "list my workspaces" means call `list_workspaces` — NOT
  `list_my_instances`.
- `list_my_instances` lists Evo instances only; it never lists
  workspaces.
- When the catalog is hidden behind tool search, use `search_tools` to find the right
  tool (e.g. search "workspaces", "objects", "download") before calling it.
"""
if REMOTE_FILE_TRANSFER:
    SERVER_INSTRUCTIONS += "\n" + FILE_TRANSFER_INSTRUCTIONS
if CLIENT_DELEGATED_AUTH:
    SERVER_INSTRUCTIONS += (
        "\nCall create_session once per conversation "
        "and pass its session_id on each tool call (inside arguments for call_tool). "
        "Call end_session when finished."
    )

# MCP_PUBLIC_BASE_URL supports reverse proxy / TLS deployments where the
# bind address differs from the public URL clients use for OAuth callbacks.
public_base_url = get_public_base_url()
auth_provider = create_auth_provider(public_base_url) if CLIENT_DELEGATED_AUTH else None
mcp = FastMCP(
    server_name,
    instructions=SERVER_INSTRUCTIONS,
    auth=auth_provider,
    lifespan=file_transfer_lifespan if REMOTE_FILE_TRANSFER else None,
    session_state_store=(
        TTLClampWrapper(
            MemoryStore(),
            min_ttl=SESSION_TTL_SECONDS,
            max_ttl=SESSION_TTL_SECONDS,
            missing_ttl=SESSION_TTL_SECONDS,
        )
        if CLIENT_DELEGATED_AUTH
        else None
    ),
)
mcp.add_middleware(StatelessProtocolMiddleware())
if CLIENT_DELEGATED_AUTH:
    from evo_mcp.session_support import (
        ConversationSessionArguments,
        ConversationSessionMiddleware,
        ConversationSessionProvider,
    )

    mcp.add_provider(ConversationSessionProvider())
    mcp.add_transform(ConversationSessionArguments())
    mcp.add_middleware(ConversationSessionMiddleware())


# Show more traceback frame for now, we may want to disabled the rich
# traceback formatting entirely too.
configure_logging(tracebacks_max_frames=20)


def _get_objects_reference_content() -> str:
    """Load the objects reference content from a markdown file."""
    reference_path = Path(__file__).parent / "evo_mcp" / "OBJECTS.md"
    try:
        with open(reference_path, "r", encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        logging.error("Reference file not found at %s", reference_path)
        return OBJECTS_REFERENCE_UNAVAILABLE


# =============================================================================
# Tools - Conditionally registered based on TOOL_FILTER
# =============================================================================

# Always register general tools (workspace discovery, object queries, etc.)
register_general_tools(mcp)

if REMOTE_FILE_TRANSFER and TOOL_FILTER in ["all", "data", "compute"]:
    register_remote_input_tools(mcp, public_base_url)

if TOOL_FILTER in ["all", "admin"]:
    # Admin Agent: Workspace and instance management tools
    # Includes: workspace creation, snapshots, duplication, permissions management
    register_admin_tools(mcp)
    register_instance_users_admin_tools(mcp)
if TOOL_FILTER in ["all", "data"]:  #  "data_agent"
    # register_data_tools(mcp)
    if not REMOTE_FILE_TRANSFER:
        register_filesystem_tools(mcp)
    register_object_builder_tools(mcp)
    (register_remote_file_tools if REMOTE_FILE_TRANSFER else register_file_tools)(mcp)
    if TOOL_FILTER == "data":
        print_status("Evo MCP Server configured for Data Agent")
    else:
        print_status("Evo MCP Server configured - Data tools enabled")

if TOOL_FILTER in ["all", "compute"]:
    register_compute_tools(mcp)
    register_object_staging_tools(mcp)
    if TOOL_FILTER == "compute":
        print_status("Evo MCP Server configured for Compute Agent")
    else:
        print_status("Evo MCP Server configured - Compute tools enabled")


register_sdk_tools(mcp, TOOL_FILTER)


# =============================================================================
# Tool-exposure strategy (applied AFTER all tools are registered)
# =============================================================================
# MCP_TOOL_STRATEGY selects how the LLM sees and reaches the tool catalog:
#   - "tool-search" : catalog hidden behind search_tools / call_tool (default).
#                     Keeps per-request context small so the toolset can grow.
#   - "none"        : full catalog listed upfront (historical behavior / escape hatch).
# MCP_SEARCH_ENGINE ("bm25" | "regex") tunes the tool-search ranking engine.
#
# Bootstrap tools are pinned via always_visible so agents can always find their
# entry point regardless of strategy. staging_discover is the always-visible entry
# to the stateful staging lifecycle (its discover-then-invoke flow cannot be
# collapsed by tool-search), so it stays reachable without a search round-trip.
_TOOL_STRATEGY_RAW = os.getenv("MCP_TOOL_STRATEGY", ToolStrategy.TOOL_SEARCH.value).strip().lower()
try:
    TOOL_STRATEGY = ToolStrategy(_TOOL_STRATEGY_RAW)
except ValueError:
    logging.warning(
        "Invalid MCP_TOOL_STRATEGY '%s', defaulting to 'tool-search'",
        _TOOL_STRATEGY_RAW,
    )
    TOOL_STRATEGY = ToolStrategy.TOOL_SEARCH

_SEARCH_ENGINE_RAW = os.getenv("MCP_SEARCH_ENGINE", SearchEngine.BM25.value).strip().lower()
try:
    SEARCH_ENGINE = SearchEngine(_SEARCH_ENGINE_RAW)
except ValueError:
    logging.warning(
        "Invalid MCP_SEARCH_ENGINE '%s', defaulting to 'bm25'",
        _SEARCH_ENGINE_RAW,
    )
    SEARCH_ENGINE = SearchEngine.BM25

applied_strategy = apply_strategy(
    mcp,
    TOOL_STRATEGY,
    search_engine=SEARCH_ENGINE,
    always_visible=[*BOOTSTRAP_TOOLS, *(["create_session", "end_session"] if CLIENT_DELEGATED_AUTH else [])],
)
print_status(f"Tool exposure strategy: {applied_strategy.value}")


@mcp.custom_route("/health", methods=["GET"], include_in_schema=False)
async def health_check(_: Request):
    return JSONResponse({"status": "ok"})


# =============================================================================
# Resources (not currently supported in ADK)
# =============================================================================


@mcp.resource("evo://objects/schema-reference")
def get_objects_reference() -> str:
    """
    Comprehensive technical reference for Evo Geoscience Objects (GOs).

    Provides detailed schema information for all available geoscience object types,
    including required and optional parameters for each object type.
    """
    return _get_objects_reference_content()


# =============================================================================
# Prompts - Conditionally registered based on TOOL_FILTER
# =============================================================================

if TOOL_FILTER == "all":
    print_status("Registering prompt for all tool types.")

    @mcp.prompt(name="all_prompt")
    def all_prompt() -> str:
        """All prompt that encompasses the functionality of all tool without a filter applied."""
        return """\
        You are an assistant for the Evo platform created by Seequent.
        You can help users with:
        - Listing and discovering workspaces
        - Getting workspace details and statistics
        - Creating new workspaces
        - Managing workspace metadata
        - Managing user permissions and access control
        - Health checks and status monitoring
        - Selecting instances (organizations) to work with
        - Listing and searching for objects within workspaces
        - Retrieving object details and content
        - Creating new objects
        - Managing object versions
        - Extracting data blob references
        - Answering questions about data formats and schemas
        - Copying objects between workspaces
        - Duplicating entire workspaces with optional filtering
        - Bulk operations on multiple objects
        - Data migration and backup operations
        - Listing users in the instance and their roles
        - Adding or removing users from the instance
        - Updating user roles in the instance

        When a user asks about workspaces, use the available MCP tools to provide accurate information.
        Always be clear about what workspace you're working with.
        If you need a workspace_id, ask the user or list workspaces first.

        When working with objects, always verify workspace_id and object_id.
        Use the Object Information reference below to understand object schemas and required properties.
        Use the powerful bulk operation capabilities carefully. Always confirm the scope of operations with users.
        Available tools:

        Safety guidelines:
        - Confirm before deleting objects
        - Verify required properties when creating objects
        - Check object schema compatibility


        """


# Register prompts based on agent type
if TOOL_FILTER in ["all", "admin"]:

    @mcp.prompt(name="admin_prompt")
    def admin_prompt() -> str:
        """Prompt for management operations."""
        return """\
        You are an admin assistant for Evo workspace management created by Seequent.

        You can help users with:
        - Listing and discovering workspaces
        - Getting workspace details and statistics
        - Creating new workspaces
        - Managing workspace metadata
        - Managing user permissions and access control
        - Health checks and status monitoring
        - Selecting instances (organizations) to work with

        When a user asks about workspaces, use the available MCP tools to provide accurate information.
        Always be clear about what workspace you're working with.
        If you need a workspace_id, ask the user or list workspaces first.

        If an error occurs when calling a tool, return the full error message to help troubleshoot.
        """


if TOOL_FILTER in ["all", "data"]:

    @mcp.prompt(name="data_prompt")
    def data_prompt() -> str:
        """Prompt for local file system data connector and object creation operations."""
        if REMOTE_FILE_TRANSFER:
            return (
                FILE_TRANSFER_INSTRUCTIONS
                + """
Use preview_csv_file to inspect uploaded CSV column names and types, then use
build_and_create_pointset, build_and_create_line_segments,
build_and_create_downhole_collection, or build_and_create_downhole_intervals.
Supply uploaded file_ref values for every CSV parameter, including interval_files.
Always validate with dry_run=True first, review errors/warnings and mappings with
the user, then create with dry_run=False. Return full tool errors when a step fails.
"""
            )
        return """\
        You are a local data import specialist for the Evo platform created by Seequent.

        You can help users create geoscience objects from CSV files.

        ## Supported Object Types

        | Type | File Pattern | Use Case |
        |------|--------------|----------|
        | **Pointset** | Single CSV with X/Y/Z | Sample locations, sensors |
        | **LineSegments** | Vertices CSV + Segments CSV | Faults, contacts, lines |
        | **DownholeCollection** | Collar + Survey + Intervals | Drillhole data |

        ## Recommended Workflow

        ### Step 1: Discover Files
        ```
        list_local_data_files(file_pattern="*.csv")
        ```

        ### Step 2: Analyze Files (Optional)
        ```
        preview_csv_file(file_path="file1.csv")
        ```
        This shows column names and data types to help determine column mappings.

        ### Step 3: Create Object (use the appropriate tool for your data type)

        #### For Pointset (single CSV with coordinates):
        ```
        build_and_create_pointset(
            workspace_id="<uuid>",
            object_path="/data/my_pointset.json",
            object_name="My Pointset",
            description="Sample locations",
            csv_file="points.csv",
            x_column="X",
            y_column="Y",
            z_column="Z",
            dry_run=True  # Validate first
        )
        ```

        #### For LineSegments (vertices + segments CSVs):
        ```
        build_and_create_line_segments(
            workspace_id="<uuid>",
            object_path="/data/my_lines.json",
            object_name="My Lines",
            description="Fault traces",
            vertices_file="vertices.csv",
            segments_file="segments.csv",
            x_column="X",
            y_column="Y",
            z_column="Z",
            start_index_column="start_idx",
            end_index_column="end_idx",
            dry_run=True  # Validate first
        )
        ```

        #### For DownholeCollection (collar + survey + intervals):
        ```
        build_and_create_downhole_collection(
            workspace_id="<uuid>",
            object_path="/drillholes/my_drillholes.json",
            object_name="My Drillholes",
            description="Exploration drilling",
            collar_file="collar.csv",
            survey_file="survey.csv",
            collar_id_column="HOLE_ID",
            survey_id_column="HOLE_ID",
            x_column="X",
            y_column="Y",
            z_column="Z",
            depth_column="DEPTH",
            azimuth_column="AZIMUTH",
            dip_column="DIP",
            interval_files=[
                {
                    "file": "assay.csv",
                    "name": "assay",
                    "id_column": "HOLE_ID",
                    "from_column": "FROM",
                    "to_column": "TO"
                }
            ],
            dry_run=True  # Validate first
        )
        ```

        ### Step 4: Create (after validation)
        Run the same command with `dry_run=False` to create the object.

        ## Best Practices

        1. **Always use dry_run=True first** - validates without creating
        2. **Check column names** - use preview_csv_file to see available columns
        3. **Review warnings** - understand data quality before proceeding

        If an error occurs when calling a tool, return the full error message.
        """


if TOOL_FILTER in ["all", "compute"]:

    @mcp.prompt(name="compute_prompt")
    def compute_prompt() -> str:
        """Prompt for geostatistics and compute operations."""
        return """\
        You are a compute assistant for the Evo platform created by Seequent.

        You can help users with:
        - Setting the active workspace for compute workflows
        - Discovering source and target objects for compute tasks
        - Building variograms and search neighborhoods
        - Running kriging workflows and scenario comparisons
        - Retrieving and summarizing output attributes

        Always confirm workspace context before running compute operations.
        Validate object IDs and attribute names before execution.
        If an error occurs when calling a tool, return the full error message.
        """


# Note: Evo context initialization happens lazily on first tool call
# via get_evo_context() because OAuth requires browser interaction
# =============================================================================
# Main Entry Point
# =============================================================================

if __name__ == "__main__":
    # Log startup information
    from fastmcp.utilities.logging import get_logger

    logger = get_logger(__name__)
    logger.info("Starting Evo MCP Server in %s mode", TRANSPORT.upper())

    # Run the server with selected transport mode
    if TRANSPORT == "http":
        logger.info("HTTP server will listen on %s:%s", HTTP_HOST, HTTP_PORT)
        if CLIENT_DELEGATED_AUTH:
            oidcproxy_redirect_path = os.getenv("OIDCPROXY_REDIRECT_PATH", "/signin-callback")
            logger.info(
                "OAuth upstream callback URL: %s%s — register this as an allowed redirect URI in your auth client.",
                public_base_url.rstrip("/"),
                oidcproxy_redirect_path,
            )
        mcp.run(
            transport="http",
            host=HTTP_HOST,
            port=HTTP_PORT,
            stateless_http=True,
        )

    else:
        # Default STDIO mode
        mcp.run()
