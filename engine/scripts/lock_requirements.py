"""Regenerate engine/requirements.lock and engine/constraints.txt.

    requirements.lock  every package the Docker image installs (direct AND transitive), each
                       at an exact version with the sha256 of its Linux wheels. The Dockerfile
                       installs it with ``pip install --require-hashes``, so a build on the VPS
                       gets exactly these files or fails. No dev tools in here.
    constraints.txt    the same versions without hashes, PLUS the dev tools and everything
                       they pull in (pytest's pluggy, iniconfig, ... and Windows-only colorama),
                       so a local install gets an exact, 7-day-old version of every package:
                       ``pip install -c constraints.txt -e ".[dev]"``

Run it on purpose, when you want to upgrade (it needs internet access to PyPI):

    Windows:  engine\\.venv\\Scripts\\python -I engine\\scripts\\lock_requirements.py
    Linux:    engine/.venv/bin/python -I engine/scripts/lock_requirements.py

It needs pip 26.1 or newer (a new venv ships an older pip; the script tells you how to
upgrade). Then rebuild the image, run the tests, and commit both files together with
pyproject.toml.

How it works:
- Inputs: the pinned dependencies in pyproject.toml (runtime and the [dev] extra), its build
  requirement (setuptools), and the Python version in the Dockerfile's FROM line.
- pip resolves them with wheels only and ``--uploaded-prior-to P7D``: every package
  (transitive ones too) is the newest release that is at least 7 days old, as DECISIONS
  D-007 asks.
- The lock: runtime + build requirement, for Linux (x86_64 and aarch64), CPython of the
  Dockerfile's version.
- The constraints: runtime + build + dev, for Linux x86_64 (that CPython) and Windows AMD64
  (CPython 3.11, the dev machine, DECISIONS D-001), with every runtime package held at its
  locked version. macOS needs no target of its own: it uses the same packages as Linux.
- pip evaluates environment markers for the machine it RUNS on, not the target. So the
  script re-walks the dependency tree with the target's markers itself: packages for other
  platforms are dropped, and target-only ones (uvloop on Linux, colorama on Windows) are
  resolved explicitly.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as installed_version
from pathlib import Path
from typing import Any

try:  # "packaging" comes with the dev tools; pip ships its own copy as a fallback
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    from packaging.version import InvalidVersion, Version
except ImportError:  # pragma: no cover
    from pip._vendor.packaging.requirements import Requirement
    from pip._vendor.packaging.utils import canonicalize_name
    from pip._vendor.packaging.version import InvalidVersion, Version

ENGINE_DIR = Path(__file__).resolve().parents[1]
PYPROJECT = ENGINE_DIR / "pyproject.toml"
DOCKERFILE = ENGINE_DIR / "Dockerfile"
LOCK_FILE = ENGINE_DIR / "requirements.lock"
CONSTRAINTS_FILE = ENGINE_DIR / "constraints.txt"

ARCHES = ("x86_64", "aarch64")  # the VPS is usually x86_64; aarch64 covers ARM servers
# The image is Debian 13 "trixie", which ships glibc 2.41. pip does not expand
# "manylinux_2_41" to older tags by itself, so every compatible tag is listed (newest first).
MAX_GLIBC_MINOR = 41
MIN_AGE = "P7D"  # DECISIONS D-007: nothing newer than 7 days
MAX_ROUNDS = 5
# --uploaded-prior-to arrived in pip 26.0, and its duration form ("P7D") in 26.1; 26.0 only
# takes a date. A venv made with `python -m venv` starts with an older pip (24.x).
MIN_PIP = "26.1"
# The Windows dev machine runs CPython 3.11 (DECISIONS D-001).
WINDOWS_DEV_PYTHON = "3.11.9"


@dataclass(frozen=True)
class Target:
    """One platform + Python to resolve for."""

    name: str  # for messages, e.g. "linux x86_64"
    python_full: str  # e.g. "3.12.15"
    platform_tags: tuple[str, ...]
    markers: dict[str, str]  # what the environment markers see on that platform


@dataclass
class Resolved:
    version: str
    hashes: set[str]
    requires_dist: list[str]


@dataclass
class Resolution:
    packages: dict[str, Resolved] = field(default_factory=dict)


# A path made only of these characters can be pasted unquoted into PowerShell, cmd and bash.
_PLAIN_WINDOWS_PATH = re.compile(r"[A-Za-z0-9_.:\\/-]+")


def python_command(executable: str | None = None, *, windows: bool | None = None) -> str:
    """This Python, written so it can be pasted into the operator's shell.

    The same rules as ``app.core.errors.python_command`` (DECISIONS D-035), copied because
    this script must not import the engine. On Windows (PowerShell, as in the README) a path
    with a space ("...\\Terminal trade\\...") needs the call operator and single quotes,
    ``& 'C:\\...\\python.exe'``: a path in double quotes is only a string to PowerShell, and
    the next word then fails with "Unexpected token '-m'". A ``'`` in the path is doubled; a
    plain path stays bare. Elsewhere: ``shlex.quote``. The arguments exist for tests.
    """
    exe = sys.executable if executable is None else executable
    is_windows = os.name == "nt" if windows is None else windows
    if not exe:  # embedded interpreters may not know their own path
        return ".venv\\Scripts\\python" if is_windows else ".venv/bin/python"
    if is_windows:
        if _PLAIN_WINDOWS_PATH.fullmatch(exe):
            return exe
        return "& '" + exe.replace("'", "''") + "'"
    return shlex.quote(exe)


def upgrade_pip_command(executable: str | None = None, *, windows: bool | None = None) -> str:
    """The exact command that upgrades this Python's pip far enough for this script."""
    return (
        f'{python_command(executable, windows=windows)} -m pip install --upgrade "pip>={MIN_PIP}"'
    )


