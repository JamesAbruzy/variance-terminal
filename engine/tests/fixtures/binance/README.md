# Binance fixtures

Raw public MAINNET responses and WebSocket frames, saved as the exact UTF-8 text received
(DECISIONS D-066). Trimming only removes array items, cut out of the received text by their
exact spans (nothing is re-serialised), so every kept value keeps its bytes. Every file is under
300 KB. Re-record them with `engine/scripts/record_binance_fixtures.py` (by hand only; the
tests never touch the network). No API key was used and no order was placed.

REST: futures `https://fapi.binance.com`, spot `https://api.binance.com`. WebSocket (routed
combined-stream paths, streams added with `SUBSCRIBE`): futures `wss://fstream.binance.com/public/stream`
(depth) and `wss://fstream.binance.com/market/stream` (aggTrade, kline), spot
`wss://stream.binance.com:9443/stream`. All times are UTC, on 2026-10-10.

## Recorded

| File | Request | Recorded | Trimmed |
|---|---|---|---|
| `futures_exchangeInfo.json` | `GET /fapi/v1/exchangeInfo` | 14:13:11Z | `symbols`: 31 of 924 kept. The watchlist perps Binance lists (BTC, ETH, SOL, HYPE, LIT, PRL in USDT; BTC, ETH, SOL in USDC), `BNBUSDT`, `XRPUSDT`, `DOGEUSDT`, `1000PEPEUSDT`, `ADAUSDT`, `LPTUSDT`, three USDC perps outside the allowlist (`BNBUSDC`, `XRPUSDC`, `DOGEUSDC`), the first four other quotes (`ETHBTC`, `BTCUSD1`, `BTCU`, `ETHU`), two `TRADIFI_PERPETUAL` (`XAUUSDT`, `XAGUSDT`), two `SETTLING` (`OMGUSDT`, `WAVESUSDT`), one `PENDING_TRADING` (`GAIBUSDT`), two non-ASCII symbols (`币安人生USDT`, `我踏马来了USDT`) and two dated contracts (`BTCUSDT_261225`, `ETHUSDT_261225`). No mainnet symbol had `marginAsset != quoteAsset`. `rateLimits`, `assets` and `exchangeFilters` are untouched. |
| `futures_fundingInfo.json` | `GET /fapi/v1/fundingInfo` | 14:13:12Z | 28 of 805 rows: those of the kept exchangeInfo symbols (`SOLUSDC` 8 h, `LITUSDT` 4 h, ...) plus `BCHUSD_PERP` and `FILUSD_PERP`, two COIN-M symbols that are in no USDⓈ-M exchangeInfo. |
| `futures_time.json` | `GET /fapi/v1/time` | 14:13:12Z | nothing |
| `futures_ticker_24hr.json` | `GET /fapi/v1/ticker/24hr` | 14:13:12Z | 28 of 789 rows (the kept symbols; SETTLING / PENDING symbols have none) |
| `futures_bookTicker.json` | `GET /fapi/v1/ticker/bookTicker` | 14:13:12Z | 28 of 791 rows |
| `futures_premiumIndex.json` | `GET /fapi/v1/premiumIndex` | 14:13:12Z | 31 of 927 rows (dated contracts show `nextFundingTime` 0) |
| `futures_premiumIndex_SOLUSDC.json` | `GET /fapi/v1/premiumIndex?symbol=SOLUSDC` | 14:13:12Z | nothing (`lastFundingRate` `0.00010000`) |
| `futures_premiumIndex_LITUSDT.json` | `GET /fapi/v1/premiumIndex?symbol=LITUSDT` | 14:13:12Z | nothing (`lastFundingRate` `0.00005000`) |
| `futures_klines_BTCUSDT_1m.json` | `GET /fapi/v1/klines?symbol=BTCUSDT&interval=1m&limit=100` | 14:13:12Z | nothing (100 bars, the newest, 14:13, still forming) |
| `spot_exchangeInfo.json` | `GET /api/v3/exchangeInfo?showPermissionSets=false&symbolStatus=TRADING` | 14:13:12Z | `symbols`: 15 of 1375 kept: BTC, ETH, SOL and HYPE in USDT and USDC (`SOLUSDC` is also a perp), `BNBUSDT`, `ETHBTC` and `LTCBTC` (quote BTC), `BNBETH` and `LINKETH` (quote ETH), `币安人生USDT` and `币安人生USDC` (non-ASCII). No TRADING pair had `isSpotTradingAllowed: false` or only a `MIN_NOTIONAL` filter, so both are synthetic below. |
| `spot_ticker_24hr_mini.json` | `GET /api/v3/ticker/24hr?type=MINI` | 14:13:13Z | 16 of 3727 rows: the kept spot symbols plus `BNBBTC`, which is not in the kept exchangeInfo (a row the adapter must ignore) |
| `spot_bookTicker.json` | `GET /api/v3/ticker/bookTicker` | 14:13:13Z | 16 of 3727 rows (the same symbols) |
| `spot_klines_SOLUSDC_1m.json` | `GET /api/v3/klines?symbol=SOLUSDC&interval=1m&limit=100` | 14:13:13Z | nothing |
| `ws_futures_depth_SOLUSDC.jsonl` | futures `/public/stream`, `SUBSCRIBE ["solusdc@depth@100ms"]` | 14:13:13Z, 5.5 s | nothing: the ack and 43 `depthUpdate` events. The snapshot below was taken 2.5 s in, so the stream crosses its `lastUpdateId`: the event on line 22 (index 21) has `u` equal to it, and the `pu` chain is unbroken. |
| `futures_depth_SOLUSDC.json` | `GET /fapi/v1/depth?symbol=SOLUSDC&limit=1000` | 14:13:16Z, while the stream above was recording | nothing (1000 levels a side, `lastUpdateId` 11782594216418) |
| `ws_spot_depth_SOLUSDC.jsonl` | spot `/stream`, `SUBSCRIBE ["solusdc@depth@100ms"]` | 14:13:24Z, 5.5 s | nothing: the ack and 20 events; the event on line 9 has `U` = `lastUpdateId + 1` |
| `spot_depth_SOLUSDC.json` | `GET /api/v3/depth?symbol=SOLUSDC&limit=1000` | 14:13:27Z, while the stream above was recording | nothing (`lastUpdateId` 6916329945) |
| `ws_futures_market.jsonl` | futures `/market/stream`, `SUBSCRIBE ["solusdt@aggTrade","btcusdt@kline_1m"]`; `UNSUBSCRIBE ["solusdt@aggTrade"]` after 8 s | 14:13:39Z, until the 14:13 bar closed plus ~4 s | nothing: 2 acks, 17 aggTrades, 29 klines (one with `"x":true`). Binance's futures kline payload has spaces after commas inside `k`. |
| `ws_spot_market.jsonl` | spot `/stream`, `SUBSCRIBE ["solusdt@aggTrade","solusdc@kline_1m"]`; `UNSUBSCRIBE` the trades after 8 s | 14:13:39Z | nothing: 2 acks, 4 aggTrades, 3 klines (forming, closed, and the new bar with no trade yet: `"f":-1`, volume 0) |

