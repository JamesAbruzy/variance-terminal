"""The golden vectors in shared/grid-vectors/ (Phase 3 contract §8, DECISIONS D-079, D-089).

The engine's maths must reproduce every file's ``expected`` exactly, and the files must be
exactly what the generator (engine/scripts/gen_grid_vectors.py) builds now: no stale, missing
or extra file. The web tests run the same files against the browser's decimal.js mirror.

The folder sits at the repository root, next to engine/. When it is missing the test FAILS
(never skips): a copy of engine/ without shared/ would otherwise pass without checking a
single vector.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from helpers import ENGINE_DIR

from app.grid.config import GridConfig
from app.grid.maths import (
    MarketContext,
    build_ladder,
    preview_from_ladder,
    preview_grid,
)

VECTORS_DIR = ENGINE_DIR.parent / "shared" / "grid-vectors"
GENERATOR = ENGINE_DIR / "scripts" / "gen_grid_vectors.py"
MSG_MISSING = (
    "shared/grid-vectors/ not found next to engine/: copy the repository's shared/ folder too."
)
MIN_VECTORS = 46


def load_generator() -> ModuleType:
    """Import scripts/gen_grid_vectors.py from its path (it is not part of the app package)."""
    spec = importlib.util.spec_from_file_location("gen_grid_vectors", GENERATOR)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses need the module registered while it loads
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module


def vector_files() -> list[Path]:
    if not VECTORS_DIR.is_dir():
        pytest.fail(MSG_MISSING)
    return sorted(VECTORS_DIR.glob("[0-9][0-9][0-9]-*.json"))


def _ids() -> list[str]:
    return [path.stem for path in sorted(VECTORS_DIR.glob("[0-9][0-9][0-9]-*.json"))] or ["none"]


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_bytes().decode("utf-8"))


def test_the_vectors_folder_exists() -> None:
    assert VECTORS_DIR.is_dir(), MSG_MISSING


def test_a_missing_folder_fails_with_a_clear_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A copy of engine/ without shared/ must FAIL loudly, never skip (D-089).
    monkeypatch.setattr(sys.modules[__name__], "VECTORS_DIR", tmp_path / "missing")
    with pytest.raises(pytest.fail.Exception, match="copy the repository's shared/ folder too"):
        vector_files()


def test_there_are_enough_vectors_with_unique_names() -> None:
    files = vector_files()
    assert len(files) >= MIN_VECTORS
    names = [_load(path)["name"] for path in files]
    assert names == [path.stem for path in files]  # name = file name without .json
    assert len(set(names)) == len(names)
    numbers = [path.name[:3] for path in files]
    assert len(set(numbers)) == len(numbers)


@pytest.mark.parametrize("name", _ids())
def test_vector(name: str) -> None:
    path = VECTORS_DIR / f"{name}.json"
    if not path.exists():
        pytest.fail(MSG_MISSING)
    vector = _load(path)
    assert vector["format"] == 1
    assert set(vector) == {"format", "name", "description", "input", "expected"}
    config = GridConfig.model_validate(vector["input"]["config"])
    market = MarketContext.from_json(vector["input"]["market"])
    result = preview_grid(config, market)
    assert result.model_dump(mode="json") == vector["expected"]
    # The same through the two steps the browser memoizes separately.
    ladder = build_ladder(config, market.meta, market.venue_order_cap, market.maker_fee)
    assert preview_from_ladder(ladder, market.book, market.ticker) == result
    # The stored config is exactly what validation gives back (no float, nothing dropped).
    assert config.model_dump(mode="json") == vector["input"]["config"]


def test_the_files_are_exactly_what_the_generator_builds() -> None:
    vector_files()  # fails with the clear message when the folder is missing
    generator = load_generator()
    wanted = generator.build_vectors()
    found = generator.existing_vectors(VECTORS_DIR)
    assert generator.differences(wanted, found) == []
    # Nothing else hides in the folder either (README.md and the NNN-*.json files only).
    assert sorted(path.name for path in VECTORS_DIR.iterdir()) == sorted(wanted)
    # LF line endings and ASCII only, as written by json.dumps(..., ensure_ascii=True).
    for name in wanted:
        data = (VECTORS_DIR / name).read_bytes()
        assert b"\r\n" not in data
        assert data.endswith(b"\n")
        if name.endswith(".json"):
            data.decode("ascii")


def test_the_generator_check_mode(capsys: pytest.CaptureFixture[str]) -> None:
    vector_files()
    generator = load_generator()
    assert generator.main(["--check"]) == 0
    assert "vectors are current" in capsys.readouterr().out


def test_the_generator_reports_stale_and_missing_files(tmp_path: Path) -> None:
    generator = load_generator()
    wanted = {"001-a.json": "x\n", "README.md": "r\n"}
    generator.write_vectors(wanted, tmp_path)
    (tmp_path / "002-old.json").write_bytes(b"{}\n")
    (tmp_path / "001-a.json").write_bytes(b"changed\n")
    found = generator.existing_vectors(tmp_path)
    assert generator.differences(wanted, found) == [
        "stale (no case makes it): 002-old.json",
        "out of date: 001-a.json",
    ]
    generator.write_vectors(wanted, tmp_path)  # writing deletes the stale file
    assert sorted(p.name for p in tmp_path.iterdir()) == ["001-a.json", "README.md"]
    assert generator.differences(wanted, generator.existing_vectors(tmp_path)) == []
    assert generator.differences(wanted, {}) == ["missing: 001-a.json", "missing: README.md"]


def test_the_contracts_required_cases_are_all_there() -> None:
    generator = load_generator()
    names = [case.name for case in generator.CASES]
    required = [
        "001-sol-lighter-static-spot-reference",
        "002-lit-lighter-spot-bidask-below-range",
        "003-hyperliquid-sigfigs-across-10000",
        "004-hyperliquid-subdollar-sigfigs",
        "005-tick-half-exact-division",
        "006-placement-packed-low",
        "007-placement-packed-high",
        "008-placement-37-curve",
        "009-curve-concentration-0",
        "010-curve-concentration-100",
        "011-bidask-weighting-top",
        "012-spot-weighting-bottom",
        "013-two-rungs",
        "014-five-hundred-rungs",
        "015-manual-spacing",
        "016-manual-spacing-too-few",
        "017-manual-spacing-too-many",
        "018-bin-basic",
        "019-bin-below-anchor-price-above",
        "020-bin-too-far",
        "021-bin-too-wide",
        "022-dynamic-trailing-same-as-static",
        "023-collision-coarse-tick",
        "024-below-min-notional",
        "025-below-min-size-coarse-lot",
        "026-remainder-cents-ties",
        "027-no-book-ticker-mid",
        "028-no-price",
        "029-bids-only-book",
        "030-thin-book-partial",
        "031-slippage-above-assumed",
        "032-price-above-range",
        "033-price-equals-min",
        "034-max-open-orders-cap",
        "035-venue-order-cap-standard",
        "036-max-position-stops-walk",
        "037-no-activation-band",
        "038-large-cushion",
        "039-leverage-too-high",
        "040-leverage-unchecked-binance",
        "041-market-mismatch",
        "042-take-profit-coarse-tick",
        "043-advanced-many-set",
        "044-price-below-tick",
        "045-exact-tick-rung-needs-snap",
        "046-binance-spot-top-50",
    ]
    assert names[: len(required)] == required


def test_every_vector_market_is_a_valid_phase_2_market() -> None:
    for path in vector_files():
        market = _load(path)["input"]["market"]
        assert set(market) == {"meta", "book", "ticker", "venue_order_cap", "maker_fee"}
        # The account's maker fee: a decimal string or null (unknown), never a JSON number.
        assert market["maker_fee"] is None or isinstance(market["maker_fee"], str)
        assert set(market["meta"]) == {
            "venue",
            "symbol",
            "market_type",
            "base",
            "quote",
            "tick_size",
            "lot_size",
            "min_size",
            "min_notional",
            "max_leverage",
            "max_price_sig_figs",
        }
        MarketContext.from_json(market)  # MarketMeta and the book rules both validate
        for side in ("bids", "asks"):
            for level in (market["book"] or {}).get(side, []):
                assert all(isinstance(value, str) for value in level)  # decimals are strings
