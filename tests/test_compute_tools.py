# SPDX-FileCopyrightText: 2026 Bentley Systems, Incorporated
#
# SPDX-License-Identifier: Apache-2.0

"""Compute tools adapt MCP inputs to evo-compute; task validation itself is covered by the SDK's tests."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import jsonschema
import pytest
from evo.compute.client import JobClient
from evo.compute.tasks import common as compute_common
from evo.compute.tasks.geostatistics.conditioned_simulator import ConSimParameters
from evo.compute.tasks.geostatistics.idw import IDWParameters
from evo.compute.tasks.geostatistics.knn import KNNParameters
from evo.compute.tasks.geostatistics.kriging import KrigingParameters
from evo.objects.typed import Attribute, DownholeIntervals, PendingAttribute, PointSet, Regular3DGrid, Variogram
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.exceptions import ValidationError as InvalidArguments

from evo_mcp.tools.compute_tools import register_compute_tools
from evo_mcp.utils import compute_helpers
from evo_mcp.utils.compute_params import ConSimBuildParams, IDWBuildParams, KNNBuildParams, KrigingBuildParams
from evo_mcp.utils.tool_support import MCPFeedback

HUB_URL = "https://api.test.evo.seequent.net"
ORG_ID = "00000000-0000-0000-0000-000000000005"
WORKSPACE_ID = "00000000-0000-0000-0000-000000000004"
OTHER_WORKSPACE_ID = "00000000-0000-0000-0000-0000000000ff"
TARGET_ID = "00000000-0000-0000-0000-000000000001"
SOURCE_ID = "00000000-0000-0000-0000-000000000002"
VARIOGRAM_ID = "00000000-0000-0000-0000-000000000003"
SCHEMA_ID = "/objects/regular-3d-grid/1.0.0/regular-3d-grid.schema.json"
ESTIMATION_TOOLS = ["kriging", "idw", "knn"]
ALL_TOOLS = [*ESTIMATION_TOOLS, "consim"]
ROTATION = {"dip_azimuth": 45.0, "dip": 30.0, "pitch": 10.0}
needs_evo_compute_0_3 = pytest.mark.skipif(
    not hasattr(compute_common, "TaskParameters"), reason="SDK checks arrive in evo-compute 0.3.0"
)


def object_url(object_id: str) -> str:
    return f"{HUB_URL}/geoscience-object/orgs/{ORG_ID}/workspaces/{WORKSPACE_ID}/objects/{object_id}"


class FakeAttributes:
    """Mirrors evo-objects: unknown names resolve to pending attributes."""

    def __init__(self, obj: Any, schema_path: str) -> None:
        self._obj = obj
        self._context = SimpleNamespace(root_model=obj)
        self._schema_path = schema_path
        self._existing: dict[str, Any] = {}

    def add(self, name: str) -> None:
        attribute = MagicMock(spec=Attribute)
        attribute.name = name
        attribute.key = f"{name}-key"
        attribute.exists = True
        attribute._obj = self._obj
        attribute._context = SimpleNamespace(schema_path=self._schema_path, root_model=self._obj)
        self._existing[name] = attribute

    def __getitem__(self, name: str) -> Any:
        return self._existing.get(name) or PendingAttribute(self, name)

    def __iter__(self):
        return iter(self._existing.values())


def fake_object(cls: type, object_id: str, schema_path: str = "attributes", *attributes: str) -> Any:
    obj = MagicMock(spec=cls)
    obj.metadata.url = object_url(object_id)
    obj.attributes = FakeAttributes(obj, schema_path)
    for name in attributes:
        obj.attributes.add(name)
    return obj


def result_attribute(name: str) -> dict[str, str]:
    return {"reference": f"cell_attributes[?name=='{name}']", "name": name}


def job_result(parameters: dict[str, Any]) -> dict[str, Any]:
    if "target_object" in parameters:
        return {
            "target": {
                "reference": parameters["target_object"],
                "name": "Simulation grid",
                "schema_id": SCHEMA_ID,
                "summary_attributes": {name: result_attribute(name) for name in ("mean", "variance", "min", "max")},
                "simulations": result_attribute("realizations"),
            },
            "validation_summary": {"reference_mean": 1.0, "mean": 1.01},
            "validation_report": {"reference": "https://example.test/report.pdf", "name": "Validation report"},
            "links": {"dashboard": "https://example.test/dashboard"},
        }
    target = parameters["target"]
    name = target["attribute"].get("name", "estimate")
    return {
        "message": "Estimation complete",
        "target": {
            "reference": target["object"],
            "name": "Target grid",
            "schema_id": SCHEMA_ID,
            "attribute": result_attribute(name),
        },
    }


@pytest.fixture
def compute(monkeypatch):
    environment = SimpleNamespace(org_id=ORG_ID, workspace_id=WORKSPACE_ID, hub_url=HUB_URL)
    context = MagicMock()
    objects = {
        SOURCE_ID: fake_object(PointSet, SOURCE_ID, "locations.attributes", "grade"),
        TARGET_ID: fake_object(Regular3DGrid, TARGET_ID, "cell_attributes", "domain"),
        VARIOGRAM_ID: fake_object(Variogram, VARIOGRAM_ID),
    }

    async def submit(*, parameters, result_type, **_):
        return SimpleNamespace(
            wait_for_results=AsyncMock(return_value=result_type.model_validate(job_result(parameters)))
        )

    submit_job = AsyncMock(side_effect=submit)
    resolve = AsyncMock(side_effect=lambda _context, object_id: objects[object_id])
    monkeypatch.setattr(compute_helpers, "get_workspace_environment", AsyncMock(return_value=environment))
    monkeypatch.setattr(compute_helpers, "get_evo_context", AsyncMock(return_value=SimpleNamespace(connector=object())))
    monkeypatch.setattr(compute_helpers.StaticContext, "from_environment", MagicMock(return_value=context))
    monkeypatch.setattr(compute_helpers, "object_from_uuid", resolve)
    monkeypatch.setattr(compute_helpers, "format_task_result_with_target", lambda result: "<div>Result</div>")
    monkeypatch.setattr(JobClient, "submit", submit_job)
    server = FastMCP("compute-test")
    register_compute_tools(server)
    return SimpleNamespace(server=server, context=context, objects=objects, resolve=resolve, submit=submit_job)


def build_inputs(tool: str, **overrides: Any) -> dict[str, Any]:
    inputs = {
        "target_object_id": TARGET_ID,
        "point_set_object_id": SOURCE_ID,
        "point_set_attribute": "grade",
        "neighborhood": {
            "ellipsoid": {"ellipsoid_ranges": {"major": 100, "semi_major": 75, "minor": 50}},
            "max_samples": 20,
        },
    }
    if tool != "consim":
        inputs["target_attribute"] = "estimate"
    if tool in ("kriging", "consim"):
        inputs["variogram_object_id"] = VARIOGRAM_ID
    return {**inputs, **overrides}


async def build(compute, tool: str, params: dict[str, Any]) -> dict[str, Any]:
    result = await compute.server.call_tool(
        f"{tool}_build_parameters", {"workspace_id": WORKSPACE_ID, "params": params}
    )
    return result.structured_content


async def run(compute, tool: str, scenarios: list[dict[str, Any]]) -> dict[str, Any]:
    result = await compute.server.call_tool(f"{tool}_run", {"workspace_id": WORKSPACE_ID, "scenarios": scenarios})
    return result.structured_content


@needs_evo_compute_0_3
@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ESTIMATION_TOOLS)
async def test_run_submits_the_built_payload_unchanged(compute, tool):
    filters = {
        "source_filter": {"where": {"attribute": "grade", "operator": "greater_than", "threshold": 0}},
        "target_filter": {"where": {"attribute": "domain", "operator": "in", "values": ["ore"]}},
    }
    inputs = build_inputs(tool, **filters)
    inputs["neighborhood"]["ellipsoid"]["rotation"] = ROTATION

    built = await build(compute, tool, inputs)
    assert built["source"]["filter"]["where"]["attribute"] == "locations.attributes[?key=='grade-key']"
    assert built["target"]["filter"]["where"]["attribute"] == "cell_attributes[?key=='domain-key']"
    assert built["target"]["attribute"] == {"operation": "create", "name": "estimate"}
    assert built["neighborhood"]["ellipsoid"]["rotation"] == ROTATION

    result = await run(compute, tool, [deepcopy(built)])

    request = compute.submit.call_args.kwargs
    assert request["parameters"] == built
    assert request["topic"] == "geostatistics"
    assert request["task"] == tool
    assert request["preview"] is True
    assert request["connector"] is compute.context.get_connector.return_value
    assert result["status"] == "success"
    assert result["scenarios_completed"] == 1
    output = result["results"][0]
    assert output["message"] == "Estimation complete"
    assert output["target"]["attribute"]["name"] == "estimate"
    assert output["target"]["locator"] == {
        "org_id": ORG_ID,
        "workspace_id": WORKSPACE_ID,
        "object_id": TARGET_ID,
        "hub_url": HUB_URL,
    }
    assert output["presentation"]["html"] == "<div>Result</div>"
    assert output["presentation"]["portal_url"]
    assert output["presentation"]["viewer_url"]


@needs_evo_compute_0_3
@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ALL_TOOLS)
async def test_run_schema_accepts_the_built_payload(compute, tool):
    target_filter = {"where": {"attribute": "domain", "operator": "in", "values": ["ore"]}}
    filter_field = "filter" if tool == "consim" else "target_filter"
    built = await build(compute, tool, build_inputs(tool, **{filter_field: target_filter}))
    schemas = {item.name: item.parameters for item in await compute.server.list_tools()}

    validator = jsonschema.Draft202012Validator(schemas[f"{tool}_run"])

    assert validator.is_valid({"workspace_id": WORKSPACE_ID, "scenarios": [built]})


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ESTIMATION_TOOLS)
async def test_run_keeps_the_filters_and_diagnostics_nested_in_build_output(compute, tool):
    built = await build(compute, tool, build_inputs(tool))
    built["source"]["filter"] = {
        "where": {
            "type": "condition",
            "attribute": built["source"]["attribute"],
            "operator": "greater_than",
            "threshold": 0,
        }
    }
    built["target"]["filter"] = {
        "where": {
            "type": "condition",
            "attribute": "cell_attributes[?key=='domain-key']",
            "operator": "in",
            "values": ["ore"],
        }
    }
    if tool == "kriging":
        built["target"]["diagnostics"] = {"kriging_variance": {"operation": "create", "name": "variance"}}

    await run(compute, tool, [built])

    submitted = compute.submit.call_args.kwargs["parameters"]
    assert submitted["source"]["filter"]["where"]["threshold"] == 0
    assert submitted["target"]["filter"]["where"]["values"] == ["ore"]
    if tool == "kriging":
        assert submitted["target"]["diagnostics"]["kriging_variance"]["name"] == "variance"


@pytest.mark.asyncio
async def test_kriging_build_accepts_legacy_search_and_method_names(compute):
    inputs = build_inputs("kriging", method={"type": "simple", "mean": 2.5})
    inputs["search"] = inputs.pop("neighborhood")

    built = await build(compute, "kriging", inputs)

    assert built["kriging_method"] == {"type": "simple", "mean": 2.5}
    assert built["neighborhood"]["max_samples"] == 20
    assert "search" not in built and "method" not in built


@pytest.mark.parametrize(
    ("build_params", "sdk_model", "objects"),
    [
        (KrigingBuildParams, KrigingParameters, {"source", "target", "variogram"}),
        (IDWBuildParams, IDWParameters, {"source", "target"}),
        (KNNBuildParams, KNNParameters, {"source", "target"}),
        (
            ConSimBuildParams,
            ConSimParameters,
            {"source_object", "source_attribute", "target_object", "variogram_model"},
        ),
    ],
)
def test_build_inputs_offer_every_sdk_option(build_params, sdk_model, objects):
    assert set(sdk_model.model_fields) - objects <= set(build_params.model_fields)


@pytest.mark.asyncio
async def test_idw_build_defaults_power_to_two(compute):
    built = await build(compute, "idw", build_inputs("idw"))

    assert built["power"] == 2.0


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ESTIMATION_TOOLS)
async def test_build_updates_an_existing_target_attribute(compute, tool):
    compute.objects[TARGET_ID].attributes.add("estimate")

    built = await build(compute, tool, build_inputs(tool))

    assert built["target"]["attribute"] == {"operation": "update", "reference": "cell_attributes[?key=='estimate-key']"}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ESTIMATION_TOOLS)
@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"point_set_attribute": "missing"}, "'missing' does not exist"),
        pytest.param(
            {"target_filter": {"where": {"attribute": "missing", "operator": "in", "values": [1]}}},
            "'missing' does not exist",
            marks=needs_evo_compute_0_3,
        ),
        pytest.param(
            {
                "neighborhood": {
                    "ellipsoid": {"ellipsoid_ranges": {"major": 100, "semi_major": 75, "minor": 50}},
                    "max_samples": 20,
                    "max_drillholes": 4,
                }
            },
            "DownholeIntervals",
            marks=needs_evo_compute_0_3,
        ),
    ],
)
async def test_build_reports_sdk_validation_errors(compute, tool, overrides, error):
    with pytest.raises(ToolError, match=error):
        await build(compute, tool, build_inputs(tool, **overrides))
    compute.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_build_accepts_drillhole_limits_for_downhole_intervals(compute):
    compute.objects[SOURCE_ID] = fake_object(DownholeIntervals, SOURCE_ID, "intervals.attributes", "grade")
    inputs = build_inputs("idw")
    inputs["neighborhood"]["max_drillholes"] = 4

    built = await build(compute, "idw", inputs)

    assert built["source"]["attribute"] == "intervals.attributes[?key=='grade-key']"
    assert built["neighborhood"]["max_drillholes"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ESTIMATION_TOOLS)
@pytest.mark.parametrize("field", ["point_set_attribute", "target_attribute"])
async def test_build_rejects_blank_attribute_names(compute, tool, field):
    with pytest.raises(InvalidArguments, match=field):
        await build(compute, tool, build_inputs(tool, **{field: "   "}))
    compute.resolve.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["power", "variogram_object_id", "kriging_method", "block_discretization"])
async def test_knn_build_rejects_options_it_does_not_use(compute, field):
    with pytest.raises(InvalidArguments, match=field):
        await build(compute, "knn", build_inputs("knn", **{field: "unsupported"}))
    compute.resolve.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ESTIMATION_TOOLS)
async def test_build_rejects_unknown_inputs(compute, tool):
    with pytest.raises(InvalidArguments, match="block_discretisation"):
        await build(compute, tool, build_inputs(tool, block_discretisation={"nx": 2, "ny": 2, "nz": 2}))
    compute.resolve.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "field"),
    [(tool, field) for tool in ESTIMATION_TOOLS for field in ("source", "target")] + [("kriging", "variogram")],
)
@pytest.mark.parametrize("move", [(WORKSPACE_ID, OTHER_WORKSPACE_ID), ("api.test", "api.other")])
async def test_run_rejects_objects_outside_the_workspace(compute, tool, field, move):
    built = await build(compute, tool, build_inputs(tool))
    if field == "variogram":
        built["variogram"] = built["variogram"].replace(*move)
    else:
        built[field]["object"] = built[field]["object"].replace(*move)

    with pytest.raises(ToolError, match="outside workspace"):
        await run(compute, tool, [built])
    compute.submit.assert_not_awaited()


@needs_evo_compute_0_3
@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ESTIMATION_TOOLS)
async def test_run_rejects_scenarios_writing_the_same_attribute(compute, tool):
    built = await build(compute, tool, build_inputs(tool))
    duplicate = deepcopy(built)
    duplicate["target"]["object"] += "?version=2"

    with pytest.raises(ToolError, match="Output collision"):
        await run(compute, tool, [built, duplicate])
    compute.submit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ALL_TOOLS)
@pytest.mark.parametrize(
    ("path", "value"),
    [pytest.param(("unexpected",), 1, marks=needs_evo_compute_0_3), (("neighborhood", "max_samples"), 0)],
)
async def test_run_validates_payloads_with_the_sdk_models(compute, tool, path, value):
    built = await build(compute, tool, build_inputs(tool))
    container = built
    for key in path[:-1]:
        container = container[key]
    container[path[-1]] = value

    with pytest.raises(InvalidArguments):
        await run(compute, tool, [built])
    compute.submit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ALL_TOOLS)
async def test_run_requires_a_scenario(compute, tool):
    with pytest.raises(InvalidArguments):
        await run(compute, tool, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ESTIMATION_TOOLS)
async def test_run_returns_results_in_scenario_order(compute, tool):
    first = await build(compute, tool, build_inputs(tool))
    second = await build(compute, tool, build_inputs(tool, target_attribute="estimate_two"))

    result = await run(compute, tool, [first, second])

    assert [item["target"]["attribute"]["name"] for item in result["results"]] == ["estimate", "estimate_two"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ALL_TOOLS)
async def test_run_reports_compute_errors(compute, tool):
    built = await build(compute, tool, build_inputs(tool))
    compute.submit.side_effect = RuntimeError("Compute service unavailable")

    with pytest.raises(ToolError, match="Compute service unavailable"):
        await run(compute, tool, [built])


@needs_evo_compute_0_3
@pytest.mark.asyncio
async def test_consim_run_submits_the_built_payload_unchanged(compute):
    compute.objects[SOURCE_ID].attributes.add("declust_wt")
    inputs = build_inputs(
        "consim",
        number_of_simulations=4,
        number_of_simulations_to_save=2,
        location_wise_quantiles=[0.1, 0.5, 0.9],
        perform_validation=True,
        report_context={"title": "Simulation", "details": [{"label": "Data", "value": "Samples"}]},
        source_filter={"where": {"attribute": "grade", "operator": "greater_than", "threshold": 0}},
        filter={"where": {"attribute": "domain", "operator": "in", "values": ["ore"]}},
        distribution={"weights_attribute": "declust_wt", "tail_extrapolation": {"upper": {"power": 0.5, "max": 10}}},
    )

    built = await build(compute, "consim", inputs)
    assert built["source_attribute"] == "locations.attributes[?key=='grade-key']"
    assert built["source_filter"]["where"]["attribute"] == "locations.attributes[?key=='grade-key']"
    assert built["filter"]["where"]["attribute"] == "cell_attributes[?key=='domain-key']"
    assert built["distribution"]["weights"] == "locations.attributes[?key=='declust_wt-key']"
    assert built["number_of_simulations_to_save"] == 2

    result = await run(compute, "consim", [deepcopy(built)])

    request = compute.submit.call_args.kwargs
    assert request["parameters"] == built
    assert request["task"] == "consim"
    output = result["results"][0]
    assert output["target"]["summary_attributes"]["mean"]["name"] == "mean"
    assert output["target"]["simulations"]["name"] == "realizations"
    assert output["target"]["locator"]["object_id"] == TARGET_ID
    assert output["validation_summary"] == {"reference_mean": 1.0, "mean": 1.01}
    assert output["validation_report"]["reference"] == "https://example.test/report.pdf"
    assert output["presentation"]["dashboard_url"] == "https://example.test/dashboard"


@needs_evo_compute_0_3
@pytest.mark.asyncio
async def test_consim_build_leaves_unset_options_to_sdk_defaults(compute):
    built = await build(compute, "consim", build_inputs("consim", number_of_simulations=3))

    assert built["number_of_simulations_to_save"] == 3
    assert built["number_of_lines"] == 500
    assert built["kriging_method"] == "simple"


@needs_evo_compute_0_3
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"distribution": {"weights_attribute": "missing"}}, "'missing' does not exist"),
        ({"target_object_id": SOURCE_ID}, "Regular3DGrid"),
        ({"variogram_object_id": TARGET_ID}, "Variogram"),
    ],
)
async def test_consim_build_reports_sdk_validation_errors(compute, change, error):
    with pytest.raises(ToolError, match=error):
        await build(compute, "consim", build_inputs("consim", **change))
    compute.submit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["source_object", "target_object", "variogram_model"])
async def test_consim_run_rejects_objects_outside_the_workspace(compute, field):
    built = await build(compute, "consim", build_inputs("consim"))
    built[field] = built[field].replace(WORKSPACE_ID, OTHER_WORKSPACE_ID)

    with pytest.raises(ToolError, match="outside workspace"):
        await run(compute, "consim", [built])
    compute.submit.assert_not_awaited()


@needs_evo_compute_0_3
@pytest.mark.asyncio
async def test_consim_run_rejects_two_simulations_on_the_same_grid(compute):
    built = await build(compute, "consim", build_inputs("consim"))

    with pytest.raises(ToolError, match="Output collision"):
        await run(compute, "consim", [built, {**built, "random_seed": 456}])
    compute.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_compute_feedback_forwards_progress():
    context = SimpleNamespace(report_progress=AsyncMock())
    MCPFeedback(context).progress(0.25, "Estimating")
    await asyncio.sleep(0)
    context.report_progress.assert_awaited_once_with(25.0, 100, "Estimating")
