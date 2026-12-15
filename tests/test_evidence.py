"""Prove a release can only reuse matching commands from the exact gated run."""

import json

import pytest
from typer.testing import CliRunner

from pdum.ship import config, evidence, packages, release
from pdum.ship.cli import app
from pdum.ship.repo import Repo


@pytest.fixture
def coverage(single_repo, tmp_path, monkeypatch):
    monkeypatch.chdir(single_repo.root)
    path = single_repo.root / "pyproject.toml"
    path.write_text(
        path.read_text()
        + """
[tool.ship.packages.demo-pkg]
test = ["echo covered", "echo release-only"]
[tool.ship.ci]
full-test = ["echo covered"]
"""
    )
    base = single_repo.commit_all("checks")
    single_repo.git("push", "origin", "main")
    for key, value in dict(
        GITHUB_REPOSITORY="demo/repo",
        GITHUB_REF="refs/heads/main",
        GITHUB_ACTIONS="true",
        GITHUB_RUN_ID="42",
        GITHUB_RUN_ATTEMPT="3",
        SHIP_VALIDATED_RUN="42.3",
        GITHUB_SHA=base,
        GITHUB_WORKFLOW_REF="demo/repo/.github/workflows/ci.yml@refs/heads/main",
    ).items():
        monkeypatch.setenv(key, value)
    receipt = tmp_path / "ship-ci.json"
    result = CliRunner().invoke(app, ["ci", "run", "--all", "--suite", "all", "--receipt", str(receipt)])
    assert result.exit_code == 0, result.output
    assert "echo covered" not in receipt.read_text()
    data = json.loads(receipt.read_text())

    def download(run, repository, name):
        assert (run, repository, name) == ("42", "demo/repo", "ship-ci-3-all")
        return data.copy()

    monkeypatch.setattr(evidence, "_download", download)
    return data, Repo(single_repo.root), config.load(single_repo.root)


def test_real_version_only_build_reuses_only_the_exact_command(coverage, monkeypatch):
    _, repo, cfg = coverage
    targets = packages.discover(cfg)
    plan = release.plan(repo, cfg, targets, selected=targets[0], bump="minor", version=None, registry_check=False)
    calls = []
    monkeypatch.setattr(release, "_run_shell", lambda command, *args: calls.append(command))
    release.execute(repo, cfg, plan, run_tests=True, publish=False, push=False, say=print)
    assert calls == ["echo release-only"]
    assert repo.is_clean()


def test_unavailable_or_mismatched_evidence_always_runs_tests(coverage, monkeypatch):
    data, repo, cfg = coverage
    pkg = packages.discover(cfg)[0]
    base = repo.head()
    packages.write_version(cfg.root, pkg, "0.1.0")

    def commands():
        return evidence.covered(repo, base, pkg, "0.1.0", print)

    assert commands() == {evidence.command_id("echo covered")}
    for key in ("run", "head", "workflow", "attempt", "repository", "suite", "commands", "schema"):
        original = data[key]
        data[key] = "wrong"
        assert not commands()
        data[key] = original
    monkeypatch.delenv("SHIP_VALIDATED_RUN")
    assert not commands()
    monkeypatch.setenv("SHIP_VALIDATED_RUN", "42.3")
    monkeypatch.setattr(evidence, "_download", lambda *_: (_ for _ in ()).throw(OSError("offline")))
    assert not commands()


@pytest.mark.parametrize("path", ["pyproject.toml", "uv.lock", "tests/test_ok.py"])
def test_non_version_drift_invalidates_evidence(coverage, path):
    _, repo, cfg = coverage
    pkg = packages.discover(cfg)[0]
    packages.write_version(cfg.root, pkg, "0.1.0")
    with (repo.root / path).open("a") as stream:
        stream.write("\n[unexpected]\nchange = true\n")
    assert not evidence.covered(repo, repo.head(), pkg, "0.1.0", print)
