"""Every engine package has an __init__.py.

pyproject.toml finds packages with setuptools' ``packages.find`` (``include = ["app*"]``), which
skips a folder without ``__init__.py``. Editable dev installs and the tests would still work
(Python imports such folders as namespace packages), but the Docker image installs the engine
NON-editable, so a missing file would drop the whole folder from the image.
"""

from __future__ import annotations

from helpers import ENGINE_DIR


def test_every_folder_with_python_code_is_a_package() -> None:
    app_dir = ENGINE_DIR / "app"
    missing = [
        str(folder.relative_to(ENGINE_DIR))
        for folder in [app_dir, *app_dir.rglob("*")]
        if folder.is_dir()
        and folder.name != "__pycache__"
        and any(folder.glob("*.py"))
        and not (folder / "__init__.py").is_file()
    ]
    assert missing == []


def test_the_phase2_packages_exist() -> None:
    for name in (
        "app/engine/market_data",
        "app/venues/common",
        "app/venues/hyperliquid",
        "app/venues/lighter",
        "app/venues/binance",
    ):
        assert (ENGINE_DIR / name / "__init__.py").is_file(), name
