"""Record raw Binance public market data into engine/tests/fixtures/binance/.

Run by hand only (never by the tests), when the fixtures need refreshing:

    Windows:  engine\\.venv\\Scripts\\python -I engine\\scripts\\record_binance_fixtures.py
    Linux:    engine/.venv/bin/python -I engine/scripts/record_binance_fixtures.py

What it does (public, unauthenticated MAINNET endpoints only; no keys, no account data):

- REST, futures (``https://fapi.binance.com``): exchangeInfo (weight 1), fundingInfo (weight 0,
  its own 500-per-5-min budget), time (1), ticker/24hr (40), ticker/bookTicker (5),
  premiumIndex (10, and 1 each for SOLUSDC and LITUSDT), klines BTCUSDT 1m x100 (2) and one
  depth snapshot (20). About 81 weight, far inside the 1200-a-minute market-data budget.
- REST, spot (``https://api.binance.com``): exchangeInfo?showPermissionSets=false&
  symbolStatus=TRADING (20), ticker/24hr?type=MINI (80), ticker/bookTicker (4), klines
  SOLUSDC 1m x100 (2) and one depth snapshot (50). About 156 of the 3000-a-minute budget.
- WebSocket, on the routed combined-stream paths the adapter uses (docs/venues/binance.md):
    ws_futures_depth_SOLUSDC.jsonl  futures /public: solusdc@depth@100ms around a REST
                                    snapshot (futures_depth_SOLUSDC.json), so the diff stream
                                    crosses the snapshot's lastUpdateId
    ws_spot_depth_SOLUSDC.jsonl     spot: the same around spot_depth_SOLUSDC.json
    ws_futures_market.jsonl         futures /market: solusdt@aggTrade for ~8 s (then
                                    UNSUBSCRIBE), btcusdt@kline_1m until a closed bar (k.x)
                                    and a few frames of the next one
    ws_spot_market.jsonl            spot: the same with solusdt@aggTrade and solusdc@kline_1m
  Every received frame is written as one line, exactly as received, in arrival order (the
  SUBSCRIBE / UNSUBSCRIBE acknowledgements included).

Trimming (DECISIONS D-066: items are removed, values are never edited; at most 300 KB a file):
array items are cut out of the received TEXT (their exact spans), so every kept value keeps
its bytes; nothing is re-serialised. What each file keeps is printed at the end; copy it into
tests/fixtures/binance/README.md.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
from websockets.asyncio.client import connect

FUTURES_REST = "https://fapi.binance.com"
SPOT_REST = "https://api.binance.com"
FUTURES_PUBLIC_WS = "wss://fstream.binance.com/public/stream"
FUTURES_MARKET_WS = "wss://fstream.binance.com/market/stream"
SPOT_WS = "wss://stream.binance.com:9443/stream"
OUT_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "binance"
MAX_BYTES = 290_000  # under the 300 KB cap

WATCH_BASES = ("BTC", "ETH", "SOL", "HYPE", "LIT", "PRL")
# Ordinary markets kept besides the watchlist and the edge cases, so lists are not tiny.
EXTRA_FUTURES = ("BNBUSDT", "XRPUSDT", "DOGEUSDT", "1000PEPEUSDT", "ADAUSDT", "LPTUSDT")
EXTRA_SPOT = ("BTCUSDT", "BTCUSDC", "ETHUSDT", "ETHUSDC", "SOLUSDT", "SOLUSDC", "BNBUSDT")

summary: list[str] = []


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- text trimming


def _skip_ws(text: str, i: int) -> int:
    while text[i] in " \t\r\n":
        i += 1
    return i


def _array_items(text: str, start: int) -> tuple[list[tuple[Any, str]], int]:
    """Every item of the JSON array whose ``[`` is at ``start``: (parsed, exact text)."""
    decoder = json.JSONDecoder()
    if text[start] != "[":
        raise ValueError(f"no array at {start}")
    items: list[tuple[Any, str]] = []
    i = _skip_ws(text, start + 1)
    if text[i] == "]":
        return items, i + 1
    while True:
        obj, end = decoder.raw_decode(text, i)
        items.append((obj, text[i:end]))
        i = _skip_ws(text, end)
        if text[i] == ",":
            i = _skip_ws(text, i + 1)
            continue
        if text[i] == "]":
            return items, i + 1
        raise ValueError(f"unexpected {text[i]!r} at {i}")


def trim_array(text: str, key: str | None, keep: Callable[[Any], bool]) -> tuple[str, int, int]:
    """Cut the items ``keep`` refuses out of one array (top level, or ``"key":[``)."""
    if key is None:
        start = _skip_ws(text, 0)
    else:
        needle = f'"{key}":['
        if text.count(needle) != 1:
            raise ValueError(f"{needle} must occur exactly once")
        start = text.index(needle) + len(needle) - 1
    items, end = _array_items(text, start)
    kept = [raw for obj, raw in items if keep(obj)]
    return text[:start] + "[" + ",".join(kept) + "]" + text[end:], len(kept), len(items)


def save(name: str, text: str, note: str) -> None:
    data = text.encode("utf-8")
    if len(data) > MAX_BYTES:
        raise SystemExit(f"{name} is {len(data)} bytes, over the {MAX_BYTES} cap: trim more")
    (OUT_DIR / name).write_bytes(data)
    summary.append(f"{name} ({len(data)} bytes): {note}")


# --------------------------------------------------------------------------- REST


class Rest:
    def __init__(self) -> None:
        self.client = httpx2.AsyncClient(timeout=20.0, headers={"User-Agent": "terminal-recorder"})

    async def get(self, base: str, path: str, params: dict[str, Any] | None = None) -> str:
        response = await self.client.get(base + path, params=params)
        response.raise_for_status()
        print(
            f"GET {path} {params or ''} -> {response.status_code}, used weight "
            f"{response.headers.get('x-mbx-used-weight-1m')}"
        )
        return response.content.decode("utf-8", errors="strict")


def _futures_keep(sym: dict[str, Any], picks: set[str]) -> bool:
    return sym["symbol"] in picks


def _pick_futures(symbols: list[dict[str, Any]]) -> set[str]:
    picks = {f"{b}USDT" for b in WATCH_BASES} | {f"{b}USDC" for b in WATCH_BASES}
    picks |= set(EXTRA_FUTURES)

    def first(pred: Callable[[dict[str, Any]], bool], n: int) -> None:
        found = [s["symbol"] for s in symbols if pred(s)]
        picks.update(found[:n])

    first(
        lambda s: (
            s["contractType"] == "PERPETUAL"
            and s["quoteAsset"] == "USDC"
            and s["baseAsset"] not in WATCH_BASES
            and s["status"] == "TRADING"
        ),
        3,
    )
    first(lambda s: s["quoteAsset"] not in ("USDT", "USDC"), 4)  # ETHBTC, BTCUSD1, BTCU, ...
    first(lambda s: s["contractType"] == "TRADIFI_PERPETUAL", 2)
    first(lambda s: s["status"] == "SETTLING", 2)
    first(lambda s: s["status"] not in ("TRADING", "SETTLING"), 1)
    first(lambda s: not s["symbol"].isascii(), 2)
    first(lambda s: s["contractType"] in ("CURRENT_QUARTER", "NEXT_QUARTER"), 2)
    first(lambda s: s["marginAsset"] != s["quoteAsset"], 2)
    return picks


async def record_rest(rest: Rest) -> tuple[set[str], set[str]]:
    # --- futures metadata ---
    stamp = _utc_now()
    text = await rest.get(FUTURES_REST, "/fapi/v1/exchangeInfo")
    symbols = json.loads(text)["symbols"]
    picks = _pick_futures(symbols)
    trimmed, kept, total = trim_array(text, "symbols", lambda s: _futures_keep(s, picks))
    save(
        "futures_exchangeInfo.json",
        trimmed,
        f"GET /fapi/v1/exchangeInfo at {stamp}; symbols trimmed to {kept} of {total}",
    )
    kept_futures = {s["symbol"] for s in symbols if s["symbol"] in picks}

    stamp = _utc_now()
    text = await rest.get(FUTURES_REST, "/fapi/v1/fundingInfo")
    rows = json.loads(text)
    known = {s["symbol"] for s in symbols}
    orphans = [r["symbol"] for r in rows if r["symbol"] not in known][:2]
    keep = kept_futures | set(orphans)
    trimmed, kept, total = trim_array(text, None, lambda r: r["symbol"] in keep)
    save(
        "futures_fundingInfo.json",
        trimmed,
        f"GET /fapi/v1/fundingInfo at {stamp}; kept the {kept} rows (of {total}) for the kept "
        f"exchangeInfo symbols plus {len(orphans)} symbols not in exchangeInfo",
    )

    stamp = _utc_now()
    save(
        "futures_time.json",
        await rest.get(FUTURES_REST, "/fapi/v1/time"),
        f"GET /fapi/v1/time at {stamp}; untrimmed",
    )

    for path, name in (
        ("/fapi/v1/ticker/24hr", "futures_ticker_24hr.json"),
        ("/fapi/v1/ticker/bookTicker", "futures_bookTicker.json"),
        ("/fapi/v1/premiumIndex", "futures_premiumIndex.json"),
    ):
        stamp = _utc_now()
        text = await rest.get(FUTURES_REST, path)
        trimmed, kept, total = trim_array(text, None, lambda r: r["symbol"] in keep)
        save(name, trimmed, f"GET {path} at {stamp}; kept {kept} of {total} rows")

    for symbol in ("SOLUSDC", "LITUSDT"):
        stamp = _utc_now()
        save(
            f"futures_premiumIndex_{symbol}.json",
            await rest.get(FUTURES_REST, "/fapi/v1/premiumIndex", {"symbol": symbol}),
            f"GET /fapi/v1/premiumIndex?symbol={symbol} at {stamp}; untrimmed",
        )

    stamp = _utc_now()
    params = {"symbol": "BTCUSDT", "interval": "1m", "limit": 100}
    save(
        "futures_klines_BTCUSDT_1m.json",
        await rest.get(FUTURES_REST, "/fapi/v1/klines", params),
        f"GET /fapi/v1/klines?symbol=BTCUSDT&interval=1m&limit=100 at {stamp}; untrimmed",
    )

    # --- spot metadata ---
    stamp = _utc_now()
    text = await rest.get(
        SPOT_REST,
        "/api/v3/exchangeInfo",
        {"showPermissionSets": "false", "symbolStatus": "TRADING"},
    )
    spot_symbols = json.loads(text)["symbols"]
    spot_picks = {f"{b}{q}" for b in WATCH_BASES for q in ("USDT", "USDC")} | set(EXTRA_SPOT)

    def first(pred: Callable[[dict[str, Any]], bool], n: int) -> None:
        spot_picks.update([s["symbol"] for s in spot_symbols if pred(s)][:n])

    first(lambda s: s["quoteAsset"] == "BTC", 2)  # ETHBTC, ...
    first(lambda s: s["quoteAsset"] not in ("USDT", "USDC", "BTC"), 2)
    first(lambda s: not s["isSpotTradingAllowed"], 1)
    first(lambda s: not s["symbol"].isascii(), 2)
    first(lambda s: any(f["filterType"] == "MIN_NOTIONAL" for f in s["filters"]), 1)
    trimmed, kept, total = trim_array(text, "symbols", lambda s: s["symbol"] in spot_picks)
    save(
        "spot_exchangeInfo.json",
        trimmed,
        f"GET /api/v3/exchangeInfo?showPermissionSets=false&symbolStatus=TRADING at {stamp}; "
        f"symbols trimmed to {kept} of {total}",
    )
    kept_spot = {s["symbol"] for s in spot_symbols if s["symbol"] in spot_picks}
    spot_keep = kept_spot | {"BNBBTC"}

    for path, params, name in (
        ("/api/v3/ticker/24hr", {"type": "MINI"}, "spot_ticker_24hr_mini.json"),
        ("/api/v3/ticker/bookTicker", None, "spot_bookTicker.json"),
    ):
        stamp = _utc_now()
        text = await rest.get(SPOT_REST, path, params)
        trimmed, kept, total = trim_array(text, None, lambda r: r["symbol"] in spot_keep)
        query = "?type=MINI" if params else ""
        save(name, trimmed, f"GET {path}{query} at {stamp}; kept {kept} of {total} rows")

    stamp = _utc_now()
    params = {"symbol": "SOLUSDC", "interval": "1m", "limit": 100}
    save(
        "spot_klines_SOLUSDC_1m.json",
        await rest.get(SPOT_REST, "/api/v3/klines", params),
        f"GET /api/v3/klines?symbol=SOLUSDC&interval=1m&limit=100 at {stamp}; untrimmed",
    )
    return kept_futures, kept_spot


# --------------------------------------------------------------------------- WebSocket


async def _ws(url: str) -> Any:
    return await connect(
        url,
        ssl=httpx2.create_ssl_context(),
        ping_interval=20,
        compression="deflate",
        max_size=2**24,
    )


async def _collect(ws: Any, frames: list[str], seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while (left := deadline - time.monotonic()) > 0:
        try:
            raw = await asyncio.wait_for(ws.recv(), left)
        except TimeoutError:
            return
        text = raw if isinstance(raw, str) else raw.decode("utf-8", errors="strict")
        if "\n" in text:
            raise SystemExit("a frame contains a newline; .jsonl cannot hold it")
        frames.append(text)


async def record_depth(rest: Rest, ws_url: str, rest_base: str, path: str, product: str) -> None:
    frames: list[str] = []
    stamp = _utc_now()
    ws = await _ws(ws_url)
    try:
        await ws.send(
            json.dumps({"method": "SUBSCRIBE", "params": ["solusdc@depth@100ms"], "id": 1})
        )
        await _collect(ws, frames, 2.5)  # buffer first, as the official procedure says
        snap_stamp = _utc_now()
        snapshot = await rest.get(rest_base, path, {"symbol": "SOLUSDC", "limit": 1000})
        await _collect(ws, frames, 3.0)
    finally:
        await ws.close()
    save(
        f"{product}_depth_SOLUSDC.json",
        snapshot,
        f"GET {path}?symbol=SOLUSDC&limit=1000 at {snap_stamp}, while the stream below was "
        "recording; untrimmed",
    )
    save(
        f"ws_{product}_depth_SOLUSDC.jsonl",
        "\n".join(frames) + "\n",
        f"{ws_url}, SUBSCRIBE solusdc@depth@100ms at {stamp}; {len(frames)} frames, untrimmed",
    )


async def record_market(ws_url: str, trade_stream: str, kline_stream: str, name: str) -> None:
    frames: list[str] = []
    stamp = _utc_now()
    ws = await _ws(ws_url)
    try:
        await ws.send(
            json.dumps({"method": "SUBSCRIBE", "params": [trade_stream, kline_stream], "id": 1})
        )
        await _collect(ws, frames, 8.0)
        await ws.send(json.dumps({"method": "UNSUBSCRIBE", "params": [trade_stream], "id": 2}))
        deadline = time.monotonic() + 75.0
        closed_at: float | None = None
        while time.monotonic() < deadline:
            await _collect(ws, frames, 1.0)
            if closed_at is None and any('"x":true' in f for f in frames):
                closed_at = time.monotonic()
            if closed_at is not None and time.monotonic() - closed_at > 4.0:
                break
    finally:
        await ws.close()
    save(
        name,
        "\n".join(frames) + "\n",
        f"{ws_url}, SUBSCRIBE {trade_stream} + {kline_stream} at {stamp}, UNSUBSCRIBE "
        f"{trade_stream} after 8 s, then until a closed bar plus ~4 s; {len(frames)} frames",
    )


async def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    rest = Rest()
    try:
        await record_rest(rest)
        await record_depth(rest, FUTURES_PUBLIC_WS, FUTURES_REST, "/fapi/v1/depth", "futures")
        await record_depth(rest, SPOT_WS, SPOT_REST, "/api/v3/depth", "spot")
        await asyncio.gather(
            record_market(
                FUTURES_MARKET_WS, "solusdt@aggTrade", "btcusdt@kline_1m", "ws_futures_market.jsonl"
            ),
            record_market(SPOT_WS, "solusdt@aggTrade", "solusdc@kline_1m", "ws_spot_market.jsonl"),
        )
    finally:
        await rest.client.aclose()
    print("\nRecorded (copy into tests/fixtures/binance/README.md):")
    for line in summary:
        print(" -", line)


if __name__ == "__main__":
    asyncio.run(main())