def require_new_enough_pip() -> None:
    """Stop with one clear line instead of pip's usage dump when pip is too old."""
    try:
        found = installed_version("pip")
    except PackageNotFoundError:
        found = "none"
    try:
        too_old = Version(found) < Version(MIN_PIP)
    except InvalidVersion:
        too_old = True
    if too_old:
        sys.exit(
            f"This script needs pip {MIN_PIP} or newer (this Python has pip {found}). Run:\n"
            f"  {upgrade_pip_command()}"
        )


def python_version_from_dockerfile() -> str:
    """'3.12.15' from 'FROM python:3.12.15-slim-trixie'."""
    match = re.search(r"^FROM python:(\d+\.\d+\.\d+)-", DOCKERFILE.read_text("utf-8"), re.M)
    if not match:
        sys.exit(f"Could not find 'FROM python:X.Y.Z-...' in {DOCKERFILE}")
    return match.group(1)


def _pyproject() -> dict[str, Any]:
    with PYPROJECT.open("rb") as file:
        return tomllib.load(file)


def top_level_requirements() -> list[str]:
    """The pinned runtime dependencies plus the build backend (to build our own package)."""
    data = _pyproject()
    return [*data["project"]["dependencies"], *data["build-system"]["requires"]]


def dev_requirements() -> list[str]:
    """The pinned dev tools (the [dev] extra): never installed in the Docker image."""
    return list(_pyproject()["project"]["optional-dependencies"]["dev"])


def platform_tags(arch: str) -> list[str]:
    tags = [f"manylinux_2_{minor}_{arch}" for minor in range(MAX_GLIBC_MINOR, 4, -1)]
    tags.append(f"manylinux2014_{arch}")  # old alias of manylinux_2_17
    if arch == "x86_64":
        tags += [f"manylinux2010_{arch}", f"manylinux1_{arch}"]  # aliases of 2_12 and 2_5
    return tags


def _markers(python_full: str, **platform: str) -> dict[str, str]:
    return {
        "implementation_name": "cpython",
        "implementation_version": python_full,
        "platform_python_implementation": "CPython",
        "platform_release": "",
        "platform_version": "",
        "python_full_version": python_full,
        "python_version": ".".join(python_full.split(".")[:2]),
        **platform,
    }


def linux_target(python_full: str, arch: str) -> Target:
    """The Docker image (Debian, glibc)."""
    markers = _markers(
        python_full,
        os_name="posix",
        platform_machine=arch,
        platform_system="Linux",
        sys_platform="linux",
    )
    return Target(f"linux {arch}", python_full, tuple(platform_tags(arch)), markers)


def windows_target(python_full: str) -> Target:
    """A 64-bit Windows dev machine."""
    markers = _markers(
        python_full,
        os_name="nt",
        platform_machine="AMD64",
        platform_system="Windows",
        sys_platform="win32",
    )
    return Target("windows AMD64", python_full, ("win_amd64",), markers)


