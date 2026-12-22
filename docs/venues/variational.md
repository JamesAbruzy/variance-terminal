# Variational (Omni) — API research

> Researched 2026-10-09 for Phase 1. Every trading-safety claim cites a source; anything not confirmed in official docs is marked **UNVERIFIED**.

Reference links such as [S1] point to the numbered list in **Sources** at the bottom. "Observed" means we saw it in our own anonymous `GET /metadata/stats` calls on 2026-10-09 (11:43, 11:49 and 18:50–18:52 UTC). Observations are not a documented contract, so they are also marked **UNVERIFIED**.

---

## Verdict — usable public trading API? **read-only (one stats snapshot endpoint). No trading API.**

Variational Omni has **no public trading API**. The official API page says the trading API "is still in development, and is not yet available to any users", and links a form for people who want to be notified at launch [S1]. The help center agrees: "The Omni Trading API is not yet live" [S2]. The roadmap still lists "Enable API trading" as not done [S3]. The only public API is a **read-only REST endpoint**, `GET /metadata/stats`. It returns one snapshot of every listing: mark price, 24h volume, open interest, funding rate and interval, base spread, and indicative bid/ask at $1k, $100k and $1M notional [S1]. Omni is RFQ-only against a single market maker (OLP), so there is no order book [S4][S12]. There is also no WebSocket, no candles, no trades feed and no account data. The Terms of Use forbid bots "not expressly authorized by the Company" that allow automated control of a user account. They also forbid "botting" as a prohibited commercial use, plus unauthorised data mining and unauthorised connections (§4.A.ii(iii), §4.A.iii–v) [S6]. So **driving the web UI or calling its private endpoints is not an option**. Polling the publicly documented read-only endpoint, within its published rate limits, is the use Variational itself offers. Treating that as authorised is our reading of [S1][S2], not an explicit ToS carve-out.

**Decision:** build a **stub adapter**. It reads `/metadata/stats` only, for display, funding comparison and spread context. Every trading and account method raises `NotSupported`. We revisit when Variational publishes trading-API docs.

## Official sources — docs, API reference, SDKs, status page, changelog URLs

