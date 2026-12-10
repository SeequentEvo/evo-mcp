# SPDX-FileCopyrightText: 2026 Bentley Systems, Incorporated
#
# SPDX-License-Identifier: Apache-2.0

"""
MCP Tools for Evo SDK operations.
"""

from evo_mcp.sdk_tools import register_sdk_tools

from .admin_tools import register_admin_tools
from .compute_tools import register_compute_tools
from .file_tools import register_file_tools
from .filesystem_tools import register_filesystem_tools
from .general_tools import register_general_tools
from .instance_users_admin_tools import register_instance_users_admin_tools
from .object_build_tools import register_object_builder_tools
from .object_staging_tools import register_object_staging_tools
from .remote_file_tools import register_remote_file_tools

__all__ = [
    "register_admin_tools",
    "register_compute_tools",
    "register_file_tools",
    "register_filesystem_tools",
    "register_general_tools",
    "register_instance_users_admin_tools",
    "register_object_builder_tools",
    "register_object_staging_tools",
    "register_remote_file_tools",
    "register_sdk_tools",
]
