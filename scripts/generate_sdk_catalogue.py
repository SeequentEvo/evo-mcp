# SPDX-FileCopyrightText: 2026 Bentley Systems, Incorporated
#
# SPDX-License-Identifier: Apache-2.0

"""Generate or check the reviewed SDK catalogue without calling Evo services."""

import argparse
import asyncio
import sys
from pathlib import Path

from evo_mcp.sdk_catalogue import (
    CATALOGUE_PATH,
    EXCLUSIONS_PATH,
    build_catalogue,
    discover_operations,
    exclusion_coverage,
    hand_authored_tool_names,
    installed_versions,
    json_text,
    load_catalogue,
    load_exclusions,
    validate_catalogue_registration,
)


def main(*, catalogue_path: Path = CATALOGUE_PATH, exclusions_path: Path = EXCLUSIONS_PATH) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--update", action="store_true")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--propose-exclusions", action="store_true", help="Write proposed exceptions for PR review.")
    args = parser.parse_args()
    if args.propose_exclusions and not args.update:
        parser.error("--propose-exclusions requires --update")
    exclusions = load_exclusions(exclusions_path)
    operations = discover_operations()
    catalogue, proposals = build_catalogue(
        operations, installed_versions(), exclusions, asyncio.run(hand_authored_tool_names())
    )
    unused = exclusion_coverage(exclusions, operations)
    removed = unused if args.propose_exclusions else []
    if args.propose_exclusions and (proposals or removed):
        removed_keys = {entry.key for entry in removed}
        exclusions = [entry for entry in exclusions if entry.key not in removed_keys] + proposals
        exclusions_path.write_text(
            json_text([item.model_dump(exclude_none=True) for item in sorted(exclusions, key=lambda item: item.key)])
        )
    excluded_keys = {entry.key for entry in exclusions}
    report = {
        "opted_in": len(operations),
        "generated": len(catalogue.tools),
        "excluded": sum(operation.key in excluded_keys for operation in operations),
        "proposed_exclusions": [entry.model_dump(exclude_none=True) for entry in proposals],
        "removed_exclusions": [entry.model_dump(exclude_none=True) for entry in removed],
        "unused_exclusions": [entry.model_dump(exclude_none=True) for entry in unused],
        "sdk_versions": catalogue.sdk_versions,
    }
    if args.report:
        args.report.write_text(json_text(report))
    print(json_text(report), end="")
    if args.update:
        catalogue_path.write_text(json_text(catalogue.model_dump()))
    if proposals and not args.propose_exclusions:
        print("Uncovered SDK operations require implementation or a reasoned exclusion entry.", file=sys.stderr)
        return 1
    if unused and not args.propose_exclusions:
        print(
            "Exclusions match no opted-in SDK operation. Fix the key or remove the entry.",
            file=sys.stderr,
        )
        return 1
    if args.check and load_catalogue(catalogue_path) != catalogue:
        print("SDK catalogue drift. Run --update and review the changes.", file=sys.stderr)
        return 1
    if args.check:
        asyncio.run(validate_catalogue_registration(catalogue_path))
    print("SDK catalogue check passed." if args.check else "SDK catalogue updated.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
