"""Record raw Hyperliquid public market data into engine/tests/fixtures/hyperliquid/.

Run by hand only (never by the tests), when the fixtures need refreshing:

    Windows:  engine\\.venv\\Scripts\\python -I engine\\scripts\\record_hyperliquid_fixtures.py
    Linux:    engine/.venv/bin/python -I engine/scripts/record_hyperliquid_fixtures.py

What it does (public, unauthenticated MAINNET endpoints only; no keys, no account data):

- REST ``POST https://api.hyperliquid.xyz/info``: ``metaAndAssetCtxs``, ``spotMetaAndAssetCtxs``
  and two ``candleSnapshot`` requests (BTC 1m, about 100 bars; HYPE/USDC spot ``@107`` 1w, about
  12 bars, whose volumes carry the venue's float noise). About 90 weight in total, far below
  the 600-a-minute market-data budget (DECISIONS D-064).
- WebSocket ``wss://api.hyperliquid.xyz/ws``: three connections for ``--seconds`` (default 75,
  so a 1m candle rolls over at least once), one per file:
    ws_book.jsonl    l2Book BTC, l2Book @107 (HYPE/USDC spot) and bbo BTC
    ws_trades.jsonl  trades BTC
    ws_candle.jsonl  candle BTC 1m
  and a fourth, short one that provokes the venue's error frames on purpose:
    ws_errors.jsonl  trades SOL subscribed twice, unsubscribed twice, then an unknown method
  Every received frame is written as one line, exactly as received, in arrival order (pongs and
  any greeting included). A ping goes out every 10 s so a pong is recorded too.

Trimming (DECISIONS D-066: items are removed, values are never edited; at most 300 KB a file):
- ``spotMetaAndAssetCtxs`` holds about three times more asset contexts than spot pairs. Contexts
  whose ``coin`` is no pair name are removed except the first ``KEEP_EXTRA_CTXS`` (so the tests
  still prove the adapter joins on ``coin``, not on position), and tokens no pair uses are
  removed. The response is re-serialised compactly only after checking that doing so
  reproduces the received text byte for byte.
- A ``.jsonl`` file over the size cap loses its LAST lines.

Then update tests/fixtures/hyperliquid/README.md with the printed summary.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
from websockets.asyncio.client import connect

REST_URL = "https://api.hyperliquid.xyz"
WS_URL = "wss://api.hyperliquid.xyz/ws"
OUT_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "hyperliquid"
MAX_BYTES = 290_000  # under the 300 KB cap, with room for a final newline
KEEP_EXTRA_CTXS = 25
PING = '{"method":"ping"}'

WS_FILES: dict[str, list[dict[str, Any]]] = {
    "ws_book.jsonl": [
        {"type": "l2Book", "coin": "BTC"},
        {"type": "l2Book", "coin": "@107"},
        {"type": "bbo", "coin": "BTC"},
    ],
    "ws_trades.jsonl": [{"type": "trades", "coin": "BTC"}],
    "ws_candle.jsonl": [{"type": "candle", "coin": "BTC", "interval": "1m"}],
}


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _compact(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _trim_spot(raw: str) -> tuple[str, str]:
    """Remove unused contexts and tokens; returns (text, what was trimmed)."""
    parsed = json.loads(raw)
    if _compact(parsed) != raw:
        # Re-serialising would change bytes we did not mean to touch: keep the raw text.
        return raw, "nothing (re-serialising would not reproduce the received text)"
    meta, ctxs = parsed
    pair_names = {pair["name"] for pair in meta["universe"]}
    used_tokens = {index for pair in meta["universe"] for index in pair["tokens"]}
    kept_ctxs: list[Any] = []
    extras = 0
    for ctx in ctxs:
        if ctx.get("coin") in pair_names:
            kept_ctxs.append(ctx)
        elif extras < KEEP_EXTRA_CTXS:
            kept_ctxs.append(ctx)
            extras += 1
    tokens = [token for token in meta["tokens"] if token["index"] in used_tokens]
    trimmed = [{**meta, "tokens": tokens}, kept_ctxs]
    note = (
        f"{len(ctxs) - len(kept_ctxs)} of {len(ctxs)} asset contexts whose coin is no pair name "
        f"(the first {KEEP_EXTRA_CTXS} such contexts kept); {len(meta['tokens']) - len(tokens)} of "
        f"{len(meta['tokens'])} tokens that no pair uses"
    )
    # Key order is preserved by json, so this equals the received text minus the removed items.
    return _compact(trimmed), note


async def _record_rest(client: httpx2.AsyncClient) -> list[str]:
    summary: list[str] = []
    for name, body in (
        ("metaAndAssetCtxs.json", {"type": "metaAndAssetCtxs"}),
        ("spotMetaAndAssetCtxs.json", {"type": "spotMetaAndAssetCtxs"}),
    ):
        at = _utc_now()
        response = await client.post("/info", json=body)
        response.raise_for_status()
        text = response.content.decode("utf-8", errors="strict")
        note = "nothing"
        if name.startswith("spot"):
            text, note = _trim_spot(text)
        (OUT_DIR / name).write_bytes(text.encode("utf-8"))
        summary.append(f"{name}: POST /info {_compact(body)} at {at}; trimmed: {note}")
    now_ms = int(time.time() * 1000)
    req = {"coin": "BTC", "interval": "1m", "startTime": now_ms - 100 * 60_000, "endTime": now_ms}
    at = _utc_now()
    response = await client.post("/info", json={"type": "candleSnapshot", "req": req})
    response.raise_for_status()
    (OUT_DIR / "candleSnapshot_BTC_1m.json").write_bytes(response.content)
    summary.append(
        f"candleSnapshot_BTC_1m.json: POST /info "
        f"{_compact({'type': 'candleSnapshot', 'req': req})} at {at}; trimmed: nothing"
    )
    # Weekly HYPE/USDC spot bars: their volumes show the venue's floating-point noise.
    week_ms = 7 * 24 * 3600 * 1000
    req = {"coin": "@107", "interval": "1w", "startTime": now_ms - 12 * week_ms, "endTime": now_ms}
    at = _utc_now()
    response = await client.post("/info", json={"type": "candleSnapshot", "req": req})
    response.raise_for_status()
    (OUT_DIR / "candleSnapshot_HYPE_USDC_1w.json").write_bytes(response.content)
    summary.append(
        f"candleSnapshot_HYPE_USDC_1w.json: POST /info "
        f"{_compact({'type': 'candleSnapshot', 'req': req})} at {at}; trimmed: nothing"
    )
    return summary


async def _record_ws(name: str, subscriptions: list[dict[str, Any]], seconds: float) -> str:
    frames: list[str] = []
    started = _utc_now()
    async with connect(WS_URL, ping_interval=None, max_size=2**24) as ws:

        async def reader() -> None:
            while True:
                frame = await ws.recv()
                text = frame if isinstance(frame, str) else frame.decode("utf-8", errors="strict")
                if "\n" in text:
                    raise RuntimeError("a frame contains a newline; .jsonl cannot hold it")
                frames.append(text)

        task = asyncio.create_task(reader())
        for subscription in subscriptions:
            await ws.send(_compact({"method": "subscribe", "subscription": subscription}))
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            await ws.send(PING)
            await asyncio.sleep(min(10.0, max(0.0, deadline - time.monotonic())))
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    kept: list[str] = []
    size = 0
    for frame in frames:
        size += len(frame.encode("utf-8")) + 1
        if size > MAX_BYTES:
            break
        kept.append(frame)
    (OUT_DIR / name).write_bytes(("\n".join(kept) + "\n").encode("utf-8"))
    subs = ", ".join(_compact(s) for s in subscriptions)
    return (
        f"{name}: wss {WS_URL} subscribe {subs}, from {started} for {seconds:g} s; "
        f"trimmed: {len(frames) - len(kept)} of {len(frames)} frames at the end (size cap)"
    )


# Sent one after another, GAP_S apart. (A subscription to an unknown coin is NOT included:
# Hyperliquid then drops the whole socket without a close frame or an error, observed
# 2026-10-10, so there is nothing to record.)
ERROR_SCRIPT = (
    '{"method":"subscribe","subscription":{"type":"trades","coin":"SOL"}}',
    '{"method":"subscribe","subscription":{"type":"trades","coin":"SOL"}}',
    '{"method":"unsubscribe","subscription":{"type":"trades","coin":"SOL"}}',
    '{"method":"unsubscribe","subscription":{"type":"trades","coin":"SOL"}}',
    '{"method":"bogus"}',
)
GAP_S = 1.5


async def _record_errors(name: str = "ws_errors.jsonl") -> str:
    frames: list[str] = []
    started = _utc_now()
    async with connect(WS_URL, ping_interval=None) as ws:

        async def reader() -> None:
            while True:
                frame = await ws.recv()
                frames.append(frame if isinstance(frame, str) else frame.decode("utf-8"))

        task = asyncio.create_task(reader())
        for message in ERROR_SCRIPT:
            await ws.send(message)
            await asyncio.sleep(GAP_S)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    (OUT_DIR / name).write_bytes(("\n".join(frames) + "\n").encode("utf-8"))
    sent = " then ".join(ERROR_SCRIPT)
    return f"{name}: wss {WS_URL} sent {sent} from {started}; trimmed: nothing"


async def _main(seconds: float, only_errors: bool) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    summary: list[str] = []
    if not only_errors:
        async with httpx2.AsyncClient(base_url=REST_URL, timeout=20) as client:
            summary += await _record_rest(client)
        summary += await asyncio.gather(
            *(_record_ws(name, subs, seconds) for name, subs in WS_FILES.items())
        )
    summary.append(await _record_errors())
    print("\n".join(summary))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seconds", type=float, default=75.0, help="WebSocket recording time")
    parser.add_argument("--only-errors", action="store_true", help="record ws_errors.jsonl only")
    args = parser.parse_args()
    asyncio.run(_main(args.seconds, args.only_errors))


if __name__ == "__main__":
    main()
