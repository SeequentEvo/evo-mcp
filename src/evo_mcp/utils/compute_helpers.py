# SPDX-FileCopyrightText: 2026 Bentley Systems, Incorporated
#
# SPDX-License-Identifier: Apache-2.0

"""Thin adapters between compute tools and evo-compute, which owns task validation and output checks."""

import asyncio
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from evo.common import StaticContext
from evo.compute.tasks import run as run_compute
from evo.compute.tasks.geostatistics.conditioned_simulator import ConSimParameters
from evo.compute.tasks.geostatistics.idw import IDWParameters
from evo.compute.tasks.geostatistics.knn import KNNParameters
from evo.compute.tasks.geostatistics.kriging import KrigingParameters
from evo.objects import ObjectReference
from evo.objects.typed import object_from_uuid
from evo.widgets import format_task_result_with_target
from fastmcp import Context
from pydantic import BaseModel

from evo_mcp.context import get_evo_context
from evo_mcp.utils.compute_params import ConSimBuildParams, IDWBuildParams, KNNBuildParams, KrigingBuildParams
from evo_mcp.utils.tool_support import MCPFeedback, build_links_from_metadata, get_workspace_environment

_REFERENCE_FIELDS = ("variogram", "source_object", "target_object", "variogram_model")


async def _workspace(workspace_id: str) -> tuple[Any, StaticContext]:
    environment = await get_workspace_environment(workspace_id)
    evo_context = await get_evo_context()
    return environment, StaticContext.from_environment(environment, evo_context.connector)


async def _load_objects(workspace_id: str, *object_ids: str) -> list[Any]:
    _, context = await _workspace(workspace_id)
    return await asyncio.gather(*(object_from_uuid(context, object_id) for object_id in object_ids))


def _settings(params: BaseModel, sdk_model: type[BaseModel]) -> dict[str, Any]:
    """SDK options the caller set, plus required ones with an MCP default; the SDK defaults the rest."""
    sdk_fields = sdk_model.model_fields
    return {
        name: getattr(params, name)
        for name in type(params).model_fields
        if name in sdk_fields and (name in params.model_fields_set or sdk_fields[name].is_required())
    }


def _payload(parameters: BaseModel) -> dict[str, Any]:
    return parameters.model_dump(mode="json", by_alias=True, exclude_none=True)


def _estimation_payload(
    sdk_model: type[BaseModel], params: Any, source: Any, target: Any, **objects: Any
) -> dict[str, Any]:
    parameters = sdk_model(
        **_settings(params, sdk_model),
        source=source.attributes[params.point_set_attribute],
        target=target.attributes[params.target_attribute],
        **objects,
    )
    return _payload(parameters)


async def build_kriging_parameters(workspace_id: str, params: KrigingBuildParams) -> dict[str, Any]:
    """Resolve published objects and return the kriging payload the SDK would submit."""
    source, target, variogram = await _load_objects(
        workspace_id, params.point_set_object_id, params.target_object_id, params.variogram_object_id
    )
    return _estimation_payload(KrigingParameters, params, source, target, variogram=variogram)


async def build_idw_parameters(workspace_id: str, params: IDWBuildParams) -> dict[str, Any]:
    """Resolve published objects and return the IDW payload the SDK would submit."""
    source, target = await _load_objects(workspace_id, params.point_set_object_id, params.target_object_id)
    return _estimation_payload(IDWParameters, params, source, target)


async def build_knn_parameters(workspace_id: str, params: KNNBuildParams) -> dict[str, Any]:
    """Resolve published objects and return the KNN payload the SDK would submit."""
    source, target = await _load_objects(workspace_id, params.point_set_object_id, params.target_object_id)
    return _estimation_payload(KNNParameters, params, source, target)


async def build_consim_parameters(workspace_id: str, params: ConSimBuildParams) -> dict[str, Any]:
    """Resolve published objects and return the ConSim payload the SDK would submit."""
    source, target, variogram = await _load_objects(
        workspace_id, params.point_set_object_id, params.target_object_id, params.variogram_object_id
    )
    settings = _settings(params, ConSimParameters)
    if (distribution := params.distribution) is not None:
        weights = distribution.weights_attribute
        settings["distribution"] = {
            "weights": None if weights is None else source.attributes[weights],
            "tail_extrapolation": distribution.tail_extrapolation,
        }
    parameters = ConSimParameters(
        source_object=source,
        source_attribute=source.attributes[params.point_set_attribute],
        target_object=target,
        variogram_model=variogram,
        **settings,
    )
    return _payload(parameters)


def _object_references(scenario: BaseModel) -> list[str]:
    sides = (getattr(scenario, "source", None), getattr(scenario, "target", None))
    references = [side.object for side in sides if side is not None]
    references += [value for name in _REFERENCE_FIELDS if isinstance(value := getattr(scenario, name, None), str)]
    return references


def _check_workspace_scope(environment: Any, scenario: BaseModel) -> None:
    expected = (
        urlsplit(str(environment.hub_url)).netloc.lower(),
        UUID(str(environment.org_id)),
        UUID(str(environment.workspace_id)),
    )
    for reference in _object_references(scenario):
        parsed = ObjectReference(reference)
        if (urlsplit(parsed.hub_url).netloc.lower(), parsed.org_id, parsed.workspace_id) != expected:
            raise ValueError(
                f"Object reference '{reference}' is outside workspace {environment.workspace_id}. "
                "Rebuild the scenario for this workspace."
            )


def _format_result(result: Any, environment: Any) -> dict[str, Any]:
    object_id = str(ObjectReference(result.target_reference).object_id)
    presentation = {
        "html": format_task_result_with_target(result),
        **build_links_from_metadata(environment, object_id),
    }
    if dashboard_url := getattr(result, "dashboard_url", None):
        presentation["dashboard_url"] = dashboard_url
    response: dict[str, Any] = {"status": "success"}
    if message := getattr(result, "message", None):
        response["message"] = message
    target = getattr(result, "target", None) or result._target  # evo-compute < 0.3.0 keeps it private
    response["target"] = {
        **target.model_dump(mode="json", exclude_none=True),
        "locator": {
            "org_id": str(environment.org_id),
            "workspace_id": str(environment.workspace_id),
            "object_id": object_id,
            "hub_url": environment.hub_url,
        },
    }
    response["presentation"] = presentation
    for name in ("validation_summary", "validation_report"):
        if (value := getattr(result, name, None)) is not None:
            response[name] = value.model_dump(mode="json")
    return response


async def run_scenarios(workspace_id: str, scenarios: list[BaseModel], ctx: Context) -> dict[str, Any]:
    """Run scenarios in parallel and return their results in input order."""
    environment, context = await _workspace(workspace_id)
    for scenario in scenarios:
        _check_workspace_scope(environment, scenario)
    results = await run_compute(context, scenarios, preview=True, fb=MCPFeedback(ctx))
    return {
        "status": "success",
        "scenarios_completed": len(results),
        "results": [_format_result(result, environment) for result in results],
    }
