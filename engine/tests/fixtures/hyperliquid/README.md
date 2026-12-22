# Hyperliquid fixtures

Raw public MAINNET responses and WebSocket frames, saved as the exact UTF-8 text received
(DECISIONS D-066). Trimming only removes array items or whole frames; values are never edited.
Every file is under 300 KB. Re-record them with `engine/scripts/record_hyperliquid_fixtures.py`
(by hand only; the tests never touch the network).

REST: `POST https://api.hyperliquid.xyz/info`. WebSocket: `wss://api.hyperliquid.xyz/ws`.
All times are UTC, on 2026-10-10.

## Recorded

| File | Request | Recorded | Trimmed |
|---|---|---|---|
| `metaAndAssetCtxs.json` | `{"type":"metaAndAssetCtxs"}` | 14:10:15Z | nothing (234 perps, 56 of them `isDelisted`, `kPEPE`, no PRL) |
| `spotMetaAndAssetCtxs.json` | `{"type":"spotMetaAndAssetCtxs"}` | 14:10:15Z | 688 of 1043 asset contexts whose `coin` is no pair name were removed (the first 25 such contexts are kept, so the join on `coin` is still tested); 186 of 503 tokens that no pair uses were removed. Kept: all 330 pairs, incl. `@107` (HYPE/USDC, not canonical), `PURR/USDC` (the only canonical pair), and pairs quoted in USDH, USDT0 and USDE. The trimmed text is the compact re-serialisation, written only after checking that re-serialising the untrimmed response reproduced it byte for byte. |
| `candleSnapshot_BTC_1m.json` | `{"type":"candleSnapshot","req":{"coin":"BTC","interval":"1m","startTime":1791635415953,"endTime":1791641415953}}` | 14:10:15Z | nothing (101 bars, the newest still forming) |
| `candleSnapshot_HYPE_USDC_1w.json` | `{"type":"candleSnapshot","req":{"coin":"@107","interval":"1w","startTime":1784389784316,"endTime":1791647384316}}` | 15:49:44Z | nothing (13 weekly bars of HYPE/USDC spot, the newest still forming; the volumes carry Hyperliquid's floating-point noise, such as `"9180293.4299999997"`, which the adapter rounds to the lot) |
| `ws_book.jsonl` | subscribe `{"type":"l2Book","coin":"BTC"}`, `{"type":"l2Book","coin":"@107"}`, `{"type":"bbo","coin":"BTC"}`; `{"method":"ping"}` every 10 s | 14:10:16Z, 80 s | nothing (447 frames: 3 acks, 15 BTC and 15 @107 snapshots, 406 bbo, 8 pongs) |
| `ws_trades.jsonl` | subscribe `{"type":"trades","coin":"BTC"}`; ping every 10 s | 14:10:16Z, 80 s | nothing (the first data frame replays 30 recent trades) |
| `ws_candle.jsonl` | subscribe `{"type":"candle","coin":"BTC","interval":"1m"}`; ping every 10 s | 14:10:16Z, 80 s | nothing (51 updates across one 1m rollover, at frame 26) |
| `ws_errors.jsonl` | sent, 1.5 s apart: subscribe trades SOL twice, unsubscribe it twice, then `{"method":"bogus"}` | 14:20:44Z | nothing (acks, `Already subscribed` / `Already unsubscribed` / `Error parsing JSON` errors, and the SOL trades that arrived meanwhile) |

No `Websocket connection established.` greeting arrived on any of these connections, so it
exists only as a synthetic case below.

A subscription to an unknown coin (`{"type":"l2Book","coin":"NOTACOIN"}`) was also tried: the
venue closed the socket at once without a close frame or an error message, so there is nothing
to record. The adapter therefore never re-subscribes a coin that left the market list.

## Synthetic (`synthetic/`, hand-made)

| File | What it is |
|---|---|
| `ws_greeting.txt` | The non-JSON greeting the docs and the official SDK say the server may send first. |
| `ws_crossed_book.jsonl` | Three BTC `l2Book` frames: crossed (bid 82735 > ask 82731), locked (82731 = 82731), then a valid one. |
| `ws_bad_frames.jsonl` | Frames that must be counted as parse errors and skipped: an `l2Book` without `levels`, a `NaN` price, a JSON-number price (`82730.5`, which `jsonparse` keeps exact, followed by a negative size), a trade with side `X`, a trade without `time`, a candle with high < low, and a frame that is not an object. |
