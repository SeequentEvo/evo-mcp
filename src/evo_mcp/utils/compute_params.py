# SPDX-FileCopyrightText: 2026 Bentley Systems, Incorporated
#
# SPDX-License-Identifier: Apache-2.0

"""Build inputs for compute tools: the SDK task models' fields, with object UUIDs and attribute names for the objects."""

from collections.abc import Mapping
from copy import copy
from typing import Annotated, Any

from evo.compute.tasks.geostatistics.conditioned_simulator import ConSimParameters, TailExtrapolationParams
from evo.compute.tasks.geostatistics.idw import IDWParameters
from evo.compute.tasks.geostatistics.knn import KNNParameters
from evo.compute.tasks.geostatistics.kriging import KrigingParameters
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, create_model

from evo_mcp.utils.tool_support import VariogramObjectId

try:
    from evo.compute.tasks.common import TaskInputModel

    _SDK_READS_BUILD_OUTPUT = True
except ImportError:  # evo-compute < 0.3.0

    class TaskInputModel(BaseModel):
        model_config = ConfigDict(extra="forbid")

    _SDK_READS_BUILD_OUTPUT = False

_NESTED_FIELDS = (
    ("source", "filter", "source_filter"),
    ("target", "filter", "target_filter"),
    ("target", "diagnostics", "diagnostics"),
)


def _lift_nested_fields(value: Any) -> Any:
    if _SDK_READS_BUILD_OUTPUT or not isinstance(value, Mapping):
        return value
    payload = dict(value)
    for side, key, field in _NESTED_FIELDS:
        nested = payload.get(side)
        if isinstance(nested, Mapping) and key in nested:
            payload[side] = {name: item for name, item in nested.items() if name != key}
            payload.setdefault(field, nested[key])
    return payload


# For run-tool scenarios: evo-compute < 0.3.0 drops the filters and diagnostics that build output nests.
FromBuildOutput = BeforeValidator(_lift_nested_fields)


def _with_sdk_fields(base: type[BaseModel], sdk_model: type[BaseModel], *omit: str, **defaults: Any) -> type[BaseModel]:
    """Copy ``sdk_model``'s fields except ``omit`` onto ``base``; ``defaults`` fills in SDK-required fields."""
    fields: dict[str, Any] = {}
    for name, field in sdk_model.model_fields.items():
        if name in omit:
            continue
        if name in defaults:
            fields[name] = (Annotated[field.annotation, copy(field)], defaults[name])
        else:
            fields[name] = (field.annotation, copy(field))
    return create_model(f"{sdk_model.__name__}Inputs", __base__=base, **fields)


class EstimationBuildParams(TaskInputModel):
    """Source and target of an estimation, identified by object UUID and attribute name."""

    target_object_id: str = Field(description="UUID of the target object, for example a BlockModel or Regular3DGrid.")
    target_attribute: str = Field(
        pattern=r"\S", description="Attribute to create on the target object, or to update if it already exists."
    )
    point_set_object_id: str = Field(
        description="UUID of the source object with sample values, for example a PointSet or DownholeIntervals."
    )
    point_set_attribute: str = Field(
        pattern=r"\S", description="Existing numeric attribute on the source object, for example 'CU_pct'."
    )


class KrigingBuildParams(_with_sdk_fields(EstimationBuildParams, KrigingParameters, "source", "target", "variogram")):
    """Inputs for kriging."""

    variogram_object_id: VariogramObjectId


class IDWBuildParams(_with_sdk_fields(EstimationBuildParams, IDWParameters, "source", "target", power=2.0)):
    """Inputs for inverse distance weighting."""


class KNNBuildParams(_with_sdk_fields(EstimationBuildParams, KNNParameters, "source", "target")):
    """Inputs for k-nearest neighbor estimation, the mean of accepted neighbors."""


_CONSIM_OBJECTS = ("source_object", "source_attribute", "target_object", "variogram_model")


class ConSimDistributionInput(TaskInputModel):
    """Normal-score distribution options, with the weights given as a source attribute name."""

    weights_attribute: str | None = Field(
        default=None, description="Existing numeric source attribute with declustering weights, e.g. 'declust_wt'."
    )
    tail_extrapolation: TailExtrapolationParams | None = None


class ConSimBuildParams(_with_sdk_fields(TaskInputModel, ConSimParameters, *_CONSIM_OBJECTS)):
    """Inputs for conditional simulation onto a regular or masked 3D grid."""

    point_set_object_id: str = Field(description="UUID of the published object with the conditioning samples.")
    point_set_attribute: str = Field(pattern=r"\S", description="Existing numeric attribute with the sample values.")
    target_object_id: str = Field(description="UUID of the target Regular3DGrid or RegularMasked3DGrid.")
    variogram_object_id: VariogramObjectId
    distribution: ConSimDistributionInput | None = None