def run_pip_resolve(
    requirements: list[str], target: Target, pins: dict[str, str] | None = None
) -> Resolution:
    """Ask pip what it would install for ``target`` (nothing is installed).

    ``pins`` (name -> version) hold packages at those versions (pip ``-c``).
    """
    py_short = "".join(target.python_full.split(".")[:2])  # "312"
    with tempfile.TemporaryDirectory() as tmp:
        req_file = Path(tmp) / "top.in"
        req_file.write_text("\n".join(requirements) + "\n", "utf-8")
        report_file = Path(tmp) / "report.json"
        command = [
            sys.executable, "-m", "pip", "install", "--dry-run", "--ignore-installed",
            "--quiet", "--disable-pip-version-check",
            "--report", str(report_file),
            "--only-binary=:all:",
            "--uploaded-prior-to", MIN_AGE,
            "--python-version", target.python_full,
            "--implementation", "cp",
            "--abi", f"cp{py_short}",
        ]  # fmt: skip
        for tag in target.platform_tags:
            command += ["--platform", tag]
        if pins:
            pins_file = Path(tmp) / "pins.txt"
            pins_file.write_text("".join(f"{n}=={v}\n" for n, v in pins.items()), "utf-8")
            command += ["-c", str(pins_file)]
        command += ["-r", str(req_file)]
        # A fixed argument list (no shell); the only inputs are our own files.
        result = subprocess.run(command, check=False)  # noqa: S603
        if result.returncode != 0:
            sys.exit(
                f"pip could not resolve the dependencies for {target.name} (see above). If pip "
                f"says 'no such option' or 'invalid value' for --uploaded-prior-to, upgrade "
                f"it: {upgrade_pip_command()}"
            )
        report: dict[str, Any] = json.loads(report_file.read_text("utf-8"))

    resolution = Resolution()
    for item in report["install"]:
        metadata = item["metadata"]
        archive = item["download_info"].get("archive_info", {})
        hashes = archive.get("hashes") or {}
        sha256 = hashes.get("sha256")
        if sha256 is None and str(archive.get("hash", "")).startswith("sha256="):
            sha256 = archive["hash"].split("=", 1)[1]
        if sha256 is None:
            sys.exit(f"pip reported no sha256 for {metadata['name']}")
        resolution.packages[canonicalize_name(metadata["name"])] = Resolved(
            version=metadata["version"],
            hashes={sha256},
            requires_dist=list(metadata.get("requires_dist") or []),
        )
    return resolution


def closure(
    requirements: list[str], resolution: Resolution, env: dict[str, str]
) -> tuple[set[str], list[Requirement]]:
    """Walk the dependency tree with the target's markers.

    Returns (names needed on the target, target-only requirements pip did not resolve).
    """
    needed: set[str] = set()
    missing: list[Requirement] = []
    queue: list[tuple[Requirement, frozenset[str]]] = []
    for text in requirements:
        req = Requirement(text)
        queue.append((req, frozenset(req.extras)))
    seen: set[tuple[str, frozenset[str]]] = set()
    while queue:
        req, extras = queue.pop()
        name = canonicalize_name(req.name)
        if (name, extras) in seen:
            continue
        seen.add((name, extras))
        package = resolution.packages.get(name)
        if package is None:
            missing.append(req)
            continue
        needed.add(name)
        for dep_text in package.requires_dist:
            dep = Requirement(dep_text)
            # A dependency counts if its marker holds for the base package or any wanted extra.
            if dep.marker is not None and not any(
                dep.marker.evaluate({**env, "extra": extra}) for extra in ("", *sorted(extras))
            ):
                continue
            queue.append((dep, frozenset(dep.extras)))
    return needed, missing


def without_marker(req: Requirement) -> str:
    extras = f"[{','.join(sorted(req.extras))}]" if req.extras else ""
    return f"{req.name}{extras}{req.specifier}"


def resolve(
    top: list[str], target: Target, pins: dict[str, str] | None = None
) -> dict[str, Resolved]:
    requirements = list(top)
    for _round in range(MAX_ROUNDS):
        resolution = run_pip_resolve(requirements, target, pins)
        needed, missing = closure(requirements, resolution, target.markers)
        if not missing:
            return {name: resolution.packages[name] for name in sorted(needed)}
        # Target-only packages that pip skipped (their marker was false on THIS machine):
        # ask for them explicitly, with the same version range, and resolve again.
        for req in missing:
            text = without_marker(req)
            if text not in requirements:
                requirements.append(text)
    sys.exit(f"Dependency set for {target.name} did not settle after {MAX_ROUNDS} rounds.")