| What | URL | Notes |
|---|---|---|
| Docs home (GitBook) | https://docs.variational.io/ | Machine-readable index: https://docs.variational.io/llms.txt [S7]. Append `.md` to any page URL for raw markdown. |
| API reference (the only API page) | https://docs.variational.io/technical-documentation/api | Read-only API plus the "trading API not yet available" notice [S1]. The old URL `/for-developers/api` now redirects here (checked 2026-10-09). |
| Help-center API article | https://help.variational.io/en/articles/14766804-variational-api-access | Read-only API is live, trading API is not [S2]. Page metadata shows it was last updated 2026-09-29. |
| Trading-API waitlist form | https://variational.typeform.com/api-request | Linked from [S1] and [S2] |
| Roadmap (closest thing to a changelog) | https://docs.variational.io/getting-started/roadmap | "Enable API trading" still unchecked [S3] |
| Official links (apps, socials, data) | https://docs.variational.io/getting-started/official-links | Mainnet app "currently in private beta". Testnet app "used for demoing new features" [S8]. |
| Support | https://docs.variational.io/more/getting-help-support | Help Center chat or in-app support. Replies can take up to 24 h [S30]. |
| Python SDK `variational` | https://pypi.org/project/variational/ · https://github.com/variational-research/variational-sdk-python | **Legacy protocol-level RFQ/settlement-pool client, not an Omni API.** See the SDK section [S9][S10]. |
| Status page | **Not documented** | None is linked in the docs. `status.variational.io` does not resolve (checked 2026-10-09). A web search found no third-party status page either. The `GlobalConfigsCheck` error tells users to "visit our Discord for updates" [S17], so Discord (https://discord.gg/variational) is the de-facto incident channel [S8]. |
| Listing / delisting feed | https://t.me/variationallistings | Official Telegram channel for listing and delisting notifications [S8]. It is the closest thing to a symbol changelog. Watch it before trusting a cached symbol list. |
| API changelog | **Not documented** | |

## Products & symbols — perp/spot, native symbol format, mapping to our normalised format (`SOL-PERP`, `LIT/USDC`)

- **Products:** perpetual futures on crypto and TradFi underlyings (stocks, ETFs, commodities, indices, pre-IPO) [S11][S12][S13], plus **Swaps**. Swaps are a separate total-return instrument with daily funding and closed hours, and they are isolated-margin only "until 24/7 trading is available" [S14]. **No spot market** is documented. Everything settles in USDC on Arbitrum [S15].
- **Native symbol:** the `ticker` field is a bare base-asset code with no quote suffix, e.g. `BTC`, `ETH` [S1]. Prices and volumes are in USDC [S1]. For TradFi perps, "you can assume the symbol matches the TradFi symbol" unless the docs table overrides it. For example, `CL` is WTI crude futures, `BZ` is Brent, and `US500` is an S&P 500 ETF basket [S11].
- Observed ticker quirks (**UNVERIFIED** meanings): multiplier prefixes (`1000PEPE`, `1000BONK`, `1000000MOG`), underscores (`RE_ETH`, `OPN_OPINION`), and digit suffixes that look like disambiguators (`FF0`, `BTR0`, `LUNA2`). Some tickers merely contain digits (`1INCH`, `C98`, `0G`, `2Z`, `API3`). Stock tickers also appear (`NVDA`, `LITE` = Lumentum).
- **Swaps vs perps (observed, UNVERIFIED convention):** swaps sit in the **same `listings` array** as perps. Their tickers carry an `S` suffix (`XAUS`, `US500S`, `CNA50S`) or a `P` suffix (`USOILP`, `UKOILP`, `COPPP`), names start "Swap on …", and `funding_interval_s = 0`. There were 14 swaps on 2026-10-09. **Collision trap:** the docs' swap reference table calls the swaps `XAU`, `US500`, `USOIL` [S14], but in the API the bare `XAU` and `US500` are the **perps** ("Gold", "State Street SPDR S&P 500 ETF Trust"). Never map by the docs' swap names.
- **Mapping to our format:**
  - Perp: `ticker` → `f"{ticker}-PERP"` (`SOL` → `SOL-PERP`). Cross-venue arb needs a **hand-curated alias table**: `1000PEPE` has a different contract size from other venues' PEPE contracts, suffixed tickers do not map 1:1, and TradFi tickers (`CL`, `BZ`, `US500`) mean different things on other venues.
  - Spot `LIT/USDC`: **N/A**, because Omni has no spot. `LIT` was **not listed** as a perp either (observed 2026-10-09; the only near match is `LITE`, which is Lumentum stock).
  - Swaps: proposed `f"{ticker}-SWAP"` with `kind="swap"`. Phase 1 hides them from arb and grid pickers.

## Environments — mainnet/testnet REST + WS URLs, how to get testnet funds

| Env | REST | WebSocket | Notes |
|---|---|---|---|
| Mainnet (read-only) | `https://omni-client-api.prod.ap-northeast-1.variational.io` [S1][S2] | **Not documented** | Only endpoint: `GET /metadata/stats` [S1] |
| Testnet | **Not documented** (no testnet API) | **Not documented** | The testnet *app* is https://omni.testnet.variational.io, "used for demoing new features" [S8] |

- **Testnet funds:** **Not documented.**
- **Mainnet access:** the app is in private beta and needs an access code. Restricted persons and locations are blocked [S15].
- Observed (**UNVERIFIED**): the endpoint sits behind Cloudflare (`Server: cloudflare`, `cf-cache-status: HIT`). It returned `Cache-Control: public, s-maxage=60, max-age=30` with `Age` values of 29, 33 and 48 s. Polling faster than about every 30–60 s therefore returns the same cached body. It serves `gzip` or `br` when asked: about 68 KB on the wire, against about 292 KB uncompressed.
- **Paper mode (Safety rule 4):** there is no testnet API, so the only option would be our own paper simulator. A paper fill against `/metadata/stats` quotes would be unrealistic: the quotes can be up to 600 s old [S1], and the real fill comes from a firm quote with OLP last look [S4][S5]. We will **not** offer Variational paper trading for strategies that act on fills.

## Authentication — key type, signing scheme, API/agent keys, can keys be trade-only with withdrawals disabled? IP whitelist?

- **Read-only API:** no authentication. The docs example calls it with plain `requests.get` and no headers [S1].
- **Omni trading API:** **Not documented** (not launched) [S1][S2]. Key type, signing scheme, agent keys, trade-only permissions, withdrawal-disable and IP whitelisting are all **Not documented**. The help center says only "Refer to the technical documentation for the latest updates on connectivity and authentication" [S2].
- **Web app today:** the user connects an EVM wallet and signs a gasless login message [S15]. That is wallet auth, not an API key, and must not be automated [S6].
- A useful safety fact for later: funds "can only be withdrawn to the wallet connected to your account" [S15].
- **Legacy SDK (do not use for Omni):** `variational` 0.6.0 signs requests with HMAC-SHA256. The signed message is `key|timestamp_ms|METHOD|path_url`, plus `|body` when there is a body, using a hex-decoded secret. The headers are `X-Variational-Key`, `X-Request-Timestamp-Ms` and `X-Variational-Signature` [S10]. Its README says "API key generation is currently unavailable" [S9]. It targets `https://api.variational.io/v1` and `https://api.testnet.variational.io/v1` [S10]. Its linked docs pages (`/for-developers/api/endpoints`, `/pagination`, `/rate-limits`, `/authentication`) return 404. On 2026-10-09 neither API hostname had an A record (checked against public DNS 8.8.8.8 and 1.1.1.1), so that API appears to be offline. This API belongs to the protocol layer; the docs describe the institutional "Variational Pro" product as "currently not live" [S31].

## Sub-accounts — support, how to select one per request

**Not documented.** The docs describe connecting one wallet and creating a portfolio [S15]. Each user has its own settlement pool with OLP [S24]. Multiple portfolios or sub-accounts per wallet are **not documented**. Per-position **isolated margin** exists "on certain markets" [S16], but isolated margin is not a sub-account. Our design runs each grid on its own sub-account, which here would mean separate wallets. That is moot until a trading API exists.

## Rate limits — exact budget model, weights, WS limits, what happens on breach

- **Read-only API** [S1]: **per IP 10 requests / 10 s**, and **global 1,000 requests / minute**. The docs do not say whether "global" is shared across all callers or counted per client (**UNVERIFIED**). Whether a Cloudflare cache HIT counts against the limit is also not stated (**UNVERIFIED**). The help center adds that API features "may be subject to rate limits or tiered permissions based on your platform activity" [S2]. Weights: **Not documented**. Rate-limit response headers: **Not documented**, and none appeared on our cached response (observed). The legacy SDK reads an `x-rate-limit-resets-in-ms` header [S10], but that belongs to the legacy API and is not confirmed for Omni (**UNVERIFIED**). Behaviour on breach of the read-only limit (status code, ban): **Not documented**. We assume HTTP 429 and back off.
- **Order placement (UI today):** 429s feed a **"strikes" system**. Strikes 1–4 get a warning. After that come temporary bans from placing orders: 5 → 15 s, 6 → 30 s, 7 → 1 m, 8 → 5 m, 9 → 1 h, 10 → 3 h, 11+ → **24 h ban** [S17]. Whether the future trading API will use the same ladder is **UNVERIFIED**. A future adapter must never retry blindly on 429.
- **WebSocket limits:** **Not documented** (there is no WS).
- **Our budget:** poll `/metadata/stats` at most once every 30 s per process. That is about 3% of the per-IP budget (2 of 60 requests per minute), and the CDN cache makes faster polling pointless.

## Market data (REST) — instruments/metadata, order book, trades, candles + supported timeframes, funding (current + history)

| Need | Available? | Details |
|---|---|---|
| Instruments / metadata | Partial | `/metadata/stats` → `listings[]` gives `ticker`, `name`, `mark_price`, `volume_24h`, long/short OI, `funding_rate`, `funding_interval_s`, `base_spread_bps` and `quotes` [S1]. **There is no tick size, lot size, min notional, max leverage or instrument-type field.** The top-level `num_markets` is documented as "listed perpetual markets", but observed it equals `len(listings)` (569), which includes the 14 swaps. |
| Order book | **No** | Omni is RFQ and "does not utilize an orderbook" [S4]. The nearest substitute is the indicative bid/ask in `quotes.size_1k`, `size_100k` and `size_1m` (`size_1m` is "majors only"). These "may be cached for up to 600 seconds", and each carries `updated_at` [S1]. Observed (**UNVERIFIED**): an undocumented `quotes.base` bid/ask object, equal to `size_1k` on only about 70 of 568 listings. Quote ages at fetch time were about 43–111 s. `size_1m` appeared on 18–19 of 569 listings. At 11:49 UTC one listing, `USFNGS` (a swap outside its trading hours), had no `quotes` and no `base_spread_bps`. |
| Spread field | Partial | `base_spread_bps` is "Base spread in basis points" [S1]. The funding docs define `total_spread = base_spread + hedging_costs` [S27], so the **base** spread leaves out OLP's hedging costs. Observed (**UNVERIFIED**): `base_spread_bps` ≈ (ask − bid) / mid of `quotes.base`, in bps (median ratio 0.998), while the `size_1k` width had a median of about 1.67 × `base_spread_bps`. **Do not use it as a cost estimate.** Use the size-tier quotes instead. |
| Trades (public tape) | **Not documented** | |
| Candles | **Not documented** | The UI has a chart, but no API endpoint is documented. Timeframes: N/A. |
| Funding (current) | Perps only | `funding_rate` ("decimals (multiply by 100 for percentage)") and `funding_interval_s` [S1]. **The period of the rate is not stated.** Live values look **annualised** (**UNVERIFIED**, see Gotchas). For swaps the API returned `funding_rate = "0"` for all 14 (observed). Real swap long/short rates are shown only by "hovering over the funding rate in the app" [S14]. A zero rate is **not** a swap marker: 81–97 non-swap listings (mostly TradFi perps such as `XAU`, `TSLA`, `US500`, whose interest component is 0% [S11]) also showed `"0"` (observed). |
| Funding (history) | **Not documented** | Only your own funding payments, via the UI CSV export (max 365 days, 10,000 rows) [S18]. |
| Index price | **Not documented** in API | The docs describe the index (Variational Oracle) and mark price conceptually [S5][S19]. |

Format notes [S1]: every number is a **string** (parse with `Decimal`), and optional fields "may be omitted when unavailable".

## Market data (WebSocket) — channels, subscribe message shape, ping/heartbeat, snapshot vs delta, sequence numbers + resync

**Not documented.** Variational has no public WebSocket. Channels, subscribe message, heartbeat, snapshot/delta semantics, sequence numbers and resync: all **Not documented**.

## Trading — order types, TIF incl. post-only, reduce-only, client order ids, amend, cancel, cancel-all, batch, dead-man switch / cancel-on-disconnect

**There is no API. Every item below is UI behaviour only and cannot be automated** [S1][S6].

| Feature | UI behaviour (documented) | Via API |
|---|---|---|
| Market | Executes "immediately at the current quoted price". An optional slippage limit, measured against the **mark** price, rejects the order if exceeded [S20][S21] | Not documented |
| Limit | Fills only when OLP's quoted price crosses the limit. **All-or-nothing, no partial fills** (partial fills are on the roadmap). Checked **every 0.1 s**, so a cross shorter than 0.1 s can be missed [S20][S3] | Not documented |
| Trigger | A market order fires when the **mark** price crosses the trigger, and stays pending until the estimated slippage is within the limit [S20] | Not documented |
| TP / SL | Triggers on mark (default) or quote, with optional auto-resize, checked every 0.1 s [S22] | Not documented |
| Expiry | Limit, trigger and TP/SL orders **expire after 120 days** [S20][S22] | Not documented |
| Post-only / TIF | **Not documented**. Our inference: post-only means little on an RFQ venue where the user is always the taker against OLP and fees are zero [S4][S23]. | Not documented |
| Reduce-only | Yes, in the order form. It rejects orders that would increase or flip the position [S15] | Not documented |
| Client order ids | **Not documented** | Not documented |
| Amend | The UI supports drag-and-drop of TP/SL/Limit/Trigger orders on the chart [S3]. Amend semantics: **Not documented**. | Not documented |
| Cancel / cancel-all / batch | **Not documented** | Not documented |
| Dead-man switch / cancel-on-disconnect | **Not documented** | Not documented |

Execution model: indicative quote → firm quote → OLP last look against its risk limits → user slippage check → booked on-chain [S4][S5]. The documented rejection reasons are `UserGrossNotionalLimitRiskCheck`, `UserNetNotionalLimitRiskCheck`, `UserInstrumentLimitRiskCheck`, `OlpVarLimitRiskCheck`, `OlpGrossNotionalRiskCheck`, `OlpNetNotionalRiskCheck`, `OlpPositionLimitRiskCheck`, `SkewAsPercentOfFdvLimit`, `OiAsPercentOfFdvLimit`, `PricingRiskCheck` and `GlobalConfigsCheck` (admins disabled trading) [S17]. Keep these names for future error mapping. Swaps do not process any order, TP/SL or liquidation while their market is closed [S14].

## Account — balances, positions, open orders, fills, funding payments

**Not documented** via any API. The UI has a positions table, portfolio metrics, and CSV exports of trades, funding, realised PnL and transfers. Exports cover a 365-day window, are capped at 10,000 rows, and exclude pending items [S15][S18]. The CSV columns are documented [S18], so a later **manual-import** feature could ingest them for PnL reporting.

## Instrument rules — tick size, lot size, min size / min notional, max leverage, precision rules, where to fetch them

| Rule | Status |
|---|---|
| Tick size | **Not documented** |
| Lot size / min size | **Not documented** |
| Min notional | **Not documented** |
| Max leverage | "a minimum of 1x to a maximum of 50x" platform-wide [S15]. Per-market maximum: **Not documented**. Leverage = 1 / initial-margin %, and maintenance margin is generally half of initial margin [S25]. Swaps are isolated-margin only [S14]. |
| Position limits | Per-user gross/net notional and per-instrument limits exist, but their values are **Not documented** [S17] |
| Precision | Numbers are returned as strings "to preserve decimal precision" [S1]. Price and size precision rules: **Not documented**. |
| Where to fetch | Nowhere via API |

Safety rule 8 ("never place an order without validated tick/lot size and min notional") **cannot be satisfied** for Variational today. That is one more reason the adapter must refuse all orders.

## Fees — maker/taker, how to fetch

- **Trading fees: none.** The docs say "There are no trading fees on Omni" [S23], and Omni "does not charge any maker or taker fees" [S12].
- Deposits and withdrawals: flat **$0.1 USDC** each [S23][S15].
- Liquidation penalty: forced close at ask + 0.5% (short) or bid − 0.5% (long) [S23][S26].
- The real cost is the **spread**: OLP earns by quoting one [S23][S24]. The UI defines spread as "half of the difference between the bid and ask quotes for your inputted size" [S15]. For net-edge maths, use half of (ask − bid) at the matching size tier from `quotes` [S1]. **Do not use `base_spread_bps` as the cost.** The docs say the total spread is the base spread plus hedging costs [S27], and observed `size_1k` widths had a median of about 1.67 × `base_spread_bps` (**UNVERIFIED**, see Market data). Remember the quote can be up to 600 s old.
- **Fetch:** there is no fee endpoint. Hard-code `maker = taker = 0` with a source comment.

## Funding — interval, where to read current/predicted rate

- **Crypto perp mechanics** [S27]: a positive rate means longs pay shorts. The premium is sampled every 60 s, and sample *i* of *N* gets weight 2i / (N(N+1)). `F = P + clamp(interest − P, −0.0005, 0.0005)`, with interest fixed at 0.00125%/hour. The rate is **capped at 2%/hour**, "except in certain special circumstances where a manual override is necessary". Impact notional is generally $7,500.
- **Interval** [S27]: variable, **1 h–8 h**. It matches Bybit's window if the market is listed there, else Binance's, else 1 h. Within an N-hour window, hours 1…N−1 pay **0** and hour N pays the funding computed over the whole window.
- **TradFi perps** [S11]: the interest rate is 0%, and the formula becomes `F = P + clamp(interest − P, −0.0005, 0.0005) / (8 / N)`, where N is the interval in hours. Stocks and ETFs also get special **dividend funding**. On ex_date − 1 the interval is set to 1 h at 15:30 ET (effective 16:00), the market goes **reduce-only** from 18:00 ET until the 20:00 ET dividend funding has run, and the interval is restored at 00:00 ET on the ex-date.
- **Pre-IPO perps:** **fixed 0.005% per 8 h** [S13].
- **Swaps:** funding once per day at the 17:00 ET close, Mon–Fri. Long and short rates are separate and generally asymmetric. One payment per week is tripled (Friday for indices and commodities, Wednesday for FX and metals) [S14]. These rates are **not** in the API (observed `funding_rate = "0"` for every swap).
- **Where to read:** the current rate is `listings[].funding_rate` with `listings[].funding_interval_s` [S1]. Predicted rate, next funding timestamp and history: **Not documented**.
- Live intervals observed at 18:50 UTC: 14400 s (306 listings), 28800 s (247), 3600 s (2: `ARK` and `KAIA`; at 11:49 UTC only `ARK`), 0 s (14, all swaps). Intervals change over time, so re-read `funding_interval_s` on every snapshot and never cache it.

## Latency & infrastructure — documented server region / matching-engine location (matters for latency arb)

- **Not documented.** The docs name no server region or matching-engine location.
- The hostname contains `ap-northeast-1`, which is AWS's code for Tokyo. That is an inference from the name only (**UNVERIFIED**).
- Responses come through Cloudflare's CDN (observed: Cloudflare IPs 104.18.22.115 and 104.18.23.115 from both 8.8.8.8 and 1.1.1.1, `Server: cloudflare`, cache HITs). From our dev machine the `CF-RAY` suffix was `SIN` (Singapore edge), not Tokyo. Ping times to this host measure the nearest CDN edge, not the pricing engine.
- **Latency arb:** Omni is a *follower* venue by construction. OLP prices come from in-house algorithms over CEX/DEX/TradFi data [S24] and an oracle that aggregates other exchanges [S19]. OLP hedges on external venues [S24], and every trade gets a firm re-quote plus last look and a `PricingRiskCheck` [S4][S17]. Even with an API, lag-sniping would likely be rejected at last look. That is an inference (**UNVERIFIED**). Today it is impossible anyway: there is no trading API, and quotes can be up to 600 s old [S1].

## SDK / ccxt support — package names, versions, maintenance status, which features ccxt covers

- **Official SDK:** PyPI `variational`, latest **0.6.0** (uploaded 2025-02-28), `requires_python >=3.11`, summary "Variational Reference SDK" [S9]. On GitHub, `variational-research/variational-sdk-python` was last pushed 2025-06-10 and is not archived [S10]. It wraps the **protocol-level RFQ API** (`/rfqs/*`, `/quotes/*`, `/settlement_pools/*`, `/portfolio/*`, `/transfers/*`, `/metadata/limits`) on `api.variational.io/v1` [S10]. Its README says key generation is unavailable [S9], its linked docs pages return 404, and its API hostnames do not resolve. Its `Client` also has `retry_rate_limits=True` **by default**, which retries automatically on HTTP 429 [S10]. On a venue whose 429 strikes escalate to a 24 h ban [S17], that default would be dangerous. **It is not usable for Omni. Do not depend on it.** The only other public repo in the `variational-research` GitHub org is a fork of the Rust `reqwest` HTTP client [S32]. There is no Omni SDK.
- **ccxt:** there is **no Variational exchange**. We found no `variational` module in `ccxt/ccxt` master `python/ccxt/` (directory listing checked; `variational.py` and `ts/src/variational.ts` return 404, while `hyperliquid.py` returns 200 as a control), and the README does not mention it. The latest ccxt on PyPI is 4.5.85, uploaded 2026-10-01 [S29].
- **Recommendation:** use **raw async HTTP** (`httpx`, already in the FastAPI stack) for the single read-only endpoint. Skip the SDK and ccxt.

## Adapter plan for this terminal

`VariationalAdapter` is a **read-only stub**. It declares `capabilities = {market_data: "stats_snapshot", trading: False, account: False, testnet: False, paper: False}`, so the risk engine, order manager and UI can grey it out. The UI shows a `READ-ONLY` tag next to the venue.

| VenueAdapter method | Variational mapping | Status |
|---|---|---|
| `connect()` | Start one background poller: `GET {BASE}/metadata/stats` every **30 s** with a timeout. Parse numbers with `Decimal`, and back off exponentially on 429 or 5xx | Supported |
| `close()` | Cancel the poller task and close the `httpx.AsyncClient` | Supported |
| health / "last heard" | Time of the last 200 response, plus the max `quotes.updated_at` age. Mark **stale** if there has been no success for > 120 s or a quote is older than 600 s [S1] | Supported (our own rule) |
| `subscribe_book(symbol, depth)` | **No book.** Raise `NotSupported`. Separately expose `get_indicative_quotes(symbol)`, returning the 1k/100k/1M tiers with `updated_at` and flagged `indicative=True`. **Never** feed these into the order-book hub or arb triggers. | Not supported (substitute provided) |
| `subscribe_trades` | — | Not supported |
| `get_candles(symbol, tf)` | — | Not supported |
| `get_funding(symbol)` | Raise `NotSupported` until Variational confirms the period of `funding_rate` (Gotcha 2, Open question 2). `FundingRate.rate` is a signed fraction **per interval** (DECISIONS D-040), and a possibly annualised value must not be put in it unconverted, nor converted on a guess. Until then the raw `funding_rate` and `funding_interval_s` (perps only) are shown only through the display-only stats snapshot, labelled "unverified, period unknown", never inside `FundingRate` and never fed to a strategy. Swaps show no rate (the API shows 0, not their real rate [S14]). Once the period is confirmed: convert it and build `FundingRate`, with a recorded-fixture test of sign and scale. | Display only (current only, no history or prediction) |
| `place_order(...)` | Raise `NotSupported("Variational has no public trading API as of 2026-10-09")` | Not supported |
| `cancel`, `cancel_all`, `amend` | Raise `NotSupported` | Not supported |
| balances / positions / open orders / fills | Raise `NotSupported` (future: optional manual CSV import [S18]) | Not supported |
| sub-account selection | Raise `NotSupported` | Not supported |
| metadata | `ticker`, `name`, kind (`perp` or `swap` via the **UNVERIFIED** heuristic `funding_interval_s == 0` plus a name starting "Swap on"), `mark_price`, `volume_24h`, OI. Tick, lot, min notional and max leverage = `None`. Fees = 0 [S23]. Rate budget = 10/10 s per IP [S1]. Normalised symbols come only from a reviewed alias table, never from string matching. `funding_interval_s` is refreshed from every snapshot. The spread shown is taken from the size-tier quotes, not from `base_spread_bps` [S27]. | Partial |
| Kill switch / reconciliation | No-op: we can hold no orders on Variational | — |

**Where it is still useful:** the Market Overview (mark price, OI, 24h volume), and a **display-only** funding column in the cross-venue funding comparison (labelled unverified until the annualisation question is settled, DECISIONS D-040). It also gives a rough "Omni vs CEX" spread reference, shown with its staleness. It is **not** an execution leg for any strategy.

**When the trading API ships:** redo this research from [S1], then replace the stub methods. Do not reuse the legacy SDK's endpoints or signing scheme.

## Gotchas

1. **No trading API, and the ToS forbids unauthorised bots.** Do not automate the web app or call its private endpoints [S6].
2. **`funding_rate` looks annualised, not per-interval (UNVERIFIED).** The most common live value is `0.1095` (about 320 of 569 listings, written as `0.1095` or `0.109500`). That equals 0.00125%/h × 8760 h, the documented interest rate annualised [S27]. Pre-IPO listings (`ANTHROPIC`, `OPENAI`) show `0.05475`, which equals the documented fixed 0.005%/8 h annualised [S13]. The docs' own sample shows BTC at `0.037347` on an 8 h interval [S1], which would be an implausible 3.7% per 8 h. Observed extremes of −10.95 and 7.60 (11:49 UTC), and **−43.227338 on `KAIA` with a 1 h interval** (18:50 UTC), would break the 2%/h cap [S27] by orders of magnitude if read per interval. Read as annualised, −43.23 / 8760 ≈ −0.49%/h, which is inside the cap. A third-party cross-check agrees: CoinGecko's Variational Omni page showed BTC 0.007%, ETH 0.006% and SOL 0.010%, and our raw values at 18:50 UTC ÷ 1095 (the number of 8 h periods in a year) give 0.0074%, 0.0062% and 0.0100% [S34]. CoinGecko is not an official source and does not state its unit. Treat the value as annualised only after Variational confirms it; until then, label it "unverified" in the UI.
3. **Stale quotes.** Bid/ask can be cached for up to 600 s [S1], and the CDN adds about 30–60 s (observed). Never use them for latency or price-spread triggers, and always show their age.
4. **`mark_price` and `quotes` are not one consistent snapshot (observed, UNVERIFIED cause).** At 11:49 UTC, BTC mark was 82,940 while its $1k bid was 83,261. Across all listings, the median gap between mark and the $1k mid was about 35 bps. Never compute a spread by mixing mark from one field with quotes from another.
5. **Indicative ≠ executable.** Real fills come from a firm quote with OLP last look and risk checks [S4][S5][S17].
6. **Swaps are mixed into `listings`.** They follow different funding rules, have **closed hours** (no fills, TP/SL or liquidations while closed) and are isolated-margin only [S14]. Their quotes can disappear while closed (observed: `USFNGS`). Filter them out of perp lists.
7. **Swap name collision:** the docs call swaps `XAU`, `US500`, `USOIL` [S14], but in the API those bare tickers are perps (or absent), and the swaps are `XAUS`, `US500S`, `USOILP` (observed).
8. **Ticker quirks** (`1000PEPE`, `RE_ETH`, digit suffixes, TradFi tickers like `CL` and `BZ`). Cross-venue mapping needs an explicit, reviewed alias table. Never auto-match by string.
9. **The TradFi index is frozen or smoothed off-hours.** During daily maintenance, holidays and weekends, equity-based perps use "Fixed Mode": the index is not recalculated and stays at its last value. Commodity-based perps use "Orderbook EWMA Mode", an EWMA of an "Impact Mid Price derived from the orderbook" with capped movement [S11]. The docs do not say which order book that is, since Omni itself has none. Pre-market, after-hours and overnight sessions use EWMA smoothing too [S11]. So during those periods an equity perp's index does not track any external market, and a commodity perp's index tracks only a smoothed, capped proxy. Exclude TradFi perps from arb outside regular hours.
10. Limit orders are **all-or-nothing**, checked every 0.1 s, and expire after 120 days [S20]. This affects any future grid design on this venue.
11. The **429 strike system escalates to a 24 h ban** on order placement [S17].
12. Funding pays **0** until the end of each N-hour window. Comparing "hourly" rates across venues needs window alignment [S27].
13. The response contains an **undocumented `quotes.base` object**, and `quotes` and `base_spread_bps` can be missing (observed). Parse defensively and ignore unknown fields.
14. The full snapshot is about 290 KB per call (observed: 291,902–291,943 bytes uncompressed, about 68 KB with `gzip` or `br`). There is no per-symbol endpoint. Send `Accept-Encoding: gzip`, which `httpx` does by default.
15. The old SDK and old doc URLs point to a **different, protocol-level API**. Its key issuance is closed and its hosts no longer resolve [S9][S10]. Don't be misled by search results for `pip install variational`.
16. Mainnet is a **private beta with access codes**, and restricted persons and locations are blocked [S15][S8].
17. Dividend events on stock perps temporarily change the funding interval and switch on reduce-only mode [S11].
18. **Counterparty liquidation (ADL).** OLP is itself subject to margin, and when OLP is liquidated, user positions are force-closed at "the settlement price plus a liquidation reward". The docs say this happens in extreme volatility or when OLP faces liquidity constraints. It shows up as "counterparty liquidation" in the trades table [S33]. For any future hedged leg on this venue, that means a position can disappear without our order. Reconciliation must catch it.
19. **`base_spread_bps` is not the cost of trading.** It leaves out hedging costs [S27], and observed `size_1k` widths were about 1.67× wider (median). Use the size-tier quotes.
20. **The legacy SDK auto-retries 429s by default** (`retry_rate_limits=True`) [S10]. Never copy that pattern; the 429 strike ladder ends in a 24 h ban [S17].
21. `funding_interval_s` changes between snapshots (`KAIA` moved to 1 h during the day, observed). Never cache it.

## Open questions

1. When will the Omni trading API launch? Will it offer API or agent keys that can trade but not withdraw, IP allow-listing, sub-accounts, client order IDs, cancel-all and cancel-on-disconnect? (Sign up via the form linked in [S1].)
2. Is `funding_rate` in `/metadata/stats` annualised? Ask support [S30].
3. Does "Global: 1000 requests per minute" mean shared across all users, so that other people's traffic could get us 429s? Do CDN cache hits count against it? [S1]
4. What does a breach of the read-only limit return, and are there rate-limit headers?
5. Will there be a testnet API, and how would one get testnet funds?
6. Where will tick size, lot size, min notional and per-market max leverage be published?
7. Will the swap/perp distinction be exposed explicitly (a `kind` field), or must we keep the heuristic? Will swap long/short funding rates be exposed?
8. Is the undocumented `quotes.base` field stable, and what does it mean?
9. Why do `mark_price` and `quotes` disagree by tens of bps in the same response?
10. Does Cloudflare bot management ever challenge non-browser clients on this endpoint? Our two `curl` calls got HTTP 200.
11. Is there a status page or API changelog?
12. What exactly is `base_spread_bps`: the full bid-ask width or a half spread, and is it always the hedging-cost-free "base spread" from [S27]? Is it the same thing as the undocumented `quotes.base` tier?
13. Will a future trading API report ADL / "counterparty liquidation" events [S33] as a distinct fill type?

## Sources — URL — what it supports — accessed 2026-10-09

All accessed 2026-10-09 (UTC). S33 and S34 were added in the second verification pass.

| # | URL | What it supports |
|---|---|---|
| S1 | https://docs.variational.io/technical-documentation/api (markdown: https://docs.variational.io/technical-documentation/api.md) | Read-only base URL, `GET /metadata/stats`, response fields, 10 req/10 s per IP and 1000/min global limits, string numbers, quotes cached up to 600 s, funding as decimal, BTC sample (0.037347, 8 h), trading API "not yet available", waitlist form |
| S2 | https://help.variational.io/en/articles/14766804-variational-api-access | Read-only API live, trading API not live, "rate limits or tiered permissions based on your platform activity" |
| S3 | https://docs.variational.io/getting-started/roadmap | "Enable API trading" and "Partial fills of limit orders" not done; read-only API done; drag-and-drop order editing in UI |
| S4 | https://docs.variational.io/variational-protocol/key-concepts/trading-via-rfq | RFQ protocol, no order book; Omni RFQ flow with OLP last look then user slippage check |
| S5 | https://docs.variational.io/omni/trading/quoted-index-and-mark-prices | Indicative vs firm quotes; mark/index price definitions |
| S6 | https://docs.variational.io/legal/terms-of-use (last updated 2026-09-11) | §4.A.ii(iii) "botting" as a prohibited commercial use, §4.A.iii(2) bots, §4.A.iv data mining, §4.A.v unauthorised connections |
| S7 | https://docs.variational.io/llms.txt | Full docs index (no other API or WS pages exist) |
| S8 | https://docs.variational.io/getting-started/official-links | Mainnet "private beta", testnet app "used for demoing new features", Discord, the Telegram listing/delisting channel, data links |
| S9 | https://pypi.org/project/variational/ (JSON: https://pypi.org/pypi/variational/json) | SDK 0.6.0, release dates, requires Python ≥3.11, "API key generation is currently unavailable" |
| S10 | https://github.com/variational-research/variational-sdk-python (`variational/auth.py`, `variational/client.py`) | Legacy HMAC signing and headers, `api.variational.io/v1` and testnet base URLs, RFQ endpoint set, `x-rate-limit-resets-in-ms` header, `retry_rate_limits=True` default (auto-retry on 429), last push 2025-06-10 |
| S11 | https://docs.variational.io/omni/trading/tradfi-perpetuals | TradFi perp symbols (`CL`, `BZ`, `US500`, `XAU`…), index smoothing and Fixed Mode, adjusted funding formula, dividend funding timetable and reduce-only toggles |
| S12 | https://docs.variational.io/omni/about-omni | No maker or taker fees, 500+ markets, OLP sole market maker |
| S13 | https://docs.variational.io/omni/trading/pre-ipo-perpetuals | Pre-IPO fixed funding 0.005% per 8 h |
| S14 | https://docs.variational.io/omni/trading/swaps | Swaps: daily funding at 17:00 ET, asymmetric long/short rates, tripled payment, rates visible by hovering in app, closed hours, isolated margin only, instrument reference table |
| S15 | https://docs.variational.io/omni/getting-started-with-omni | Arbitrum/USDC, private beta and access codes, gasless wallet login, 1x–50x leverage, reduce-only, spread definition, $0.1 transfer fee, withdrawals only to the connected wallet |
| S16 | https://docs.variational.io/omni/trading/margin | Cross vs isolated margin "on certain markets", IM/MM |
| S17 | https://docs.variational.io/omni/trading/risk-limits-rate-limits | Risk-check error names (`GlobalConfigsCheck` points to Discord for updates); 429 strikes and ban ladder |
| S18 | https://docs.variational.io/technical-documentation/trade-and-transfer-history | CSV exports (365 days, 10,000 rows, no pending items) and columns |
| S19 | https://docs.variational.io/variational-protocol/key-concepts/variational-oracle | The oracle uses a weighted combination of prices on different exchanges |
| S20 | https://docs.variational.io/omni/trading/market-limit-and-trigger-orders | Market/limit/trigger semantics, all-or-nothing limits, 0.1 s checks, 120-day expiry |
| S21 | https://docs.variational.io/omni/trading/slippage | Slippage limits measured against mark price |
| S22 | https://docs.variational.io/omni/trading/take-profit-and-stop-loss | TP/SL triggers, auto-resize, 0.1 s checks, 120-day expiry |
| S23 | https://docs.variational.io/omni/trading/fees | No trading fees, $0.1 transfer fee, liquidation penalty, spread-based revenue |
| S24 | https://docs.variational.io/omni/the-omni-liquidity-provider-olp | OLP is counterparty to all trades, prices from CEX/DEX/TradFi data, hedges on external venues, per-user settlement pool with OLP |
| S25 | https://docs.variational.io/omni/trading/leverage | Leverage = 1/IM%, MM ≈ half of IM |
| S26 | https://docs.variational.io/omni/trading/liquidation | Partial liquidations, 0.5% penalty |
| S27 | https://docs.variational.io/omni/trading/funding-rates | Funding formula and weights, 0.00125%/h interest, 2%/h cap, 1–8 h window waterfall, $7,500 impact notional, `total_spread = base_spread + hedging_costs` |
| S28 | (merged into S24) | — |
| S29 | https://github.com/ccxt/ccxt/tree/master/python/ccxt · https://pypi.org/pypi/ccxt/json | No Variational module in ccxt; ccxt 4.5.85 (2026-10-01) |
| S30 | https://docs.variational.io/more/getting-help-support | Support channels (Help Center, in-app), up to 24 h response |
| S31 | https://docs.variational.io/pro/about-pro | "Variational Pro is currently not live"; Pro is the institutional RFQ product with API access for market makers |
| S32 | https://api.github.com/orgs/variational-research/repos | The org's only public repos are the legacy SDK and a `reqwest` fork |
| S33 | https://docs.variational.io/omni/trading/automatic-deleveraging-counterparty-liquidation | When OLP is liquidated, user positions are force-closed at the settlement price plus a liquidation reward; shown as "counterparty liquidation" |
| S34 | https://www.coingecko.com/en/exchanges/variational-omni (**third-party, not official**) | Displayed funding BTC 0.007%, ETH 0.006%, SOL 0.010%, with no unit or interval stated. Used only as corroboration for the annualisation hypothesis. |
| — | `GET https://omni-client-api.prod.ap-northeast-1.variational.io/metadata/stats` (anonymous calls at 11:43, 11:49 and 18:50–18:52 UTC, 2026-10-09; 5 calls in total) | Observed only (**UNVERIFIED**): 569 listings including 14 swaps, Cloudflare cache headers and `SIN` edge, gzip/br support, no rate-limit headers, `quotes.base` field, `base_spread_bps` ≈ `quotes.base` width, funding value distribution and extremes, zero funding on swaps and many TradFi perps, interval changes, mark vs quote gap, ticker formats, `LIT` not listed |

## Verification log

### First pass (2026-10-09, about 11:40–12:00 UTC)

Independent fact-check on 2026-10-09. Every docs page was fetched as raw markdown (`<page>.md`) with `curl`, not through a summariser, so all quotes were checked word for word.

| What was checked | Against | Result / change |
|---|---|---|
| Trading API not available; read-only endpoint, base URL, fields, rate limits, 600 s cache, string numbers, funding "decimal" | S1 (`api.md`) | **Confirmed.** Added the docs' BTC sample (`0.037347` on 8 h) as more evidence on annualisation, and noted that `num_markets` is documented as perps only but counts swaps too. |
| Help-center statements | S2 (WebFetch) | **Confirmed.** Added "tiered permissions based on your platform activity". |
| Roadmap items | S3 | **Confirmed** "Enable API trading" unchecked and read-only API checked. Added "Partial fills of limit orders" unchecked as support for the all-or-nothing claim. |
| RFQ flow, last look, no order book; indicative vs firm quotes | S4, S5 | **Confirmed.** |
| ToS bot, data-mining and unauthorised-connection clauses | S6 (full text) | **Confirmed.** Made the citation precise (§4.A.iii(2), iv, v; last updated 2026-09-11). |
| Docs index has no other API or WS page | S7 | **Confirmed.** Found an extra page, "About Pro" (S31): Pro is "currently not live". Added it as context for the legacy SDK. |
| Official links, private beta, testnet app | S8, S15 | **Confirmed.** |
| SDK version, upload date, Python requirement, README key notice | S9 (PyPI JSON) | **Confirmed** 0.6.0, 2025-02-28, `>=3.11`. |
| SDK signing scheme, headers, base URLs, endpoint set, rate-limit header | S10 (`auth.py`, `client.py` raw source; GitHub API) | **Confirmed** word for word, plus push date 2025-06-10, not archived. **New:** `api.variational.io` and `api.testnet.variational.io` have no A records (public DNS). Replaced "we did not call those hosts" with that finding. |
| Old doc URLs | HTTP status checks | **Confirmed:** `/for-developers/api` redirects to S1; `/endpoints`, `/pagination`, `/rate-limits`, `/authentication` return 404. |
| Order types, 0.1 s checks, 120-day expiry, reduce-only, slippage vs mark | S15, S20, S21, S22 | **Confirmed.** Reworded "fills at OLP's firm quote" to the docs' own wording. Labelled the post-only remark as our inference. |
| 429 strike ladder and risk-check names | S17 | **Confirmed.** "Likely the future API too" was speculation; it is now marked **UNVERIFIED**. |
| Funding formula, weights, 2%/h cap, window waterfall, $7,500 impact notional | S27 | **Confirmed.** Added the weight formula. |
| TradFi funding, dividend procedure | S11 | **Confirmed.** Added the exact adjusted formula, the dividend timetable, and the off-hours index "Fixed Mode" (new gotcha). |
| Pre-IPO fixed funding; annualisation arithmetic | S13; own maths | **Confirmed** 0.005%/8 h × 3 × 365 = 0.05475 and 0.00125%/h × 8760 = 0.1095. Still **UNVERIFIED** as an API contract. |
| Swap funding, closed hours, tickers | S14 + live call | **Confirmed.** **New:** swaps are isolated-only, their long/short rates are only shown in the app, and the API returns `funding_rate = "0"` for all 14 swaps. Also new: the docs name swaps `XAU`/`US500`/`USOIL` while the API uses `XAUS`/`US500S`/`USOILP`, and bare `XAU`/`US500` are perps (collision gotcha). |
| Fees, transfer fee, liquidation penalty | S12, S15, S23, S26 | **Confirmed.** Added the UI's own half-spread definition (S15). |
| Leverage 1–50x, IM/MM, isolated margin | S15, S16, S25 | **Confirmed.** |
| Sub-accounts "one portfolio per connected wallet" | S15, S24 | The docs never say "one per wallet". **Reworded** to "multiple portfolios or sub-accounts per wallet are not documented". |
| CSV export limits and columns | S18 | **Confirmed.** |
| OLP sole counterparty, hedging, oracle | S12, S19, S24 | **Confirmed.** Merged duplicate source S28 into S24. |
| ccxt has no Variational; ccxt version | GitHub contents API listing of `python/ccxt` (no match among 112 entries), raw-file 404s with a `hyperliquid.py` 200 control, README grep, PyPI JSON | **Confirmed.** Added ccxt 4.5.85's upload date (2026-10-01). |
| Other official SDKs | GitHub org repo list (S32) | Only the legacy SDK and a `reqwest` fork. No Omni SDK. |
| Trading API launched since the docs were written? | WebSearch (press and third-party coverage) | No launch found. Coverage describes the API as upcoming in 2026. Not cited as a source. |
| Status page | DNS/HTTP probe of `status.variational.io` | Does not resolve. "Not documented" stands. |
| Observed endpoint behaviour | One more anonymous `GET /metadata/stats` at 11:49 UTC | Re-confirmed: 569 listings, 14 swaps, Cloudflare `s-maxage=60, max-age=30`, ~290 KB, `quotes.base`, `size_1m` on 18, interval counts, `LIT` absent (`LITE` is Lumentum). **New:** no rate-limit headers; quote ages 43–101 s; the quote-less listing is the swap `USFNGS` while closed; mark vs $1k-mid gap has a median of ~35 bps (new gotcha). Updated the funding-value count. |
| `funding_rate` period | Docs, Allium docs, web search | No official statement found. A third-party aggregator search snippet looked consistent with annualisation but could not be fetched (HTTP 429), so it was **not** used. Stays **UNVERIFIED**. |

### Second pass (2026-10-09, 18:40–19:00 UTC, independent skeptic re-check)

All 23 cited docs pages and `llms.txt` were re-downloaded as raw markdown and byte-compared with the first pass's copies. **All are unchanged.** Every claim below was re-read against the fresh text, not against the first pass's notes.

| What was checked | Against | Result / change |
|---|---|---|
| Verdict: trading API "still in development, and is not yet available to any users"; read-only base URL, endpoint, both rate limits, 600 s cache, string numbers, funding "decimals", optional fields | S1 (`api.md`, fresh) | **Confirmed** word for word. Verdict `read-only` stands. |
| Help-center article | S2 (raw HTML) | **Confirmed.** It links the same typeform. Page metadata says last updated 2026-09-29. Added that date. |
| Roadmap: "Enable API trading" and "Partial fills of limit orders" unchecked | S3 | **Confirmed.** |
| Launch since the docs were written? | WebSearch (two queries) | No launch announcement found. Third-party coverage still calls the API upcoming. |
| ToS clauses | S6 (fresh, byte-identical, last updated 2026-09-11) | **Confirmed.** **Added** §4.A.ii(iii) ("botting" as a prohibited commercial use), and said explicitly that treating polling of the documented read-only endpoint as authorised is our inference. |
| Auth: no auth on read-only; trading auth not documented; legacy HMAC scheme and headers | S1; S10 raw `auth.py` and `client.py` | **Confirmed.** **New:** the legacy `Client` defaults to `retry_rate_limits=True` (auto-retry on 429). Added it to the SDK section and Gotchas, because the 429 strike ladder ends in a 24 h ban. |
| Legacy API hosts offline | `Resolve-DnsName` against 8.8.8.8 and 1.1.1.1 | **Confirmed:** `api.variational.io`, `api.testnet.variational.io` and `status.variational.io` return only an SOA (no A record). The read-only host resolves to 104.18.22.115 and 104.18.23.115. |
| SDK version, dates, Python requirement, README key notice | S9 (PyPI JSON, fresh) | **Confirmed** 0.6.0 (2025-02-28), `>=3.11`, "API key generation is currently unavailable". |
| No ccxt module; ccxt version | S29 (raw-file 404 for `variational.py` and `variational.ts`, `hyperliquid.py` 200 control, 112-entry directory listing, README grep = 0) | **Confirmed.** ccxt 4.5.85, uploaded 2026-10-01T06:38 UTC. |
| Org repos | S32 | **Confirmed:** only the legacy SDK and a `reqwest` fork. |
| 429 strike ladder and risk-check names | S17 | **Confirmed.** Added that `GlobalConfigsCheck` points users to Discord, and listed Discord plus the Telegram listing channel in Official sources [S8]. |
| Order types, all-or-nothing limits, 0.1 s checks, 120-day expiry, reduce-only, slippage vs mark, TP/SL trigger basis | S15, S20, S21, S22 | **Confirmed.** |
| RFQ flow (OLP last look, then the user's slippage check), indicative vs firm quotes, OLP sole counterparty, hedging, per-user settlement pool | S4, S5, S12, S24 | **Confirmed.** |
| Funding formula, 2%/h cap, window waterfall, impact notional | S27 | **Confirmed.** **New:** the same page defines `total_spread = base_spread + hedging_costs`. Together with an observation that `base_spread_bps` ≈ the width of `quotes.base` and is about 1.67× narrower than the `size_1k` width, this led to a **correction in Fees**: the doc had suggested `base_spread_bps` as a cost input, and it now says not to use it. Added a "Spread field" row and Gotcha 19. |
| TradFi perps: symbols, adjusted funding, dividend timetable (ET) | S11 | **Confirmed.** **Corrected** Gotcha 9: commodity perps use an EWMA of an "Impact Mid Price derived from the orderbook" with capped movement. The docs do not say "their own book", and Omni has none. Also noted EWMA smoothing in pre-market, after-hours and overnight sessions. |
| Pre-IPO fixed 0.005%/8 h; swaps funding, tripled days, closed hours, isolated-only | S13, S14 | **Confirmed.** Made the swap margin wording precise: isolated only "until 24/7 trading is available". |
| Fees, transfer fee, liquidation penalty, leverage, margin | S15, S16, S23, S25, S26 | **Confirmed.** |
| ADL / counterparty liquidation | S33 (docs page not cited before) | **Gap filled:** added Gotcha 18 and Open question 13. |
| Sub-accounts | Docs index, getting-started page, WebSearch | Still **Not documented**. |
| Status page | WebSearch | None found (only unrelated "Omni" products). "Not documented" stands. |
| `funding_rate` period | Live call at 18:50 UTC; S34 (CoinGecko, third-party) | Still **UNVERIFIED**, but with more evidence: `KAIA` at −43.227338 on a 1 h interval is impossible per interval and is −0.49%/h if annualised. CoinGecko's displayed BTC, ETH and SOL rates match raw value ÷ 1095. Added this to Gotcha 2 and kept the UNVERIFIED label. |
| Observed endpoint behaviour | 3 more anonymous calls at 18:50–18:52 UTC (well inside 10 per 10 s) | Re-confirmed 569 listings, 14 swaps, `num_markets` = 569, Cloudflare `s-maxage=60, max-age=30`, no rate-limit headers, `LIT` absent (`LITE` = Lumentum Holdings). **New:** gzip and br supported (about 68 KB on the wire); `CF-RAY` edge `SIN`; `KAIA` moved to a 1 h interval (3600 s count 1 → 2); 81–97 non-swap TradFi perps also report funding `"0"` (so zero is not a swap marker); quote ages 48–106 s; `quotes.base` = `size_1k` on 68–72 listings; `USFNGS` had quotes while its market was open. Updated the Environments, Market data, Funding, Latency and Gotchas sections. |
| Template conformance | Task template | Renamed the Sources heading to the template form. All required sections are present. |
