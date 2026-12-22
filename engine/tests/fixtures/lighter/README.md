# Lighter fixtures

Recorded from Lighter's **public mainnet** API (no keys) on **2026-10-10 between 14:14:15 and
14:15:35 UTC** with `engine/scripts/record_lighter_fixtures.py` (5 REST requests, one
WebSocket for 75 s). Every file is the exact UTF-8 text received. Trimming only dropped whole
items (frames from the END of a `.jsonl` file, entries of an array); no value was edited.
WebSocket files hold one raw frame per line, in arrival order.

REST base: `https://mainnet.zklighter.elliot.ai`. WebSocket: `wss://mainnet.zklighter.elliot.ai/stream`.

## Recorded

| File | Request | Trimmed |
|---|---|---|
| `status.json` | `GET /` | no |
| `orderBookDetails.json` | `GET /api/v1/orderBookDetails?filter=all` | `order_book_details` kept 17 of 239 perps: the watchlist BTC ETH SOL HYPE LIT PRL (PRL is market 4097), 1000PEPE, VARIATIONAL and GME (force reduce-only), MKR and YZY (inactive; MKR has `min_initial_margin_fraction` 0), DOGE XRP AVAX LINK SUI ADA. All 11 spot markets kept (AZTEC/USDC is inactive, rhQQQ/rhSPY are lower-case names). Re-serialised with a writer that keeps every number's text; the script first checks it reproduces the untrimmed response byte for byte. |
| `candles_btc_1m.json` | `GET /api/v1/candles?market_id=1&resolution=1m&start_timestamp=<now-500 min>&end_timestamp=<now>&count_back=500` | no (500 bars, the newest still forming; volumes show float noise such as `0.6491799999999989`) |
| `candles_sol_1d.json` | `GET /api/v1/candles?market_id=2&resolution=1d&start_timestamp=<now-120 d>&end_timestamp=<now>&count_back=120` | no (120 daily bars ending 2026-10-10, 00:00 UTC opens) |
| `ws_session_start.jsonl` | the `{"type":"connected","session_id":...}` greeting, then 2 answers to `{"type":"ping"}` | later pongs dropped |
| `ws_errors.jsonl` | answers to `subscribe market_stats/2049` (a spot id on the perp channel: `30004`) and `subscribe order_book/9999` (no such market: `30005`) | no. Note: the error frames name no channel. |
| `ws_market_stats.jsonl` | `subscribe market_stats/all`: the `subscribed/market_stats` frame (235 markets, keyed by market id) and 3 `update/market_stats` frames (only the markets that changed) | frames after the 4th dropped |
| `ws_spot_market_stats.jsonl` | `subscribe spot_market_stats/all`: `subscribed/...` (11 markets) and 39 updates | frames after the 40th dropped |
| `ws_order_book_btc.jsonl` | `subscribe order_book/1` (BTC perp): the full-depth snapshot (1535 bids, 1404 asks) and 416 diffs; every diff's `begin_nonce` equals the previous `nonce` | frames dropped from the end to stay under 300 KB (the closing `unsubscribed` frame too) |
| `ws_order_book_prl.jsonl` | `subscribe order_book/4097` (PRL perp): snapshot and 29 diffs | frames after the 30th dropped |
| `ws_trade_btc.jsonl` | `subscribe trade/1`: `subscribed/trade` (the last 50 trades, newest first, plus 38 `liquidation_trades`) and 118 updates | frames dropped from the end to stay under 300 KB |
| `ws_candle_btc_1m.jsonl` | `subscribe candle/1/1m`: the live bar, then updates across the 14:15 boundary. Frame 57 (line 57, index 56) carries BOTH bars: the 14:14 bar's final state and the new 14:15 bar | no |
| `ws_candle_sol_1d.jsonl` | `subscribe candle/2/1d`: today's live 1d bar and 48 updates | no |

## Hand-made (`synthetic/`)

| File | What it pins |
|---|---|
| `orderBookDetails_edge.json` | Entries copied from the recorded ADA / LIT/USDC rows with one change each: fees in percent (`"0.0028"`, `"0.0280"`), `min_initial_margin_fraction` 0 and 3333, `hidden`, `is_frozen`, supported decimals that disagree, names that are not plain asset codes (`BAD-NAME`, non-ASCII `ÉTH`, `NOSLASH`), a perp in the spot list, a non-USDC/USDT spot quote (`WBTC/ETH`), a USDT spot pair, and one name on two market ids (`DUPE`). |
| `market_stats_edge.jsonl` | A `subscribed/market_stats` frame for the synthetic markets: a locked bid/ask (`0.27012`/`0.27012`), funding `"0.0012"` and `"-0.0039"`, a float-noise quote volume `88.12800000000004`, empty `""` prices and a `"0.000"` last price. |
| `order_book_gap.jsonl` | Snapshot (nonce 100), a diff with `begin_nonce` 100 that deletes a level with `"0.00000"`, then a diff with `begin_nonce` 107 (a gap). |
| `order_book_crossed.jsonl` | A snapshot whose best bid equals its best ask, then a late diff. |
| `candle_sol_1d_week_rollover.jsonl` | One `update/candle` with Sunday 2026-10-11's final 1d bar and Monday 2026-10-12's first one (closes the ISO week). |
| `ws_control.jsonl` | A server `{"type":"ping"}` and a `{"type":"shutdown","close_in_ms":1000}` (both seen only in the official SDK's source). |

## Re-recording

Run the script (it respects the 30-a-minute market-data budget), update the recording time
above, then run `pytest -q tests/test_lighter_parse.py tests/test_lighter_adapter.py`: the
exact-value assertions name recorded values (for example PRL's funding `"0.0012"` and the
BTC snapshot nonce) and must be updated to the new recording.
