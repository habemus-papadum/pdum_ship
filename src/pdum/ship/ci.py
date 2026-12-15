"""Plan validation from the working tree. Release selection and weekly policy are independent."""

from __future__ import annotations

import fnmatch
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
            if dep not in members:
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


def plan(repo: Repo, config: Config, base: str | None, *, full=False) -> dict:
    inventory = [
        p for p in projects(config) if p.dir != Path(".") and not (p.ecosystem == "npm" and config.is_pnpm_root(p.dir))
    ]
    members = {p.name: p for p in inventory}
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
        if unknown := set(owners) - members.keys():
            raise ConfigError(f"unknown projects for {pattern}: {sorted(unknown)}")
    pnpm_lock = (Path(config.pnpm_root) / "pnpm-lock.yaml").as_posix()
    for path in changed:
        if any(fnmatch.fnmatchcase(path, p) for p in config.shared_paths):
            reasons.append(f"shared path: {path}")
            continue
        targets = {
            name for pattern, names in config.ci_paths.items() if fnmatch.fnmatchcase(path, pattern) for name in names
        }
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
            if not targets:
                reasons.append(f"unowned path: {path}")
        for name in sorted(targets):
            project = members[name]
            if path == project.manifest.as_posix():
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

    why = {name: list(paths) for name, paths in direct.items()}
    pending = deque(sorted(direct))
    while pending:
        name = pending.popleft()
        for consumer in sorted(consumers.get(name, ())):
            if consumer not in why:
                why[consumer] = [f"depends on {name}"]
                pending.append(consumer)
    commands = {}
    for name in members:
        settings = config.package(name)
        commands[name] = settings.ci_test or settings.test or []
        if not isinstance(commands[name], list) or not all(isinstance(c, str) and c.strip() for c in commands[name]):
            raise ConfigError(f"Expected a list of test commands for {name}")
        if name in why and not commands[name]:
            reasons.append(f"no test command for {name}")
    names = sorted(members if reasons else why)
    steps = [
        {
            "name": name,
            "ecosystem": members[name].ecosystem,
            "commands": commands[name],
            "reasons": why.get(name, ["comprehensive validation"]),
        }
        for name in names
    ]
    tests = config.ci_full_test if reasons else [c for name in names for c in commands[name]]
    return {
        "schema": 1,
        "head": head,
        "base": base,
        "full": bool(reasons),
        "reasons": reasons,
        "changed": changed,
        "direct": sorted(direct),
        "affected": names,
        "projects": steps,
        "commands": list(dict.fromkeys([*config.ci_always_test, *tests])),
    }
