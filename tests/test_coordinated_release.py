"""Release real distributions to disposable git repositories. Registry operations are fakes."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from pdum.ship import cli, config, coordinated, packages, registry, release
from pdum.ship.repo import Repo
from pdum.ship.versions import Version


@pytest.fixture
def pair(workspace_repo, monkeypatch):
    demo = workspace_repo
    monkeypatch.chdir(demo.root)
    # A previously released dependency, and a consumer that will have a different version.
    subprocess.run(["uv", "version", "--package", "demo-a", "1.4.3+dev", "--no-sync"], check=True)
    dep = Path("packages/b/pyproject.toml")
    dep.write_text(
        dep.read_text().replace("dependencies = []", 'dependencies = [\n    "Demo_A>=1.4",  # keep this note\n]')
        + "\n[tool.uv.sources]\ndemo-a = { workspace = true }\n"
    )
    subprocess.run(["uv", "lock"], check=True)
    demo.commit_all("configure dependency")
    demo.git("tag", "demo-a-v1.4.3")
    demo.git("push", "-q", "origin", "main", "--tags")
    return demo


def plan(demo):
    cfg = config.load(demo.root)
    members = packages.discover(cfg)
    repo = Repo(demo.root)
    return (
        repo,
        cfg,
        release.plan(repo, cfg, members, selected=members[::-1], bump="minor", version=None, registry_check=False),
    )


@pytest.mark.parametrize("names", [["demo-b", "demo-a"], ["demo-b,demo-a"]])
def test_dry_run_names_order_versions_and_floors(pair, names):
    repo = Repo(pair.root)
    head = repo.head()
    result = CliRunner().invoke(cli.app, ["release", *names, "--bump", "minor", "--dry-run", "--no-registry-check"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "Publication order: demo-a → demo-b" in result.output
    assert "Demo_A>=1.4 → Demo_A>=1.5.0" in result.output
    assert "demo-b-v0.1.0" in result.output and "demo-a-v1.5.0" in result.output
    assert repo.is_clean() and repo.head() == head and not (pair.root / "dist").exists()


def test_publication_order_real_build_tag_and_restore(pair):
    result = CliRunner().invoke(
        cli.app,
        ["release", "--plan-first", "--no-registry-check", "--no-publish", "--bump", "minor", "--", "demo-b,demo-a"],
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert result.output.count("→ tests for") == 1
    assert "dry run: nothing written" in result.output
    assert "Validated the same plan at" in result.output
    assert pair.origin_tags() == ["demo-a-v1.4.3", "demo-a-v1.5.0", "demo-b-v0.1.0"]
    repo = Repo(pair.root)
    assert repo.is_clean() and repo.head() == repo.rev_parse("origin/main")
    assert repo.tag_commit("demo-a-v1.5.0") == repo.tag_commit("demo-b-v0.1.0")
    assert "Demo_A>=1.5.0" in repo.git("show", "demo-b-v0.1.0:packages/b/pyproject.toml")
    for name, version in [("a", "1.5.0+dev"), ("b", "0.1.0+dev")]:
        body = Path(f"packages/{name}/pyproject.toml").read_text()
        assert tomllib.loads(body)["project"]["version"] == version
    assert "Demo_A>=1.5.0" in body and "# keep this note" in body
    subprocess.run(["uv", "lock", "--check"], check=True)


def test_coupled_selection_and_ambiguous_or_duplicate_packages_refused(pair):
    repo, cfg, _ = plan(pair)
    members = packages.discover(cfg)
    with pytest.raises(release.ReleaseError, match="distinct"):
        release.plan(repo, cfg, members, selected=members * 2, bump="minor", version=None, registry_check=False)
    with pytest.raises(release.ReleaseError, match="--version"):
        release.plan(repo, cfg, members, selected=members, bump=None, version=Version(9, 0, 0), registry_check=False)
    for arg in ["demo-a,", "demo-b,,demo-a", "demo-b,demo-b"]:
        assert (
            CliRunner()
            .invoke(cli.app, ["release", arg, "--bump", "minor", "--dry-run", "--no-registry-check"])
            .exit_code
            == 1
        )


def test_unsafe_floor_cycle_disabled_package_and_optional_dependency(pair):
    root = Path("pyproject.toml")
    original = root.read_text()
    root.write_text(original + "\n[tool.ship.packages.demo-a]\npublish = false\n")
    with pytest.raises(release.ReleaseError, match="publishable Python"):
        plan(pair)
    root.write_text(original)
    a = Path("packages/a/pyproject.toml")
    a.write_text(a.read_text() + '\n[project.optional-dependencies]\ntest = ["demo-b>=0"]\n')
    with pytest.raises(release.ReleaseError, match="cyclic"):
        plan(pair)
    b = Path("packages/b/pyproject.toml")
    b.write_text(b.read_text().replace("Demo_A>=1.4", "Demo_A>=1.4,<2"))
    with pytest.raises(release.ReleaseError, match="single >= floor"):
        plan(pair)
    b.write_text(b.read_text().replace("Demo_A>=1.4,<2", "external>=1"))
    _, cfg, planned = plan(pair)
    assert [i.package.name for i in planned.items] == ["demo-b", "demo-a"]
    coordinated.edit(cfg, planned.floors)
    assert 'test = ["demo-b>=0.1.0"]' in a.read_text()


def test_existing_version_stops_whole_plan(pair, monkeypatch):
    asked = []

    def exists(cfg, package, version):
        asked.append((package.name, version))
        return package.name == "demo-b"

    monkeypatch.setattr(registry, "has", exists)
    result = CliRunner().invoke(cli.app, ["release", "demo-b,demo-a", "--bump", "minor", "--plan-first"])
    assert result.exit_code == 1 and "already has demo-b" in result.output
    assert asked == [("demo-a", "1.5.0"), ("demo-b", "0.1.0")]
    assert Repo(pair.root).is_clean() and not Path("dist").exists()


def test_revalidation_blocks_a_changed_plan(pair, monkeypatch):
    real_plan = release.plan
    calls = 0

    def change(*args, **kwargs):
        nonlocal calls
        calls += 1
        result = real_plan(*args, **kwargs)
        if calls == 2:
            result.items[0].version = Version(9, 0, 0)
        return result

    monkeypatch.setattr(release, "plan", change)
    result = CliRunner().invoke(
        cli.app, ["release", "demo-b,demo-a", "--bump", "minor", "--plan-first", "--no-registry-check", "--no-publish"]
    )
    assert result.exit_code == 1 and "changed after the dry run" in result.output
    assert Repo(pair.root).is_clean() and not Path("dist").exists()


def test_test_failure_restores_floors_lock_and_versions(pair, monkeypatch):
    repo, cfg, planned = plan(pair)
    monkeypatch.setattr(release, "default_tests", lambda *_: ["exit 1"])
    monkeypatch.setattr(release, "_publish", lambda *_: pytest.fail("unexpected upload"))
    with pytest.raises(release.ReleaseError, match="command failed"):
        release.execute(repo, cfg, planned, publish=True, push=True, run_tests=True, say=lambda _: None)
    assert repo.is_clean()
    assert pair.origin_tags() == ["demo-a-v1.4.3"]


@pytest.mark.parametrize("bad", ["demo-a", "demo-b", "none"])
def test_confirm_each_upload_before_next_and_preserve_interruption(pair, monkeypatch, bad):
    repo, cfg, planned = plan(pair)
    events = []
    published = {}

    def upload(cfg, item, files, say):
        name = item.package.name
        events.append(f"upload {name}")
        published[name] = files

    def metadata(target, name):
        events.append(f"check {name}")
        return 200, {
            "files": [
                {
                    "filename": f.name,
                    "hashes": {"sha256": "bad" if name == bad else hashlib.sha256(f.read_bytes()).hexdigest()},
                }
                for f in published[name]
            ]
        }

    monkeypatch.setattr(release, "_publish", upload)
    monkeypatch.setattr(registry, "python_metadata", metadata)
    expected = ["upload demo-a", "check demo-a", "upload demo-b", "check demo-b"]
    if bad == "none":
        release.execute(repo, cfg, planned, publish=True, push=True, run_tests=True, say=lambda _: None)
        assert events == expected and repo.is_clean()
        return
    with pytest.raises(release.ReleaseError, match="registry verification"):
        release.execute(repo, cfg, planned, publish=True, push=True, run_tests=True, say=lambda _: None)
    assert events == (expected if bad == "demo-b" else expected[:2])
    receipt = json.loads(Path("dist/ship-recovery/release.json").read_text())
    assert receipt["uncertain"] == bad
    assert receipt["uploaded"] == ([] if bad == "demo-a" else ["demo-a"])
    assert "Demo_A>=1.5.0" in Path("dist/ship-recovery/release.patch").read_text()
    assert pair.origin_tags() == ["demo-a-v1.4.3"]


def test_action_preserves_one_argument_and_validates_boolean_controls(tmp_path):
    doc = yaml.safe_load((Path(__file__).parents[1] / ".github/actions/release/action.yml").read_text())
    step = next(s for s in doc["runs"]["steps"] if s["name"] == "ship release")
    uv = tmp_path / "uv"
    uv.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    uv.chmod(0o755)
    for dry_run in ["true", "false", "unexpected"]:
        summary = tmp_path / f"{dry_run}.summary"
        subprocess.run(
            ["bash", "-eo", "pipefail", "-c", step["run"]],
            env={
                **os.environ,
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "GITHUB_STEP_SUMMARY": str(summary),
                "PACKAGE": "demo-a,demo-b",
                "BUMP": "minor",
                "DRY_RUN": dry_run,
                "PLAN_FIRST": "true",
            },
            check=True,
        )
        args = summary.read_text().splitlines()
        assert args[-3:] == ["--plan-first" if dry_run == "false" else "--dry-run", "--", "demo-a,demo-b"]


def test_release_gate_checks_short_runs_promptly(monkeypatch):
    gate = Path(__file__).parents[1] / ".github/actions/release/check_ci.py"
    scope = {"__name__": "test_gate"}
    exec(compile(gate.read_text(), str(gate), "exec"), scope)
    scope["candidates"] = lambda head: [head]
    monkeypatch.setenv("SHA", "head")
    monkeypatch.setenv("BRANCH", "main")
    monkeypatch.setenv("WORKFLOW", "ci.yml")
    waits = []
    monkeypatch.setattr(scope["time"], "sleep", waits.append)
    monkeypatch.setattr(scope["subprocess"], "check_output", lambda *args, **kwargs: "[]")
    with pytest.raises(SystemExit, match="Timed out"):
        scope["main"]()
    assert waits[:24] == [5] * 24
    assert sum(waits) == 1800


def test_lock_drift_prevents_publication_and_restores_sources(pair, monkeypatch):
    repo, cfg, planned = plan(pair)
    original = release._run

    def run(args, *a, **kw):
        original(args, *a, **kw)
        if args == ["uv", "lock"]:
            lock = Path("uv.lock")
            lock.write_text("changed = true\n" + lock.read_text())

    monkeypatch.setattr(release, "_run", run)
    monkeypatch.setattr(release, "_publish", lambda *_: pytest.fail("unexpected upload"))
    with pytest.raises(release.ReleaseError, match="unchanged lock"):
        release.execute(repo, cfg, planned, publish=True, push=True, run_tests=True, say=lambda _: None)
    assert repo.is_clean()
    assert pair.origin_tags() == ["demo-a-v1.4.3"]


def test_registry_metadata_lag_does_not_repeat_an_upload(pair, monkeypatch):
    _, cfg, planned = plan(pair)
    metadata = iter([(404, None), (200, {"files": []}), (200, {"files": [{"filename": "demo.whl"}]})])
    pauses = []
    monkeypatch.setattr(registry, "python_metadata", lambda *_: next(metadata))
    monkeypatch.setattr(coordinated.time, "sleep", pauses.append)
    file = Path("demo.whl")
    file.write_bytes(b"test")
    coordinated.verify_upload(cfg, planned.items[0].package, [file])
    assert pauses == [1, 2]


@pytest.mark.parametrize("option", ["--no-registry-check", "--skip-tests", "--no-push"])
def test_cli_publication_checks_cannot_be_disabled(pair, option):
    result = CliRunner().invoke(cli.app, ["release", "demo-b,demo-a", "--bump", "minor", option])
    assert result.exit_code == 1 and "planned publication requires registry checks" in result.output
    assert Repo(pair.root).is_clean()


def test_moving_remote_prevents_first_upload(pair, monkeypatch):
    repo, cfg, planned = plan(pair)
    monkeypatch.setattr(repo, "rev_parse", lambda ref: "changed")
    monkeypatch.setattr(release, "_publish", lambda *_: pytest.fail("unexpected upload"))
    with pytest.raises(release.ReleaseError, match="remote advanced"):
        release.execute(repo, cfg, planned, publish=True, push=True, run_tests=True, say=lambda _: None)
    assert repo.is_clean() and pair.origin_tags() == ["demo-a-v1.4.3"]
