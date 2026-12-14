# SPDX-FileCopyrightText: 2026 Bentley Systems, Incorporated
#
# SPDX-License-Identifier: Apache-2.0

"""MCP tool registration for compute tasks."""

from typing import Annotated, Any

from evo.compute.tasks.geostatistics.idw import IDWParameters
from evo.compute.tasks.geostatistics.knn import KNNParameters
from evo.compute.tasks.geostatistics.kriging import KrigingParameters
from fastmcp import Context
from pydantic import Field

from evo_mcp.utils.compute_helpers import (
    build_idw_parameters,
    build_knn_parameters,
    build_kriging_parameters,
    run_scenarios,
)
from evo_mcp.utils.compute_params import FromBuildOutput, IDWBuildParams, KNNBuildParams, KrigingBuildParams


def register_compute_tools(mcp) -> None:
    """Register compute-related tools with the FastMCP server."""

    @mcp.tool()
    async def kriging_build_parameters(
        workspace_id: str,
        params: KrigingBuildParams,
    ) -> dict[str, Any]:
        """Build a validated kriging payload from primitive inputs.

        Drillhole limits in the neighborhood need a DownholeIntervals source.

        Args:
            workspace_id: Workspace UUID where the task should run.
            params: Kriging build parameters including source, target, variogram,
                neighborhood, kriging method, and optional filters, discretization, or diagnostics.

        Returns:
            A validated payload object suitable for kriging_run.
        """
        return await build_kriging_parameters(workspace_id, params)

    @mcp.tool()
    async def idw_build_parameters(workspace_id: str, params: IDWBuildParams) -> dict[str, Any]:
        """Build validated inverse distance weighting (IDW) parameters for idw_run.

        Resolve the existing source and target objects, select nearby samples
        using the search neighborhood, and configure distance-weighting power.
        Drillhole limits in the neighborhood need a DownholeIntervals source.
        No variogram is required. This step does not execute estimation.
        """
        return await build_idw_parameters(workspace_id, params)

    @mcp.tool()
    async def knn_build_parameters(workspace_id: str, params: KNNBuildParams) -> dict[str, Any]:
        """Build validated k-nearest neighbor (KNN) parameters for knn_run.

        KNN estimates the arithmetic mean of accepted neighbors within the
        search ellipsoid. neighborhood.max_samples sets the maximum neighbor count;
        fewer may be used depending on sample availability and search limits.
        Drillhole limits in the neighborhood need a DownholeIntervals source.
        No variogram or weighting power is required. Does not run estimation.
        """
        return await build_knn_parameters(workspace_id, params)

    @mcp.tool()
    async def knn_run(
        workspace_id: str,
        scenarios: Annotated[list[Annotated[KNNParameters, FromBuildOutput]], Field(min_length=1)],
        ctx: Context,
    ) -> dict[str, Any]:
        """Run k-nearest neighbor (KNN) estimation scenarios in parallel.

        Accept payloads from knn_build_parameters and average accepted nearby
        samples with equal weights. Give each scenario its own target
        attribute. Writes target attributes and returns output references and
        viewer links in input order, reporting progress.
        """
        return await run_scenarios(workspace_id, scenarios, ctx)

    @mcp.tool()
    async def idw_run(
        workspace_id: str,
        scenarios: Annotated[list[Annotated[IDWParameters, FromBuildOutput]], Field(min_length=1)],
        ctx: Context,
    ) -> dict[str, Any]:
        """Run inverse distance weighting (IDW) estimation scenarios in parallel.

        Accept payloads from idw_build_parameters. Give each scenario its own
        target attribute. Estimates create or update attributes on the
        published target objects. Returns output references and viewer links
        in input order, with progress reported while running.
        """
        return await run_scenarios(workspace_id, scenarios, ctx)

    @mcp.tool()
    async def kriging_run(
        workspace_id: str,
        scenarios: Annotated[list[Annotated[KrigingParameters, FromBuildOutput]], Field(min_length=1)],
        ctx: Context,
    ) -> dict[str, Any]:
        """Run one or more kriging compute tasks in parallel.

        Give each scenario its own target attribute.

        Args:
            workspace_id: Workspace UUID where all tasks should run.
            scenarios: List of KrigingParameters objects, as built by kriging_build_parameters.

        Returns:
            A list of result summaries in the same order as the input scenarios.
        """
        return await run_scenarios(workspace_id, scenarios, ctx)