The weight header seen while recording matched the documented weights (ticker/24hr 40,
premiumIndex 10, spot 24hr 80, spot bookTicker 4, spot depth 1000: 50, futures depth 1000: 20,
spot klines 2), except futures klines with `limit=100`, which cost 1 instead of the
documented 2; the adapter keeps the documented (higher) value.

## Synthetic (`synthetic/`, hand-made)

| File | What | Made from |
|---|---|---|
| `ws_futures_depth_gap.jsonl` | a gap in the futures diff stream | `ws_futures_depth_SOLUSDC.jsonl` with line 27 (index 26, `u` 11782594261049) removed: the next event's `pu` no longer matches |
| `ws_spot_depth_gap.jsonl` | a gap in the spot diff stream | `ws_spot_depth_SOLUSDC.jsonl` with line 12 (index 11, `u` 6916329971) removed: the next event's `U` is not the previous `u + 1` |
| `futures_depth_crossed.json` | a crossed snapshot | `futures_depth_SOLUSDC.json`'s id, times and top 20 levels a side, plus a bid at 109.9000 above the best ask |
| `futures_exchangeInfo_edge.json` | off-grid and broken markets | the recorded `SOLUSDT` entry and copies renamed `OFFPUSDT` (`minPrice` 0.4250, off the 0.0100 tick), `OFFQUSDT` (`minQty` 0.015, off the 0.01 step), `NONOTUSDT` (no `MIN_NOTIONAL` filter), `BADTUSDT` (`tickSize` "1e-x") and a 21-character base asset |
| `spot_exchangeInfo_edge.json` | spot filter variants | the recorded `SOLUSDC` entry, `OLDUSDC` (only a `MIN_NOTIONAL` filter, 10) and `HALTUSDC` (`isSpotTradingAllowed: false`) |
| `futures_bookTicker_edge.json` | crossed, empty and unreadable book tickers | `futures_bookTicker.json` with `SOLUSDC`'s bid set to its ask (locked), `BTCUSDT`'s bid `"0.00"` (no bids) and `ETHUSDT`'s ask `"-1.00"` |
| `ws_spot_server_shutdown.jsonl` | the spot `serverShutdown` event | the combined-stream example in the official spot docs (`web-socket-streams.md`, "Server Shutdown") |
| `ws_subscribe_error.jsonl` | a refused `SUBSCRIBE` | the error shape from the official spot docs' error table |
