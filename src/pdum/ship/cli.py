"""The ``ship`` command line."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Annotated

import typer

from . import __version__, ci, deps, release
from . import config as config_mod
from . import packages as packages_mod
from .config import Config
from .packages import Package
from .repo import Repo
from .versions import BUMPS, Version, VersionError

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="Release packages and refresh dependencies. One version per package; the tag is the truth.",
)
ci_app = typer.Typer(no_args_is_help=True, help="Plan affected validation workloads.")
app.add_typer(ci_app, name="ci")
deps_app = typer.Typer(no_args_is_help=True, help="Refresh or check dependencies.")
app.add_typer(deps_app, name="deps")
skills_app = typer.Typer(no_args_is_help=True, help="Write ship's agent skills into this repository.")
app.add_typer(skills_app, name="skills")


def _print_version(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def _root(
    version_flag: Annotated[
        bool, typer.Option("--version", help="Print ship's version and exit", callback=_print_version, is_eager=True)
    ] = False,
) -> None:
    """Release packages and refresh dependencies. One version per package; the tag is the truth."""


def say(message: str) -> None:
    typer.echo(message)


def fail(message: str, code: int = 1) -> None:
    typer.echo(f"ship: {message}", err=True)
    raise typer.Exit(code)


def _load() -> tuple[Repo, Config, list[Package]]:
    try:
        repo = Repo.discover(Path.cwd())
        cfg = config_mod.load(repo.root)
        pkgs = packages_mod.discover(cfg)
    except (config_mod.ConfigError, packages_mod.PackageError, release.GitError) as exc:
        fail(str(exc))
        raise  # unreachable; keeps type checkers calm
    return repo, cfg, pkgs


@app.command()
def version() -> None:
    """Print ship's own version."""
    say(__version__)


@app.command(name="packages")
def list_packages() -> None:
    """List the versioned release packages, their manifest versions and their last tags."""
    repo, cfg, pkgs = _load()
    if not pkgs:
        say("no versioned release packages found")
        return
    for p in pkgs:
        tag, _ = release.last_release(repo, p)
        say(f"{p.name}\t{p.ecosystem}\t{p.dir}\t{packages_mod.read_version(cfg.root, p)}\t{tag or '-'}")


@app.command()
def changed() -> None:
    """List the packages with commits since their last release tag."""
    repo, cfg, pkgs = _load()
    any_changed = False
    for p in pkgs:
        commits = release.commits_since_release(repo, cfg, p)
        tag, _ = release.last_release(repo, p)
        if commits:
            any_changed = True
            say(f"{p.name}: {len(commits)} commit(s) since {tag or 'the start'}")
            for line in commits[:10]:
                say(f"  {line}")
            if len(commits) > 10:
                say(f"  … {len(commits) - 10} more")
    if not any_changed:
        say("no package has changed since its last release")


def _plan(base, github, comprehensive=False):
    if sum([bool(base), github, comprehensive]) > 1:
        fail("Choose only one of --base, --github or --all.")
    repo, cfg, _ = _load()
    if github:
        base = ci.github_base(repo, "ci.yml")
    elif not base and not comprehensive:
        base = f"{cfg.remote}/{cfg.branch}"
    try:
        return cfg, ci.plan(repo, cfg, base, full=comprehensive)
    except (config_mod.ConfigError, release.GitError, packages_mod.PackageError) as exc:
        fail(str(exc))


def _explain_paths(plan: dict) -> None:
    for path in plan["ignored"]:
        say(f"documentation: {path}")
    for path in plan["unowned"]:
        if f"unowned path: {path}" not in plan["reasons"]:
            say(f"unowned: {path}")
    for reason in plan["reasons"]:
        say(f"full: {reason}")


@app.command()
def affected(base: str | None = None, github: bool = False) -> None:
    """Explain affected projects compared with the merge base (default: the remote release branch)."""
    _, plan = _plan(base, github)
    _explain_paths(plan)
    for step in plan["projects"]:
        say(f"{step['name']}: {', '.join(step['reasons'])}")
    if not plan["full"] and not plan["projects"]:
        say("no affected projects")


@ci_app.command("plan")
def ci_plan(
    base: str | None = None,
    github: bool = False,
    comprehensive: Annotated[bool, typer.Option("--all")] = False,
    actions: bool = False,
) -> None:
    """Emit a JSON validation plan. Use --github in an Actions checkout with full history."""
    _, plan = _plan(base, github, comprehensive)
    if actions:
        if not github:
            fail("--actions requires --github.")
        ci.write_actions(plan)
    say(json.dumps(plan, indent=2))


