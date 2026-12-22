"""python -m app.cli paper-record (Phase 4 contract §8.17), against fake adapters (no network)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

import pytest
from market_fakes import FakeMarketAdapter, make_book, make_trade, perp_meta

from app import cli
from app.core.config import Settings
from app.domain.enums import Side, VenueId
from app.paper.replay import load_replay
from app.venues.base import MAIN_ACCOUNT, BookHandler, TradeHandler
from app.venues.stubs import STUB_CLASSES

LI = VenueId.LIGHTER


class TapeAdapter(FakeMarketAdapter):
    """Sends one book per book subscription and two trades per trade subscription."""

    venue_id = LI
    trades: ClassVar[int] = 2

    async def subscribe_book(self, symbol: str, depth: int, on_book: BookHandler) -> None:
        await super().subscribe_book(symbol, depth, on_book)
        await on_book(make_book(LI, symbol, bids=[("100.000", "1")], asks=[("100.010", "2")]))

    async def subscribe_trades(self, symbol: str, on_trade: TradeHandler) -> None:
        await super().subscribe_trades(symbol, on_trade)
        for index in range(self.trades):
            await on_trade(make_trade(LI, symbol, f"t{index}", price="100.005", side=Side.SELL))


def factory(adapter_class: type[FakeMarketAdapter] = TapeAdapter) -> Any:
    built: list[FakeMarketAdapter] = []

    def _build(settings: Settings) -> dict[Any, Any]:
        adapters: dict[Any, Any] = {(v, MAIN_ACCOUNT): STUB_CLASSES[v](settings) for v in VenueId}
        adapter = adapter_class(
            settings,
            markets=[perp_meta(LI, base, tick_size=Decimal("0.001")) for base in ("SOL", "BTC")],
        )
        adapters[(LI, MAIN_ACCOUNT)] = adapter
        built.append(adapter)
        return adapters

    _build.built = built  # type: ignore[attr-defined]
    return _build


def test_a_recording_writes_a_valid_tape(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "tapes" / "sol.jsonl"
    build = factory()
    code = cli.paper_record_command("lighter", "sol-perp", 0.2, str(out), adapter_factory=build)
    assert code == 0
    printed = capsys.readouterr().out
    assert printed.startswith("OK Lighter SOL-PERP: 1 books, 2 trades")
    header, events = load_replay(out)
    assert (header.venue, header.symbol, header.source) == (LI, "SOL-PERP", "recorded")
    assert header.meta.symbol == "SOL-PERP"
    assert [e.kind for e in events if e.kind != "ticker"] == ["book", "trade", "trade"]
    adapter = build.built[0]
    assert adapter.closed == 1
    assert adapter.called("subscribe_book") == [("SOL-PERP", 50)]  # depth 50
    assert [c.method for c in adapter.calls][:2] == ["connect", "get_markets"]


def test_no_trades_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    class Quiet(TapeAdapter):
        trades = 0

    code = cli.paper_record_command(
        "lighter", "SOL-PERP", 0.1, str(tmp_path / "t.jsonl"), adapter_factory=factory(Quiet)
    )
    assert code == 1
    assert "FAIL Lighter SOL-PERP: 1 books, 0 trades" in capsys.readouterr().out


def test_an_unknown_market_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    build = factory()
    code = cli.paper_record_command(
        "lighter", "ETH-PERP", 0.1, str(tmp_path / "t.jsonl"), adapter_factory=build
    )
    assert code == 1
    assert "FAIL Lighter ETH-PERP: UnknownSymbolError" in capsys.readouterr().out
    assert build.built[0].closed == 1
    assert not (tmp_path / "t.jsonl").exists()


@pytest.mark.parametrize(
    ("venue", "symbol", "seconds", "message"),
    [
        ("nowhere", "SOL-PERP", 1.0, "Unknown venue 'nowhere'"),
        ("okx", "SOL-PERP", 1.0, "OKX has no market data yet."),
        ("lighter", "SOL PERP", 1.0, "Unrecognised symbol"),
        ("lighter", "SOL-PERP", 0, "--seconds must be more than 0 and at most 3600."),
        ("lighter", "SOL-PERP", 3601, "--seconds must be more than 0 and at most 3600."),
    ],
)
def test_bad_arguments_exit_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    venue: str,
    symbol: str,
    seconds: float,
    message: str,
) -> None:
    code = cli.paper_record_command(venue, symbol, seconds, str(tmp_path / "t.jsonl"))
    assert code == 2
    assert message in capsys.readouterr().err


def test_the_command_is_wired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[Any, ...]] = []

    def fake(venue: str, symbol: str, seconds: float, out: str) -> int:
        seen.append((venue, symbol, seconds, out))
        return 0

    monkeypatch.setattr(cli, "paper_record_command", fake)
    target = str(tmp_path / "x.jsonl")
    assert (
        cli.main(["paper-record", "--venue", "lighter", "--symbol", "SOL-PERP", "--out", target])
        == 0
    )
    assert seen == [("lighter", "SOL-PERP", 120.0, target)]
