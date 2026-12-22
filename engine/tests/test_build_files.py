"""Static checks of the Docker build files (Docker itself is not needed to run these).

- The image installs from requirements.lock, hash-checked, and the lock agrees with
  pyproject.toml; constraints.txt holds the same versions plus the dev tools' whole tree
  (regenerate both with scripts/lock_requirements.py, which needs pip 26.1+).
- uvicorn's log level is fixed at info: at debug it logs the session cookie (DECISIONS D-028).
- Only /app/data is writable by the runtime user.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
import tomllib
from types import ModuleType

import pytest
from helpers import ENGINE_DIR
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from app.core.errors import python_command

DOCKERFILE = (ENGINE_DIR / "Dockerfile").read_text("utf-8")
LOCK_TEXT = (ENGINE_DIR / "requirements.lock").read_text("utf-8")
CONSTRAINTS_TEXT = (ENGINE_DIR / "constraints.txt").read_text("utf-8")


def _instructions() -> list[str]:
    """Dockerfile instructions with comments removed and continuation lines joined."""
    lines = [line for line in DOCKERFILE.splitlines() if not line.lstrip().startswith("#")]
    return [part.strip() for part in "\n".join(lines).replace("\\\n", " ").splitlines() if part]


def _lock_entries() -> dict[str, tuple[str, list[str]]]:
    """name -> (version, sha256 hashes) from requirements.lock."""
    entries: dict[str, tuple[str, list[str]]] = {}
    joined = LOCK_TEXT.replace("\\\n", " ")
    for line in joined.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        spec, *options = line.split()
        name, version = spec.split("==")
        hashes = [opt.removeprefix("--hash=sha256:") for opt in options]
        assert all(opt.startswith("--hash=sha256:") for opt in options), line
        entries[canonicalize_name(name)] = (version, hashes)
    return entries


def test_cmd_fixes_uvicorn_log_level_to_info() -> None:
    cmd = next(line for line in _instructions() if line.startswith("CMD"))
    assert "--log-level info" in cmd
    assert "LOG_LEVEL" not in cmd  # LOG_LEVEL=debug must never reach uvicorn


def test_only_the_data_folder_is_writable() -> None:
    chown_lines = [line for line in _instructions() if "chown" in line]
    assert chown_lines == ["RUN mkdir -p /app/data && chown app:app /app/data"]
    assert "chown -R" not in DOCKERFILE
    instructions = _instructions()
    # Everything is copied and installed BEFORE switching to the unprivileged user.
    user_index = instructions.index("USER app")
    assert all(not line.startswith(("COPY", "RUN")) for line in instructions[user_index:])


def test_dependencies_install_from_the_hash_checked_lock() -> None:
    runs = [line for line in _instructions() if line.startswith("RUN pip install")]
    assert runs[0] == "RUN pip install --require-hashes --only-binary=:all: -r requirements.lock"
    # Our own package: nothing new resolved, the locked setuptools, and a consistency check.
    assert runs[1] == "RUN pip install --no-deps --no-build-isolation . && pip check"
    assert len(runs) == 2


def test_lock_matches_pyproject_pins() -> None:
    with (ENGINE_DIR / "pyproject.toml").open("rb") as file:
        project = tomllib.load(file)
    lock = _lock_entries()
    pinned = [*project["project"]["dependencies"], *project["build-system"]["requires"]]
    for text in pinned:
        req = Requirement(text)
        (specifier,) = req.specifier  # every direct dependency is pinned with ==
        assert specifier.operator == "=="
        name = canonicalize_name(req.name)
        assert name in lock, f"{name} is missing from requirements.lock"
        assert lock[name][0] == specifier.version, f"{name}: lock and pyproject disagree"


def test_every_locked_package_has_hashes() -> None:
    lock = _lock_entries()
    assert len(lock) >= 30  # the whole transitive set, not just the direct dependencies
    for name, (version, hashes) in lock.items():
        assert re.fullmatch(r"[0-9][0-9A-Za-z.+!-]*", version), name
        assert hashes, f"{name} has no hash"
        assert all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in hashes), name
    assert "uvloop" in lock  # Linux-only: proves markers were evaluated for Linux
    assert "colorama" not in lock  # Windows-only: must not be in a Linux image


def _constraint_entries() -> dict[str, str]:
    constraints = {}
    for line in CONSTRAINTS_TEXT.splitlines():
        if line and not line.startswith("#"):
            name, version = line.split("==")
            constraints[canonicalize_name(name)] = version
    return constraints


def test_constraints_hold_every_locked_version() -> None:
    # Local dev runs the same runtime versions as the Docker image.
    constraints = _constraint_entries()
    for name, (version, _hashes) in _lock_entries().items():
        assert constraints.get(name) == version, f"{name}: constraints and lock disagree"


def test_constraints_pin_the_dev_tools_and_their_dependencies() -> None:
    # Without these, a local install would float pytest's dependencies to the newest
    # release, outside the 7-day rule (DECISIONS D-007).
    constraints = _constraint_entries()
    with (ENGINE_DIR / "pyproject.toml").open("rb") as file:
        dev = tomllib.load(file)["project"]["optional-dependencies"]["dev"]
    for text in dev:
        req = Requirement(text)
        (specifier,) = req.specifier
        assert constraints.get(canonicalize_name(req.name)) == specifier.version, req.name
    for name in ("iniconfig", "pluggy", "packaging", "pygments", "httpcore2", "truststore"):
        assert name in constraints, name
    assert "colorama" in constraints  # Windows-only: resolved with Windows markers
    lock = _lock_entries()
    assert "colorama" not in lock  # ...and still kept out of the Linux image
    assert "pytest" not in lock  # no dev tools in the image
    # Nothing in the constraints that neither the lock nor the dev tree explains.
    assert all(re.fullmatch(r"[0-9][0-9A-Za-z.+!-]*", v) for v in constraints.values())


# --------------------------------------------------------------------------- lock script


def _load_lock_script() -> ModuleType:
    """Import scripts/lock_requirements.py as a module (it is not part of the app package)."""
    path = ENGINE_DIR / "scripts" / "lock_requirements.py"
    spec = importlib.util.spec_from_file_location("lock_requirements_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up while it loads
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("found", ["24.0", "25.3", "26.0.1", "not-a-version"])
def test_lock_script_stops_early_with_an_old_pip(
    monkeypatch: pytest.MonkeyPatch, found: str
) -> None:
    # A venv made with `python -m venv` ships pip 24.x, which does not know
    # --uploaded-prior-to; pip 26.0 knows it but rejects "P7D". One clear line instead.
    script = _load_lock_script()
    monkeypatch.setattr(script, "installed_version", lambda _name: found)

    def _must_not_run(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the pip check must run before any resolving or writing")

    monkeypatch.setattr(script, "run_pip_resolve", _must_not_run)
    monkeypatch.setattr(script, "write_files", _must_not_run)
    with pytest.raises(SystemExit) as exc:
        script.main([])
    message = str(exc.value.code)
    assert "pip 26.1 or newer" in message
    assert f"has pip {found}" in message
    assert '-m pip install --upgrade "pip>=26.1"' in message


SPACE_PATH = r"C:\Users\me\Desktop\Terminal trade\engine\.venv\Scripts\python.exe"


def test_lock_script_pip_hint_pastes_into_powershell() -> None:
    # The owner's repo path has a space. A double-quoted path is only a string to PowerShell
    # ("Unexpected token '-m'"), so the hint uses the call operator, as D-035 does.
    script = _load_lock_script()
    hint = script.upgrade_pip_command(SPACE_PATH, windows=True)
    assert hint.startswith("& '")
    assert hint == f"& '{SPACE_PATH}' -m pip install --upgrade \"pip>=26.1\""
    assert hint.endswith('-m pip install --upgrade "pip>=26.1"')
    plain = r"C:\venv\Scripts\python.exe"
    assert script.upgrade_pip_command(plain, windows=True).startswith(plain + " -m pip")
    linux = script.upgrade_pip_command("/srv/Terminal trade/.venv/bin/python", windows=False)
    assert linux.startswith("'/srv/Terminal trade/.venv/bin/python' -m pip")


@pytest.mark.parametrize(
    ("exe", "windows"),
    [
        (SPACE_PATH, True),
        (r"C:\Users\o'brien\py\python.exe", True),
        (r"C:\venv\Scripts\python.exe", True),
        ("", True),
        ("/srv/Terminal trade/.venv/bin/python", False),
        ("/usr/bin/python3", False),
        ("", False),
    ],
)
def test_lock_script_python_command_matches_the_engine(exe: str, windows: bool) -> None:
    # The script keeps its own copy (it must not import the engine); the two must agree.
    script = _load_lock_script()
    assert script.python_command(exe, windows=windows) == python_command(exe, windows=windows)


def test_lock_script_uses_the_pasteable_hint_in_both_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = _load_lock_script()
    monkeypatch.setattr(script, "upgrade_pip_command", lambda: "<HINT>")
    monkeypatch.setattr(script, "installed_version", lambda _name: "24.0")
    with pytest.raises(SystemExit) as old_pip:
        script.require_new_enough_pip()
    assert str(old_pip.value.code).endswith("  <HINT>")

    def _failed_pip(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(args=[], returncode=2)

    monkeypatch.setattr(script.subprocess, "run", _failed_pip)
    with pytest.raises(SystemExit) as failed:
        script.run_pip_resolve(["x==1"], script.windows_target("3.11.9"))
    assert str(failed.value.code).endswith("upgrade it: <HINT>")


@pytest.mark.parametrize("found", ["26.1", "26.2.1"])
def test_lock_script_accepts_a_new_enough_pip(monkeypatch: pytest.MonkeyPatch, found: str) -> None:
    script = _load_lock_script()
    monkeypatch.setattr(script, "installed_version", lambda _name: found)
    script.require_new_enough_pip()  # no SystemExit


def test_lock_script_target_markers() -> None:
    script = _load_lock_script()
    windows = script.windows_target("3.11.9")
    assert windows.markers["sys_platform"] == "win32"
    assert windows.platform_tags == ("win_amd64",)
    linux = script.linux_target("3.12.15", "aarch64")
    assert linux.markers["platform_machine"] == "aarch64"
    assert linux.markers["python_version"] == "3.12"
    assert "manylinux_2_17_aarch64" in linux.platform_tags
