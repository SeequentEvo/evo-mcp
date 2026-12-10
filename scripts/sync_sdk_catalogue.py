# SPDX-FileCopyrightText: 2026 Bentley Systems, Incorporated
#
# SPDX-License-Identifier: Apache-2.0

"""Prepare released SDK updates and publish a signed, reviewable catalogue PR."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import urlopen

SDK_PACKAGES = tuple(
    (Path(__file__).resolve().parents[1] / "src/evo_mcp/sdk_sync/packages.txt").read_text().splitlines()
)
SYNC_BRANCH_PREFIX = "automation/sdk-catalogue-"
CATALOGUE = "src/evo_mcp/sdk_sync/catalogue.json"
SYNC_PATHS = frozenset(
    {
        "pyproject.toml",
        "uv.lock",
        CATALOGUE,
        "src/evo_mcp/sdk_sync/operation_exclusions.json",
    }
)


def json_text(value) -> str:
    return json.dumps(value, indent=2, sort_keys=True) + "\n"


def canonical_package(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def run(arguments: list[str], **kwargs) -> str:
    return subprocess.run(arguments, check=True, text=True, capture_output=True, **kwargs).stdout.strip()


def pypi_json(package: str, version: str | None = None) -> dict:
    if package not in SDK_PACKAGES:
        raise ValueError(f"Unsupported SDK package: {package}")
    suffix = f"/{quote(version, safe='')}" if version is not None else ""
    with urlopen(f"https://pypi.org/pypi/{package}{suffix}/json", timeout=30) as response:
        return json.load(response)


def validate_release(package: str, version: str, data: dict) -> None:
    from packaging.version import Version

    if Version(version).is_prerelease or Version(version).is_devrelease or Version(version).local:
        raise ValueError(f"Only stable published SDK releases are supported: {package} {version}")
    info = data["info"]
    if canonical_package(info["name"]) != package or Version(info["version"]) != Version(version):
        raise ValueError(f"PyPI release identity mismatch: {package} {version}")
    files = data["urls"]
    if not files or any(file.get("yanked", False) for file in files):
        raise ValueError(f"SDK release is empty or yanked: {package} {version}")
    if not any(file["packagetype"] == "bdist_wheel" for file in files):
        raise ValueError(f"SDK release has no wheel: {package} {version}")


def latest_release(package: str) -> str:
    from packaging.version import Version

    project = pypi_json(package)
    candidates = [
        Version(version)
        for version, files in project["releases"].items()
        if files
        and not any(file.get("yanked", False) for file in files)
        and not Version(version).is_prerelease
        and not Version(version).is_devrelease
        and not Version(version).local
        and any(file["packagetype"] == "bdist_wheel" for file in files)
    ]
    if not candidates:
        raise ValueError(f"No stable, non-yanked SDK wheel is available for {package}.")
    version = str(max(candidates))
    validate_release(package, version, pypi_json(package, version))
    return version


def locked_versions() -> dict[str, str]:
    lock = tomllib.loads(Path("uv.lock").read_text())
    return {package["name"]: package["version"] for package in lock["package"] if package["name"] in SDK_PACKAGES}


def prepare(repo: str, report_path: Path) -> bool:
    from packaging.version import Version

    if skip_open_sync_pr(repo):
        report_path.write_text(json_text({"status": "skipped", "reason": "open_sdk_update_pr"}))
        return False
    before = locked_versions()
    targets = {name: latest_release(name) for name in SDK_PACKAGES}
    for name, previous in before.items():
        if Version(targets[name]) < Version(previous):
            raise ValueError(f"Refusing to downgrade {name} from {previous} to {targets[name]}.")
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"UV_INDEX", "UV_EXTRA_INDEX_URL", "UV_INDEX_URL", "UV_DEFAULT_INDEX"}
    }
    environment["UV_DEFAULT_INDEX"] = "https://pypi.org/simple"
    environment["UV_NO_CONFIG"] = "true"
    run(["uv", "add", "--no-sync", "--raw", *(f"{name}=={targets[name]}" for name in SDK_PACKAGES)], env=environment)
    after = locked_versions()
    if any(after.get(name) != target for name, target in targets.items()):
        raise ValueError("Resolved SDK versions do not match the verified PyPI releases.")
    result = {"before": before, "after": after}
    report_path.write_text(json_text(result))
    print(json_text(result), end="")
    return True


def bundle(update_path: Path, catalogue_report_path: Path, destination: Path) -> None:
    """Export data only; publishing uses the script from a fresh trusted checkout."""
    changed_files()
    files = {}
    for name in sorted(SYNC_PATHS):
        path = Path(name)
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Expected a regular update file: {name}")
        files[name] = path.read_text()
    destination.write_text(
        json_text(
            {
                "base": run(["git", "rev-parse", "HEAD"]),
                "files": files,
                "update": json.loads(update_path.read_text()),
                "report": json.loads(catalogue_report_path.read_text()),
            }
        )
    )


def validate_bundle(path: Path) -> dict:
    """Validate untrusted update data without importing or installing its dependencies."""
    if path.is_symlink() or path.stat().st_size > 20_000_000:
        raise ValueError("Invalid or oversized update bundle.")
    data = json.loads(path.read_text())
    if set(data) != {"base", "files", "update", "report"} or set(data["files"]) != SYNC_PATHS:
        raise ValueError("Unexpected bundle fields or files.")
    if data["base"] != run(["git", "rev-parse", "HEAD"]):
        raise ValueError("The bundle base does not match the trusted checkout.")
    if any(not isinstance(content, str) for content in data["files"].values()):
        raise ValueError("Update files must contain text.")
    versions = data["update"]["after"]
    if set(versions) != set(SDK_PACKAGES) or any(
        not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+\.\d+", value) for value in versions.values()
    ):
        raise ValueError("Expected exact stable SDK release versions.")
    if data["update"]["before"] != locked_versions():
        raise ValueError("The bundle does not describe the reviewed base SDK versions.")
    project = tomllib.loads(data["files"]["pyproject.toml"])
    original = tomllib.loads(Path("pyproject.toml").read_text())
    dependencies = original["project"]["dependencies"]
    for name, version in versions.items():
        matches = [index for index, item in enumerate(dependencies) if item.startswith(f"{name}==")]
        if len(matches) != 1:
            raise ValueError(f"Missing exact reviewed SDK requirement: {name}")
        dependencies[matches[0]] = f"{name}=={version}"
    if project != original:
        raise ValueError("Only exact SDK requirements may change in pyproject.toml.")
    lock = tomllib.loads(data["files"]["uv.lock"])
    locked = {item["name"]: item["version"] for item in lock["package"] if item["name"] in SDK_PACKAGES}
    catalogue = json.loads(data["files"][CATALOGUE])
    if locked != versions or catalogue["sdk_versions"] != versions or data["report"]["sdk_versions"] != versions:
        raise ValueError("Pins, lock, catalogue, and report SDK versions must match.")
    for package in lock["package"]:
        source = package["source"]
        if source != {"registry": "https://pypi.org/simple"} and not (
            package["name"] == project["project"]["name"] and source == {"virtual": "."}
        ):
            raise ValueError("Only public PyPI dependency sources are allowed.")
        for file in [*package.get("wheels", []), *([package["sdist"]] if "sdist" in package else [])]:
            url = urlsplit(file["url"])
            if url.scheme != "https" or url.netloc != "files.pythonhosted.org":
                raise ValueError("Only public PyPI distribution URLs are allowed.")
    if not isinstance(json.loads(data["files"]["src/evo_mcp/sdk_sync/operation_exclusions.json"]), list):
        raise ValueError("Exclusions must be a JSON list.")
    return data


def publish_bundle(repo: str, path: Path, branch: str) -> None:
    if set(path.parent.iterdir()) != {path}:
        raise ValueError("Unexpected files in the downloaded artifact.")
    if run(["git", "status", "--porcelain"]):
        raise ValueError("Publishing requires a clean trusted checkout.")
    data = validate_bundle(path)
    base_branch = github("GET", f"repos/{repo}")["default_branch"]
    base = github("GET", f"repos/{repo}/git/ref/heads/{quote(base_branch, safe='')}")["object"]["sha"]
    if base != data["base"]:
        raise ValueError("The base branch advanced during generation. Rerun the sync workflow.")
    for name, content in data["files"].items():
        Path(name).write_text(content)
    publish(repo, data["update"], data["report"], branch)


def github(method: str, endpoint: str, payload: dict | None = None):
    command = ["gh", "api", "--method", method, endpoint]
    if payload is not None:
        command.extend(["--input", "-"])
    output = run(command, input=json.dumps(payload) if payload is not None else None)
    return json.loads(output) if output else None


def sync_branch(run_number: str, run_attempt: str) -> str:
    """Name a new branch for each run. A rerun gets its own branch instead of reusing one."""
    if not run_number.isdecimal() or not run_attempt.isdecimal():
        raise ValueError("The workflow run number and attempt must be positive integers.")
    return f"{SYNC_BRANCH_PREFIX}{run_number}" + ("" if run_attempt == "1" else f"-{run_attempt}")


def skip_open_sync_pr(repo: str) -> bool:
    matching, page = [], 1
    while True:
        query = urlencode({"state": "open", "per_page": 100, "page": page})
        pulls = github("GET", f"repos/{repo}/pulls?{query}")
        matching.extend(
            pull
            for pull in pulls
            if pull["state"] == "open"
            and pull["head"]["ref"].startswith(SYNC_BRANCH_PREFIX)
            and (pull["head"]["repo"] or {}).get("full_name", "").lower() == repo.lower()
        )
        if len(pulls) < 100:
            break
        page += 1
    if matching:
        urls = ", ".join(pull["html_url"] for pull in matching)
        print(f"SKIPPED: SDK update PR is already open: {urls}")
        return True
    return False


def changed_files() -> list[str]:
    tracked = run(["git", "diff", "--name-only", "HEAD", "--"]).splitlines()
    untracked = run(["git", "ls-files", "--others", "--exclude-standard"]).splitlines()
    paths = sorted(set(tracked + untracked))
    unexpected = set(paths) - SYNC_PATHS
    if unexpected:
        raise ValueError(f"Refusing to publish unexpected files: {sorted(unexpected)}")
    return paths


def tree_changes(paths: list[str]) -> list[dict]:
    changes = []
    for name in paths:
        path = Path(name)
        entry = {"path": name, "mode": "100644", "type": "blob"}
        if path.is_file():
            entry["content"] = path.read_text()
        else:
            entry["sha"] = None
        changes.append(entry)
    return changes


def tool_changes() -> dict[str, list[str]]:
    """Compare generated tools with the default branch so reviewers can spot new duplicates."""
    before = {tool["name"]: tool for tool in json.loads(run(["git", "show", f"HEAD:{CATALOGUE}"]))["tools"]}
    after = {tool["name"]: tool for tool in json.loads(Path(CATALOGUE).read_text())["tools"]}
    return {
        "added": [
            f"`{name}` ({after[name]['group']}, {after[name]['effect']})"
            for name in sorted(after.keys() - before.keys())
        ],
        "removed": [f"`{name}`" for name in sorted(before.keys() - after.keys())],
        "changed": [
            f"`{name}`: {changed_fields(before[name], after[name])}"
            for name in sorted(before.keys() & after.keys())
            if before[name] != after[name]
        ],
    }


def changed_fields(before: dict, after: dict) -> str:
    return ", ".join(sorted(key for key in before.keys() | after.keys() if before.get(key) != after.get(key)))


def pr_body(update: dict, catalogue_report: dict, tools: dict[str, list[str]]) -> str:
    template = Path(".github/pull_request_template.md").read_text()
    lines = [
        "Update the reviewed SDK catalogue and released dependencies.",
        "",
        "| SDK | Before | After |",
        "| --- | --- | --- |",
    ]
    for name, version in sorted(update["after"].items()):
        previous = update["before"].get(name)
        if previous != version:
            lines.append(f"| {name} | {previous or 'not installed'} | {version} |")
    lines.extend(
        [
            "",
            f"Catalogue: {catalogue_report['generated']} generated tools, "
            f"{catalogue_report['excluded']} excluded opt-ins.",
            "",
            "Check each added tool against the hand-authored tools. If a hand-authored tool calls the same "
            "service operation, add a reasoned entry to `src/evo_mcp/sdk_sync/operation_exclusions.json`.",
        ]
    )
    for heading, key in (("Added tools", "added"), ("Removed tools", "removed"), ("Changed tools", "changed")):
        lines.extend(["", f"### {heading}", "", *(f"- {item}" for item in tools[key] or ["None."])])
    lines.extend(
        [
            "",
            "These changes become active only after MCP review, merge, and deployment.",
            "A maintainer must approve the GitHub Actions runs on this bot-created PR before CI can run.",
        ]
    )
    for proposal in catalogue_report["proposed_exclusions"]:
        lines.append(
            f"\nProposed exception for `{proposal['sdk_package']}/{proposal['client']}/{proposal['operation']}`: "
            f"{proposal['reason']}"
        )
    for removed in catalogue_report["removed_exclusions"]:
        lines.append(
            f"\nRemoved exception for `{removed['sdk_package']}/{removed['client']}/{removed['operation']}`: "
            f"{removed['reason']} The installed SDK no longer opts in this operation."
        )
    lines.extend(
        [
            "",
            "Validation: `PYTHONPATH=src uv run --locked --extra dev python scripts/generate_sdk_catalogue.py --check` passed.",
            "`PYTHONPATH=src uv run --locked --extra dev pytest -q` passed in the read-only generation job.",
        ]
    )
    marker = "<!-- Describe your proposed changes in detail -->"
    if marker not in template:
        raise ValueError("The pull request template changed. Update the sync script before publishing.")
    return template.replace(marker, marker + "\n\n" + "\n".join(lines), 1)


def publish(repo: str, update_path: Path | dict, catalogue_report_path: Path | dict, branch: str) -> None:
    paths = changed_files()
    if not paths:
        print("NO_OP: released SDK versions and catalogue are unchanged.")
        return
    if not os.environ.get("GH_TOKEN"):
        raise ValueError("GH_TOKEN must contain GITHUB_TOKEN with Contents and Pull requests write permissions.")
    if skip_open_sync_pr(repo):
        return
    update = update_path if isinstance(update_path, dict) else json.loads(update_path.read_text())
    catalogue_report = (
        catalogue_report_path
        if isinstance(catalogue_report_path, dict)
        else json.loads(catalogue_report_path.read_text())
    )
    if catalogue_report["sdk_versions"] != update["after"]:
        raise ValueError("Catalogue generation did not use the resolved SDK versions.")
    body = pr_body(update, catalogue_report, tool_changes())
    base_branch = github("GET", f"repos/{repo}")["default_branch"]
    base = github("GET", f"repos/{repo}/git/ref/heads/{quote(base_branch, safe='')}")["object"]["sha"]
    if base != run(["git", "rev-parse", "HEAD"]):
        raise ValueError("The base branch advanced during generation. Rerun the sync workflow.")
    refs = github("GET", f"repos/{repo}/git/matching-refs/heads/{branch}")
    if any(ref["ref"] == f"refs/heads/{branch}" for ref in refs):
        raise ValueError(f"Branch {branch} already exists. The updater never reuses branches. Start a new run.")
    base_commit = github("GET", f"repos/{repo}/git/commits/{base}")
    tree = github(
        "POST", f"repos/{repo}/git/trees", {"base_tree": base_commit["tree"]["sha"], "tree": tree_changes(paths)}
    )
    commit = github(
        "POST",
        f"repos/{repo}/git/commits",
        {"message": "Update released SDK catalogue", "tree": tree["sha"], "parents": [base]},
    )
    # GitHub signs commits for GITHUB_TOKEN when author/committer are omitted.
    if not commit.get("verification", {}).get("verified"):
        raise ValueError("GitHub did not verify the Actions commit signature. No branch was updated.")
    if skip_open_sync_pr(repo):
        return
    latest_base = github("GET", f"repos/{repo}/git/ref/heads/{quote(base_branch, safe='')}")["object"]["sha"]
    if latest_base != base:
        raise ValueError("The base branch advanced before publication. No branch was updated.")
    github("POST", f"repos/{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit["sha"]})
    if skip_open_sync_pr(repo):
        return
    payload = {"title": "Update released SDK catalogue", "body": body}
    pull = github("POST", f"repos/{repo}/pulls", {**payload, "head": branch, "base": base_branch})
    print(f"PR_READY: {pull['html_url']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    prepare_parser = subparsers.add_parser("prepare")
    prepare_parser.add_argument("--repo", required=True)
    prepare_parser.add_argument("--report", type=Path, required=True)
    prepare_parser.add_argument("--output", type=Path, help="GitHub Actions step output file.")
    bundle_parser = subparsers.add_parser("bundle")
    bundle_parser.add_argument("--update-report", type=Path, required=True)
    bundle_parser.add_argument("--catalogue-report", type=Path, required=True)
    bundle_parser.add_argument("--destination", type=Path, required=True)
    isolated_parser = subparsers.add_parser("publish-bundle")
    isolated_parser.add_argument("--repo", required=True)
    isolated_parser.add_argument("--bundle", type=Path, required=True)
    isolated_parser.add_argument("--run-number", required=True)
    isolated_parser.add_argument("--run-attempt", required=True)
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepared = prepare(args.repo, args.report)
            if args.output:
                with args.output.open("a") as output:
                    output.write(f"prepared={str(prepared).lower()}\n")
        elif args.command == "bundle":
            bundle(args.update_report, args.catalogue_report, args.destination)
        elif args.command == "publish-bundle":
            publish_bundle(args.repo, args.bundle, sync_branch(args.run_number, args.run_attempt))
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"Command failed ({error.returncode}): {error.stderr.strip()}") from error


if __name__ == "__main__":
    main()
