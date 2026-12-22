"""Record Lighter public market data into tests/fixtures/lighter/ (run by hand, never by tests).

    cd engine
    .venv/Scripts/python scripts/record_lighter_fixtures.py            # ~80 s, 5 REST requests

Read-only and keyless: only the public mainnet endpoints of the Phase 2 contract §8.2 are
called. It makes 5 REST requests (Lighter's Standard budget is 60 a minute per IP; market data
may use 30, D-064) and opens ONE WebSocket for about 75 seconds, so a 1-minute candle rolls
over while it records.

Fixture rules (contract §14.3): every frame and response is saved as the exact UTF-8 text
received. Trimming only drops whole items (frames from the end of a .jsonl file, entries from
an array); values are never edited. The trimmed orderBookDetails is re-serialised with a
writer that keeps every number's original text, and the script first proves that writer gives
back the untrimmed response byte for byte. After recording, update tests/fixtures/lighter/
README.md (recording time) and re-run the Lighter tests: the exact-value assertions there name
the recorded values.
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
import websockets

REST_URL = "https://mainnet.zklighter.elliot.ai"
WS_URL = "wss://mainnet.zklighter.elliot.ai/stream"
OUT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "lighter"
MAX_BYTES = 300_000  # contract §14.3: at most 300 KB per fixture file
RECORD_SECONDS = 75.0

# Mainnet ids observed 2026-10-10 (only used to pick what to record; the adapter never
# hard-codes them): BTC perp 1, SOL perp 2, PRL perp 4097.
BTC, SOL, PRL = 1, 2, 4097

# Perps kept in the trimmed orderBookDetails: the watchlist, the edge cases, a few others.
WATCHLIST = ("BTC", "ETH", "SOL", "HYPE", "LIT", "PRL")  # D-055
EDGE_CASES = (
    "1000PEPE",  # a numeric prefix (contract size per 1000 tokens)
    "VARIATIONAL",  # force_reduce_only: excluded
    "GME",  # a stock market, force_reduce_only: excluded
    "MKR",  # inactive: excluded
    "YZY",  # inactive: excluded
)
ORDINARY = ("DOGE", "XRP", "AVAX", "LINK", "SUI", "ADA")
KEEP_PERPS = frozenset({*WATCHLIST, *EDGE_CASES, *ORDINARY})


class Raw(str):
    """A JSON number's original text (so a re-serialised file keeps it exactly)."""


def raw_loads(text: str) -> Any:
    return json.loads(text, parse_float=Raw, parse_int=Raw)


def raw_dumps(value: Any) -> str:
    """Compact JSON (the venue's own format) with every number written as received."""
    if isinstance(value, Raw):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    if isinstance(value, dict):
        return "{" + ",".join(f"{raw_dumps(k)}:{raw_dumps(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(raw_dumps(v) for v in value) + "]"
    raise TypeError(f"unexpected {type(value).__name__}")


def trimmed(text: str, keep: Callable[[Any], Any]) -> str:
    """``keep(parsed)`` drops items; refuses if the writer cannot reproduce ``text`` exactly."""
    if raw_dumps(raw_loads(text)) != text:
        raise SystemExit("the raw-preserving writer does not reproduce the response: not trimming")
    return raw_dumps(keep(raw_loads(text)))


def write(name: str, text: str) -> None:
    data = text.encode("utf-8")
    if len(data) > MAX_BYTES:
        raise SystemExit(f"{name} is {len(data)} bytes, above the {MAX_BYTES} limit")
    (OUT / name).write_bytes(data)
    print(f"wrote {name} ({len(data)} bytes)")


def write_frames(name: str, frames: list[str], *, keep_first: int | None = None) -> None:
    """One raw frame per line, arrival order; drops frames from the END to stay <= 300 KB."""
    chosen = frames if keep_first is None else frames[:keep_first]
    while chosen and len(("\n".join(chosen) + "\n").encode("utf-8")) > MAX_BYTES:
        chosen = chosen[:-1]
    write(name, "\n".join(chosen) + "\n")


