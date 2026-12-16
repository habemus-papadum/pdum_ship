"""Plan validation from the working tree. Release selection and weekly policy are independent."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import subprocess
import tomllib
from collections import defaultdict, deque
from pathlib import Path

import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from .config import Config, ConfigError
from .packages import Package, projects
from .repo import GitError, Repo


def github_base(repo: Repo, workflow: str) -> str | None:
    """Find a validated ancestor, never just the previous push. A failed lookup means full CI."""
    event = os.getenv("GITHUB_EVENT_NAME")
    if event not in {"pull_request", "push"} or repo.head() != os.getenv("GITHUB_SHA"):
        return None
    try:
        if event == "pull_request":
            # On pull_request we test the synthetic merge, not the unmerged head.
            base = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["pull_request"]["base"]["sha"]
            if not re.fullmatch(r"[0-9a-f]{40}", base) or repo.rev_parse("HEAD^1") != base:
                return None
            return base
        branch = os.environ["GITHUB_REF_NAME"]
        result = subprocess.run(
            [
                "gh",
                "run",
                "list",
                "--repo",
                os.environ["GITHUB_REPOSITORY"],
                "--workflow",
                workflow,
                "--branch",
                branch,
                "--limit",
                "100",
                "--json",
                "headSha,status,conclusion,event",
            ],
            cwd=repo.root,
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        # A canceled push is not a baseline. Use the latest result on each commit.
        results: dict[str, bool] = {}
        for run in json.loads(result.stdout):
            if run["event"] in {"push", "workflow_dispatch"}:
                results.setdefault(run["headSha"], run["status"] == "completed" and run["conclusion"] == "success")
        for sha in repo.git("rev-list", "--first-parent", "--max-count=500", "HEAD").splitlines()[1:]:
            if results.get(sha):
                return sha
    except (KeyError, TypeError, ValueError, GitError, OSError, subprocess.SubprocessError):
        return None
    return None


def _changes(repo: Repo, base: str) -> list[str]:
    # Diff against the merge base so local branches include uncommitted work and deleted paths.
    diff = repo.git("diff", "--name-only", "--no-renames", "-z", base, "--")
    untracked = repo.git("ls-files", "--others", "--exclude-standard", "-z")
    return sorted(set((diff + untracked).split("\0")) - {""})


def _names(package: Package, config: Config) -> set[str]:
    text = (config.root / package.manifest).read_text()
    if package.ecosystem == "python":
        doc = tomllib.loads(text)
        project = doc["project"]
        if set(project.get("dynamic", [])) & {"dependencies", "optional-dependencies"}:
            raise ValueError("dynamic dependencies")
        requirements = list(project.get("dependencies", []))
        requirements.extend(r for group in project.get("optional-dependencies", {}).values() for r in group)
        # All groups are included, so include-group references need no recursive traversal.
        requirements.extend(
            r for group in doc.get("dependency-groups", {}).values() for r in group if isinstance(r, str)
        )
        requirements.extend(doc.get("build-system", {}).get("requires", []))
        return {canonicalize_name(Requirement(r).name) for r in requirements}
    doc = json.loads(text)
    names = set()
    for key in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        for name, spec in doc.get(key, {}).items():
            names.add(name)
            if spec.startswith(("workspace:", "npm:")):
                target = spec.split(":", 1)[1]
                if target.startswith((".", "/")):
                    raise ValueError("relative dependency alias")
                if "@" in target[1:]:
                    names.add(target.rsplit("@", 1)[0])
    return names


def _graph(config: Config, members: dict[str, Package]) -> dict[str, set[str]]:
    consumers: dict[str, set[str]] = defaultdict(set)
    names = members.keys() | config.ci_projects.keys()
    for name, project in config.ci_projects.items():
        for dep in project.dependencies:
            if dep not in names:
                raise ConfigError(f"{name} has unknown dependency {dep!r}")
            consumers[dep].add(name)
    identities = {
        (p.ecosystem, canonicalize_name(p.name) if p.ecosystem == "python" else p.name): p.name
        for p in members.values()
    }
    if len(identities) != len(members):
        raise ValueError("ambiguous workspace names")
    for name, package in members.items():
        for dep in _names(package, config):
            if owner := identities.get((package.ecosystem, dep)):
                consumers[owner].add(name)
        for dep in config.package(name).test_dependencies:
            if dep not in names:
                raise ConfigError(f"{name} has unknown test-dependency {dep!r}")
            consumers[dep].add(name)
    return consumers


def _uv_owners(before: str, after: str, members: dict[str, Package]) -> set[str]:
    """Walk both resolutions to the first workspace consumer of each changed distribution."""
    index = {canonicalize_name(p.name): p.name for p in members.values() if p.ecosystem == "python"}
    dependents: dict[str, set[str]] = defaultdict(set)
    roots = set()

    def read(text):
        data = tomllib.loads(text)
        records = defaultdict(list)
        for item in data.pop("package"):
            name = canonicalize_name(item["name"])
            source = item["source"]
            if "editable" in source or "virtual" in source:
                if name not in index:
                    roots.add(name)
                # A workspace version bump has no effect on the resolution.
                item.pop("version", None)
            records[name].append(item)
            deps = list(item.get("dependencies", []))
            for key in ("dev-dependencies", "optional-dependencies"):
                deps.extend(d for group in item.get(key, {}).values() for d in group)
            for dep in deps:
                dependents[canonicalize_name(dep["name"])].add(name)
        return data, records

    old, a = read(before)
    new, b = read(after)
    if old != new:
        raise ValueError("workspace or resolver metadata changed")
    owners = set()
    for start in a.keys() | b.keys():
        if a.get(start) == b.get(start):
            continue
        pending, seen, found = [start], set(), set()
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            if name in roots:
                raise ValueError("root dependency changed")
            if name in index:
                found.add(index[name])
            else:
                pending.extend(dependents[name])
        if not found:
            raise ValueError("unmapped resolution")
        owners.update(found)
    return owners


def _pnpm_owners(before: str, after: str, members: dict[str, Package], config: Config) -> set[str]:
    """Trace pnpm v9 snapshots and peer variants through both old and new importer graphs."""
    index = {
        (config.root / p.dir).relative_to(config.pnpm_dir).as_posix(): p.name
        for p in members.values()
        if p.ecosystem == "npm"
    }

    def read(text):
        lock = yaml.safe_load(text)
        importers = lock.pop("importers")
        packages = lock.pop("packages", {})
        snapshots = lock.pop("snapshots", {})
        if str(lock["lockfileVersion"]) not in {"9", "9.0"}:
            raise ValueError("unknown pnpm resolution format")

        def edges(parent):
            for group in ("dependencies", "devDependencies", "optionalDependencies"):
                for dep, data in parent.get(group, {}).items():
                    ref = data["version"] if isinstance(data, dict) else data
                    if ref.startswith("link:"):
                        # Local edges are already in the manifest graph.
                        continue
                    key = f"{dep}@{ref}"
                    if key not in snapshots:
                        # Aliases refer to the target package by its real name.
                        key = ref
                    if key not in snapshots:
                        raise ValueError("unknown snapshot reference")
                    yield key

        users = defaultdict(set)
        for importer, record in importers.items():
            pending = list(edges(record))
            visited = set()
            while pending:
                key = pending.pop()
                if key in visited:
                    continue
                visited.add(key)
                users[key].add(importer)
                users[key.partition("(")[0]].add(importer)
                pending.extend(edges(snapshots[key]))
        return lock, importers, packages, snapshots, users

    old, old_importers, old_packages, old_snapshots, old_users = read(before)
    new, new_importers, new_packages, new_snapshots, new_users = read(after)
    if old != new:
        raise ValueError("shared pnpm settings changed")

    def differences(a, b):
        return {key for key in a.keys() | b.keys() if key not in a or key not in b or a[key] != b[key]}

    changed = differences(old_importers, new_importers)
    for key in differences(old_packages, new_packages) | differences(old_snapshots, new_snapshots):
        owners = old_users[key] | new_users[key]
        if not owners:
            raise ValueError("unmapped pnpm resolution")
        changed.update(owners)
    return {index[k] for k in changed}


def _workspace_input(config: Config, path: str) -> bool:
    """Recognize workspace roots and missing member manifests even under report mode."""
    pnpm = Path(config.pnpm_root)
    if Path(path) in {Path("pyproject.toml"), pnpm / "package.json", pnpm / "pnpm-workspace.yaml"}:
        return True
    # An experiment may have its own manifest outside the workspace. Only protect
    # member directories. Their globs cannot change without a root manifest diff.
    file = Path(path)
    if file.name == "pyproject.toml":
        data = tomllib.loads((config.root / "pyproject.toml").read_text())
        patterns = data.get("tool", {}).get("uv", {}).get("workspace", {}).get("members", [])
        parent = file.parent
    elif (
        file.name == "package.json" and file.is_relative_to(pnpm) and (config.pnpm_dir / "pnpm-workspace.yaml").exists()
    ):
        data = yaml.safe_load((config.pnpm_dir / "pnpm-workspace.yaml").read_text()) or {}
        patterns = data.get("packages") or []
        parent = file.parent.relative_to(pnpm)
    else:
        return False
    return any(fnmatch.fnmatchcase(parent.as_posix(), pattern) for pattern in patterns)


def plan(repo: Repo, config: Config, base: str | None, *, full=False) -> dict:
    workspace = projects(config)
    inventory = [
        p for p in workspace if p.dir != Path(".") and not (p.ecosystem == "npm" and config.is_pnpm_root(p.dir))
    ]
    members = {p.name: p for p in inventory}
    if conflicts := config.ci_projects.keys() & {p.name for p in workspace}:
        raise ConfigError(f"CI project names conflict with workspace projects: {sorted(conflicts)}")
    targets_by_name = members | config.ci_projects
    ignored = []
    unowned = []
    reasons = []
    head = repo.head()
    changed = []
    direct: dict[str, list[str]] = defaultdict(list)
    if full:
        reasons.append("comprehensive validation requested")
    elif not base:
        reasons.append("no verified base")
    else:
        try:
            commit = repo.git("rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").strip()
            base = repo.git("merge-base", commit, head).strip()
            changed = _changes(repo, base)
        except GitError:
            reasons.append("base unavailable or unrelated")
            base = None
    if len(members) != len(inventory):
        reasons.append("ambiguous workspace names")
    try:
        consumers = _graph(config, members)
    except ConfigError:
        raise
    except (TypeError, ValueError, AttributeError) as exc:
        reasons.append(f"could not resolve dependencies: {exc}")
        consumers = {}
    for pattern, owners in config.ci_paths.items():
        if unknown := set(owners) - targets_by_name.keys():
            raise ConfigError(f"unknown projects for {pattern}: {sorted(unknown)}")
    if unknown := set(config.ci_full_projects) - targets_by_name.keys():
        raise ConfigError(f"unknown full-projects: {sorted(unknown)}")
    pnpm_lock = (Path(config.pnpm_root) / "pnpm-lock.yaml").as_posix()
    for path in changed:
        if any(fnmatch.fnmatchcase(path, p) for p in config.shared_paths):
            reasons.append(f"shared path: {path}")
            continue
        if any(fnmatch.fnmatchcase(path, p) for p in config.ci_full_paths):
            reasons.append(f"full path: {path}")
            continue
        targets = {
            name for pattern, names in config.ci_paths.items() if fnmatch.fnmatchcase(path, pattern) for name in names
        }
        targets.update(
            name
            for name, project in config.ci_projects.items()
            if any(fnmatch.fnmatchcase(path, p) for p in project.paths)
        )
        if (
            not targets
            and path.endswith((".md", ".rst", ".mdx"))
            and any(fnmatch.fnmatchcase(path, pattern) for pattern in config.ci_docs_paths)
        ):
            ignored.append(path)
            continue
        if path in {"uv.lock", pnpm_lock}:
            try:
                old = repo.git("show", f"{base}:{path}")
                new = (config.root / path).read_text()
                targets.update(
                    _uv_owners(old, new, members) if path == "uv.lock" else _pnpm_owners(old, new, members, config)
                )
            except (ValueError, TypeError, AttributeError, KeyError, OSError, GitError, yaml.YAMLError):
                reasons.append(f"unresolved or global lockfile change: {path}")
                continue
        else:
            owners = [p for p in inventory if Path(path).is_relative_to(p.dir)]
            if owners:
                deepest = max(len(p.dir.parts) for p in owners)
                targets.update(p.name for p in owners if len(p.dir.parts) == deepest)
            if _workspace_input(config, path) and not any(p.manifest.as_posix() == path for p in owners):
                reasons.append(f"workspace input: {path}")
            elif not targets:
                unowned.append(path)
                if config.ci_unowned_paths == "full":
                    reasons.append(f"unowned path: {path}")
        for name in sorted(targets):
            project = members.get(name)
            if project and path == project.manifest.as_posix():
                try:
                    previous = repo.git("show", f"{base}:{path}")
                    old_name = (
                        tomllib.loads(previous)["project"]["name"]
                        if project.ecosystem == "python"
                        else json.loads(previous)["name"]
                    )
                    if old_name != project.name:
                        reasons.append(f"project renamed: {path}")
                except (GitError, ValueError, KeyError, TypeError):
                    reasons.append(f"new or unrecognized project: {path}")
            direct[name].append(path)

    if unowned and config.ci_unowned_paths == "error":
        raise ConfigError(f"unowned paths: {', '.join(unowned)}")

    why = {name: list(paths) for name, paths in direct.items()}
    pending = deque(sorted(direct))
    while pending:
        name = pending.popleft()
        for consumer in sorted(consumers.get(name, ())):
            if consumer not in why:
                why[consumer] = [f"depends on {name}"]
                pending.append(consumer)
    for name in sorted(set(config.ci_full_projects) & why.keys()):
        reasons.append(f"full coverage required for {name}")
    commands = {name: p.test for name, p in config.ci_projects.items()}
    for name in members:
        settings = config.package(name)
        commands[name] = settings.ci_test or settings.test or []
        if not isinstance(commands[name], list) or not all(isinstance(c, str) and c.strip() for c in commands[name]):
            raise ConfigError(f"Expected a list of test commands for {name}")
        if name in why and not commands[name]:
            reasons.append(f"no test command for {name}")
    names = sorted(targets_by_name if reasons else why)
    steps = [
        {
            "name": name,
            "ecosystem": targets_by_name[name].ecosystem,
            "commands": commands[name],
            "reasons": why.get(name, ["comprehensive validation"]),
        }
        for name in names
    ]
    tests = config.ci_full_test if reasons else [c for name in names for c in commands[name]]
    skip = config.ci_skip_empty and not reasons and not names
    return {
        "schema": 1,
        "head": head,
        "base": base,
        "full": bool(reasons),
        "skip": skip,
        "ignored": ignored,
        "unowned": unowned,
        "reasons": reasons,
        "changed": changed,
        "direct": sorted(direct),
        "affected": names,
        "projects": steps,
        "commands": [] if skip else list(dict.fromkeys([*config.ci_always_test, *tests])),
    }


def fingerprint(selection: dict) -> str:
    return hashlib.sha256(json.dumps(selection, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def actions_outputs(selection: dict) -> dict:
    """Only fixed job names and hashes cross the planning/execution boundary."""
    mode = os.getenv("SHIP_CI_MODE", "affected")
    head, base = selection["head"], selection["base"]
    full = (
        mode != "affected"
        or os.getenv("GITHUB_EVENT_NAME") not in {"push", "pull_request"}
        or head != os.getenv("GITHUB_SHA")
        or selection["full"]
        or not re.fullmatch("[a-f0-9]{40}", base or "")
        or base == head
        or not selection["changed"]
    )
    # Keep the matrix valid even when a job-level condition skips it.
    suites = ["python"]
    if full or any(p["ecosystem"] == "npm" for p in selection["projects"]):
        suites.append("javascript")
    return {
        "suites": json.dumps(suites),
        "base": "" if full else base,
        "full": str(full).lower(),
        "skip": str(not full and selection["skip"]).lower(),
        "digest": fingerprint(selection),
    }


def write_actions(selection: dict) -> None:
    outputs = actions_outputs(selection)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
        for key, value in outputs.items():
            print(f"{key}={value}", file=stream)
    evidence = {key: selection[key] for key in ("head", "base", "reasons", "direct", "affected", "ignored", "unowned")}
    evidence["selected"] = "full" if outputs["full"] == "true" else "skip" if outputs["skip"] == "true" else "affected"
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as stream:
        print("### Ship validation\n\n```json", json.dumps(evidence, indent=2), "```", sep="\n", file=stream)


def suite_commands(cfg: Config, selection: dict, suite: str, digest: str | None) -> list[str]:
    if suite == "all":
        if not selection["full"] or not cfg.ci_full_test:
            raise ConfigError("Use --all and configure [tool.ship.ci] full-test for a comprehensive run.")
        return selection["commands"]
    if suite not in {"python", "javascript"} or selection["full"] or digest != fingerprint(selection):
        raise ConfigError("CI plan changed or requires full coverage. Run comprehensive validation.")
    if selection["skip"]:
        raise ConfigError("No validation job was scheduled for this plan.")
    commands = list(cfg.ci_always_test) if suite == "python" else []
    ecosystem = "python" if suite == "python" else "npm"
    for project in selection["projects"]:
        if project["ecosystem"] == ecosystem:
            commands.extend(project["commands"])
    if not commands:
        raise ConfigError(f"No checks selected for the {suite} job.")
    return list(dict.fromkeys(commands))