@ci_app.command("run")
def ci_run(
    suite: Annotated[str, typer.Option(help="python, javascript or all")],
    base: str | None = None,
    digest: str | None = None,
    comprehensive: Annotated[bool, typer.Option("--all")] = False,
    receipt: Path | None = None,
) -> None:
    """Recompute and verify a planned job, then run its trusted checkout commands."""
    if (suite == "all") != comprehensive or (not comprehensive and not (digest and base)):
        fail("Choose --suite all --all, or provide --base, --digest and a planned suite.")
    cfg, selection = _plan(base, False, comprehensive)
    try:
        commands = ci.suite_commands(cfg, selection, suite, digest)
    except config_mod.ConfigError as exc:
        fail(str(exc))
    if receipt is not None:
        if receipt.exists() or receipt.is_symlink():
            fail("Choose a new receipt path outside the checkout.")
        if not Repo(cfg.root).is_clean():
            fail("CI receipts require clean tracked sources.")
    for command in commands:
        say(f"  $ {command}")
        if subprocess.run(command, cwd=cfg.root, shell=True).returncode:
            fail(f"validation failed: {command}")
    if receipt is not None:
        from .evidence import record

        record(Repo(cfg.root), selection, suite, commands, receipt)


@app.command("test")
def run_tests(
    base: str | None = None,
    github: bool = False,
    affected_only: Annotated[bool, typer.Option("--affected")] = False,
    comprehensive: Annotated[bool, typer.Option("--all")] = False,
) -> None:
    """Run affected checks or the full CI command list. Stop at the first failed check."""
    if affected_only and comprehensive:
        fail("Choose --affected or --all.")
    cfg, plan = _plan(base, github, comprehensive)
    if plan["full"] and not cfg.ci_full_test:
        fail("Full validation required. Configure [tool.ship.ci] full-test.")
    _explain_paths(plan)
    for command in plan["commands"]:
        say(f"  $ {command}")
        if subprocess.run(command, cwd=cfg.root, shell=True).returncode:
            fail(f"validation failed: {command}")
    if not plan["commands"]:
        say("no changes requiring validation")


