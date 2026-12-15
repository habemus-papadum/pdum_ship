"""Reuse exact test commands from the gated CI run. A miss always means test again."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import tomllib
from pathlib import Path

from .packages import Package
from .repo import GitError, Repo


def command_id(command: str) -> str:
    return hashlib.sha256(command.encode()).hexdigest()


def record(repo: Repo, selection: dict, suite: str, commands: list[str], path: Path) -> None:
    """Write hashes only after all commands pass. Never place a shell command in an artifact."""
    if repo.head() != selection["head"] or not repo.is_clean():
        print("CI changed tracked sources. Release checks will run again.")
        return
    receipt = {
        "schema": 1,
        "repository": os.getenv("GITHUB_REPOSITORY"),
        "workflow": os.getenv("GITHUB_WORKFLOW_REF"),
        "run": os.getenv("GITHUB_RUN_ID"),
        "attempt": os.getenv("GITHUB_RUN_ATTEMPT"),
        "head": selection["head"],
        "suite": suite,
        "commands": sorted({command_id(c) for c in commands}),
    }
    path.write_text(json.dumps(receipt, sort_keys=True) + "\n")


def only_release_version(repo: Repo, base: str, package: Package, version: str) -> bool:
    """Reconstruct the only allowed changes from the committed tree, including the uv lock."""
    if repo.head() != base or repo.git("diff", "--summary", base, "--").strip():
        return False
    paths = set(repo.git("diff", "--name-only", "-z", base, "--").strip("\0").split("\0"))
    manifest = package.manifest.as_posix()
    allowed = {manifest}
    if package.ecosystem == "python":
        allowed.add("uv.lock")
    if manifest not in paths or paths - allowed:
        return False
    original = repo.git("show", f"{base}:{manifest}")
    current = (repo.root / manifest).read_text()
    if package.ecosystem == "npm":
        expected = json.loads(original)
        expected["version"] = version
        return expected == json.loads(current)
    expected = tomllib.loads(original)
    expected["project"]["version"] = version
    if expected != tomllib.loads(current):
        return False
    if "uv.lock" in paths:
        lock = tomllib.loads(repo.git("show", f"{base}:uv.lock"))
        for row in lock["package"]:
            if row["name"] == package.name and row.get("source", {}).get("editable") == package.dir.as_posix():
                row["version"] = version
        return lock == tomllib.loads((repo.root / "uv.lock").read_text())
    return True


def _download(run: str, repository: str, name: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="ship-ci-") as directory:
        subprocess.run(
            ["gh", "run", "download", run, "--repo", repository, "--name", name, "--dir", directory],
            check=True,
            timeout=20,
            capture_output=True,
        )
        path = Path(directory) / "ship-ci.json"
        if path.is_symlink() or path.stat().st_size > 65536:
            raise ValueError("unexpected receipt")
        return json.loads(path.read_bytes())


def covered(repo: Repo, base: str, package: Package, version: str, say) -> set[str]:
    # The action supplies this pair only for a successful run on the exact release SHA.
    proof = os.getenv("SHIP_VALIDATED_RUN", "")
    if not re.fullmatch(r"[1-9][0-9]*\.[1-9][0-9]*", proof):
        return set()
    run, attempt = proof.split(".")
    repository, ref = os.getenv("GITHUB_REPOSITORY"), os.getenv("GITHUB_REF", "")
    if (
        os.getenv("GITHUB_ACTIONS") != "true"
        or not repository
        or not ref.startswith("refs/heads/")
        or os.getenv("GITHUB_SHA") != base
    ):
        return set()
    try:
        if not only_release_version(repo, base, package, version):
            say("Release inputs differ from CI beyond the package version. Running release tests.")
            return set()
        suite = "all" if package.dir == Path(".") else ("python" if package.ecosystem == "python" else "javascript")
        evidence = _download(run, repository, f"ship-ci-{attempt}-{suite}")
        expected = {
            "schema": 1,
            "repository": repository,
            "run": run,
            "attempt": attempt,
            "workflow": f"{repository}/.github/workflows/ci.yml@{ref}",
            "head": base,
            "suite": suite,
        }
        commands = evidence.pop("commands")
        if (
            evidence != expected
            or not isinstance(commands, list)
            or not all(re.fullmatch("[0-9a-f]{64}", c) for c in commands)
        ):
            raise ValueError("receipt mismatch")
        say(f"Verified CI evidence for {base} from run {run}, attempt {attempt}.")
        return set(commands)
    except (GitError, ValueError, TypeError, KeyError, AttributeError, OSError, subprocess.SubprocessError):
        say("No matching CI evidence. Running release tests.")
        return set()
