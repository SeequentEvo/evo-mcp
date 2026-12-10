# SPDX-FileCopyrightText: 2026 Bentley Systems, Incorporated
#
# SPDX-License-Identifier: Apache-2.0

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("sync_sdk_catalogue", ROOT / "scripts/sync_sdk_catalogue.py")
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


def release(*, version="1.0", yanked=False, files=True):
    return {
        "info": {"name": "evo-files", "version": version},
        "urls": [{"packagetype": "bdist_wheel", "yanked": yanked}] if files else [],
    }


@pytest.mark.parametrize(
    ("version", "data", "reason"),
    [
        ("1.0", release(yanked=True), "yanked"),
        ("1.0", release(files=False), "empty"),
        ("1.0rc1", release(version="1.0rc1"), "stable"),
        ("1.0", release(version="2.0"), "identity mismatch"),
    ],
)
def test_rejects_invalid_release(version, data, reason):
    with pytest.raises(ValueError, match=reason):
        sync.validate_release("evo-files", version, data)


def test_latest_release_ignores_yanked_and_prerelease_wheels(monkeypatch):
    def pypi(package, version=None):
        if version:
            return release(version=version)
        return {
            "releases": {
                "1.0": release()["urls"],
                "2.0": release(yanked=True)["urls"],
                "3.0rc1": release()["urls"],
                "4.0": [],
            }
        }

    monkeypatch.setattr(sync, "pypi_json", pypi)
    assert sync.latest_release("evo-files") == "1.0"


BRANCH = "automation/sdk-catalogue-41"


def pull_request(*, branch="automation/sdk-catalogue-40", repo="owner/repo"):
    return {
        "state": "open",
        "head": {"ref": branch, "repo": {"full_name": repo}},
        "html_url": "https://github.com/owner/repo/pull/123",
    }


def test_open_updater_pr_skips_before_dependencies_or_generation(monkeypatch, tmp_path, capsys):
    calls = github_mock(monkeypatch, pulls=[pull_request()])
    network = Mock(side_effect=AssertionError("No PyPI request expected"))
    commands = Mock(side_effect=AssertionError("No dependency command expected"))
    monkeypatch.setattr(sync, "pypi_json", network)
    monkeypatch.setattr(sync, "run", commands)
    report, output = tmp_path / "report.json", tmp_path / "output"
    monkeypatch.setattr(
        sys,
        "argv",
        ["sync", "prepare", "--repo", "owner/repo", "--report", str(report), "--output", str(output)],
    )
    sync.main()
    assert output.read_text() == "prepared=false\n"
    assert json.loads(report.read_text()) == {"status": "skipped", "reason": "open_sdk_update_pr"}
    assert capsys.readouterr().out == "SKIPPED: SDK update PR is already open: https://github.com/owner/repo/pull/123\n"
    assert len(calls) == 1 and calls[0][0] == "GET"
    network.assert_not_called()
    commands.assert_not_called()


def test_unknown_distribution_cannot_be_used_as_url_input():
    with pytest.raises(ValueError, match="Unsupported SDK package"):
        sync.pypi_json("https://example.com")


@pytest.mark.parametrize(
    "pulls",
    [
        [],
        [pull_request(branch="unrelated")],
        [pull_request(branch="automation/sdk-catalogue")],
        [pull_request(repo="other/repo")],
    ],
)
def test_prepare_keeps_version_only_updates_and_ignores_unrelated_prs(monkeypatch, tmp_path, pulls):
    github_mock(monkeypatch, pulls=pulls)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["evo-files==1.0"]\n')
    before = {"evo-files": "1.0", "evo-sdk-common": "1.0"}
    after = {name: "2.0" for name in sync.SDK_PACKAGES}
    versions = iter([before, after])
    monkeypatch.setattr(sync, "locked_versions", lambda: next(versions))
    monkeypatch.setattr(sync, "latest_release", lambda package: "2.0")
    command = Mock(return_value="")
    monkeypatch.setattr(sync, "run", command)
    monkeypatch.setenv("UV_INDEX", "https://private.invalid/simple")
    monkeypatch.setenv("UV_EXTRA_INDEX_URL", "https://private.invalid/extra")
    monkeypatch.setenv("UV_INDEX_URL", "https://private.invalid/legacy")
    report = tmp_path / "report.json"
    assert sync.prepare("owner/repo", report)
    (add,) = command.call_args_list
    assert add.args[0][:3] == ["uv", "add", "--no-sync"]
    assert "--raw" in add.args[0]
    assert "evo-files==2.0" in add.args[0]
    assert "evo-colormaps==2.0" in add.args[0]
    for call in (add,):
        environment = call.kwargs["env"]
        assert environment["UV_DEFAULT_INDEX"] == "https://pypi.org/simple"
        assert not {"UV_INDEX", "UV_EXTRA_INDEX_URL", "UV_INDEX_URL"} & environment.keys()
    assert json.loads(report.read_text())["before"] != json.loads(report.read_text())["after"]


