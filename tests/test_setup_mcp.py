# SPDX-FileCopyrightText: 2026 Bentley Systems, Incorporated
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "setup_mcp.py"
spec = importlib.util.spec_from_file_location("setup_mcp", SCRIPT_PATH)
if spec is None or spec.loader is None:
    raise RuntimeError(f"Unable to load setup module from {SCRIPT_PATH}")
setup = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = setup
spec.loader.exec_module(setup)


@pytest.mark.parametrize("choice", sorted(setup.CLIENT_CHOICES))
def test_stdio_config_starts_checkout_through_locked_uv(tmp_path, choice):
    client = setup.CLIENT_CHOICES[choice]
    uv = str(tmp_path / "bin" / "uv")

    top_level_key, entry = setup.build_config_entry(client, "stdio", uv, setup.build_launch_args(tmp_path), {})

    expected_args = ["run", "--locked", "--project", str(tmp_path), "python", str(tmp_path / "src" / "mcp_tools.py")]
    if client.client_type == "cursor":
        assert (top_level_key, entry) == ("mcpServers", {"command": uv, "args": expected_args})
    else:
        assert (top_level_key, entry) == ("servers", {"type": "stdio", "command": uv, "args": expected_args})


def test_http_start_runs_locked_launch_in_checkout(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("MCP_TRANSPORT=http\nMCP_HTTP_HOST=localhost\nMCP_HTTP_PORT=5001\n")
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(setup.subprocess, "run", run)
    uv = str(tmp_path / "bin" / "uv")
    launch_args = setup.build_launch_args(tmp_path)

    assert setup.start_http_server(uv, launch_args, tmp_path) == 0

    [(command, kwargs)] = calls
    assert command == [uv, *launch_args]
    assert kwargs["cwd"] == str(tmp_path)
    assert kwargs["env"]["MCP_TRANSPORT"] == "http"
    assert kwargs["env"]["MCP_HTTP_PORT"] == "5001"


def test_resolve_uv_executable_accepts_only_uv(monkeypatch, tmp_path):
    assert setup.resolve_uv_executable(sys.executable) is None
    assert setup.resolve_uv_executable(str(tmp_path / "missing-uv")) is None
    assert setup.resolve_uv_executable("") is None

    uv_path = tmp_path / "bin" / "uv"
    monkeypatch.setattr(setup.shutil, "which", lambda name: str(uv_path) if name == "uv" else None)
    monkeypatch.setattr(
        setup.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, stdout="uv 0.9.7 (test)\n"),
    )

    assert setup.resolve_uv_executable("uv") == str(uv_path)