@app.command(name="release")
def release_cmd(
    package: Annotated[
        list[str] | None, typer.Argument(help="One package or several Python packages. Omit for coupled repositories.")
    ] = None,
    bump: Annotated[str | None, typer.Option(help="patch, minor or major, applied to the last tag")] = None,
    version: Annotated[str | None, typer.Option("--version", help="Exact X.Y.Z instead of a bump")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Plan and print; write nothing")] = False,
    plan_first: Annotated[
        bool, typer.Option("--plan-first", help="Run a dry plan, then revalidate it before executing in this process.")
    ] = False,
    no_publish: Annotated[bool, typer.Option("--no-publish", help="Do everything except upload")] = False,
    no_push: Annotated[bool, typer.Option("--no-push", help="Commit and tag locally only")] = False,
    skip_tests: Annotated[bool, typer.Option("--skip-tests", help="Do not run the test commands")] = False,
    no_registry_check: Annotated[
        bool, typer.Option("--no-registry-check", help="Do not ask the registry whether the version exists")
    ] = False,
) -> None:
    """Release selected packages, each versioned from its own tag unless the repository is coupled."""
    repo, cfg, pkgs = _load()
    if bump is not None and bump not in BUMPS:
        fail(f"--bump must be one of {', '.join(BUMPS)}")
    explicit: Version | None = None
    if version is not None:
        try:
            explicit = Version.parse(version)
        except VersionError as exc:
            fail(str(exc))
    names = [name.strip() for value in package or [] for name in value.split(",")]
    if any(not name for name in names):
        fail("empty package name in release selection")
    if dry_run and plan_first:
        fail("--dry-run and --plan-first are mutually exclusive")
    if (plan_first or len(names) > 1) and not no_publish and not dry_run:
        if no_registry_check or skip_tests or no_push:
            fail("planned publication requires registry checks, release tests and an atomic push")
    try:
        chosen = [packages_mod.find(pkgs, name) for name in names]
    except packages_mod.PackageError as exc:
        fail(str(exc))
        raise
    selected = chosen if len(chosen) > 1 else chosen[0] if chosen else None

    def prepare() -> release.ReleasePlan:
        problems = release.preflight(repo, cfg, pkgs, check_remote=not no_push and not dry_run, allow_dirty=dry_run)
        if problems:
            for problem in problems:
                say(f"✗ {problem}")
            fail("preflight failed")
        return release.plan(
            repo,
            cfg,
            pkgs,
            selected=selected,
            bump=bump,  # type: ignore[arg-type]
            version=explicit,
            registry_check=not no_registry_check,
        )

    try:
        source = repo.head()
        plan = prepare()
        release.describe(plan, say)
        if dry_run or plan_first:
            say("dry run: nothing written")
            if dry_run:
                return
            if prepare() != plan or repo.head() != source:
                fail("release plan or source changed after the dry run")
            say(f"Validated the same plan at {source}; proceeding with the release.")
    except release.ReleaseError as exc:
        fail(str(exc))
        raise
    try:
        release.execute(
            repo,
            cfg,
            plan,
            publish=not no_publish,
            push=not no_push,
            run_tests=not skip_tests,
            say=say,
        )
    except release.ReleaseError as exc:
        fail(str(exc))


@deps_app.command(name="refresh")
def deps_refresh(
    all_packages: Annotated[
        bool, typer.Option("--all", help="Upgrade third-party packages too, within their ranges")
    ] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print the commands; change nothing")] = False,
    no_test: Annotated[bool, typer.Option("--no-test", help="Do not run the tests after refreshing")] = False,
    report_dir: Annotated[
        Path | None, typer.Option(help="Save refresh diagnostics and candidate locks before rollback")
    ] = None,
    allow_downgrades: Annotated[
        bool,
        typer.Option(
            "--allow-downgrades",
            help="Accept third-party packages being downgraded while refreshing ours",
        ),
    ] = False,
) -> None:
    """Upgrade our packages in the lockfiles to their newest releases, then test."""
    repo, cfg, pkgs = _load()
    if not repo.is_clean():
        fail("the working tree has uncommitted changes; refresh needs a clean tree")
    before = deps.lock_state(cfg)
    try:
        moved = deps.refresh(
            repo,
            cfg,
            pkgs,
            everything=all_packages,
            run_tests=not no_test,
            dry_run=dry_run,
            allow_downgrades=allow_downgrades,
            say=say,
            report_dir=report_dir,
        )
    except deps.RefreshError as exc:
        fail(str(exc))
        raise
    if dry_run:
        return
    if not moved:
        say("lockfiles unchanged" if deps.lock_state(cfg) == before else "lockfile metadata updated and not committed")
        return
    say("")
    say("package\tbefore\tafter\tchange")
    for m in moved:
        say(f"{m.name}\t{m.before or '-'}\t{m.after or '-'}\t{m.kind}")
    others = [m for m in moved if not cfg.is_ours(m.name)]
    if others and not all_packages:
        say("")
        say(f"{len(others)} third-party package(s) moved with ours (new or raised requirements)")
    say("")
    say("the lockfile is updated and not committed")


@deps_app.command(name="verify")
def deps_verify() -> None:
    """Run maintenance checks against the currently installed locked environment."""
    _, cfg, _ = _load()
    try:
        deps.verify(cfg, say)
    except deps.RefreshError as exc:
        fail(str(exc))


@deps_app.command(name="check")
def deps_check(
    hook: Annotated[
        bool, typer.Option("--hook", help="Fast subset for a pre-commit hook: development links and lockfiles")
    ] = False,
) -> None:
    """Report policy violations: development links, stale lockfiles, pins, peer ranges, version markers."""
    repo, cfg, pkgs = _load()
    problems = deps.check(repo, cfg, pkgs, hook=hook)
    if not problems:
        say("ok")
        return
    for problem in problems:
        say(f"✗ {problem}")
    raise typer.Exit(1)


@skills_app.command(name="sync")
def skills_sync() -> None:
    """Write current copies of the skills into .agents/skills and point .claude/skills at them."""
    from . import skills

    repo = _load()[0]
    try:
        changed = skills.sync(repo.root)
    except skills.SkillsError as exc:
        fail(str(exc))
        raise
    if not changed:
        say("skills are current")
        return
    for path in changed:
        say(f"wrote {path.relative_to(repo.root)}")


@skills_app.command(name="check")
def skills_check() -> None:
    """Report skill copies that are missing or stale for this version of ship."""
    from . import skills

    repo = _load()[0]
    problems = skills.problems(repo.root)
    if not problems:
        say("ok")
        return
    for problem in problems:
        say(f"✗ {problem}")
    raise typer.Exit(1)


def main() -> None:
    try:
        app()
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