def test_prepare_refuses_out_of_order_downgrade(monkeypatch, tmp_path):
    github_mock(monkeypatch)
    monkeypatch.setattr(sync, "locked_versions", lambda: {"evo-files": "9.0"})
    monkeypatch.setattr(sync, "latest_release", lambda package: "2.0")
    with pytest.raises(ValueError, match="Refusing to downgrade"):
        sync.prepare("owner/repo", tmp_path / "report.json")


@pytest.mark.parametrize("stage", ["github", "pypi"])
def test_prepare_read_failures_are_not_successful_skips(monkeypatch, tmp_path, stage):
    github_mock(monkeypatch)
    monkeypatch.setattr(sync, "locked_versions", lambda: {})
    failure = Mock(side_effect=RuntimeError(f"{stage} unavailable"))
    monkeypatch.setattr(sync, "github" if stage == "github" else "pypi_json", failure)
    report = tmp_path / "report.json"
    with pytest.raises(RuntimeError, match=f"{stage} unavailable"):
        sync.prepare("owner/repo", report)
    assert not report.exists()


def test_tree_changes_include_new_content_and_deletions(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "added.json").write_text('{"new": true}')
    assert sync.tree_changes(["added.json", "removed.json"]) == [
        {"path": "added.json", "mode": "100644", "type": "blob", "content": '{"new": true}'},
        {"path": "removed.json", "mode": "100644", "type": "blob", "sha": None},
    ]