def merge(per_arch: dict[str, dict[str, Resolved]]) -> dict[str, Resolved]:
    """The lock: the same packages and versions on every Linux arch, hashes combined."""
    merged: dict[str, Resolved] = {}
    for arch, packages in per_arch.items():
        for name, package in packages.items():
            if name not in merged:
                merged[name] = Resolved(package.version, set(package.hashes), [])
            elif merged[name].version != package.version:
                other = merged[name].version
                sys.exit(f"{name}: {other} on one platform, {package.version} on {arch}")
            else:
                merged[name].hashes |= package.hashes
    names = [set(packages) for packages in per_arch.values()]
    if any(n != names[0] for n in names):
        sys.exit("The platforms need different packages; this script expects the same set.")
    return dict(sorted(merged.items()))


def union_versions(per_target: dict[str, dict[str, str]]) -> dict[str, str]:
    """The constraints: every package any target needs (a package may exist on one platform
    only, like colorama), and one version per package across all targets."""
    union: dict[str, str] = {}
    for target, versions in per_target.items():
        for name, version in versions.items():
            if union.setdefault(name, version) != version:
                sys.exit(f"{name}: {union[name]} on one target, {version} on {target}")
    return dict(sorted(union.items()))


def write_files(
    packages: dict[str, Resolved], constraints: dict[str, str], python_full: str
) -> None:
    today = datetime.now(UTC).date().isoformat()
    header = [
        "# Generated by scripts/lock_requirements.py on " + today + ". Do not edit by hand.",
        f"# Linux ({', '.join(ARCHES)}), CPython {python_full}, wheels only; every release is at",
        "# least 7 days old (DECISIONS D-007). Used by the Dockerfile with --require-hashes.",
    ]
    lock_lines = list(header)
    for name, package in packages.items():
        hash_lines = [f"    --hash=sha256:{digest}" for digest in sorted(package.hashes)]
        lock_lines.append(f"{name}=={package.version} \\")
        lock_lines.append(" \\\n".join(hash_lines))
    LOCK_FILE.write_text("\n".join(lock_lines) + "\n", "utf-8", newline="\n")

    constraint_lines = [
        "# Generated by scripts/lock_requirements.py together with requirements.lock. Do not edit",
        "# by hand. The lock's versions (no hashes) plus the [dev] tools and all they pull in, for",
        f"# Linux (CPython {python_full}) and Windows (CPython {WINDOWS_DEV_PYTHON}).",
        "# Every release is at least 7 days old (DECISIONS D-007).",
        '# Local dev: pip install -c constraints.txt -e ".[dev]"',
        *(f"{name}=={version}" for name, version in constraints.items()),
    ]
    CONSTRAINTS_FILE.write_text("\n".join(constraint_lines) + "\n", "utf-8", newline="\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.parse_args(argv)
    require_new_enough_pip()  # first: an old pip fails every resolve below
    python_full = python_version_from_dockerfile()
    top = top_level_requirements()

    # 1. The Docker image: runtime + build requirement, Linux only, with hashes.
    per_arch = {arch: resolve(top, linux_target(python_full, arch)) for arch in ARCHES}
    packages = merge(per_arch)
    locked = {name: package.version for name, package in packages.items()}

    # 2. Local dev: the same runtime versions (held by pins) plus the dev tools' whole tree.
    dev_targets = [linux_target(python_full, "x86_64"), windows_target(WINDOWS_DEV_PYTHON)]
    per_target = {
        target.name: {
            name: package.version
            for name, package in resolve(top + dev_requirements(), target, locked).items()
        }
        for target in dev_targets
    }
    constraints = union_versions({"the lock": locked, **per_target})

    write_files(packages, constraints, python_full)
    print(
        f"Wrote {LOCK_FILE.name} ({len(packages)} packages) and "
        f"{CONSTRAINTS_FILE.name} ({len(constraints)} packages)."
    )
    for name, version in constraints.items():
        where = "" if name in locked else "  (dev only)"
        print(f"  {name}=={version}{where}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
