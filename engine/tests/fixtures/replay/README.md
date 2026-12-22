# Replay tapes for the paper venue

Tapes for the deterministic replay harness (`app/paper/replay.py`, ARCHITECTURE Part 5 §8.17).
Each file is UTF-8 JSON lines: a `replay/1` header (venue, symbol, the market's rules, the
source, a description), then one market event per line in receive order (`t` = the LOCAL
receive time, `ts` = the venue's time; numbers are strings). The tests that play them are
`test_paper_replay.py` (one rule per synthetic tape) and `test_paper_honesty.py` (the recorded
tapes). Every file stays under 300 KB (a test checks it, and that it is listed here).

## Recorded (public endpoints, `paper-record`)

Recorded on 2026-10-11 between 05:25:49 and 05:27:50 UTC (all three at the same time) with
`.venv\Scripts\python -m app.cli paper-record --venue <id> --symbol <symbol> --seconds 120 --out <file>`:
public market data only, no keys, no database. Trimmed by removing whole BOOK events only
(every trade and ticker is kept, the first book always): the raw recordings were 2.3 MB
(Lighter) and 2.6 MB (Binance), one book about every 100 ms.

| File | Market | What is in it |
|---|---|---|
| `recorded_lighter_sol_perp.jsonl` | Lighter `SOL-PERP` | 119 s: 114 books (every 9th of 1024, depth 50), 168 trades, 7 tickers |
| `recorded_hyperliquid_btc_perp.jsonl` | Hyperliquid `BTC-PERP` | 119 s: 24 books (all of them: one 20-level snapshot about every 5 s), 157 trades, 8 tickers; untrimmed |
| `recorded_binance_sol_perp.jsonl` | Binance `SOL-PERP` (USDT) | 120 s: 109 books (every 10th of 1082, depth 50), 138 trades, 8 tickers |

Seen in the recordings: every venue's timestamps ran AHEAD of the local receive time (the
median of `ts - t`: books 0.42 to 0.75 s, trades 0.47 to 0.60 s on all three venues). Since all
three agree, this machine's clock was about 0.6 s behind. That is more than the 100 ms print
margin (§8.6) allows for, so on a machine with such a clock paper fills can count prints from
a few hundred ms before an order went live: keep the clock synchronised (NTP). Phase 8
measures the venue clock offset.

## Synthetic (written by hand, `source: synthetic`)

Each one pins one rule; the test that plays it is named after it in `test_paper_replay.py`.
The markets' rules: Lighter `SOL-PERP` tick 0.001 lot 0.001; Hyperliquid `BTC-PERP` tick 1,
lot 0.00001, 5 significant figures; Binance `SOL-PERP` tick 0.01 lot 0.01.

| File | Rule (contract section) |
|---|---|
| `synthetic_lighter_book_before_trade.jsonl` | A book update that already shows 2 traded at 99.990 arrives before the trade itself (same venue ts): a bid resting there gets nothing from it; the next print at 99.990 fills it (§8.6, D-106) |
| `synthetic_hyperliquid_level_grows.jsonl` | Hyperliquid 5 s snapshots: an order live after a stale book waits for the next snapshot, whose larger level is ASSIGNED as its queue (not a minimum); prints eat it before any fill (§8.6) |
| `synthetic_binance_identical_snapshots.jsonl` | The same thin bid snapshot every second during a three-attempt stop exit (reduce-only IOCs): what earlier walks took stays taken (§8.7, impact memory) |
| `synthetic_lighter_replay_after_restart.jsonl` | Two prints fill a bid; after a restart the venue replays them on subscribe (same ids and times): they never fill again (§8.6 high-water mark, §8.14) |
| `synthetic_lighter_post_only_cross.jsonl` | A taker buy inside the spread proves an ask at 100.005: a post-only bid there crosses and Lighter cancels it (`canceled-post-only`) (§8.5) |
| `synthetic_hyperliquid_post_only_cross.jsonl` | The same on Hyperliquid `SOL-PERP` (tick 0.001): rejected, "Post only order would have immediately matched" (§8.5) |
| `synthetic_binance_post_only_cross.jsonl` | The same on Binance `SOL-PERP` (tick 0.001): rejected, `-5022` (§8.5) |
| `synthetic_lighter_queue_at_price.jsonl` | A bid behind 2 visible at its price: prints at the price eat the queue, then fill it partially, then a print through fills the rest (§8.6) |
| `synthetic_lighter_down_up.jsonl` | Ten minutes: the mid falls from 100.000 to 98.510 and rises to 100.447, a 5-level book and one taker print every 2 s (a grid's walk; RUNNER's scenarios use it too) |
| `synthetic_binance_funding.jsonl` | Binance funding rate 0.0001 at mark 100 seen every 5 s up to the funding time at t = 60 s: a long opened before pays 0.01 per lot, one opened after pays nothing (§8.11) |
| `synthetic_lighter_funding_estimate.jsonl` | Lighter: an hourly rate seen up to t = 60 s; only an ESTIMATE, never credited (§8.11, D-107) |
| `synthetic_hyperliquid_funding_estimate.jsonl` | The same on Hyperliquid `BTC-PERP`, with a snapshot every 5 s (§8.11, D-107) |