async def record_rest(client: httpx2.AsyncClient) -> None:
    status = await client.get("/")
    write("status.json", status.text)

    details = await client.get("/api/v1/orderBookDetails", params={"filter": "all"})

    def keep(doc: dict[str, Any]) -> dict[str, Any]:
        doc["order_book_details"] = [
            m for m in doc["order_book_details"] if m["symbol"] in KEEP_PERPS
        ]
        return doc  # all spot markets are kept (11 on 2026-10-10)

    write("orderBookDetails.json", trimmed(details.text, keep))

    now_ms = int(time.time() * 1000)
    for name, market, resolution, count, span_ms in (
        ("candles_btc_1m.json", BTC, "1m", 500, 500 * 60_000),
        ("candles_sol_1d.json", SOL, "1d", 120, 120 * 86_400_000),
    ):
        response = await client.get(
            "/api/v1/candles",
            params={
                "market_id": market,
                "resolution": resolution,
                "start_timestamp": now_ms - span_ms,
                "end_timestamp": now_ms,
                "count_back": count,
            },
        )
        write(name, response.text)


async def record_ws() -> dict[str, list[str]]:
    channels = [
        "market_stats/all",
        "spot_market_stats/all",
        f"order_book/{BTC}",
        f"order_book/{PRL}",
        f"trade/{BTC}",
        f"candle/{BTC}/1m",
        f"candle/{SOL}/1d",
        "market_stats/2049",  # a spot id on the perp stats channel: answered with an error
        "order_book/9999",  # no such market: answered with an error
    ]
    frames: dict[str, list[str]] = {}
    tls = httpx2.create_ssl_context()  # the engine's trust store (truststore)
    async with websockets.connect(
        WS_URL, ssl=tls, max_size=2**24, ping_interval=None, compression="deflate"
    ) as ws:

        async def reader() -> None:
            while True:
                raw = await ws.recv()
                text = raw if isinstance(raw, str) else raw.decode("utf-8")
                message = json.loads(text)
                key = message.get("channel") or message.get("type") or "error"
                frames.setdefault(str(key).split(":")[0], []).append(text)

        task = asyncio.create_task(reader())
        try:
            for channel in channels:
                await ws.send(json.dumps({"type": "subscribe", "channel": channel}))
            started = time.monotonic()
            while time.monotonic() - started < RECORD_SECONDS:
                await ws.send('{"type":"ping"}')  # keepalive (the link pings every 2.5 s)
                await asyncio.sleep(2.5)
            await ws.send(json.dumps({"type": "unsubscribe", "channel": f"order_book/{BTC}"}))
            await asyncio.sleep(1.0)
        finally:
            task.cancel()
    return frames


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    print(f"recording at {datetime.now(UTC).isoformat(timespec='seconds')}")
    async with httpx2.AsyncClient(base_url=REST_URL, timeout=20) as client:
        await record_rest(client)
    frames = await record_ws()
    for key, items in frames.items():
        print(f"  {key}: {len(items)} frames")
    write_frames("ws_session_start.jsonl", frames.get("connected", []) + frames.get("pong", [])[:2])
    write_frames("ws_errors.jsonl", frames.get("error", []) + frames.get("unsubscribed", []))
    write_frames("ws_market_stats.jsonl", frames.get("market_stats", []), keep_first=4)
    write_frames("ws_spot_market_stats.jsonl", frames.get("spot_market_stats", []), keep_first=40)
    write_frames("ws_trade_btc.jsonl", frames.get("trade", []))
    # The candle channel name holds the market and resolution: split it per stream.
    for market, resolution, name in ((BTC, "1m", "btc_1m"), (SOL, "1d", "sol_1d")):
        wanted = f'"channel":"candle:{market}:{resolution}"'
        write_frames(
            f"ws_candle_{name}.jsonl", [f for f in frames.get("candle", []) if wanted in f]
        )
    prl = [f for f in frames.get("order_book", []) if f'"channel":"order_book:{PRL}"' in f]
    btc = [f for f in frames.get("order_book", []) if f'"channel":"order_book:{BTC}"' in f]
    write_frames("ws_order_book_btc.jsonl", btc)
    write_frames("ws_order_book_prl.jsonl", prl, keep_first=30)


if __name__ == "__main__":
    asyncio.run(main())
