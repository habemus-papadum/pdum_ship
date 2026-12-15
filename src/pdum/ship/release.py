"""The release flow: plan from the tags, then execute step by step.

Order of an execution, for each package in the plan:

1. write the release version into the manifest (and re-lock);
2. run the package's ``before-build`` commands, then build and check the built files
   carry no ``+dev`` (a package with ``build = false`` is neither built nor published here);
3. run the tests;
4. publish;
5. commit, tag ``<component>-v<version>``, push commit and tags atomically;
6. create a GitHub release when ``gh`` is available;
7. write ``<version>+dev`` back, re-lock, commit, push.

Up to step 4 every failure is reverted with ``git checkout``. After publishing, nothing is
reverted: the registry already has the version, so the remaining steps are printed as
recovery instructions instead.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import tarfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import coordinated, deps, evidence, registry
from .config import Config
from .packages import Package, PackageError, lockfile_for, read_version, write_version
from .repo import GitError, Repo
from .versions import ZERO, Bump, Version, VersionError, split_dev

Say = Callable[[str], None]


class ReleaseError(RuntimeError):
    """The release cannot proceed; the message says why and what to do."""


@dataclass
class PackagePlan:
    package: Package
    last_tag: str | None
    last_release: Version | None
    manifest_version: str
    version: Version
    commits: list[str]

    @property
    def tag(self) -> str:
        return self.package.tag(str(self.version))


@dataclass
class ReleasePlan:
    items: list[PackagePlan]
    coupled: bool = False
    warnings: list[str] = field(default_factory=list)
    floors: list[coordinated.Floor] = field(default_factory=list)
    coordinated: bool = False


# -- reading the tags ------------------------------------------------------------


def last_release(repo: Repo, package: Package) -> tuple[str | None, Version | None]:
    prefix = f"{package.tag_component}-v"
    best: tuple[Version, str] | None = None
    for tag in repo.tags(package.tag_glob):
        try:
            version = Version.parse(tag[len(prefix) :])
        except VersionError:
            continue
        if best is None or version > best[0]:
            best = (version, tag)
    if best is None:
        return None, None
    return best[1], best[0]


def pathspecs(config: Config, package: Package) -> list[str]:
    """What counts as a change to this package: its directory and the shared paths."""
    specs = [str(package.dir) if str(package.dir) != "." else "."]
    specs.extend(f":(glob){p}" for p in config.shared_paths)
    specs.extend(f":(exclude,glob){p}" for p in config.ignore_paths)
    return specs


RESTORE_SUBJECT = "back to development: "


def _commits_touching(repo: Repo, config: Config, package: Package, since: str | None) -> list[str]:
    """Commits after ``since`` that count as a change to the package.

    ship's own restore commit touches the manifest and the lockfile after every release;
    it is recognised by its subject and left out.
    """
    prefixes = (RESTORE_SUBJECT, *config.ignore_subjects)
    lines = repo.commits_since(since, pathspecs(config, package))
    return [line for line in lines if not line.split(" ", 1)[-1].startswith(prefixes)]


def commits_since_release(repo: Repo, config: Config, package: Package) -> list[str]:
    tag, _ = last_release(repo, package)
    return _commits_touching(repo, config, package, tag)


# -- preflight -------------------------------------------------------------------


def preflight(
    repo: Repo, config: Config, packages: list[Package], *, check_remote: bool, allow_dirty: bool = False
) -> list[str]:
    """``allow_dirty`` is for a dry run: it writes nothing, so uncommitted changes do not matter."""
    problems: list[str] = []
    if not allow_dirty and not repo.is_clean():
        problems.append("the working tree has uncommitted changes:\n" + repo.status_porcelain())
    branch = repo.current_branch()
    if branch != config.branch:
        problems.append(f"on branch {branch!r}; releases happen on {config.branch!r}")
    problems.extend(deps.dev_link_problems(config, packages))
    problems.extend(deps.lock_problems(config))
    if check_remote:
        if not repo.has_remote(config.remote):
            problems.append(f"remote {config.remote!r} is not configured")
        else:
            try:
                repo.fetch(config.remote, config.branch)
                if not repo.fetch_tags(config.remote):
                    problems.append(f"could not fetch release tags from {config.remote}")
            except GitError as exc:
                problems.append(str(exc))
            else:
                remote_head = repo.rev_parse(f"{config.remote}/{config.branch}")
                if remote_head != repo.head():
                    problems.append(f"HEAD is not {config.remote}/{config.branch}; pull or push first")
    return problems


# -- planning --------------------------------------------------------------------


def _plan_one(
    repo: Repo,
    config: Config,
    package: Package,
    *,
    bump: Bump | None,
    version: Version | None,
    registry_check: bool,
) -> PackagePlan:
    if not package.publishable or not config.versions(package.name):
        raise ReleaseError(f"{package.name} is not a release target (private or versioning = false)")
    tag, last = last_release(repo, package)
    manifest_version = read_version(config.root, package)
    base, is_dev = split_dev(manifest_version)
    expected = (last or ZERO).dev
    if not is_dev:
        raise ReleaseError(
            f"{package.name} manifest says {manifest_version!r}; between releases it must say "
            f"{expected!r}. ship owns version fields; set it back with "
            f"`uv version --package {package.name} {expected}` or edit package.json."
        )
    if last is not None and base != str(last):
        raise ReleaseError(
            f"{package.name} manifest says {manifest_version!r} but the last tag is {tag}; expected {expected!r}."
        )
    if version is None:
        if bump is None:
            raise ReleaseError("give --bump patch|minor|major or --version X.Y.Z")
        version = (last or ZERO).bump(bump)
    if last is not None and version <= last:
        raise ReleaseError(f"{version} is not after the last release {last} of {package.name}")
    if registry_check:
        _check_available(config, package, version)
    commits = _commits_touching(repo, config, package, tag)
    return PackagePlan(package, tag, last, manifest_version, version, commits)


def _check_available(config: Config, package: Package, version: Version) -> None:
    try:
        exists = registry.has(config, package, str(version))
    except registry.RegistryError as exc:
        raise ReleaseError(str(exc)) from exc
    if exists is True:
        raise ReleaseError(
            f"the registry already has {package.name} {version}; "
            "tag it instead if that upload came from an interrupted release"
        )
    if exists is None:
        raise ReleaseError(
            f"could not ask the registry about {package.name} {version}; "
            "pass --no-registry-check to proceed without the answer"
        )


def plan(
    repo: Repo,
    config: Config,
    packages: list[Package],
    *,
    selected: Package | list[Package] | None,
    bump: Bump | None,
    version: Version | None,
    registry_check: bool,
) -> ReleasePlan:
    if config.coupled is None:
        if selected is None:
            raise ReleaseError("name the package to release; this repository is not coupled")
        if isinstance(selected, list):
            if version is not None or not bump:
                raise ReleaseError("a coordinated release requires --bump and cannot use --version")
            if len(selected) < 2 or len(set(selected)) != len(selected):
                raise ReleaseError("name at least two distinct packages for a coordinated release")
            items = {p: _plan_one(repo, config, p, bump=bump, version=None, registry_check=False) for p in selected}
            for p, item in items.items():
                if not item.last_release and item.manifest_version != ZERO.dev:
                    raise ReleaseError(f"{p.name}: no tag matches the development marker {item.manifest_version}")
            try:
                ordered, floors = coordinated.order(config, {p: i.version for p, i in items.items()})
            except (PackageError, ValueError) as exc:
                raise ReleaseError(str(exc)) from exc
            if registry_check:
                for package in ordered:
                    _check_available(config, package, items[package].version)
            return ReleasePlan([items[p] for p in ordered], coordinated=True, floors=floors)
        return ReleasePlan(
            [_plan_one(repo, config, selected, bump=bump, version=version, registry_check=registry_check)]
        )

    # Coupled: every package moves to one version, computed from the newest last release.
    if selected is not None:
        raise ReleaseError(f"this repository is coupled ({config.coupled}); `ship release` releases every package")
    targets = [p for p in packages if p.publishable and config.versions(p.name) and config.package(p.name).publish]
    if not targets:
        raise ReleaseError("no publishable packages found")
    if version is None:
        if bump is None:
            raise ReleaseError("give --bump patch|minor|major or --version X.Y.Z")
        newest = max((last_release(repo, p)[1] or ZERO for p in targets), default=ZERO)
        version = newest.bump(bump)
    items = [_plan_one(repo, config, p, bump=None, version=version, registry_check=registry_check) for p in targets]
    return ReleasePlan(items, coupled=True)


# -- execution -------------------------------------------------------------------


def _run(args: list[str], cwd: Path, say: Say, *, env: dict[str, str] | None = None) -> None:
    say(f"  $ {' '.join(args)}")
    proc = subprocess.run(args, cwd=cwd, env=env)
    if proc.returncode != 0:
        raise ReleaseError(f"command failed ({proc.returncode}): {' '.join(args)}")


def _run_shell(command: str, cwd: Path, say: Say) -> None:
    say(f"  $ {command}")
    proc = subprocess.run(command, cwd=cwd, shell=True)
    if proc.returncode != 0:
        raise ReleaseError(f"command failed ({proc.returncode}): {command}")


def _pnpm(config: Config) -> list[str]:
    """``pnpm`` as run from the repository root, entering the workspace when it is nested."""
    return ["pnpm"] if config.pnpm_root == "." else ["pnpm", "-C", config.pnpm_root]


def default_tests(config: Config, package: Package) -> list[str]:
    override = config.package(package.name).test
    if override is not None:
        return override
    if config.test is not None:
        return config.test
    if package.ecosystem == "python":
        return ["uv run --locked pytest"]
    pnpm = " ".join(_pnpm(config))
    if config.is_pnpm_root(package.dir):
        return [f"{pnpm} test"]
    return [f"{pnpm} --filter {package.name} test"]


def _version_files(config: Config, package: Package) -> list[Path]:
    files = [config.root / package.manifest]
    lock = lockfile_for(config, package)
    if lock is not None:
        files.append(lock)
    return files


def _npm_has_script(root: Path, package: Package, script: str) -> bool:
    import json

    data = json.loads((root / package.manifest).read_text())
    return script in (data.get("scripts") or {})


def _build(config: Config, item: PackagePlan, say: Say) -> list[Path]:
    package = item.package
    settings = config.package(package.name)
    for command in settings.before_build:
        _run_shell(command, config.root, say)
    if not settings.build:
        say(f"→ {package.name} is marked build = false; another workflow builds and publishes it from the tag")
        return []
    out_dir = config.root / "dist" / package.tag_component
    if out_dir.exists():
        shutil.rmtree(out_dir)
    if package.ecosystem == "npm":
        # Build the package and the workspace packages it depends on; pnpm publish packs
        # whatever `files` names, so the build must come first.
        if _npm_has_script(config.root, package, "build"):
            if config.is_pnpm_root(package.dir):
                _run(["pnpm", "run", "build"], config.pnpm_dir, say)
            else:
                _run(["pnpm", "--filter", f"{package.name}...", "run", "build"], config.pnpm_dir, say)
        out_dir.mkdir(parents=True)
        _run(["pnpm", "pack", "--pack-destination", str(out_dir)], config.root / package.dir, say)
        files = list(out_dir.glob("*.tgz"))
        if len(files) != 1:
            raise ReleaseError("pnpm pack did not produce exactly one tarball")
        with tarfile.open(files[0]) as archive:
            manifest = archive.extractfile("package/package.json")
            data = json.load(manifest) if manifest else {}
        if data.get("name") != package.name or data.get("version") != str(item.version):
            raise ReleaseError("packed npm metadata does not match the planned release")
        if settings.publish:
            for section in ("dependencies", "peerDependencies", "optionalDependencies"):
                for name, spec in (data.get(section) or {}).items():
                    if isinstance(spec, str) and spec.startswith(("file:", "link:", "workspace:", "catalog:")):
                        raise ReleaseError(f"packed npm {section} {name} retains a local dependency: {spec!r}")
        return files
    _run(
        ["uv", "build", "--package", package.name, "--out-dir", str(out_dir)],
        config.root,
        say,
    )
    # uv build also writes a .gitignore into the output directory; only distributions count.
    files = sorted(f for f in out_dir.iterdir() if f.suffix == ".whl" or f.name.endswith(".tar.gz"))
    if not files:
        raise ReleaseError(f"uv build produced no distribution in {out_dir}")
    expected = f"-{item.version}"
    bad = [f.name for f in files if expected not in f.name or "dev" in f.name]
    if bad:
        raise ReleaseError(f"built files do not carry the release version {item.version}: {bad}")
    return files


def _publish(config: Config, item: PackagePlan, files: list[Path], say: Say) -> None:
    package = item.package
    if package.ecosystem == "python":
        target = registry.python_target(config)
        _run(
            ["uv", "publish", "--publish-url", target.publish_url, *(str(f) for f in files)],
            config.root,
            say,
            env=registry.python_publish_env(config),
        )
        return
    # Publish the exact artifact that was built and checked, also retained on failure.
    args = ["pnpm", "publish", str(files[0]), "--no-git-checks"]
    url = registry.npm_target(config, package.name, package)
    args += ["--registry", url]
    # In GitHub Actions with `id-token: write`, attach a provenance attestation. Publishing
    # still authenticates with the token; the attestation only records where the build ran.
    if url == registry.NPM_REGISTRY:
        args += ["--access", "public"]
    else:
        args.append("--provenance=false")
    if url == registry.NPM_REGISTRY and os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL"):
        args.append("--provenance")
    _run(args, config.pnpm_dir, say)


def execute(
    repo: Repo,
    config: Config,
    release_plan: ReleasePlan,
    *,
    publish: bool,
    push: bool,
    run_tests: bool,
    say: Say,
) -> None:
    root = config.root
    items = release_plan.items
    for item in items:
        if not item.package.publishable or not config.versions(item.package.name):
            raise ReleaseError(f"{item.package.name} is not a release target (private or versioning = false)")
    touched: list[Path] = []
    for item in items:
        touched.extend(_version_files(config, item.package))
    touched = sorted(set(touched))

    base = repo.head()
    if release_plan.coordinated:
        if publish and not run_tests:
            raise ReleaseError("coordinated publication requires release tests")
        if not repo.is_clean():
            raise ReleaseError("coordinated release needs a clean checkout")
    try:
        built: dict[str, list[Path]] = {}
        if release_plan.coordinated:
            # Prepare the whole workspace before the first build. Each release remains
            # independent, but all consumers see the exact selected dependency versions.
            original_lock = (root / "uv.lock").read_bytes()
            for item in items:
                write_version(root, item.package, str(item.version))
            coordinated.edit(config, release_plan.floors)
            _run(["uv", "lock"], root, say)
            coordinated.check_lock(root, {i.package: i.version for i in items}, original_lock)
            prepared = {p: p.read_bytes() for p in touched}
        for item in items:
            say(f"→ {item.package.name}: {item.manifest_version} → {item.version}")
            if not release_plan.coordinated:
                write_version(root, item.package, str(item.version))
            built[item.package.name] = _build(config, item, say)
            if read_version(root, item.package) != str(item.version):
                raise ReleaseError(f"{item.package.manifest} did not take version {item.version}")

        if run_tests:
            reusable = set()
            if len(items) == 1 and not release_plan.coordinated and not release_plan.coupled:
                candidate = items[0]
                settings = config.package(candidate.package.name)
                if settings.build and not settings.before_build:
                    reusable = evidence.covered(repo, base, candidate.package, str(candidate.version), say)
            seen: set[str] = set()
            for item in items:
                for command in default_tests(config, item.package):
                    if command in seen:
                        continue
                    seen.add(command)
                    if evidence.command_id(command) in reusable:
                        say(f"Already passed in CI: {command}")
                        continue
                    say(f"→ tests for {item.package.name}")
                    _run_shell(command, root, say)
        else:
            say("→ tests skipped (--skip-tests)")
        if release_plan.coordinated:
            if repo.head() != base or any(p.read_bytes() != data for p, data in prepared.items()):
                raise ReleaseError("coordinated release inputs changed during build or test")
            for item in items:
                coordinated.check_wheel(item.package, item.version, built[item.package.name], release_plan.floors)
            if push:
                repo.fetch(config.remote, config.branch)
                if repo.rev_parse(f"{config.remote}/{config.branch}") != base:
                    raise ReleaseError("remote advanced during coordinated release; revalidate the new source")
    except (ReleaseError, PackageError, GitError, OSError, ValueError, zipfile.BadZipFile) as exc:
        say("✗ reverting version changes")
        repo.checkout_paths([p.relative_to(root) for p in touched])
        if isinstance(exc, ReleaseError):
            raise
        raise ReleaseError(str(exc)) from exc

    uploaded: list[str] = []
    attempted: str | None = None
    phase = "publication"

    def interrupted(exc: Exception) -> ReleaseError:
        directory = root / "dist" / "ship-recovery"
        directory.mkdir(parents=True, exist_ok=True)
        receipt = {
            "source_commit": base,
            "phase": phase,
            "uploaded": uploaded,
            "uncertain": attempted,
            "packages": [
                {
                    "name": i.package.name,
                    "version": str(i.version),
                    "tag": i.tag,
                    "manifest": str(i.package.manifest),
                    "files": [str(f.relative_to(root)) for f in built.get(i.package.name, [])],
                }
                for i in items
            ],
        }
        (directory / "release.json").write_text(json.dumps(receipt, indent=2) + "\n")
        (directory / "release.patch").write_text(
            repo.git("diff", base, "--", *(str(p.relative_to(root)) for p in touched))
        )
        return ReleaseError(
            f"release interrupted during {phase}: {exc}\n"
            f"Completed uploads: {', '.join(uploaded) or 'none confirmed'}.\n"
            + (
                f"{attempted} may be partially uploaded; inspect its registry files before retrying.\n"
                if attempted
                else ""
            )
            + "Release versions and build files were preserved; no upload was undone.\n"
            + f"Recovery details: {directory / 'release.json'} and release.patch.\n"
            + "Use the original source commit and built files to finish only missing uploads. "
            "Then finish the release commit/tags and development restore as described in README: Interrupted releases. "
            "Do not rerun a normal release or bump again to conceal the partial result."
        )

    try:
        if publish:
            for item in items:
                if not config.package(item.package.name).publish:
                    say(f"→ {item.package.name} is marked publish = false; not uploaded")
                    continue
                phase = "publication"
                attempted = item.package.name
                say(f"→ publishing {item.package.name} {item.version}")
                _publish(config, item, built[item.package.name], say)
                if release_plan.coordinated:
                    phase = "registry verification"
                    coordinated.verify_upload(config, item.package, built[item.package.name])
                uploaded.append(item.package.name)
                attempted = None
        else:
            say("→ publish skipped (--no-publish)")

        phase = "release commit and tags"
        summary = ", ".join(f"{i.package.name} {i.version}" for i in items)
        repo.add([p.relative_to(root) for p in touched if p.exists()])
        repo.commit(summary)
        for item in items:
            repo.tag(item.tag, f"{item.package.name} {item.version}")
        tags = [item.tag for item in items]
        say(f"→ committed and tagged: {', '.join(tags)}")

        if push:
            phase = "release push"
            refs = [f"HEAD:refs/heads/{config.branch}", *(f"refs/tags/{t}" for t in tags)]
            say(f"  $ git push --atomic {config.remote} {' '.join(refs)}")
            repo.git("push", "--quiet", "--atomic", config.remote, *refs)
            if config.github_release and shutil.which("gh"):
                for item in items:
                    args = [
                        "gh",
                        "release",
                        "create",
                        item.tag,
                        "--verify-tag",
                        "--generate-notes",
                        "--title",
                        f"{item.package.name} {item.version}",
                    ]
                    args += [str(f) for f in built.get(item.package.name, [])]
                    say(f"  $ {shlex.join(args)}")
                    proc = subprocess.run(args, cwd=root)
                    if proc.returncode != 0:
                        say(f"! GitHub release for {item.tag} failed; the tag and package are published")
        else:
            say("→ push skipped (--no-push); the commit and tags are local")

        phase = "development-version restore"
        for item in items:
            write_version(root, item.package, item.version.dev)
        repo.add([p.relative_to(root) for p in touched if p.exists()])
        repo.commit(RESTORE_SUBJECT + ", ".join(i.version.dev for i in items))
        if push:
            phase = "development-version push"
            repo.push(config.remote, config.branch)
        say("→ development versions restored")
    except Exception as exc:
        # Once uploads begin, an unexpected registry or Git error also needs a receipt.
        raise interrupted(exc) from exc

    for item in items:
        say("")
        say(f"{item.package.name} {item.version} ({item.tag}); since {item.last_tag or 'the start'}:")
        for line in item.commits or ["  (no commits touched this package)"]:
            say(f"  {line}")


def describe(release_plan: ReleasePlan, say: Say) -> None:
    if release_plan.coordinated:
        say("Publication order: " + " → ".join(i.package.name for i in release_plan.items))
        for floor in release_plan.floors:
            say(f"  {floor.consumer.name}: {floor.before} → {floor.after}")
    for item in release_plan.items:
        say(f"{item.package.name} ({item.package.ecosystem}, {item.package.dir})")
        say(f"  last release: {item.last_tag or 'none'}")
        say(f"  manifest:     {item.manifest_version}")
        say(f"  next:         {item.version}  tag {item.tag}")
        say(f"  commits since last release: {len(item.commits)}")
        for line in item.commits[:20]:
            say(f"    {line}")
        if len(item.commits) > 20:
            say(f"    … {len(item.commits) - 20} more")
