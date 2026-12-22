"""The runner rests its bids by the editor's resting rule (Phase 4 contract §9.5, D-083, D-111).

Every golden vector in ``shared/grid-vectors/`` is run through ``build_ladder`` and the
runner's ``bid_plan`` with the state of a FRESH grid (no exits, nothing held, every rung
eligible, no live bid, the vector book's best ask). The plan must be exactly the set of rungs
the preview marks ``"resting"``: the runner never rests more (or other) bids than the editor
promised. New vectors are picked up automatically.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from helpers import ENGINE_DIR

from app.grid.config import GridConfig
from app.grid.maths import MarketContext, build_ladder, reference_price
from app.strategies.grid.planner import PlanInputs, RungView, bid_plan, plan_bids

VECTORS_DIR = ENGINE_DIR.parent / "shared" / "grid-vectors"
MSG_MISSING = (
    "shared/grid-vectors/ not found next to engine/: copy the repository's shared/ folder too."
)
MIN_VECTORS = 58  # every vector Phase 3 shipped; more are fine


def _files() -> list[Path]:
    return sorted(VECTORS_DIR.glob("[0-9][0-9][0-9]-*.json"))


def _ids() -> list[str]:
    return [path.stem for path in _files()] or ["none"]


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_bytes().decode("utf-8"))


def test_the_vectors_are_there() -> None:
    # Never skip: a copy of engine/ without shared/ must fail loudly (D-089).
    assert VECTORS_DIR.is_dir(), MSG_MISSING
    assert len(_files()) >= MIN_VECTORS


@pytest.mark.parametrize("name", _ids())
def test_fresh_bid_plan_equals_the_preview(name: str) -> None:
    if not VECTORS_DIR.is_dir():
        pytest.fail(MSG_MISSING)
    vector = _load(VECTORS_DIR / f"{name}.json")
    config = GridConfig.model_validate(vector["input"]["config"])
    market = MarketContext.from_json(vector["input"]["market"])
    expected = {
        rung["index"] for rung in vector["expected"]["rungs"] if rung["status"] == "resting"
    }
    ladder = build_ladder(config, market.meta, market.venue_order_cap, market.maker_fee)
    ref = reference_price(market.book, market.ticker)
    if ref is None:
        # No reference price: the preview rests nothing, and the runner places nothing (step 8
        # of the tick stops before the plan).
        assert expected == set()
        return
    ask = market.book.asks[0][0] if market.book is not None and market.book.asks else None
    inputs = PlanInputs(
        ladder=ladder,
        ask=ask,
        ref=ref,
        rungs={rung.index: RungView(rung.index, True, False) for rung in ladder.rungs},
        slots_taken=0,
        held_cost=ref - ref,  # Decimal 0
    )
    assert set(bid_plan(inputs)) == expected
    result = plan_bids(inputs)
    # For a fresh grid the position cap (total_usd when max position is unset) never binds:
    # a fresh ladder's bids add up to at most the total.
    if config.risk.max_position_usd is None:
        assert result.stopped_by != "position_cap"
    assert vector["expected"]["stats"]["can_rest_now"] == len(result.rungs)
