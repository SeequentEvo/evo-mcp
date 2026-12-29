# SPDX-FileCopyrightText: 2026 Bentley Systems, Incorporated
#
# SPDX-License-Identifier: Apache-2.0

"""Exercise the real server mode wiring in isolated interpreters."""

import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("tool_filter", "delegated", "transfer_flag"),
    [
        ("all", False, "true"),
        ("data", False, "true"),
        ("compute", False, "true"),
        ("all", True, None),
        ("all", True, "false"),
    ],
    ids=["hosted-all", "hosted-data", "hosted-compute", "delegated-unset", "delegated-false"],
)
def test_hosted_catalog_has_binary_input_and_no_local_filesystem_tools(tool_filter, delegated, transfer_flag, tmp_path):
    source = Path(__file__).resolve().parents[1] / "src"
    script = """
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastmcp import Client
from fastmcp.server.auth.oidc_proxy import OIDCConfiguration

from evo_mcp.client_auth import SilentAuthOIDCProxy
from evo_mcp.file_transfer import FileTransferError, FileTransfers, resolve_input_path

configuration = OIDCConfiguration(
    issuer="https://ims.example",
    authorization_endpoint="https://ims.example/authorize",
    token_endpoint="https://ims.example/token",
    jwks_uri="https://ims.example/jwks",
    response_types_supported=["code"],
    subject_types_supported=["public"],
    id_token_signing_alg_values_supported=["RS256"],
)
with patch.object(SilentAuthOIDCProxy, "get_oidc_configuration", return_value=configuration):
    import mcp_tools

async def check():
    async with Client(mcp_tools.mcp) as client:
        assert (await client.list_tools())
    tools = {tool.name: tool for tool in await mcp_tools.mcp.list_tools()}
    assert 'prepare_file_upload' in tools
    assert 'preview_csv_file' in tools
    assert 'configure_local_data_directory' not in tools
    assert 'list_local_data_files' not in tools
    assert 'original bytes' in mcp_tools.SERVER_INSTRUCTIONS
    if mcp_tools.TOOL_FILTER in ('all', 'data'):
        assert 'file_ref' in tools['upload_file'].parameters['properties']
        assert 'local_file_path' not in tools['upload_file'].parameters['properties']
        assert 'local_filename' not in tools['download_file'].parameters['properties']
        assert 'content_base64' not in tools['upload_file'].parameters['properties']
        assert 'file_ref' in mcp_tools.data_prompt()
    if mcp_tools.TOOL_FILTER in ('all', 'compute'):
        assert 'staging_create_object' in tools
    if mcp_tools.CLIENT_DELEGATED_AUTH:
        assert 'session_id' in tools['prepare_file_upload'].parameters['required']
        context = SimpleNamespace(file_transfers=FileTransfers(Path("transfer-test")))
        with patch("evo_mcp.context.get_evo_context", new=AsyncMock(return_value=context)):
            try:
                await resolve_input_path("input.csv")
            except FileTransferError:
                pass
            else:
                raise AssertionError("Delegated input unexpectedly resolved a local path")

asyncio.run(check())
"""
    environment = {
        **os.environ,
        "PYTHONPATH": str(source),
        "PYTHON_DOTENV_DISABLED": "1",
        "MCP_TRANSPORT": "http",
        "CLIENT_DELEGATED_AUTH": "true" if delegated else "false",
        "AUTH_METHOD": "native_app",
        "EVO_CLIENT_ID": "evo-client",
        "EVO_MCP_JWT_SIGNING_KEY": secrets.token_hex(32) if delegated else "",
        "MCP_TOOL_FILTER": tool_filter,
        "MCP_TOOL_STRATEGY": "none",
        "EVO_MCP_STATE_DIR": str(tmp_path),
        "EVO_MCP_CACHE_DIR": str(tmp_path / "cache"),
        "FASTMCP_HOME": str(tmp_path / "fastmcp"),
    }
    if transfer_flag is None:
        environment.pop("EVO_MCP_REMOTE_FILE_TRANSFER", None)
    else:
        environment["EVO_MCP_REMOTE_FILE_TRANSFER"] = transfer_flag
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
