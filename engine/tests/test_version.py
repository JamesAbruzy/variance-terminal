"""The package version matches pyproject.toml (the UI shows it as "Terminal · v0.1.0")."""

from __future__ import annotations

import tomllib

from helpers import ENGINE_DIR

import app


def test_version_matches_pyproject() -> None:
    with (ENGINE_DIR / "pyproject.toml").open("rb") as file:
        project = tomllib.load(file)["project"]
    assert app.__version__ == project["version"] == "0.1.0"
