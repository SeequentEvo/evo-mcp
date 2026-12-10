# SDK tool catalogue

Evo MCP exposes reviewed SDK operations alongside its hand-authored tools.
SDK owners opt in public async client methods with `@mcp_tool`. Discovery uses
the installed wheels' public exports, not unreleased source or documentation.

## Add or exclude an operation

1. Release the SDK method with opt-in metadata, a useful description, and typed
   inputs and outputs.
2. Update the exact SDK requirement and lock from public PyPI:
   `uv add --no-sync --raw 'package==version'`.
3. Regenerate and check from the repository root:

   ```bash
   PYTHONPATH=src uv run --locked --extra dev python scripts/generate_sdk_catalogue.py --update
   PYTHONPATH=src uv run --locked --extra dev python scripts/generate_sdk_catalogue.py --check
   ```

4. Review the generated names, descriptions, schemas, effects, and tool groups.
   If a hand-authored tool already covers an operation, add its package, client,
   method, and reason to `src/evo_mcp/sdk_sync/operation_exclusions.json`.
5. Run `PYTHONPATH=src uv run --locked --extra dev pytest -q`. Include the manifest,
   lock, catalogue, and exclusion changes in the same PR.

Generation reports unsupported operations as proposed exclusions. Fix the
contract or review the reason before using `--update --propose-exclusions`.
That option also removes exclusions no longer matched by installed SDK opt-ins.
Plain `--check` fails on unused exclusions and catalogue drift without changing
files. Unknown packages and duplicate exclusions are errors.

`src/evo_mcp/sdk_sync/packages.txt` lists supported distributions. Supporting a
new distribution also requires reviewed dependency and client-construction
changes; adding a name alone does not provide an adapter.

## Review and deploy

Generated tools use the existing authentication, instance selection, and tool
filters. Find them with `search_tools` and invoke them through `call_tool`.
Effect annotations are hints, not permission or confirmation checks.

The six SDK requirements, lock, and catalogue must agree. Any installed-version
mismatch stops the whole server; matching versions with changed method
definitions also fail registration. Use the locked environment, or regenerate
and review an intentional SDK update rather than bypassing these checks.

After merging, update the checkout and restart the client. Rebuild Docker
Compose with `docker compose up --build`. Merging alone does not update running
servers or publish a container image.

## Automated updates

The updater runs at **18:00 UTC daily**, or manually. It resolves stable,
non-yanked public PyPI releases and updates exact pins, lock, catalogue, and
exclusions together. Generation and tests run in a read-only job. A separate
write-enabled job validates the four-file data bundle and unchanged base before
creating a signed branch and reviewable PR. It never installs the updated SDKs,
executes artifact code, or auto-merges.

An existing updater PR makes the run skip with a link. Review or close it before
the next update. Resolution, generation, test, or publication failures are
reported in the run logs and summaries; fix the cause and rerun. Inspect any
branch created before a publication failure, since the updater does not delete
branches. A stale base or unexpected artifact files block publication.

Repository policies must permit Actions to create PRs and grant the publishing
job write permissions. A maintainer approves the bot PR's CI runs with
**Approve workflows to run**, reviews the proposed changes, and merges through
the normal process. Keep catalogue coverage and the test matrix required.