def test_no_op_does_not_require_token_or_call_github(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(sync, "changed_files", lambda: [])
    monkeypatch.setattr(sync, "github", Mock(side_effect=AssertionError("no API call expected")))
    monkeypatch.delenv("GH_TOKEN", raising=False)
    sync.publish("owner/repo", tmp_path / "absent.json", tmp_path / "absent-report.json", BRANCH)
    assert capsys.readouterr().out == "NO_OP: released SDK versions and catalogue are unchanged.\n"


@pytest.mark.parametrize(
    ("attempt", "branch"), [("1", "automation/sdk-catalogue-41"), ("2", "automation/sdk-catalogue-41-2")]
)
def test_each_run_uses_a_new_branch(attempt, branch):
    assert sync.sync_branch("41", attempt) == branch


@pytest.mark.parametrize(("number", "attempt"), [("", "1"), ("41", "x"), ("41/../main", "1")])
def test_invalid_run_identity_cannot_name_a_branch(number, attempt):
    with pytest.raises(ValueError, match="positive integers"):
        sync.sync_branch(number, attempt)


def test_open_updater_pr_on_a_later_page_skips(monkeypatch, capsys):
    pages = []

    def github(method, endpoint, payload=None):
        page = int(parse_qs(urlsplit(endpoint).query)["page"][0])
        pages.append(page)
        return [pull_request(branch=f"feature-{index}") for index in range(100)] if page == 1 else [pull_request()]

    monkeypatch.setattr(sync, "github", github)
    assert sync.skip_open_sync_pr("owner/repo")
    assert pages == [1, 2]
    assert "SKIPPED" in capsys.readouterr().out


def catalogue(*tools):
    return json.dumps({"schema_version": 1, "sdk_versions": {}, "tools": list(tools)})


def tool(name, **fields):
    return {"name": name, "group": "data", "effect": "read", "description": "Read.", **fields}


@pytest.fixture
def publisher(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github/pull_request_template.md").write_text((ROOT / ".github/pull_request_template.md").read_text())
    (tmp_path / "uv.lock").write_text("version = 1\n")
    path = tmp_path / sync.CATALOGUE
    path.parent.mkdir(parents=True)
    path.write_text(catalogue(tool("sdk_kept"), tool("sdk_changed", description="New."), tool("sdk_added")))
    before = catalogue(tool("sdk_kept"), tool("sdk_changed"), tool("sdk_removed"))
    update, report = tmp_path / "update.json", tmp_path / "report.json"
    update.write_text(json.dumps({"before": {"evo-files": "1.0"}, "after": {"evo-files": "2.0"}}))
    report.write_text(
        json.dumps(
            {
                "sdk_versions": {"evo-files": "2.0"},
                "generated": 3,
                "excluded": 0,
                "proposed_exclusions": [],
                "removed_exclusions": [],
            }
        )
    )
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setattr(sync, "changed_files", lambda: ["uv.lock"])
    monkeypatch.setattr(sync, "run", lambda command: before if command[:2] == ["git", "show"] else "base")
    return update, report


def github_mock(monkeypatch, *, signed=True, base="base", branch_exists=False, pulls=None, open_after=None):
    calls = []
    pull_checks = 0

    def github(method, endpoint, payload=None):
        nonlocal pull_checks
        calls.append((method, endpoint, payload))
        if "/pulls?" in endpoint:
            assert method == "GET"
            query = parse_qs(urlsplit(endpoint).query)
            assert query["state"] == ["open"] and query["page"] == ["1"]
            assert "head" not in query and "base" not in query
            pull_checks += 1
            if open_after is not None and pull_checks >= open_after:
                return [pull_request()]
            return pulls or []
        if endpoint == "repos/owner/repo":
            return {"default_branch": "main"}
        if endpoint.endswith("/git/ref/heads/main"):
            return {"object": {"sha": base}}
        if endpoint.endswith("/git/commits/base"):
            return {"tree": {"sha": "base-tree"}}
        if "/git/matching-refs/" in endpoint:
            return [{"ref": f"refs/heads/{BRANCH}", "object": {"sha": "previous"}}] if branch_exists else []
        if endpoint.endswith("/git/trees"):
            return {"sha": "new-tree"}
        if endpoint.endswith("/git/commits"):
            return {"sha": "new-commit", "verification": {"verified": signed}}
        if "/pulls" in endpoint:
            return {"html_url": "https://github.com/owner/repo/pull/124"}
        return {}

    monkeypatch.setattr(sync, "github", github)
    return calls


def writes(calls):
    return [(method, endpoint) for method, endpoint, _ in calls if method != "GET"]


def test_publishes_signed_pr_from_new_run_branch_and_lists_tool_changes(monkeypatch, publisher, capsys):
    calls = github_mock(monkeypatch)
    update, report = publisher
    sync.publish("owner/repo", update, report, BRANCH)
    commit = next(payload for _, endpoint, payload in calls if endpoint.endswith("/git/commits"))
    assert "author" not in commit and "committer" not in commit
    assert commit["parents"] == ["base"]
    assert [(method, payload) for method, endpoint, payload in calls if "/git/refs" in endpoint] == [
        ("POST", {"ref": f"refs/heads/{BRANCH}", "sha": "new-commit"})
    ]
    pull = calls[-1][2]
    assert pull["head"] == BRANCH and pull["base"] == "main"
    body = pull["body"]
    assert "| evo-files | 1.0 | 2.0 |" in body
    assert "## Description" in body and "## Checklist" in body
    assert "<!-- Describe your proposed changes in detail -->" in body
    assert "### Added tools\n\n- `sdk_added` (data, read)\n" in body
    assert "### Removed tools\n\n- `sdk_removed`\n" in body
    assert "### Changed tools\n\n- `sdk_changed`: description\n" in body
    assert "sdk_kept" not in body
    assert "maintainer must approve the GitHub Actions runs" in body
    assert capsys.readouterr().out == "PR_READY: https://github.com/owner/repo/pull/124\n"


def test_unchanged_tool_lists_say_none(monkeypatch, publisher):
    calls = github_mock(monkeypatch)
    before = (Path.cwd() / sync.CATALOGUE).read_text()
    monkeypatch.setattr(sync, "run", lambda command: before if command[:2] == ["git", "show"] else "base")
    sync.publish("owner/repo", *publisher, BRANCH)
    body = calls[-1][2]["body"]
    for heading in ("Added tools", "Removed tools", "Changed tools"):
        assert f"### {heading}\n\n- None.\n" in body


def test_pr_summary_names_added_and_removed_exclusions(monkeypatch, publisher):
    calls = github_mock(monkeypatch)
    update, report = publisher
    content = json.loads(report.read_text())
    entry = {
        "sdk_package": "evo-files",
        "client": "FileAPIClient",
        "operation": "old_operation",
        "reason": "Covered by the existing file tool.",
    }
    content["removed_exclusions"] = [entry]
    content["proposed_exclusions"] = [{**entry, "operation": "new_operation", "reason": "Unsupported output."}]
    report.write_text(json.dumps(content))
    sync.publish("owner/repo", update, report, BRANCH)
    body = calls[-1][2]["body"]
    assert "Removed exception for `evo-files/FileAPIClient/old_operation`: Covered by the existing file tool." in body
    assert "Proposed exception for `evo-files/FileAPIClient/new_operation`: Unsupported output." in body


@pytest.mark.parametrize("scenario", ["first-update", "mixed-exclusions", "no-op"])
def test_prepare_generate_check_publish_end_to_end(monkeypatch, tmp_path, scenario, capsys):
    from evo_mcp.sdk_catalogue import Catalogue, Operation, json_text

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github/pull_request_template.md").write_text((ROOT / ".github/pull_request_template.md").read_text())
    path = tmp_path / sync.CATALOGUE
    path.parent.mkdir(parents=True)
    exclusions = path.with_name("operation_exclusions.json")
    before = Catalogue(sdk_versions={"evo-files": "1.0"}, tools=[])
    path.write_text(json_text(before.model_dump()))
    old = {"sdk_package": "evo-files", "client": "FileAPIClient", "operation": "removed", "reason": "Existing tool."}
    exclusions.write_text(json_text([old] if scenario == "mixed-exclusions" else []))
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["evo-files==1.0"]\n')
    lock = tmp_path / "uv.lock"
    lock.write_text('[[package]]\nname = "evo-files"\nversion = "1.0"\n')
    originals = {name: Path(name).read_text() for name in sync.SYNC_PATHS}
    target = "1.0" if scenario == "no-op" else "2.0"

    def commands(command, **kwargs):
        if command[:2] == ["uv", "add"]:
            assert kwargs["env"]["UV_DEFAULT_INDEX"] == "https://pypi.org/simple"
            lock.write_text(f'[[package]]\nname = "evo-files"\nversion = "{target}"\n')
            (tmp_path / "pyproject.toml").write_text(f'[project]\ndependencies = ["evo-files=={target}"]\n')
            return ""
        if command[:2] == ["git", "show"]:
            return originals[sync.CATALOGUE]
        assert command == ["git", "rev-parse", "HEAD"]
        return "base"

    monkeypatch.setattr(sync, "SDK_PACKAGES", ("evo-files",))
    monkeypatch.setattr(sync, "latest_release", lambda package: target)
    monkeypatch.setattr(sync, "run", commands)
    monkeypatch.setattr(
        sync, "changed_files", lambda: [name for name, text in originals.items() if Path(name).read_text() != text]
    )
    monkeypatch.setenv("GH_TOKEN", "test-token")
    calls = github_mock(monkeypatch)
    update, report = tmp_path / "update.json", tmp_path / "report.json"
    assert sync.prepare("owner/repo", update)

    spec = importlib.util.spec_from_file_location("generate_e2e", ROOT / "scripts/generate_sdk_catalogue.py")
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)

    async def unsupported(self) -> bytearray:
        """An operation needing an exclusion."""

    operations = (
        [Operation("evo-files", "evo.files", "FileAPIClient", "replacement", unsupported, "read", None)]
        if scenario == "mixed-exclusions"
        else []
    )
    monkeypatch.setattr(generator, "discover_operations", lambda: operations)
    monkeypatch.setattr(generator, "installed_versions", sync.locked_versions)
    monkeypatch.setattr(generator, "hand_authored_tool_names", AsyncMock(return_value=set()))
    monkeypatch.setattr(generator, "validate_catalogue_registration", AsyncMock())
    args = ["generate"]
    monkeypatch.setattr(sys, "argv", [*args, "--update", "--propose-exclusions", "--report", str(report)])
    assert generator.main(catalogue_path=path, exclusions_path=exclusions) == 0
    monkeypatch.setattr(sys, "argv", [*args, "--check"])
    assert generator.main(catalogue_path=path, exclusions_path=exclusions) == 0
    sync.publish("owner/repo", update, report, BRANCH)
    if scenario == "no-op":
        assert writes(calls) == []
        assert "NO_OP:" in capsys.readouterr().out
    else:
        assert calls[-1][0:2] == ("POST", "repos/owner/repo/pulls")
        assert "| evo-files | 1.0 | 2.0 |" in calls[-1][2]["body"]
        if scenario == "mixed-exclusions":
            assert "Removed exception for `evo-files/FileAPIClient/removed`" in calls[-1][2]["body"]
            assert "Proposed exception for `evo-files/FileAPIClient/replacement`" in calls[-1][2]["body"]


@pytest.mark.parametrize("open_after", [1, 2, 3])
def test_intervening_open_pr_is_never_duplicated(monkeypatch, publisher, capsys, open_after):
    calls = github_mock(monkeypatch, open_after=open_after)
    sync.publish("owner/repo", *publisher, BRANCH)
    assert "SKIPPED: SDK update PR is already open" in capsys.readouterr().out
    assert not any("/pulls" in endpoint for _, endpoint in writes(calls))
    assert any("/git/refs" in endpoint for _, endpoint in writes(calls)) == (open_after == 3)
    if open_after == 1:
        assert writes(calls) == []


def test_existing_run_branch_is_never_reused(monkeypatch, publisher):
    calls = github_mock(monkeypatch, branch_exists=True)
    with pytest.raises(ValueError, match="never reuses branches"):
        sync.publish("owner/repo", *publisher, BRANCH)
    assert writes(calls) == []


def test_missing_write_token_fails_before_github_calls(monkeypatch, publisher):
    monkeypatch.delenv("GH_TOKEN")
    calls = github_mock(monkeypatch)
    with pytest.raises(ValueError, match="GITHUB_TOKEN"):
        sync.publish("owner/repo", *publisher, BRANCH)
    assert calls == []


def test_ref_write_failure_does_not_create_pr_or_report_success(monkeypatch, publisher, capsys):
    calls = github_mock(monkeypatch)
    github = sync.github

    def fail_ref_write(method, endpoint, payload=None):
        if method == "POST" and "/git/refs" in endpoint:
            raise RuntimeError("GitHub rejected the ref update")
        return github(method, endpoint, payload)

    monkeypatch.setattr(sync, "github", fail_ref_write)
    with pytest.raises(RuntimeError, match="rejected the ref update"):
        sync.publish("owner/repo", *publisher, BRANCH)
    assert not any("/pulls" in endpoint for _, endpoint in writes(calls))
    assert "PR_READY" not in capsys.readouterr().out


def test_unsigned_commit_never_creates_branch_or_pr(monkeypatch, publisher):
    calls = github_mock(monkeypatch, signed=False)
    with pytest.raises(ValueError, match="No branch was updated"):
        sync.publish("owner/repo", *publisher, BRANCH)
    assert not any("/git/refs" in endpoint or "/pulls" in endpoint for _, endpoint in writes(calls))


def test_changed_base_never_creates_commit(monkeypatch, publisher):
    calls = github_mock(monkeypatch, base="advanced")
    with pytest.raises(ValueError, match="base branch advanced"):
        sync.publish("owner/repo", *publisher, BRANCH)
    assert writes(calls) == []


def test_base_advance_after_signing_never_creates_branch(monkeypatch, publisher):
    calls = github_mock(monkeypatch)
    github = sync.github
    base_reads = 0

    def advance_base(method, endpoint, payload=None):
        nonlocal base_reads
        result = github(method, endpoint, payload)
        if endpoint.endswith("/git/ref/heads/main"):
            base_reads += 1
            if base_reads == 2:
                return {"object": {"sha": "advanced"}}
        return result

    monkeypatch.setattr(sync, "github", advance_base)
    with pytest.raises(ValueError, match="advanced before publication"):
        sync.publish("owner/repo", *publisher, BRANCH)
    assert not any("/git/refs" in endpoint or "/pulls" in endpoint for _, endpoint in writes(calls))


def test_unexpected_changes_are_not_published(monkeypatch):
    monkeypatch.setattr(sync, "run", lambda command: "README.md")
    with pytest.raises(ValueError, match="unexpected files"):
        sync.changed_files()


@pytest.fixture
def update_bundle(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    files = {name: (ROOT / name).read_text() for name in sync.SYNC_PATHS}
    for name, text in files.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    versions = sync.locked_versions()
    data = {
        "base": "base",
        "files": files,
        "update": {"before": versions, "after": versions},
        "report": {"sdk_versions": versions},
    }
    artifact = tmp_path / "artifact"
    artifact.mkdir()
    path = artifact / "sdk-bundle.json"
    path.write_text(json.dumps(data))
    monkeypatch.setattr(sync, "run", lambda command: "" if command[1] == "status" else "base")
    return path, data


@pytest.mark.parametrize(
    "change",
    ["path", "base", "manifest", "source", "url", "versions", "before", "nontext", "extra-field"],
)
def test_untrusted_bundle_rejected_without_writes(monkeypatch, update_bundle, change):
    path, data = update_bundle
    if change == "path":
        data["files"]["../injected.py"] = "print('no')"
    elif change == "base":
        data["base"] = "stale"
    elif change == "manifest":
        data["files"]["pyproject.toml"] += '\n[build-system]\nrequires = ["unreviewed"]\n'
    elif change == "source":
        data["files"]["uv.lock"] = data["files"]["uv.lock"].replace(
            "https://pypi.org/simple", "https://unapproved.invalid/simple"
        )
    elif change == "url":
        data["files"]["uv.lock"] = data["files"]["uv.lock"].replace("files.pythonhosted.org", "unapproved.invalid")
    elif change == "versions":
        data["files"][sync.CATALOGUE] = data["files"][sync.CATALOGUE].replace('"0.12.1"', '"0.12.2"')
    elif change == "before":
        data["update"]["before"] = {}
    elif change == "nontext":
        data["files"]["uv.lock"] = None
    else:
        data["script"] = "injected"
    path.write_text(json.dumps(data))
    github = Mock(side_effect=AssertionError("No GitHub call expected"))
    monkeypatch.setattr(sync, "github", github)
    before = {name: Path(name).read_bytes() for name in sync.SYNC_PATHS}
    with pytest.raises(ValueError):
        sync.publish_bundle("owner/repo", path, BRANCH)
    github.assert_not_called()
    assert before == {name: Path(name).read_bytes() for name in sync.SYNC_PATHS}


def test_bundle_publication_rechecks_live_base(monkeypatch, update_bundle):
    path, _ = update_bundle
    calls = github_mock(monkeypatch, base="advanced")
    with pytest.raises(ValueError, match="base branch advanced"):
        sync.publish_bundle("owner/repo", path, BRANCH)
    assert writes(calls) == []


def test_bundle_publication_passes_validated_data_without_executing_it(monkeypatch, update_bundle):
    path, data = update_bundle
    github_mock(monkeypatch)
    publish = Mock()
    monkeypatch.setattr(sync, "publish", publish)
    sync.publish_bundle("owner/repo", path, BRANCH)
    publish.assert_called_once_with("owner/repo", data["update"], data["report"], BRANCH)


def test_bundle_refuses_extra_artifact_files(monkeypatch, update_bundle):
    path, _ = update_bundle
    (path.parent / "extra.py").write_text("raise RuntimeError('must not run')")
    with pytest.raises(ValueError, match="Unexpected files"):
        sync.publish_bundle("owner/repo", path, BRANCH)


def test_bundle_export_validates_changed_paths(monkeypatch, update_bundle, tmp_path):
    path, data = update_bundle
    update, report = tmp_path / "update.json", tmp_path / "report.json"
    update.write_text(json.dumps(data["update"]))
    report.write_text(json.dumps(data["report"]))
    monkeypatch.setattr(sync, "changed_files", lambda: ["uv.lock"])
    sync.bundle(update, report, path)
    assert json.loads(path.read_text()) == data


def test_publisher_can_load_without_site_packages():
    result = subprocess.run(
        [sys.executable, "-I", "-S", str(ROOT / "scripts/sync_sdk_catalogue.py"), "publish-bundle", "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--bundle" in result.stdout


def test_direct_publish_cli_cannot_bypass_bundle_validation(monkeypatch):
    publish = Mock()
    monkeypatch.setattr(sync, "publish", publish)
    monkeypatch.setattr(sys, "argv", ["sync", "publish"])
    with pytest.raises(SystemExit) as error:
        sync.main()
    assert error.value.code == 2
    publish.assert_not_called()


def test_workflow_isolates_write_permissions_and_untrusted_artifacts():
    import yaml

    workflow = yaml.safe_load((ROOT / ".github/workflows/sync-sdk-catalogue.yaml").read_text())
    generate, publish = workflow["jobs"]["generate"], workflow["jobs"]["publish"]
    assert set(generate["permissions"].values()) == {"read"}
    assert publish["needs"] == "generate"
    assert publish["permissions"] == {"contents": "write", "pull-requests": "write"}
    commands = "\n".join(step.get("run", "") for step in publish["steps"])
    assert "uv " not in commands and "pip " not in commands
    assert "python -I scripts/sync_sdk_catalogue.py publish-bundle" in commands
    checkout = next(step for step in publish["steps"] if step.get("uses", "").startswith("actions/checkout"))
    assert checkout["with"] == {"ref": "${{ github.sha }}", "persist-credentials": False}
