# Compute tools — `tools/compute_tools.py`

## Shared behavior

All compute tools use the same build → inspect → run flow. Validation comes
from the `evo-compute` parameter models; the tools only add what the SDK can't
know:

- Build tools take object UUIDs and attribute names, load the published
  objects, and pass them to the SDK model. Every other build input is a field
  copied from that model, with its name, default, limits, and aliases, so new
  SDK options appear without MCP changes. The SDK rejects unknown fields,
  missing source attributes, unknown filter attributes, and drillhole limits on
  a source that isn't `DownholeIntervals`. Filter attribute names are resolved
  to attribute expressions, and a filter condition can omit `"type"`.
- Build output is the exact payload sent to Evo, with filters nested in
  `source` and `target`. Pass it to the run tool as is, or edit it first; the
  run tool validates it again with the same SDK model.
- Every referenced object must belong to the `workspace_id` passed to the run
  tool, on the same hub and instance.
- The SDK rejects scenarios in one run call that would overwrite each other's
  output, before anything is submitted.

These SDK checks and filter name resolution need evo-compute 0.3.0. With 0.2.0
the tools run without them, so a filter condition needs `"type"` and a full
attribute path. Unknown build inputs are rejected with either version.

## Inverse distance weighting (IDW)

Use `idw_build_parameters(workspace_id, params)` followed by
`idw_run(workspace_id, scenarios)`. The builder resolves a published source
object (such as a `PointSet` or `DownholeIntervals`) and an existing target
object. It returns inspectable JSON without executing estimation.

Parameters are `point_set_object_id`, an existing numeric `point_set_attribute`,
`target_object_id`, `target_attribute`, and `neighborhood` (ellipsoid and
sample, sector, and drillhole limits). Optional source and target filters
restrict the input samples and output locations. `power` is a positive
distance-weighting exponent, defaulting to `2.0`. Distances are measured in the
anisotropic space defined by the search ellipsoid. No variogram or kriging
method is required.

The runner submits scenarios concurrently, reports progress, and returns target
attribute references plus portal/viewer links in input order. Estimates create
or update attributes on published target objects; this is not a dry run. Use
distinct output attribute names when comparing scenarios.

## K-nearest neighbors (KNN)

Use `knn_build_parameters(workspace_id, params)` followed by
`knn_run(workspace_id, scenarios)`. Inputs are the same source, target,
`neighborhood`, and optional filters as IDW, without `power` or a variogram.

Evo KNN computes the arithmetic mean of accepted neighbors, with equal weights.
Set `neighborhood.max_samples` to the maximum neighbor count; this is not a
separate `k` parameter. Search constraints and sample availability can reduce
that count.

The runner reports progress and returns created/updated attribute references
and links in scenario order. Use distinct output attributes for comparisons.

## Conditional simulation (ConSim)

Use `consim_build_parameters(workspace_id, params)` followed by
`consim_run(workspace_id, scenarios)`. This wraps the SDK's high-level `consim`
task: Evo handles normal-score transformation, conditioning kriging,
turning-bands simulation, back-transformation, and requested statistics and
reporting. MCP does not implement the numerical algorithms or download all
realizations.

Required inputs are `point_set_object_id`, an existing numeric
`point_set_attribute`, `target_object_id`, `variogram_object_id`, and
`neighborhood`. The target must be a `Regular3DGrid` or `RegularMasked3DGrid`.
Local staged edits must be published first. Use a variogram compatible with the
simulation's normal-score modelling workflow; schema validation does not
establish scientific suitability.

The other options come straight from the SDK's `ConSimParameters`, with the same
names, defaults, and limits, and the tool schema describes each one. Options left
out use the SDK default; for example, `number_of_simulations_to_save` defaults to
the number of simulations, up to five. `distribution` takes a `weights_attribute`
name (such as declustering weights) and optional `tail_extrapolation`. The
neighborhood takes no octant, quadrant, or drillhole limits.

Results contain the target locator, mean/variance/min/max attribute references,
the saved ensemble reference when requested, optional quantile and cutoff
references, the validation summary and report, and portal, viewer, and
dashboard links.

With evo-compute 0.2.0, the tool schema doesn't describe the options,
`number_of_simulations_to_save` defaults to five, and results leave out the
validation report.

Concurrent ConSim scenarios must use different target grids. These are real
compute jobs, not dry runs: grid size, simulation count, line count, and
discretization affect runtime and storage. Validate simulation statistics and
conditioning against representative data before production use.

## Kriging

Kriging is deliberately **two steps** so the LLM (or user) can inspect and adjust
configuration before execution.

```mermaid
flowchart LR
    A["kriging_build_parameters\nworkspace_id + KrigingBuildParams"] --> B["Validated JSON payload\n(inspectable between steps)"]
    B --> C["kriging_run\nworkspace_id + scenarios"]
    C --> D["Results with\nportal/viewer links"]
```

---

## `kriging_build_parameters`

Resolves source, target, and variogram from Evo (parallel) and returns the
`KrigingParameters` payload that `kriging_run` submits:

```
point_set_object_id + point_set_attribute
variogram_object_id
target_object_id    + target_attribute
neighborhood (ellipsoid + sample/sector/drillhole limits; alias: search)
kriging_method (ordinary | simple; alias: method)
source_filter, target_filter, block_discretization, diagnostics (optional)
```

### Parameter details

- **Names**: `neighborhood` and `kriging_method` are canonical and emitted in
  built payloads. `search` and `method` are still accepted as input aliases.
- **Ellipsoid**: `neighborhood.ellipsoid` takes `ellipsoid_ranges` (or `ranges`)
  and an optional `rotation` (`dip_azimuth`, `dip`, `pitch`).
- **Limits**: `max_samples`, optional `min_samples`, octant and quadrant
  limits, and drillhole limits (`max_samples_per_drillhole`, `max_drillholes`,
  `min_drillholes`, `drillhole_limit_scope`). Drillhole limits need a
  `DownholeIntervals` source. The tool schema describes each field.

---

## `kriging_run`

Accepts one or more `KrigingParameters` payloads and runs them in parallel.
Progress is bridged from the SDK's `IFeedback` → FastMCP `ctx.report_progress()`.

Returns per-scenario: target name, attribute created/updated, portal + viewer links.

---

## Why two steps?

- LLM can summarize inputs to the user for confirmation before execution
- Multi-scenario runs: build N payloads, review, then run in one batch
- Separates Evo object resolution (build) from compute submission (run)
