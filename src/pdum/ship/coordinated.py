"""Prepare and verify a set of independently versioned Python distributions."""

from __future__ import annotations

import hashlib
import time
import tomllib
import zipfile
from dataclasses import dataclass
from email.parser import BytesParser
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

import tomlkit
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from . import registry
from .config import Config
from .packages import Package, PackageError
from .versions import Version


@dataclass(frozen=True)
class Floor:
    consumer: Package
    extra: str | None
    index: int
    before: str
    after: str


def order(config: Config, versions: dict[Package, Version]) -> tuple[list[Package], list[Floor]]:
    """Calculate publication order and explicit edits without writing any files."""
    selected = {canonicalize_name(p.name): p for p in versions}
    if len(selected) != len(versions) or len({p.tag_component for p in versions}) != len(versions):
        raise PackageError("coordinated releases need distinct project names and tag components")
    if not (config.root / "uv.lock").is_file():
        raise PackageError("coordinated releases require a locked uv workspace")
    sorter = TopologicalSorter()
    floors = []
    for package in versions:
        if package.ecosystem != "python" or not config.package(package.name).publish:
            raise PackageError(f"{package.name}: coordinated releases require publishable Python packages")
        sorter.add(package)
        project = tomllib.loads((config.root / package.manifest).read_text())["project"]
        if {"dependencies", "optional-dependencies"}.intersection(project.get("dynamic", [])):
            raise PackageError(f"{package.name}: coordinated releases need static dependencies")
        groups = {None: project.get("dependencies", []), **project.get("optional-dependencies", {})}
        for extra, specs in groups.items():
            for index, spec in enumerate(specs):
                req = Requirement(spec)
                dep = selected.get(canonicalize_name(req.name))
                if not dep or dep == package:
                    continue
                planned = str(versions[dep])
                if req.url or len(req.specifier) != 1 or next(iter(req.specifier)).operator != ">=":
                    raise PackageError(f"{package.name}: expected a single >= floor for {req.name}")
                if planned not in req.specifier:
                    raise PackageError(f"{package.name}: {req.name} {planned} does not satisfy its floor")
                sorter.add(package, dep)
                req.specifier = SpecifierSet(f">={planned}")
                floors.append(Floor(package, extra, index, spec, str(req)))
    try:
        return list(sorter.static_order()), floors
    except CycleError as exc:
        cycle = " → ".join(p.name for p in exc.args[1])
        raise PackageError(f"cyclic release dependencies: {cycle}") from exc


def edit(config: Config, floors: list[Floor]) -> None:
    for package in dict.fromkeys(f.consumer for f in floors):
        manifest = config.root / package.manifest
        doc = tomlkit.parse(manifest.read_text())
        project = doc["project"]
        for floor in floors:
            if floor.consumer != package:
                continue
            specs = project["dependencies"] if floor.extra is None else project["optional-dependencies"][floor.extra]
            if specs[floor.index] != floor.before:
                raise PackageError(f"{manifest} changed after planning")
            specs[floor.index] = floor.after
        manifest.write_text(doc.as_string())


def check_lock(root: Path, versions: dict[Package, Version], before: bytes) -> None:
    """Only editable workspace versions may change. No release-time resolution drift."""
    lock = tomllib.loads(before.decode())
    expected = {canonicalize_name(p.name): (p.dir, str(v)) for p, v in versions.items()}
    for pkg in lock["package"]:
        if pkg["name"] in expected and "editable" in pkg["source"]:
            path, version = expected.pop(pkg["name"])
            if Path(pkg["source"]["editable"]) != path:
                raise PackageError(f"unexpected workspace source for {pkg['name']}")
            pkg["version"] = version
    if expected or lock != tomllib.loads((root / "uv.lock").read_text()):
        raise PackageError("coordinated release requires local workspace dependencies and an otherwise unchanged lock")


def check_wheel(package: Package, version: Version, files: list[Path], floors: list[Floor]) -> None:
    """Require a wheel containing the exact planned version and the planned internal floors."""
    wheels = [f for f in files if f.suffix == ".whl"]
    if len(wheels) != 1:
        raise PackageError(f"{package.name}: expected one wheel")
    with zipfile.ZipFile(wheels[0]) as wheel:
        names = [n for n in wheel.namelist() if n.endswith(".dist-info/METADATA")]
        if len(names) != 1:
            raise PackageError(f"{package.name}: missing or ambiguous wheel metadata")
        meta = BytesParser().parsebytes(wheel.read(names[0]))
    name_matches = canonicalize_name(meta.get("Name", "")) == canonicalize_name(package.name)
    if not name_matches or meta.get("Version") != str(version):
        raise PackageError(f"{package.name}: wheel name or version differs from plan")
    requires = [Requirement(s) for s in meta.get_all("Requires-Dist", [])]
    for floor in floors:
        if floor.consumer != package:
            continue
        req = Requirement(floor.after)
        matches = [r for r in requires if canonicalize_name(r.name) == canonicalize_name(req.name)]
        if not matches or any(r.url or r.specifier != req.specifier for r in matches):
            raise PackageError(f"{package.name}: wheel lacks the planned dependency floor for {req.name}")


def verify_upload(config: Config, package: Package, files: list[Path]) -> None:
    """Wait for registry visibility before uploading a dependent. Never repeat writes."""
    target = registry.python_target(config)
    expected = {}
    for path in files:
        with path.open("rb") as stream:
            expected[path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
    for pause in (0, 1, 2, 4):
        if pause:
            time.sleep(pause)
        status, data = registry.python_metadata(target, package.name)
        if status == 200 and data:
            found = {row["filename"]: row.get("hashes", {}) for row in data.get("files", [])}
            if expected.keys() <= found.keys():
                for filename, digest in expected.items():
                    hashes = found[filename]
                    if not isinstance(hashes, dict) or ("sha256" in hashes and hashes["sha256"] != digest):
                        raise PackageError(f"registry checksum mismatch for {filename}")
                return
        elif status != 404:
            break
    raise PackageError(f"could not confirm all uploaded files for {package.name}")
