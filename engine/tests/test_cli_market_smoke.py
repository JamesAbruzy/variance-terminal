"""python -m app.cli market-smoke (Phase 2 contract §9.7), run against fake adapters."""

from __future__ import annotations

from typing import Any, ClassVar

import pytest
from market_fakes import FAKE_NOW, FakeMarketAdapter, make_book, make_candle, perp_meta

from app import cli
from app.core.config import Settings
from app.domain.enums import Timeframe, VenueId
from app.venues.base import MAIN_ACCOUNT, BookHandler
from app.venues.errors import VenueUnavailable
from app.venues.stubs import STUB_CLASSES

HL = VenueId.HYPERLIQUID


class BookingAdapter(FakeMarketAdapter):
    """A fake that sends one book for every subscription, except for ``silent`` symbols."""

    venue_id = HL
    silent: ClassVar[frozenset[str]] = frozenset()

    async def subscribe_book(self, symbol: str, depth: int, on_book: BookHandler) -> None:
        await super().subscribe_book(symbol, depth, on_book)
        if symbol not in self.silent:
            await on_book(make_book(HL, symbol, bids=[("100", "1")], asks=[("100.5", "2")]))


def factory(adapter_class: type[FakeMarketAdapter] = BookingAdapter, **attrs: Any) -> Any:
    built: list[FakeMarketAdapter] = []

    def _build(settings: Settings) -> dict[Any, Any]:
        adapters: dict[Any, Any] = {(v, MAIN_ACCOUNT): STUB_CLASSES[v](settings) for v in VenueId}
        adapter = adapter_class(
            settings, markets=[perp_meta(HL, b) for b in ("BTC", "SOL", "DOGE")]
        )
        adapter.candles[("BTC-PERP", Timeframe.M1)] = [
            make_candle(HL, "BTC-PERP", Timeframe.M1, FAKE_NOW, closed=True)
        ]
        for name, value in attrs.items():
            setattr(adapter, name, value)
        adapters[(HL, MAIN_ACCOUNT)] = adapter
        built.append(adapter)
        return adapters

    _build.built = built  # type: ignore[attr-defined]
    return _build


def test_a_healthy_venue_exits_0(capsys: pytest.CaptureFixture[str]) -> None:
    build = factory()
    assert cli.market_smoke_command("hyperliquid", 1.0, adapter_factory=build) == 0
    out = capsys.readouterr().out
    assert "Hyperliquid: 3 markets loaded" in out
    assert "watchlist markets listed: BTC-PERP, SOL-PERP" in out
    assert "candles BTC-PERP 1m: 1 (1 closed)" in out
    assert "BTC-PERP" in out and "book ok" in out and "100.5" in out
    assert "link ws: connected=True latency_ms=12" in out
    assert "OK Hyperliquid: connected, 3 markets, 2 books" in out
    adapter = build.built[0]
    assert adapter.closed == 1  # closed in every case
    assert [args[1] for args in adapter.called("subscribe_book")] == [50, 50]


def test_a_missing_book_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    class Quiet(BookingAdapter):
        silent = frozenset({"SOL-PERP"})

    build = factory(Quiet)
    assert cli.market_smoke_command("hyperliquid", 0.05, adapter_factory=build) == 1
    out = capsys.readouterr().out
    assert "SOL-PERP         NO BOOK" in out
    assert "FAIL Hyperliquid: no book within 0.05 s for SOL-PERP" in out
    assert build.built[0].closed == 1


def test_a_connect_failure_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    build = factory(connect_errors=[VenueUnavailable("blocked in this region (HTTP 451)")])
    assert cli.market_smoke_command("hyperliquid", 1.0, adapter_factory=build) == 1
    assert (
        "FAIL Hyperliquid: VenueUnavailable: blocked in this region (HTTP 451)"
        in capsys.readouterr().out
    )
    assert build.built[0].closed == 1


def test_not_connected_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    class Disconnected(BookingAdapter):
        async def connect(self) -> None:
            await super().connect()
            self.link.connected = False

    assert cli.market_smoke_command("hyperliquid", 1.0, adapter_factory=factory(Disconnected)) == 1
    assert "FAIL Hyperliquid: not connected" in capsys.readouterr().out


def test_placeholders_and_later_venues_exit_1(capsys: pytest.CaptureFixture[str]) -> None:
    def stubs(settings: Settings) -> dict[Any, Any]:
        return {(v, MAIN_ACCOUNT): STUB_CLASSES[v](settings) for v in VenueId}

    assert cli.market_smoke_command("lighter", 1.0, adapter_factory=stubs) == 1
    assert "FAIL Lighter: adapter not built yet." in capsys.readouterr().out
    assert cli.market_smoke_command("okx", 1.0, adapter_factory=stubs) == 1
    assert "FAIL OKX: no market data yet (it arrives in Phase 6)." in capsys.readouterr().out


def test_bad_arguments_exit_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.market_smoke_command("kraken", 1.0) == 2
    assert "Unknown venue 'kraken'" in capsys.readouterr().err
    assert cli.market_smoke_command("binance", 0) == 2
    assert cli.main(["market-smoke", "--venue", "okx", "--seconds", "1"]) == 1


def test_the_smoke_command_reads_no_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BINANCE_API_KEY", "SENTINEL-KEY")
    settings = cli._public_settings()
    assert settings.binance_api_key is None
    assert settings.market_data_enabled is True
