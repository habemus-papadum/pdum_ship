"""Use real git diffs, including untracked files, renames and canceled push history."""

import json
from types import SimpleNamespace

import pytest
from conftest import _init_repo
from typer.testing import CliRunner

from pdum.ship import ci, config
from pdum.ship.cli import app
from pdum.ship.repo import Repo


@pytest.fixture
def mixed(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    d = _init_repo(root, tmp_path / "bare")
    monkeypatch.chdir(root)
    d.write(
        "pyproject.toml",
        """
[project]
name = "mixed"
version = "0"
[tool.uv]
package = false
[tool.uv.workspace]
members = ["py/*"]
[tool.ship]
ours = ["demo-*"]
versioning = false
pnpm-root = "web"
shared-paths = ["tools/**"]
[tool.ship.ci]
always-test = ["echo policy"]
full-test = ["echo full"]
[tool.ship.ci.paths]
"contracts/*.json" = ["demo-api"]
[tool.ship.packages.demo-core]
test = ["echo py"]
[tool.ship.packages.demo-api]
test = ["echo release"]
ci-test = ["echo py", "echo api"]
test-dependencies = ["@demo/site"]
[tool.ship.packages."@demo/site"]
test = ["echo site"]
[tool.ship.packages."@demo/client"]
test-dependencies = ["demo-api"]
test = ["echo client"]
""",
    )
    d.write("py/core/pyproject.toml", '[project]\nname="demo-core"\nversion="1"')
    d.write(
        "py/api/pyproject.toml",
        """[project]
name="demo-api"
version="1"
[project.optional-dependencies]
test = ["Demo_Core[test]>=1"]
""",
    )
    d.write("py/extra/pyproject.toml", '[project]\nname="extra"\nversion="1"')
    d.write("web/pnpm-workspace.yaml", 'packages: ["packages/*"]')
    d.write("web/package.json", '{"name":"mixed","private":true}')
    d.write("web/packages/client/package.json", '{"name":"@demo/client"}')
    d.write(
        "web/packages/site/package.json",
        '{"name":"@demo/site","private":true,"peerDependencies":{"@demo/client":"workspace:>=1.0"}}',
    )
    d.write("web/pnpm-lock.yaml", "lockfileVersion: 9\nimporters:\n  packages/client: {dependencies: {}}\n")
    d.write(
        "uv.lock",
        """version = 1
[[package]]
name="demo-core"
source={editable="py/core"}
version="1"
dependencies=[{name="helper"}]
[[package]]
name="helper"
source={registry="example"}
version="1"
dependencies=[{name="transitive"}]
[[package]]
name="transitive"
source={registry="example"}
version="1"
""",
    )
    d.commit_all("baseline")
    return d


def plan(d, base="HEAD"):
    return ci.plan(Repo(d.root), config.load(d.root), base)


def test_python_extras_private_peer_deps_and_cycle(mixed):
    mixed.write("py/core/new.py", "")
    p = plan(mixed)
    assert p["direct"] == ["demo-core"]
    assert p["affected"] == ["@demo/client", "@demo/site", "demo-api", "demo-core"]
    assert not p["full"]
    assert p["commands"] == ["echo policy", "echo client", "echo site", "echo py", "echo api"]
    assert p["projects"][1]["reasons"] == ["depends on @demo/client"]
    result = CliRunner().invoke(app, ["ci", "plan", "--base", "HEAD"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == p
    assert "depends on demo-core" in CliRunner().invoke(app, ["affected", "--base", "HEAD"]).stdout


def test_mapped_contract_and_staged_rename(mixed):
    mixed.write("contracts/v1.json", "{}")
    assert plan(mixed)["direct"] == ["demo-api"]
    mixed.commit_all("add contract")
    mixed.git("mv", "contracts/v1.json", "py/core/tests.json")
    assert plan(mixed)["direct"] == ["demo-api", "demo-core"]


@pytest.mark.parametrize("path", ["unknown.txt", "tools/script", "py/extra/example.py", "pyproject.toml"])
def test_unknown_shared_or_untested_project_goes_full(mixed, path):
    original = (mixed.root / path).read_text() if (mixed.root / path).exists() else ""
    mixed.write(path, original + "\n")
    p = plan(mixed)
    assert p["full"] and p["reasons"]
    assert p["commands"] == ["echo policy", "echo full"]


def test_missing_base_and_no_change(mixed):
    assert plan(mixed, "missing")["full"]
    assert plan(mixed, None)["full"]
    assert plan(mixed)["commands"] == ["echo policy"]
    assert plan(mixed)["affected"] == []


def test_uv_lock_old_and_new_resolution(mixed):
    path = mixed.root / "uv.lock"
    original = path.read_text()
    path.write_text(original.replace('version="1"', 'version="2"', 1))
    assert plan(mixed)["direct"] == []
    path.write_text(
        original.replace(
            'name="transitive"\nsource={registry="example"}\nversion="1"',
            'name="transitive"\nsource={registry="example"}\nversion="2"',
        )
    )
    assert plan(mixed)["direct"] == ["demo-core"]
    path.write_text(original.partition('dependencies=[{name="transitive"}]')[0])
    assert plan(mixed)["direct"] == ["demo-core"]
    path.write_text(original.replace("version = 1", "version = 2"))
    assert plan(mixed)["full"]
    path.write_text("invalid")
    assert plan(mixed)["full"]


def test_pnpm_lock_and_nested_root(mixed):
    path = mixed.root / "web/pnpm-lock.yaml"
    path.write_text(path.read_text().replace("dependencies: {}", "dependencies: {lib: {version: 'link:../lib'}}"))
    assert plan(mixed)["direct"] == ["@demo/client"]
    path.write_text(path.read_text() + "snapshots: {lib: {}}\n")
    assert plan(mixed)["full"]


def test_deleted_workspace(mixed):
    mixed.git("rm", "py/core/pyproject.toml")
    assert plan(mixed)["full"]


def test_github_uses_validated_ancestor(mixed, monkeypatch):
    repo = Repo(mixed.root)
    good = repo.head()
    mixed.write("py/core/one.py", "")
    canceled = mixed.commit_all("changed core")
    mixed.write("web/packages/client/two.ts", "")
    current = mixed.commit_all("changed client")
    for key, value in dict(
        GITHUB_SHA=current, GITHUB_EVENT_NAME="push", GITHUB_REF_NAME="main", GITHUB_REPOSITORY="a/b"
    ).items():
        monkeypatch.setenv(key, value)
    calls = []
    original = ci.subprocess.run

    def fake(args, **kwargs):
        if args[0] != "gh":
            return original(args, **kwargs)
        calls.append(args)
        return SimpleNamespace(
            stdout=json.dumps(
                [
                    dict(headSha=canceled, event="push", status="completed", conclusion="cancelled"),
                    dict(headSha=good, event="push", status="completed", conclusion="success"),
                ]
            )
        )

    monkeypatch.setattr(ci.subprocess, "run", fake)
    base = ci.github_base(repo, "ci.yml")
    assert calls and base == good
    assert plan(mixed, base)["direct"] == ["@demo/client", "demo-core"]
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    assert ci.github_base(repo, "ci.yml") is None
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    payload = mixed.root / "event.json"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(payload))
    payload.write_text(json.dumps({"pull_request": {"base": {"sha": good}}}))
    assert ci.github_base(repo, "ci.yml") is None
    payload.write_text(json.dumps({"pull_request": {"base": {"sha": canceled}}}))
    assert ci.github_base(repo, "ci.yml") == canceled


def test_full_commands_and_failure(mixed):
    root = mixed.root / "pyproject.toml"
    root.write_text(root.read_text().replace('["echo full"]', '["exit 1","echo unreachable"]'))
    result = CliRunner().invoke(app, ["test", "--all"])
    assert result.exit_code == 1 and "validation failed" in result.output
    assert "unreachable" not in result.output
    root.write_text(root.read_text().replace('full-test = ["exit 1","echo unreachable"]', ""))
    result = CliRunner().invoke(app, ["test", "--all"])
    assert result.exit_code == 1 and "full-test" in result.output


def test_unknown_named_edge_is_an_error(mixed):
    root = mixed.root / "pyproject.toml"
    root.write_text(root.read_text().replace('test-dependencies = ["demo-api"]', 'test-dependencies = ["typo"]'))
    with pytest.raises(config.ConfigError, match="typo"):
        plan(mixed)


def test_pnpm_snapshot_peer_variants_and_root_dependencies(mixed):
    path = mixed.root / "web/pnpm-lock.yaml"
    baseline = """lockfileVersion: '9.0'
importers:
  packages/client:
    dependencies:
      alias: {version: '@demo/third@1(peer@2)'}
packages:
  '@demo/third@1': {}
  transitive@1: {resolution: {integrity: old}}
snapshots:
  '@demo/third@1(peer@2)':
    dependencies: {transitive: '1'}
  transitive@1: {}
"""
    path.write_text(baseline)
    mixed.commit_all("lock")
    path.write_text(baseline.replace("integrity: old", "integrity: new"))
    assert plan(mixed)["direct"] == ["@demo/client"]
    path.write_text(baseline.replace("packages/client:", ".:"))
    assert plan(mixed)["full"]
    path.write_text(baseline.replace("transitive: '1'", "transitive: '2'"))
    assert plan(mixed)["full"]


def test_bad_command_configuration_never_executes(mixed):
    root = mixed.root / "pyproject.toml"
    root.write_text(root.read_text().replace('test = ["echo py"]', 'test = "echo py"'))
    result = CliRunner().invoke(app, ["test", "--base", "HEAD"])
    assert result.exit_code == 1 and "test commands" in result.output


def test_rename_does_not_lose_old_dependents(mixed):
    path = mixed.root / "py/core/pyproject.toml"
    path.write_text(path.read_text().replace("demo-core", "other"))
    assert plan(mixed)["full"]


def test_github_lookup_failure_selects_full(mixed, monkeypatch):
    repo = Repo(mixed.root)
    monkeypatch.setenv("GITHUB_SHA", repo.head())
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    monkeypatch.setenv("GITHUB_REPOSITORY", "demo/repo")
    original = ci.subprocess.run

    def broken(args, **kwargs):
        if args[0] == "gh":
            raise OSError("offline")
        return original(args, **kwargs)

    monkeypatch.setattr(ci.subprocess, "run", broken)
    result = CliRunner().invoke(app, ["ci", "plan", "--github"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["full"]


def test_actions_recomputes_the_plan_before_execution(mixed, monkeypatch, tmp_path):
    repo = Repo(mixed.root)
    base = repo.head()
    mixed.write("py/core/new.py", "hello")
    head = mixed.commit_all("implementation")
    monkeypatch.setattr(ci, "github_base", lambda *args: base)
    for key, value in dict(
        GITHUB_SHA=head,
        GITHUB_EVENT_NAME="push",
        SHIP_CI_MODE="affected",
        GITHUB_OUTPUT=str(tmp_path / "output"),
        GITHUB_STEP_SUMMARY=str(tmp_path / "summary"),
    ).items():
        monkeypatch.setenv(key, value)
    runner = CliRunner()
    result = runner.invoke(app, ["ci", "plan", "--github", "--actions"])
    assert result.exit_code == 0, result.output
    outputs = dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines())
    assert json.loads(outputs["suites"]) == ["python", "javascript"]
    assert outputs["full"] == "false" and outputs["base"] == base
    args = ["ci", "run", "--base", base, "--digest", outputs["digest"], "--suite"]
    result = runner.invoke(app, [*args, "python"])
    assert result.exit_code == 0 and "echo api" in result.output and "echo site" not in result.output
    result = runner.invoke(app, [*args, "javascript"])
    assert result.exit_code == 0 and "echo site" in result.output and "echo policy" not in result.output
    mixed.write("unknown", "")
    assert runner.invoke(app, [*args, "python"]).exit_code != 0


@pytest.mark.parametrize(
    "mode,event",
    [
        ("shadow", "push"),
        ("unknown", "pull_request"),
        ("full", "push"),
        ("affected", "schedule"),
        ("affected", "workflow_dispatch"),
    ],
)
def test_force_full(mixed, monkeypatch, mode, event):
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("SHIP_CI_MODE", mode)
    base = Repo(mixed.root).head()
    mixed.write("py/api/probe", "")
    monkeypatch.setenv("GITHUB_SHA", mixed.commit_all("probe"))
    assert ci.actions_outputs(plan(mixed, base))["full"] == "true"


def test_docs_policy_and_protected_consumer(mixed):
    root = mixed.root / "pyproject.toml"
    root.write_text(
        root.read_text().replace(
            "[tool.ship.ci]",
            """[tool.ship.ci]
docs-paths=["docs/**", "py/core/*.md"]
full-projects=["demo-api"]""",
        )
    )
    mixed.commit_all("policy")
    mixed.write("docs/readme.md", "")
    mixed.write("py/core/guide.md", "")
    assert plan(mixed)["commands"] == ["echo policy"]
    mixed.write("docs/test.py", "")
    assert plan(mixed)["full"]
    mixed.commit_all("base")
    mixed.write("py/core/source.py", "")
    assert "full coverage required for demo-api" in plan(mixed)["reasons"]


def test_failed_command_cannot_issue_receipt(mixed, tmp_path):
    root = mixed.root / "pyproject.toml"
    root.write_text(root.read_text().replace('["echo full"]', '["exit 1"]'))
    mixed.commit_all("fail")
    path = tmp_path / "ship-ci.json"
    result = CliRunner().invoke(app, ["ci", "run", "--all", "--suite", "all", "--receipt", str(path)])
    assert result.exit_code == 1 and "validation failed" in result.output
    assert not path.exists()


def configure(mixed, settings="", extra=""):
    root = mixed.root / "pyproject.toml"
    root.write_text(root.read_text().replace("[tool.ship.ci]", "[tool.ship.ci]\n" + settings) + extra)
    return mixed.commit_all("configure CI")


def test_report_ignores_only_unowned_paths(mixed):
    configure(mixed, 'unowned-paths="report"\ndocs-paths=["*.md"]')
    mixed.write("experiments/idea/pyproject.toml", "[project]")
    mixed.write("AGENTS.md", "")
    p = plan(mixed)
    assert p["unowned"] == ["experiments/idea/pyproject.toml"]
    assert p["ignored"] == ["AGENTS.md"]
    assert p["commands"] == ["echo policy"]
    assert not p["full"] and not p["skip"]
    mixed.write("py/core/source.py", "")
    p = plan(mixed)
    assert p["direct"] == ["demo-core"]
    assert p["affected"] == ["@demo/client", "@demo/site", "demo-api", "demo-core"]
    assert not p["full"] and not p["skip"]
    result = CliRunner().invoke(app, ["affected", "--base", "HEAD"])
    assert result.exit_code == 0
    assert "unowned: experiments/idea/pyproject.toml" in result.stdout
    assert "documentation: AGENTS.md" in result.stdout


def test_strict_ownership_rejects_unowned_paths(mixed):
    configure(mixed, 'unowned-paths="error"\nskip-empty=true')
    mixed.write("notes/sketch", "")
    mixed.write("py/core/file", "")
    result = CliRunner().invoke(app, ["test", "--base", "HEAD"])
    assert result.exit_code == 1
    assert "unowned paths: notes/sketch" in result.output
    assert "echo policy" not in result.output


@pytest.mark.parametrize("path", ["pyproject.toml", "web/package.json", "web/pnpm-workspace.yaml"])
def test_unowned_policy_cannot_skip_workspace_inputs(mixed, path):
    configure(mixed, 'unowned-paths="report"\nskip-empty=true')
    manifest = mixed.root / path
    manifest.write_text(manifest.read_text() + "\n")
    p = plan(mixed)
    assert p["full"] and not p["skip"]


@pytest.mark.parametrize("path", ["py/core/pyproject.toml", "web/packages/client/package.json"])
def test_removed_workspace_is_protected_in_report_mode(mixed, path):
    configure(mixed, 'unowned-paths="report"\nskip-empty=true')
    mixed.git("rm", path)
    assert plan(mixed)["full"]


def test_report_mode_preserves_existing_fallbacks(mixed):
    configure(mixed, 'unowned-paths="report"\nskip-empty=true')
    assert plan(mixed, "no-base")["full"]
    mixed.write("py/extra/a.py", "")
    assert plan(mixed)["full"]
    mixed.commit_all("change uncovered project")
    mixed.write("uv.lock", "invalid")
    assert plan(mixed)["full"]


def test_skip_empty_with_verified_base(mixed, monkeypatch, tmp_path):
    base = configure(mixed, 'unowned-paths="report"\nskip-empty=true\ndocs-paths=["README.md"]')
    mixed.write("README.md", "guide")
    mixed.write("experiment/main.py", "")
    head = mixed.commit_all("unregistered experiment")
    p = plan(mixed, base)
    assert p["skip"] and p["commands"] == [] and not p["full"]
    run = CliRunner().invoke(app, ["test", "--affected", "--base", base])
    assert run.exit_code == 0 and "no changes requiring validation" in run.output and "echo policy" not in run.output
    for key, value in dict(
        GITHUB_SHA=head,
        GITHUB_EVENT_NAME="push",
        SHIP_CI_MODE="affected",
        GITHUB_OUTPUT=str(tmp_path / "output"),
        GITHUB_STEP_SUMMARY=str(tmp_path / "summary"),
    ).items():
        monkeypatch.setenv(key, value)
    ci.write_actions(p)
    outputs = dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines())
    assert outputs["skip"] == "true" and outputs["full"] == "false"
    assert json.loads(outputs["suites"]) == ["python"]
    summary = (tmp_path / "summary").read_text()
    assert '"selected": "skip"' in summary and "README.md" in summary and "experiment/main.py" in summary
    with pytest.raises(config.ConfigError, match="No validation job"):
        ci.suite_commands(config.load(mixed.root), p, "python", outputs["digest"])
    for override in ({"base": head}, {"base": None}, {"head": base}, {"changed": []}):
        forced = ci.actions_outputs(p | override)
        assert forced["full"] == "true" and forced["skip"] == "false"
    for key, value in [("SHIP_CI_MODE", "full"), ("GITHUB_EVENT_NAME", "schedule")]:
        with monkeypatch.context() as m:
            m.setenv(key, value)
            forced = ci.actions_outputs(p)
            assert forced["full"] == "true" and forced["skip"] == "false"


CI_PROJECTS = """
[tool.ship.ci.projects.bootstrap]
paths = ["jobs/bootstrap/**"]
dependencies = ["demo-core"]
test = ["echo job"]

[tool.ship.ci.projects.visualize]
paths = ["reports/**"]
dependencies = ["bootstrap"]
ecosystem = "npm"
test = ["echo site"]
"""


def test_job_ownership_selection_suite_and_release_isolation(mixed):
    from pdum.ship import packages, release

    configure(mixed, 'unowned-paths="report"\nskip-empty=true\ndocs-paths=["*.md"]', CI_PROJECTS)
    cfg = config.load(mixed.root)
    mixed.write("jobs/bootstrap/spec.md", "input")
    p = plan(mixed)
    assert p["direct"] == ["bootstrap"] and p["affected"] == ["bootstrap", "visualize"]
    assert not p["full"] and not p["skip"]
    digest = ci.fingerprint(p)
    assert ci.suite_commands(cfg, p, "python", digest) == ["echo policy", "echo job"]
    assert ci.suite_commands(cfg, p, "javascript", digest) == ["echo site"]
    assert "bootstrap" not in {pkg.name for pkg in packages.projects(cfg)}
    pkg = packages.find(packages.projects(cfg), "demo-core")
    assert ":(glob)jobs/bootstrap/**" not in release.pathspecs(cfg, pkg)
    mixed.write("py/core/source.py", "")
    with pytest.raises(config.ConfigError, match="CI plan changed"):
        ci.suite_commands(cfg, plan(mixed), "python", digest)
    mixed.commit_all("baseline")
    mixed.write("py/core/lib.py", "")
    p = plan(mixed)
    assert p["direct"] == ["demo-core"]
    assert "bootstrap" in p["affected"] and "visualize" in p["affected"]
    assert p["commands"].count("echo site") == 1
    assert plan(mixed, None)["commands"] == ["echo policy", "echo full"]


def test_ci_project_mappings_and_protected_consumers(mixed):
    manifest = mixed.root / "pyproject.toml"
    manifest.write_text(
        manifest.read_text().replace("[tool.ship.ci.paths]", '[tool.ship.ci.paths]\n"data/*.csv"=["bootstrap"]')
    )
    configure(mixed, 'full-projects=["visualize"]', CI_PROJECTS)
    mixed.write("data/a.csv", "sample")
    p = plan(mixed)
    assert p["direct"] == ["bootstrap"]
    assert p["reasons"] == ["full coverage required for visualize"]


def test_full_paths_take_priority_and_leave_release_inputs_unchanged(mixed):
    from pdum.ship import packages, release

    configure(mixed, 'full-paths=["ci/**"]\ndocs-paths=["*.md"]\nunowned-paths="report"\nskip-empty=true')
    mixed.write("ci/example.md", "fixture")
    p = plan(mixed)
    assert p["full"] and not p["skip"] and p["reasons"] == ["full path: ci/example.md"]
    cfg = config.load(mixed.root)
    pkg = packages.find(packages.projects(cfg), "demo-core")
    specs = release.pathspecs(cfg, pkg)
    assert ":(glob)tools/**" in specs
    assert ":(glob)ci/**" not in specs


@pytest.mark.parametrize(
    "invalid",
    [
        'skip-empty="yes"',
        'unowned-paths="ignore"',
        'full-paths="foo"',
        "projects=true",
        "projects.job=true",
        'projects.job.test=["x"]',
        'projects.job.paths=["file"]',
        "projects.job.extra=1",
        'projects.job.ecosystem="js"',
        'projects.job.dependencies="demo-core"',
        'projects.job.test=[""]',
    ],
)
def test_malformed_ci_options_fail(mixed, invalid):
    configure(mixed, invalid)
    with pytest.raises(config.ConfigError):
        plan(mixed)


@pytest.mark.parametrize("substitution", ['dependencies=["typo"]', "name"])
def test_ci_project_conflict_or_unknown_dependency(mixed, substitution):
    extra = (
        CI_PROJECTS.replace("bootstrap", "demo-core")
        if substitution == "name"
        else CI_PROJECTS.replace('dependencies = ["demo-core"]', substitution)
    )
    configure(mixed, extra=extra)
    with pytest.raises(config.ConfigError, match="conflict|unknown dependency"):
        plan(mixed)
