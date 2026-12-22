# OKX — API research

> Researched 2026-10-09 for Phase 1. Every trading-safety claim cites a source; anything not confirmed in official docs is marked **UNVERIFIED**.

Reference tags such as [S14] point to the numbered list in **Sources** at the bottom. All of them are official OKX pages unless the list says otherwise. The OKX v5 reference is one very long page (`https://www.okx.com/docs-v5/en/`). Each `#anchor` in the Sources list is a section of that page.

"Observed" means we saw it in an anonymous public market-data call (`GET https://openapi.okx.com/api/v5/public/instruments?...`, no API key) on 2026-10-09, re-checked on 2026-10-10. That is real venue behaviour, but it is not a documented contract, so it is also marked **UNVERIFIED**.

The changelog's newest dated entry is 2026-09-30, and it has an "Upcoming changes" block that was also updated on 2026-09-30, so the docs are current [S63].

Two independent fact-checks (2026-10-09 and 2026-10-10) re-read every safety-relevant claim against the live docs, the released SDK packages and public market data. What changed is listed in the **Verification log** at the end.

---

## Verdict — usable public trading API? **full**

OKX has a complete, documented public trading API (**v5**). One REST and WebSocket specification covers spot, margin, perpetual swaps, expiry futures, options and event contracts. The product is chosen with `instType` (`SPOT`, `MARGIN`, `SWAP`, `FUTURES`, `OPTION`, `EVENTS`) [S15]. Everything this terminal needs is documented:

- **Market data:** instrument rules (`tickSz`, `lotSz`, `minSz`, `ctVal`, `lever`, price-limit bands, upcoming rule changes), order books (400 levels, snapshot plus incremental with `seqId`/`prevSeqId`), trades, candles from 1s to 3M, and funding (current, predicted and history).
- **Trading:** `post_only` order type, `reduceOnly`, client order IDs (`clOrdId`), amend, cancel, batch place, cancel and amend (20 per request), an `expTime` request deadline, and a **Cancel All After** dead-man timer.
- **Private streams:** orders, fills (VIP4+ only), positions, account and balance_and_position.
- **Testing:** a **Demo Trading** environment that uses the same REST host with an `x-simulated-trading: 1` header, separate `wspap.okx.com` WebSockets and separate demo API keys [S11].

**Sub-accounts work by giving each sub-account its own API key.** There is no per-request sub-account parameter. Rate limits are counted per User ID, and each sub-account has its own User ID [S14].

Design items that need care (details in **Gotchas**):

1. **There is no general "cancel all orders" endpoint.** `mass-cancel` covers only MMP options orders [S23]. Our kill switch must list open orders and batch-cancel them. Cancel All After is the backstop [S24].
2. **Perp sizes are in contracts.** One contract is worth `ctVal` units of the base currency (0.01 BTC for BTC-USDT-SWAP, as documented and observed) [S15][S85].
3. **The order-book `checksum` is deprecated and is now always 0.** Use `seqId`/`prevSeqId` [S70][S38].
4. **WebSocket order operations use an integer `instIdCode`, not `instId`.** The code can differ between production and demo [S33][S15][S73].
5. **Self-trade prevention is mandatory across the master account and all its sub-accounts** [S17]. A grid sub-account and an arb sub-account can never trade with each other.

---

## Official sources — docs, API reference, SDKs, status page, changelog URLs

| What | URL | Notes |
|---|---|---|
| API v5 reference (single page) | https://www.okx.com/docs-v5/en/ | [S1]–[S62] |
| Best-practice guide | https://www.okx.com/docs-v5/trick_en/ | [S74] |
| Changelog (incl. "Upcoming changes") | https://www.okx.com/docs-v5/log_en/ | [S63]. Newest entry 2026-09-30 |
| US & AU docs (us.okx.com users) | https://app.okx.com/docs-v5/en/ | [S78]. Reviewed only for REST/WS URLs (see Environments) |
| EU docs (eea.okx.com users) | https://my.okx.com/docs-v5/en/ | [S78]. Reviewed only for REST/WS URLs (see Environments) |
| API key management (web) | https://www.okx.com/account/my-api | Linked from [S2] |
| Status page (web) | https://www.okx.com/status | [S76] |
| Status API | `GET /api/v5/system/status`, WS channel `status` | [S61] |
| Trading-server migration notice | https://www.okx.com/help/okx-trading-server-migration-announcement-hong-kong-tokyo | [S75] |
| Demo trading help | https://www.okx.com/help/how-to-use-demo-trading | [S77] |
| Python SDK (linked from docs) | https://pypi.org/project/python-okx/ and https://github.com/okxapi/python-okx | [S79][S80] |
| Market-maker sample (linked from docs) | https://github.com/okxapi/okx-sample-market-maker | [S81]. **Dead link:** GitHub returns 404 on 2026-10-09, and `python-okx` is the only public repo under `okxapi` |
| OKX API Agreement | https://www.okx.com/help/okx-api-agreement | The docs say continued API use counts as accepting it [S1]. The owner should read it. Not reviewed here |

---

## Products & symbols — perp/spot, native symbol format, mapping to our normalised format (`SOL-PERP`, `LIT/USDC`)

**Native IDs (`instId`)** [S12][S15]:

| Product | `instType` | `instId` format | Example |
|---|---|---|---|
| Spot | `SPOT` | `BASE-QUOTE` | `LIT-USDC`, `BTC-USDT` |
| Spot margin | `MARGIN` | same as spot | `BTC-USDT` (trade with `tdMode` `cross`/`isolated`) |
| USDT-margined perp (linear) | `SWAP` | `BASE-USDT-SWAP` | `SOL-USDT-SWAP` |
| USDC-margined perp (linear) | `SWAP` | `BASE-USDC-SWAP` | `BTC-USDC-SWAP` (format from the docs table only; **none listed**, see below) |
| Coin-margined perp (inverse) | `SWAP` | `BASE-USD-SWAP` | `BTC-USD-SWAP` (`ctVal` is in USD, 100 USD for BTC-USD-SWAP per [S15]) |
| USD-margined (USDⓈ) perp | `SWAP` | `BASE-USD_UM-SWAP` | `BTC-USD_UM-SWAP` (format from the docs table only; **none listed**, see below) |
| Expiry futures | `FUTURES` | `BASE-QUOTE-YYMMDD` | `BTC-USDT-250808` |

The docs table explains how `uly`, `instFamily`, `settleCcy` and `instId` relate [S12]. **Observed 2026-10-09 (UNVERIFIED as permanent) [S85]:** `GET /public/instruments?instType=SWAP` returned 500 swaps. 485 settle in USDT and 15 are coin-margined (`-USD-SWAP`). There were **no** USDC-margined or `USD_UM` swaps: `BTC-USDC-SWAP` and `BTC-USD_UM-SWAP` return `51001`, and `instFamily=BTC-USDC` returns `51000`. The USDC/USD_UM rows above are formats the docs describe, not products we can trade today. For perps, `instFamily` is the `instId` without `-SWAP` (for example `BTC-USDT`). Each instrument also has an integer **`instIdCode`**. WebSocket order operations and SBE need it [S15][S33].

**Mapping to our normalised format** (decided in `docs/DECISIONS.md` D-027; USDT default confirmed by the owner 2026-10-10)

| Ours | OKX | Rule |
|---|---|---|
| `SOL-PERP` | `SOL-USDT-SWAP` | Default: USDT-margined linear swap (D-027 fixes the settle currency to USDT on OKX, because `X-PERP` alone would be ambiguous). `SOL-USDC-SWAP` does **not** exist (observed error 51001 on 2026-10-09, **UNVERIFIED** as permanent) [S85]. Today the only live alternatives are coin-margined (`SOL-USD-SWAP`), which are **not representable yet**; the docs also describe USDC and USD_UM formats that are not currently listed. |
| `LIT/USDC` | `LIT-USDC` | Spot: replace `/` with `-`. Observed `live` on 2026-10-09 [S85]. |
| `LIT/USD` | `LIT-USDC` + `tradeQuoteCcy=USD` | OKX merged the USD and USDC spot books. Crypto-USD spot IDs were delisted and are not mapped [S67]. |

Reverse mapping: a `SPOT` `A-B` becomes `A/B`. A `SWAP` `A-USDT-SWAP` becomes `A-PERP`. Any other swap (coin-margined `-USD-SWAP`, and USDC or USD_UM swaps if they appear) is **not representable yet**: the adapter leaves it out of `get_markets()`, raises "unknown symbol" for it, and never falls back to the USDT swap. A `BASE-QUOTE-PERP` form is reserved for such markets and needs its own decision first (D-027). The `ctVal` contract-size conversion stays inside the adapter. For FUTURES, OPTION and EVENTS: out of scope for now.

---

## Environments — mainnet/testnet REST + WS URLs, how to get testnet funds

| | REST | WS public | WS private | WS business |
|---|---|---|---|---|
| **Production (global)** | `https://openapi.okx.com` | `wss://ws.okx.com/ws/v5/public` | `wss://ws.okx.com/ws/v5/private` | `wss://ws.okx.com/ws/v5/business` |
| **Demo trading** | `https://openapi.okx.com` **+ header `x-simulated-trading: 1`** | `wss://wspap.okx.com/ws/v5/public` | `wss://wspap.okx.com/ws/v5/private` | `wss://wspap.okx.com/ws/v5/business` |
| **US & AU production** (app.okx.com accounts) | `https://us.okx.com` | `wss://wsus.okx.com/ws/v5/public` | `wss://wsus.okx.com/ws/v5/private` | `wss://wsus.okx.com/ws/v5/business` |
| **US & AU demo** | `https://us.okx.com` + `x-simulated-trading: 1` | `wss://wsuspap.okx.com/ws/v5/public` | `wss://wsuspap.okx.com/ws/v5/private` | `wss://wsuspap.okx.com/ws/v5/business` |
| **EEA production** (my.okx.com accounts) | `https://eea.okx.com` | `wss://wseea.okx.com/ws/v5/public` | `wss://wseea.okx.com/ws/v5/private` | `wss://wseea.okx.com/ws/v5/business` |
| **EEA demo** | `https://eea.okx.com` + `x-simulated-trading: 1` | `wss://wseeapap.okx.com/ws/v5/public` | `wss://wseeapap.okx.com/ws/v5/private` | `wss://wseeapap.okx.com/ws/v5/business` |

Sources: global [S10][S11]; US/AU and EEA rows from the regional docs [S78]. We read the regional docs **only for these URLs**. Product lists, rules and limits there may differ and were not reviewed.

- **New REST host.** `openapi.okx.com` became the recommended REST host on 2026-05-20. `www.okx.com` "will continue to work and will not be deprecated" [S72].
- **Regional hosts.** `openapi.okx.com` **does not work** for US & AU users, who must use `us.okx.com`, or for EU users, who must use `eea.okx.com` [S1]. The changelog also names `tr.okx.com` as a regional domain [S72]; its WS URLs were not checked. **Which OKX entity the owner is registered with is an open question.** The host set must be one config value per account, never mixed.
- **Port 8443 ends on 2026-10-31.** WebSocket connections on port 8443 stop working then. Use the default port 443 (no `:8443` in the URL) [S64].
- **Which socket carries what.** Candles (`candle*`) and `trades-all` live on **business** [S39][S40]. Books, trades, tickers, funding, mark price, instruments and status live on **public**. Orders, fills, positions, account and WS order entry live on **private** [S31][S57][S33]. A wrong path returns an error. `64001` means the channel has moved to `/business`. `64002` means the channel is not supported on `/business`. `60008` means the endpoint does not support that channel [S62].
- **SBE.** The binary market-data feed is `wss://ws.okx.com/ws/v5/public-sbe` (demo: `wspap`). It needs a login, which is done with headers on the HTTP upgrade. Its `bbo-tbt` is open to **any fee tier**. Its `trades` and `books-l2-tbt` need **VIP4+** in live and VIP1+ in demo [S65b]. SBE order entry (`/ws/v5/trade-sbe`) and private data (`/ws/v5/private-sbe`) are planned for demo in early November 2026 and production in early December 2026 [S65]. We do not need SBE now.

**Demo keys and funds**

- **Getting a key.** Log in, then go to Trade → Demo Trading → Personal Center → Demo Trading API → Create Demo Trading API Key [S11].
- **Keys are environment-specific.** A key from the wrong environment fails with `50101 APIKey does not match current environment` [S62]. Demo keys do not expire [S2].
- **Some functions are missing.** Withdraw, deposit and purchase/redemption are not supported in demo [S11].
- **Funds.** Demo accounts start with a virtual balance. You can reset it on the web or app after closing all positions and cancelling all orders [S77].
- **Topping up by API.** `POST /api/v5/account/demo-adjust-balance` works in demo only. It can raise BTC, ETH, USDT or OKB balances. Increases are limited to **3 requests per user per day** (reset 00:00 UTC). Per-request maximums are BTC 1, ETH 1, USDT 5000, OKB 100 [S56].
- **Sub-accounts.** They cannot be created in demo mode. Ones created in live mode can be used in demo [S77].
- **Separate market data.** The demo help page says "The demo trading mode and live trading are completely separate". It also says market data "can't be used as a reference across the two" and that demo price moves are unrelated to live market conditions [S77]. The same page also mentions "real-time market data", so it contradicts itself. **Never use demo books or prices as live market data.** How far they diverge in practice is **UNVERIFIED**.
- **`instIdCode` differs.** The docs say it can differ between production and demo [S15]. Observed on 2026-10-09 and again on 2026-10-10 for `SOL-USDT-SWAP`: production `10530`, demo `2021032621933942` [S85] (**UNVERIFIED** as stable).
- **Other instrument rules differ too.** Observed on 2026-10-10 for `SOL-USDT-SWAP`: `lever` is 100 in production but 50 in demo, and `maxMktSz` is 39000 in production but 10000 in demo. `tickSz`, `lotSz`, `minSz` and `ctVal` matched [S85] (**UNVERIFIED** as stable). Always load instruments from the environment you trade in, never mix the two caches.

---

## Authentication — key type, signing scheme, API/agent keys, can keys be trade-only with withdrawals disabled? IP whitelist?

- **Key material:** API key, secret key and **passphrase**. The passphrase is chosen by the user at creation. OKX stores only a salted hash and cannot recover it. Lose it and you must make a new key [S2].
- **REST headers:** `OK-ACCESS-KEY`, `OK-ACCESS-SIGN`, `OK-ACCESS-TIMESTAMP` and `OK-ACCESS-PASSPHRASE`, plus `Content-Type: application/json` [S3].
- **REST signature:** `Base64(HMAC_SHA256(secret, timestamp + METHOD + requestPath + body))` [S3].
  - `timestamp` is ISO-8601 UTC with milliseconds, e.g. `2020-12-08T09:08:57.715Z`.
  - `METHOD` is upper-case.
  - GET query parameters belong to `requestPath`, not `body`.
  - Requests more than **30 s** off server time are rejected with `50102`. The docs advise syncing with `GET /api/v5/public/time` [S3][S49].
- **WS login:** `{"op":"login","args":[{"apiKey","passphrase","timestamp","sign"}]}` [S6].
  - `timestamp` here is **Unix seconds** (REST uses ISO milliseconds).
  - `sign = Base64(HMAC_SHA256(secret, timestamp + "GET" + "/users/self/verify"))`.
  - The login expires 30 s after its timestamp. Failure returns `60009` [S6].
- **Permissions:** `Read`, `Trade` and `Withdraw`. A key can hold one or more [S2]. **Trade-only with withdrawals disabled is supported:** create the key with Read + Trade only.
  - Note: `Trade` also covers "funding transfer" and settings changes [S2].
  - `GET /api/v5/account/config` returns the calling key's `perm` (`read_only`/`trade`/`withdraw`) and bound `ip` list [S53]. The adapter can refuse to start if `withdraw` is present or `ip` is empty.
- **IP whitelist:** up to **20 IPs** per key, IPv4/IPv6 and CIDR segments [S2]. A key **without** an IP binding that has `trade` or `withdraw` permission **expires after 14 days of inactivity**. For WS, only the login counts as use [S2]. Binding the VPS IP satisfies our safety rule and also stops expiry. A request from an unlisted IP gets `50110` [S62].
- **KYC Level 2 is required to place orders by API** (REST and WS place/batch-place) in live trading since 2026-04-07. Otherwise orders fail with `59113` ("KYC level 2 or above is required for placing orders"). Demo is not affected [S92]. Note that the API reference's error table shows a different, older `59113` text about margin in restricted regions [S62]. Expect the code, not a specific message.
  - `GET /api/v5/account/config` returns `kycLv` (0 to 3). For a sub-account key it is the **master account's** KYC level [S53]. The adapter can check `kycLv ≥ 2` at startup in live mode instead of discovering the problem on the first order.
- **Agent / sub-keys:** OKX has no separate "agent key" concept like a DEX API wallet. Sub-account keys are ordinary keys owned by the sub-account (see below). The docs' "Agent" tab is the **OKX Agent Trade Kit**, an MCP/CLI tool for AI assistants that uses the same ordinary API keys [S90]. It is not relevant to this terminal.
- **Optional request deadline:** `expTime` (Unix ms) makes OKX drop a place or amend request (single or batch) that arrives late. It is a header on REST and a top-level message field on WS [S13]. This is useful for latency-sensitive strategies.

---

## Sub-accounts — support, how to select one per request

- **Supported.** Each sub-account has its **own UID** [S14][S58].
- **Selecting one:** there is **no per-request sub-account parameter** on trading endpoints. The place-order parameters have no `subAcct` field [S17]. **You act as a sub-account by signing with that sub-account's own API key.** The adapter therefore holds one credential set (key, secret, passphrase) per sub-account.
- **Keys** are created by the master on the web, or by `POST /api/v5/users/subaccount/apikey` [S59]:
  - `perm`: `read_only` or `trade`. **The API cannot create a withdraw permission.**
  - `ip`: up to 20 addresses.
  - The master's own key must be IP-bound to call it. Limit: 1 request/s.
- **Master-only helpers:**
  - `GET /api/v5/users/subaccount/list` [S58]
  - `GET /api/v5/account/subaccount/balances?subAcct=` (6 requests/2 s) [S60]
  - `POST /api/v5/asset/subaccount/transfer` (1 request/s, master only) [S60].
  - The "Only API keys with Transfer privilege can call this endpoint" wording appears on that endpoint **and** on the general funds-transfer endpoint `POST /api/v5/asset/transfer` (2 requests/s per currency) [S60][S87]. "Transfer privilege" is not one of the three documented key permissions; the Trade permission's description includes "funding transfer" [S2]. See **Open questions**.
  - "Sub-account can transfer out to master account by default." Transfers between sub-accounts need the master to grant it first [S87]. So a sub-account's Trade key can probably move funds to the master (**UNVERIFIED** in practice). It cannot withdraw.
- **Rate limits are per sub-account**, because they are per User ID [S14]. There is also a **sub-account order cap** (next section).
- **Sharing:** self-trade prevention is enforced at master-account level across the master and all sub-accounts [S17]. Whether the fee tier is shared is **UNVERIFIED** (see Fees). Nothing else is documented as shared.
- **Demo:** sub-accounts cannot be created in demo, but live-created ones can be used there [S77].

---

## Rate limits — exact budget model, weights, WS limits, what happens on breach

**Model** [S14]:

- Private REST is limited per **User ID** (each sub-account is separate). Public REST is limited per **IP**. WS login and subscribe are limited per **connection**. WS order management is limited per **User ID**.
- **Order limits:** place, amend and cancel are counted **per instrument (`instId`)**, and options per instrument family.
  - Place, amend and cancel have **independent** budgets.
  - REST and WS **share** the budget.
  - Batch endpoints have their own per-order budget. A batch holding one order counts as a single-order call.
- **Each order can have at most 3 amends in flight.** A fourth is rejected with `51513`.
- **Sub-account order cap:** **1000 new + amend order requests per 2 s per sub-account.** It covers REST and WS place/amend, single and batch. Each order in a batch counts. The cap applies **alongside** the per-instrument limits. Breach returns `50061`.
  - The fill-ratio uplift is "only applicable to >= VIP5 customers". Tiers run from 1,000 to 10,000 per 2 s, recalculated daily at 08:00 UTC. The master trading account counts as a sub-account here.
  - Block trading, spread trading, MMP and **spot/margin orders are exempt** from this cap.
  - `GET /api/v5/trade/account-rate-limit` (1 request/s) reports the current cap [S25].
- **On breach:** error **`50011`**, returned as HTTP 200 "Rate limit reached…" or HTTP 429 "Too Many Requests" [S14][S62]. WS can return `60014 Requests too frequent` [S62].
  - **HTTP 429 is not always our rate limit.** `50013` "Systems are busy. Please try again later." also comes with HTTP 429 [S62]. Decide by the `code`, not the HTTP status: `50011`/`50061` mean slow down our buckets, `50013` means OKX is overloaded (back off and retry, but do not shrink our budget).
  - Ban or penalty escalation: **Not documented.**
  - **No rate-limit response headers are documented**, so the adapter must keep its own token buckets.

**Per-endpoint limits we will use** (requests per 2 s unless noted):

| Endpoint | Limit | Rule | Src |
|---|---|---|---|
| `POST /api/v5/trade/order` (and WS `order`) | 60 | User ID + instId | [S17][S33] |
| `POST /api/v5/trade/batch-orders` (and WS `batch-orders`) | 300 **orders**, max 20 per request | User ID + instId | [S18] |
| `POST /api/v5/trade/cancel-order` (and WS) | 60 | User ID + instId | [S19][S33] |
| `POST /api/v5/trade/cancel-batch-orders` | 300 orders, max 20 per request | User ID + instId | [S20] |
| `POST /api/v5/trade/amend-order` (and WS) | 60 | User ID + instId | [S21][S33] |
| `POST /api/v5/trade/amend-batch-orders` | 300 orders, max 20 per request | User ID + instId | [S22] |
| `POST /api/v5/trade/cancel-all-after` | **1 per second** | User ID + tag | [S24] |
| `GET /api/v5/trade/order` | 60 | User ID + instId | [S26] |
| `GET /api/v5/trade/orders-pending` | 60 | User ID | [S27] |
| `GET /api/v5/trade/orders-history` | 40 | User ID | [S28] |
| `GET /api/v5/trade/fills` | 60 | User ID | [S29] |
| `GET /api/v5/trade/fills-history` | 10 | User ID | [S30] |
| `GET /api/v5/account/balance` | 10 | User ID | [S50] |
| `GET /api/v5/account/positions` | 10 | User ID | [S51] |
| `GET /api/v5/account/bills` | **5 per second** | User ID | [S52] |
| `GET /api/v5/account/config` | 5 | User ID | [S53] |
| `POST /api/v5/account/set-leverage` | 20 | User ID | [S54] |
| `GET /api/v5/account/trade-fee` | 5 | User ID | [S55] |
| `GET /api/v5/account/instruments` | 20 | User ID + instType | [S16] |
| `GET /api/v5/public/instruments` | 20 | IP + instType | [S15] |
| `GET /api/v5/market/books` | 40 | IP | [S34] |
| `GET /api/v5/market/books-full` | 10 | IP | [S34] |
| `GET /api/v5/market/candles` | 40 | IP | [S35] |
| `GET /api/v5/market/history-candles` | 20 | IP | [S35] |
| `GET /api/v5/market/trades` | 100 | IP | [S36] |
| `GET /api/v5/market/history-trades` | 20 | IP | [S36] |
| `GET /api/v5/market/ticker`, `/tickers` | 20 | IP | [S37] |
| `GET /api/v5/public/funding-rate` | 10 | IP + instId | [S42] |
| `GET /api/v5/public/funding-rate-history` | 10 | IP + instId | [S43] |
| `GET /api/v5/public/mark-price` | 10 | IP + instId | [S46] |
| `GET /api/v5/public/position-tiers` | 10 | IP | [S48] |
| `GET /api/v5/public/price-limit` | 20 | IP | [S47] |
| `GET /api/v5/public/time` | 10 | IP | [S49] |
| `GET /api/v5/system/status` | **1 per 5 s** | — | [S61] |

**WebSocket limits** [S4][S5][S7]:

- New connections: **3 per second per IP**.
- `subscribe`/`unsubscribe`/`login` requests: **480 per connection per hour**.
- One subscribe message can carry many `args`, up to **64 KB** total.
- An idle connection, with no subscription or no data for **30 s**, is closed.
- Private channels `orders`, `account`, `positions`, `balance_and_position`, `liquidation-warning` and `account-greeks` are capped at **30 connections per channel per sub-account**. Breach sends a `channel-conn-count-error` event. WS order operations are not affected.
- The docs advise keeping fewer than 30 deep-book (50/400-level) channels per connection [S38].
- **`fills` channel:** a future cap of **20 connections per sub-account** is announced [S32].

**Exchange-level order caps** [S12]:

- **500 pending orders per instrument.** Limit, post-only and the others all count.
- **4,000 pending orders in total.**
- A taker that would match more than 1,000 maker orders is cancelled for the remainder.

These caps bound how many rungs a grid can rest.

---

## Market data (REST) — instruments/metadata, order book, trades, candles + supported timeframes, funding (current + history)

| Need | Endpoint | Notes |
|---|---|---|
| Instruments / metadata | `GET /api/v5/public/instruments?instType=SPOT\|SWAP[&instId=]` | Fields: `tickSz`, `lotSz`, `minSz`, `ctVal`, `ctMult`, `ctValCcy`, `ctType`, `settleCcy`, `lever` (max ceiling), `maxLmtSz`, `maxMktSz`, `maxLmtAmt`, `maxMktAmt`, `state`, `instIdCode`, `groupId` (fee group), `tradeQuoteCcyList`, price-limit band percentages and `upcChg` (scheduled `tickSz`/`minSz`/`maxMktSz` changes with `effTime`) [S15]. The account version `GET /api/v5/account/instruments` shows what *this* account may trade, including region-specific `tradeQuoteCcyList` [S16]. |
| Order book | `GET /api/v5/market/books?instId=&sz=` | Up to **400** levels per side. Default is 1. The server cache refreshes every 50 ms. Levels are `[px, sz, "0", numOrders]`; **`sz` is in contracts for derivatives** and base currency for spot. Includes `seqId` [S34]. `GET /api/v5/market/books-full` gives up to 5000 levels per side, refreshed every 1 s [S34]. |
| Recent trades | `GET /api/v5/market/trades?instId=&limit=` (max 500) | `GET /api/v5/market/history-trades` covers 3 months with pagination by `tradeId` or ts [S36]. |
| Candles | `GET /api/v5/market/candles?instId=&bar=&after=&before=&limit=` | Covers the **latest 1,440 bars only**, max 300 per call. Rows are `[ts,o,h,l,c,vol,volCcy,volCcyQuote,confirm]`. `vol` is in contracts for derivatives (base for spot). `volCcy` is in **base currency for derivatives** (quote for spot), and `volCcyQuote` is in quote currency, so no `ctVal` conversion is needed for volume. `confirm=1` means the candle is closed [S35]. |
| Older candles | `GET /api/v5/market/history-candles` | "Recent years"; `1s` only for the last 3 months [S35]. |
| Ticker / 24h volume | `GET /api/v5/market/ticker?instId=`, `GET /api/v5/market/tickers?instType=` | `last`, best bid/ask, `vol24h`, `volCcy24h`, `open24h` [S37]. |
| Funding (current / next) | `GET /api/v5/public/funding-rate?instId=` (`instId=ANY` returns all perps **and X-Perp FUTURES**) | `fundingRate`, `fundingTime`, `nextFundingTime`, min/max caps, `settState`, `settFundingRate`, `premium` [S42]. The docs say `ANY` covers "all perpetual and X-Perps futures contracts" [S42]. Observed 2026-10-10: 737 rows, 500 `SWAP` + 237 `FUTURES` (e.g. `XAU-USD_UM_XPERP-310502`) [S85]. **Filter on `instType == "SWAP"`** before using the list. |
| Funding history | `GET /api/v5/public/funding-rate-history?instId=&limit=` (max 400) | Up to **3 months**. Has `fundingRate` and `realizedRate` [S43]. |
| Mark price | `GET /api/v5/public/mark-price?instType=SWAP` | [S46] |
| Max leverage by size | `GET /api/v5/public/position-tiers` | [S48] |
| Price limits | `GET /api/v5/public/price-limit?instId=` | Returns `buyLmt`/`sellLmt`/`enabled` [S47]. Orders outside the band are rejected with `51006` [S62]. |

**Candle `bar` values** [S35]:

- Intraday: `1s` (history only), `1m`, `3m`, `5m`, `15m`, `30m`, `1H`, `2H`, `4H`.
- 6H and above, **UTC+8 aligned**: `6H`, `12H`, `1D`, `2D`, `3D`, `1W`, `1M`, `3M`.
- 6H and above, **UTC aligned**: `6Hutc`, `12Hutc`, `1Dutc`, `2Dutc`, `3Dutc`, `1Wutc`, `1Mutc`, `3Mutc`.

UI mapping:

| UI | OKX `bar` |
|---|---|
| 1m | `1m` |
| 15m | `15m` |
| 1h | `1H` |
| 4h | `4H` |
| 12h | `12Hutc` |
| 1d | `1Dutc` |
| 3d | `3Dutc` |
| 1w | `1Wutc` |

---

## Market data (WebSocket) — channels, subscribe message shape, ping/heartbeat, snapshot vs delta, sequence numbers + resync

**Subscribe message** (one message can carry many `args`, up to 64 KB) [S7]:

```json
{"id":"1512","op":"subscribe","args":[{"channel":"books","instId":"SOL-USDT-SWAP"}]}
```

The ack is `{"id":"1512","event":"subscribe","arg":{...},"connId":"..."}`. Errors arrive as `{"event":"error","code":"60012",...}` [S7][S38].

**Heartbeat** [S4]:

1. Start an N-second timer (N < 30) whenever a message arrives.
2. If it fires, send the **literal text `ping`**.
3. Expect the text `pong`. If none arrives within N seconds, reconnect.

For the JSON sockets the docs describe **only this text ping/pong**, so the app must do it itself. ccxt.pro's code comment agrees that OKX does not support protocol-level ping [S83]. Protocol-level ping frames (opcode 9, every 20 s) are documented only for the SBE socket [S65b].

The server sends `{"event":"notice","code":"64008"}` **60 s before a service-upgrade disconnect** on public, private and business sockets. Reconnect proactively when it arrives [S8][S71]. The overview section [S8] still says "Public and Private for now", but the 2026-06-11 changelog extends it to `/business` [S71].

**Channels we need**

| Channel | Path | Behaviour | Src |
|---|---|---|---|
| `books` | public | 400 levels: snapshot, then **incremental every 100 ms** | [S38] |
| `books5` | public | 5-level **snapshot** every 100 ms when changed | [S38] |
| `bbo-tbt` | public | 1-level snapshot every 10 ms when changed | [S38] |
| `books50-l2-tbt` / `books-l2-tbt` | public, **login + VIP4+** | 50 or 400 levels, incremental every 10 ms. Other users get `64003`. The 2026-04-07 changelog lowered both to **VIP4+** (from VIP6/VIP5). The best-practice page still says VIP5 for `books-l2-tbt`, which is **stale** [S38][S91][S74] | [S38][S91] |
| `books-rpi` | public | 400 levels, snapshot then 100 ms deltas. Merges organic and RPI (Retail Price Improvement) depth; level format is `[px, totalQty, nonRpiQty, count]`. `books-elp` is deprecated in its favour. Not needed for Phase 2 | [S38] |
| `trades` | public | Aggregated per taker order, price and source. Has `count` and `seqId` | [S40] |
| `trades-all` | **business** | One trade per message | [S40] |
| `tickers` | public | At most 1 update per 100 ms | [S41] |
| `candle1m` … `candle1Wutc` (full list below) | **business** | At most 1 push per second. Has `confirm` | [S39] |
| `funding-rate` | public | Pushed every 30–90 s | [S44] |
| `mark-price` | public | Every 200 ms on change, else every 10 s | [S46] |
| `price-limit` | public | `buyLmt`/`sellLmt` every 200 ms on change | [S47] |
| `instruments` | public | Pushes on state or rule changes. **Since 2026-09-30, pushes can be incremental.** Update the cache by `instId` and do not assume a full list | [S45][S66] |
| `status` | public | Maintenance events | [S61] |

The candle channel names are `candle3M`, `candle1M`, `candle1W`, `candle1D`, `candle2D`, `candle3D`, `candle5D`, `candle12H`, `candle6H`, `candle4H`, `candle2H`, `candle1H`, `candle30m`, `candle15m`, `candle5m`, `candle3m`, `candle1m`, `candle1s`, plus the `…utc` variants `candle3Mutc` through `candle6Hutc` [S39].

**Snapshot vs delta, sequencing and resync** [S38][S70]:

- `books`, `books-l2-tbt` and `books50-l2-tbt` push `action:"snapshot"` first, then `action:"update"` deltas.
- **`checksum` is deprecated.** Since 2026-06-23 it is fixed to `0` and **must not be used** [S70].
- Continuity check: each message's `prevSeqId` must equal the previous `seqId`. The snapshot has `prevSeqId = -1`.
  - **Heartbeat:** about every 60 s with no change, an empty update arrives with `seqId == prevSeqId`. This is normal.
  - **Reset:** after maintenance, `seqId` can drop below `prevSeqId`. This is a legitimate reset. Continue from the new numbers.
- **Resync procedure for JSON books: Not documented.** (A buffer-and-REST-snapshot procedure is documented only for the SBE `books-l2-tbt` feed [S65b].) Our plan is to drop the book, unsubscribe and resubscribe to get a fresh snapshot, and to mark the book stale in the UI meanwhile.
  - ccxt.pro, when a message's `prevSeqId` ≠ the stored `seqId` (snapshots with `-1` are skipped), deletes the local book and the subscription and rejects the waiting `watchOrderBook` call with `InvalidNonce`. The next `watchOrderBook` call then resubscribes. It does not send an explicit unsubscribe [S83].
- **Subscription conflict:** you cannot subscribe to `books-l2-tbt` together with `books50-l2-tbt`/`books` for the same instrument [S38].
- **Same data everywhere:** all connections receive the same book image and the same `seqId` sequence [S38][S74]. No update is sent if a level changes A→B→A within an interval [S74].

---

## Trading — order types, TIF incl. post-only, reduce-only, client order ids, amend, cancel, cancel-all, batch, dead-man switch / cancel-on-disconnect

**Place order:** `POST /api/v5/trade/order`, or WS `op:"order"` on `/ws/v5/private` [S17][S33].

- **Required fields:** `instId`, `tdMode`, `side`, `ordType`, `sz`.
  - `tdMode` is `cash` for spot (in Spot and Futures account modes).
  - For SWAP the REST reference's tdMode table lists **only `cross`**, and it describes `isolated` as "only applicable to spot margin isolated". However, the WS place-order reference still lists `isolated`, and error `54025` mentions perpetuals "in isolated margin mode" [S17][S33][S62]. The docs contradict each other, so isolated perps are **UNVERIFIED**. We use `cross`, which is what our design needs anyway. `isolated` is also not available in Multi-currency or Portfolio margin modes [S17].
  - `px` is required for limit-like types.
  - `posSide` is required only in long/short position mode.
- **`ordType`:** `market`, `limit`, **`post_only`**, `fok`, `ioc`, `optimal_limit_ioc` (futures/swap only), `mmp`, `mmp_and_post_only`, `rpi`. `elp` is deprecated, accepted until 2026-10-31 [S17].
  - Time-in-force is expressed through `ordType`. There is no separate TIF field.
  - **Post-only:** "If the order would have executed on placement, it will be canceled instead" [S17]. The request still returns `sCode=0`. The order then ends `canceled` with `cancelSource=31` ("The post-only order will take liquidity in taker orders") [S31].
  - Since 2026-08-20 the `orders` channel **does not push `live`** for a post-only that fails. It pushes only `canceled`, and `live` arrives about 1 ms after the order is really on the book [S68].
- **`reduceOnly`** (bool) [S17]:
  - Applies only to **MARGIN** orders and to **FUTURES/SWAP in net mode**, and only in **Futures mode or Multi-currency margin**.
  - If `sz` exceeds the position, the **whole order is rejected**. It is not trimmed.
  - **Aggregate rule (matters for grids):** for a FUTURES/SWAP instrument, "the sum of the current order size and all reverse direction reduce-only pending orders" with higher price-time priority "cannot exceed the contract quantity of position". A ladder of reduce-only take-profits can never add up to more than the open position. Rungs beyond that are rejected.
  - In long/short mode, all closing orders are implicitly reduce-only.
  - The `cancelSource` values `22`/`23` show OKX auto-cancelling reduce-only orders when a better-priced order in the same direction exists [S31].
- **`clOrdId`** [S17]:
  - Up to **32 case-sensitive alphanumeric characters**.
  - Must be unique among this User ID's **pending** orders. It can be reused once an order is terminal.
  - `GET /trade/order?clOrdId=` returns only the latest match.
  - Batch: it must also be unique within the request [S18].
  - **The `fills` channel echoes `clOrdId` only if it is a positive signed-int64 number.** Otherwise it returns `"0"` [S32]. Using numeric clOrdIds keeps both channels useful.
- **`tag`:** up to 16 characters. Used by tag-level Cancel All After [S17][S24].
- **Other useful fields** [S17][S13]:
  - `stpMode`: `cancel_maker` (default), `cancel_taker` or `cancel_both`.
  - `pxAmendType`: `0` rejects an out-of-band price (default). `1` lets OKX move the price into the band.
  - `banAmend`: for spot market orders. Default `false` silently shrinks the order on low balance.
  - `tgtCcy`: spot market orders size in quote by default when buying.
  - `slippagePct`: the maximum acceptable slippage for SPOT and spot-margin **market** orders, from 0 to 0.05 (5%) with up to 2 decimal places of the percentage. It defaults to `0.00%` when omitted, and it cannot be amended. Whether the 0% default means "no protection" or "zero tolerance" is **not stated**.
  - `tradeQuoteCcy` (SPOT): it must be one of the instrument's `tradeQuoteCcyList`. Some regions must send it or get `51000` [S17].
  - `expTime` header: deadline in Unix ms [S13].
- **Response:** `sCode`/`sMsg` per order, plus gateway `inTime`/`outTime` in microseconds [S17].
  - **`sCode=0` means "accepted", not "resting"** [S19][S21].
  - The `orders` channel is the source of truth for state.

**Cancel:** `POST /api/v5/trade/cancel-order` takes `instId` + `ordId`/`clOrdId`. Batch: `POST /api/v5/trade/cancel-batch-orders`, max 20 [S19][S20]. WS: `cancel-order` / `batch-cancel-orders` [S33].

**Amend:** `POST /api/v5/trade/amend-order` [S21]. WS: `amend-order` [S33].

- **`newSz` is the new *total* size**, not the remaining size. If `newSz` ≤ the filled quantity, the order becomes `filled`.
- `newPx` sets the new price.
- `cxlOnFail=true` auto-cancels the order if the amend fails.
- `reqId` is up to 32 characters and is echoed back.
- At most 3 amends can be in flight (`51513`) [S14].
- An amend that would break post-only fails with `51511` [S62].
- Batch amend: max 20 [S22].

**Batch:** place, cancel and amend each take up to **20 orders per request**, at 300 orders/2 s [S18][S20][S22]. In Portfolio-margin mode a batch place is all-or-nothing [S18].

**Cancel-all: not natively supported** for normal orders. `POST /api/v5/trade/mass-cancel` is **"Only applicable to Option in Portfolio Margin mode, and MMP privilege is required"** [S23]. ccxt also reports `cancelAllOrders: False` [S82]. We must emulate it (see Adapter plan).

**Dead-man switch: `POST /api/v5/trade/cancel-all-after`** [S24]:

- `timeOut` is `0` (disable) or **10–120 s**. Limit: 1 request/s.
- Without `tag`, it covers **all order-book orders of that sub-account**. With `tag`, it covers only orders carrying that tag (max 20 live tag timers).
- OKX recommends a heartbeat **every second**. A trigger cancels orders one by one and "may take up to a few seconds". The docs say not to use it as a strategy tool [S24].
- Orders it cancels show `cancelSource=20` [S31].

**Cancel-on-disconnect (WS): Not documented.** Only the CAA timer exists.

**WS order entry specifics:**

- The args take **`instIdCode` (integer), not `instId`.** `instId` is "Deprecated, will be ignored" in WS amend and cancel since 2026-04-07 [S73]. The current WS place-order reference lists only `instIdCode` [S33].
- **`id` is required** on WS order messages (up to 32 characters) [S33].
- `instIdCode` "is null when the value is not generated" [S15]. For such an instrument, WS order entry is impossible: fall back to REST (which takes `instId`) or refuse to trade it.
- REST and WS share the same rate budget [S33].

**Self-trade prevention is mandatory** across the master account and all its sub-accounts. The default is `cancel_maker`, and the taker's `stpMode` decides [S17]. Cancels show `cancelSource=32` [S31].

Other system cancels the order manager should map to a readable reason [S31]: `27` (price-limit check failed because the counterparty price differs by more than 5%) and `33` (the order exceeded the maximum number of matches per taker order, see the 1,000-maker cap [S12]).

**Other rejections to handle** [S62][S69]:

| Code | Meaning |
|---|---|
| `51121` | Size is not a multiple of `lotSz` |
| `51006` | Price is outside the price limit |
| `51016` | Duplicate `clOrdId` |
| `51008_*` | Insufficient balance or margin |
| `51024` | Account restrictions, including regional ones |
| `54094` | Cool-off period active. Non-reduce-only SWAP/FUTURES orders are rejected; reduce-only is still allowed |
| `54109` | Trading not activated for this pair. After the USD→USDC spot merge, call `POST /api/v5/account/activate-feature` with `feature=1` (USDC order-book trading), only when this error appears [S67][S88] |
| `51001` | Instrument ID / `instIdCode` doesn't exist (e.g. a delisted `X-USD` spot ID, or `SOL-USDC-SWAP`) |
| `59113` | Live order placement without KYC Level 2 [S92] |
| `51000` | Parameter error. Also returned for a missing `posSide` in long/short mode, or a missing `tradeQuoteCcy` where a region requires it [S17] |

---

## Account — balances, positions, open orders, fills, funding payments

| Need | REST | WS (private) |
|---|---|---|
| Balances / equity | `GET /api/v5/account/balance` (`totalEq`, per-currency `details`) [S50] | `account` (on events and at intervals); `balance_and_position` (lowest latency on fills and transfers) [S57][S74] |
| Positions | `GET /api/v5/account/positions` (net mode: `pos` sign = direction) [S51] | `positions` (initial snapshot, then events and interval pushes) [S57] |
| Open orders | `GET /api/v5/trade/orders-pending` (`live`/`partially_filled`, 100 per page) [S27] | `orders` (**no initial snapshot**; updates only) [S31] |
| One order | `GET /api/v5/trade/order` [S26] | — |
| Closed orders | `GET /api/v5/trade/orders-history` (7 days; **cancelled orders with no fills are kept only 2 hours**) [S28] | — |
| Fills | `GET /api/v5/trade/fills` (3 days), `/fills-history` (3 months). Fields include `fillPx`, `fillSz`, `fee` (negative = paid), `feeCcy`, `execType` `M`/`T`, `tradeId`, `fillTime` [S29][S30] | `fills` (**VIP4+ only**, else `64003`) [S32]. For everyone else, fills come through the `orders` channel |
| Funding payments | `GET /api/v5/account/bills` (7 days, 5 requests/s) and `/bills-archive` (3 months). Funding rows have `subType` **173 = funding fee expense**, **174 = funding fee income**. For these rows the docs say to read the fee amount from `pnl` [S52]. `GET /api/v5/account/subtypes` maps the full list [S52] | — |
| Account mode / position mode / key perms | `GET /api/v5/account/config` (`acctLv` 1 Spot / 2 Futures / 3 Multi-currency / 4 Portfolio; `posMode` `net_mode`/`long_short_mode`; `perm`; `ip`; `uid`/`mainUid`; `kycLv`; `acctStpMode`) [S53] | — |

**Duplicate pushes on the `orders` channel** [S31]:

- Discard repeated `tradeId`s, which are unique per `instId`.
- Process only the first terminal message per `ordId`.
- Process only the first message per amend `reqId`.

**Reconciliation help:** the positions channel carries `tradeId`, so positions can be matched against order fills. Liquidation and ADL do **not** generate order updates [S74].

---

## Instrument rules — tick size, lot size, min size / min notional, max leverage, precision rules, where to fetch them

Source of truth: `GET /api/v5/public/instruments` at startup [S15]. Then the `instruments` WS channel, which since 2026-09-30 sends incremental pushes [S45][S66].

**Field rules** [S15]:

- **`tickSz`** is the minimum price increment.
  - Rounding rules for a `px` that is not a multiple are documented **only for OPTION** [S17]. For SPOT and SWAP it is not documented whether OKX rejects or rounds (**UNVERIFIED**). Always round ourselves, toward the passive side for post-only.
- **`lotSz`** is the size increment, in **contracts for SWAP** and base currency for SPOT. `sz` must be a multiple, or OKX returns `51121`.
- **`minSz`** is the minimum size, in the same units. Both rules apply: `sz ≥ minSz` and `sz` is a multiple of `lotSz`.
- **`ctVal`** is the contract face value.
  - Linear: in base currency. The docs give `ctVal=0.01 BTC` for BTC-USDT-SWAP, and the notional is `sz × ctVal × markPx`.
  - Inverse: in USD.
  - **Our sizes are in base units, so `contracts = base_qty / ctVal`**, then round **down** to `lotSz`.
- **Min notional: no explicit field.** Error codes `51020` ("should meet or exceed the minimum order amount") and `51120` ("Order amount is less than {x}") show a minimum exists, but the threshold is **Not documented**. Derive a floor from `minSz × px` (× `ctVal` for swaps).
- **Max size:** `maxLmtSz`/`maxMktSz` (`51005` if exceeded), in contracts for derivatives. `maxMktSz` is in **USDT** for SPOT/MARGIN, not base. `maxLmtAmt` is the max USD amount of one limit order (observed populated for SWAP too). `maxMktAmt` is the max USD of one market order, SPOT/MARGIN only [S15][S62].
- **Max leverage:** `lever` is the exchange ceiling. The usable leverage depends on tier (`GET /api/v5/public/position-tiers`) [S15][S48]. Set it per instrument with `POST /api/v5/account/set-leverage`. Read it with `GET /api/v5/account/leverage-info` [S54].
- **`state`:** trade only when `live`.
  - `post_only` state means only post-only orders are accepted, and existing post-only orders can be amended or cancelled.
  - `preopen`, `suspend`, `rebase` and `test` (test pairs) are not tradable. `settling` applies only to EVENTS [S15].
- **`upcChg`:** scheduled `tickSz`/`minSz`/`maxMktSz` changes with an `effTime`. For FUTURES/SWAP, a `minSz` change also changes `lotSz` at the same time. The engine should re-validate resting grids at that time [S15].
- **`instIdCode` lifecycle:** it "will change if a trading symbol is relisted" but stays the same when an `instId` is renamed [S65b]. It can also be `null` when not yet generated [S15]. Never persist it. Reload it from instruments on every start, per environment.
- **Price-limit bands:** `initPxLmtPct`, `floatPxLmtPct` and `maxPxLmtPct`. The live band comes from `price-limit` [S15][S47].

**Observed 2026-10-09 (UNVERIFIED; always fetch live) [S85]:**

| instId | ctVal | tickSz | lotSz | minSz | lever | instIdCode |
|---|---|---|---|---|---|---|
| SOL-USDT-SWAP | 1 SOL | 0.01 | 0.01 | 0.01 | 100 | 10530 |
| BTC-USDT-SWAP | 0.01 BTC | 0.1 | 0.01 | 0.01 | 100 | 10459 |
| LIT-USDC (spot) | — | 0.0001 | 0.001 | 1 | — | 475594 |

LIT-USDC also returned `tradeQuoteCcyList` = USDG, USD, USDC, RLUSD. All values in this table were re-fetched during the fact-checks on 2026-10-09 and 2026-10-10 and matched. Demo values can differ from these (see Environments).

---

## Fees — maker/taker, how to fetch

- `GET /api/v5/account/trade-fee?instType=SPOT|SWAP[&instId=|&instFamily=]` returns a `feeGroup` array of `{groupId, maker, taker}` [S55].
  - Match an instrument's `groupId` (from instruments) with `instType` to get its fee.
  - Pass `instId`/`instFamily` to get market-maker programme rates [S55].
- **Sign convention:** **positive = rebate, negative = commission** for maker/taker rates [S55]. On fills, `fee` is negative when charged and positive when a rebate [S29].
  - This is the **opposite** of our models, where a positive fee is paid and a negative one is a rebate, both for `MarketMeta` fee rates and for the `Fill.fee` amount. The adapter negates OKX rates and fill fees before building the models, and pins both signs with recorded-response tests (ARCHITECTURE §8.10, DECISIONS D-031).
  - Fills for non-VIP4 accounts arrive on the `orders` channel as `fillFee` (see Account). That it uses the same sign as the REST `fee` is assumed, not re-checked against the channel's field list: Open question 15.
- The API **does not reflect zero-fee pairs**. See https://www.okx.com/fees [S55].
- Fee tier: `level` in the same response [S55]. The tier is shared by the master and its sub-accounts (**UNVERIFIED**, inferred from the master-level fill-ratio rules [S14]).

---

## Funding — interval, where to read current/predicted rate

- **Interval:** "currently set at 8 hours" but can be changed per contract to 6, 4, 2 or 1 h. **Compute it as `nextFundingTime − fundingTime`**. Do not hard-code 8 h [S42][S43].
- **Current / predicted:** `fundingRate` is the predicted rate for the upcoming settlement at `fundingTime`; the final settled rate may differ [S42]. Also:
  - `settFundingRate` with `settState` (`processing`/`settled`).
  - `minFundingRate`/`maxFundingRate` caps.
  - `premium` and `impactValue`.
  - `nextFundingRate` is `""` because the `next_period` method is no longer supported [S42].
  - REST: `GET /api/v5/public/funding-rate` (`instId=ANY` returns all perps plus X-Perp FUTURES, so filter on `instType`) [S42]. WS: `funding-rate`, every 30–90 s [S44].
- **History:** `GET /api/v5/public/funding-rate-history` covers 3 months. It has `realizedRate` (the actual settled rate) [S43].
- **Observed 2026-10-09 and 2026-10-10:** `SOL-USDT-SWAP` had `nextFundingTime − fundingTime` = 8 h [S85] (**UNVERIFIED** as fixed).
- **Our payments:** bills `subType` 173/174 [S52].

---

## Latency & infrastructure — documented server region / matching-engine location (matters for latency arb)

- **Official:** OKX's notice (published 2026-05-14, rescheduled 2026-06-12) says **"All latency-sensitive services will be migrated from Hong Kong to Tokyo"**. The planned window was the end of July 2026, with zero downtime and unchanged API endpoints and fields [S75].
  - **Whether the migration completed is not confirmed** in any official page we read (**UNVERIFIED**). The notice page metadata shows a modification on 2026-08-19, but the visible text has no completion statement.
  - Third-party, non-official: Tron Weekly (2026-08-06), citing Glassnode's public latency probes, reports the move as finished. It says Tokyo latency fell from about 52 ms to about 4 ms and Hong Kong rose from about 5 ms to about 63 ms. Glassnode itself warns these are not order-execution measurements [S89]. Treat Tokyo as **likely but UNVERIFIED**.
- **Cloud provider / availability zone: Not documented.**
- Third-party, non-official reports [S86] say OKX's colocation is now limited to DMM/DMT clients and that market-data recorders moved to Tokyo (**UNVERIFIED**).
- Colocation exists, because the 8443 notice mentions "Colo connections" [S64], but access terms are **Not documented** publicly.
- **Measurement aids:**
  - REST and WS order responses carry gateway `inTime`/`outTime` (µs) [S17][S33].
  - Order-book `ts` and the bbo-tbt matching-engine timestamp [S38].
  - The `expTime` deadline [S13].
- **Implication:** for latency arb against OKX, a VPS in Tokyo is the documented direction. Measure before committing (Phase 8).

---

## SDK / ccxt support — package names, versions, maintenance status, which features ccxt covers

**python-okx** (`pip install python-okx`) [S79][S80]:

- Linked from the official docs as the "Python SDK" [S1]. Its own README says: "This is an unofficial Python wrapper for the OKX exchange v5 API."
- Latest version **0.4.4**, released 2026-09-07 (PyPI upload time). Requires Python ≥3.7.
- Live and demo are selected with `flag` (`"0"` live, `"1"` demo). **The low-level `OkxClient` defaults to `flag='1'` (demo)** and to host `https://www.okx.com` [S80].
- REST is **synchronous** (`httpx.Client`). WS has async classes (`WsPublicAsync`, `WsPrivateAsync`) [S80].
- GitHub on 2026-10-09: 863 stars, 11 open issues + PRs (GitHub API count), last push 2026-09-07.

**ccxt** (`pip install ccxt`, id **`okx`**) [S82][S83][S84]:

- Latest **4.5.85**, uploaded to PyPI on **2026-10-01**. Requires Python ≥3.10, so it works on both 3.11 and 3.12 [S84].
- Async REST lives in `ccxt.async_support.okx`. WebSocket lives in `ccxt.pro.okx`, which ships inside the same repo (`python/ccxt/pro/okx.py`).
- **REST `has`:** `cancelAllOrders: False`, `cancelAllOrdersAfter: True`, `cancelOrders`, `createOrders`, `createReduceOnlyOrder`, `editOrder`, `createPostOnlyOrder`, `fetchOrderBook`, `fetchTrades`, `fetchOHLCV`, `fetchFundingRate`, `fetchFundingRateHistory`, `fetchFundingHistory`, `fetchBalance`, `fetchPositions`, `fetchOpenOrders`, `fetchMyTrades`, `fetchTradingFee`, `fetchLeverage`, `setLeverage`, `sandbox`.
- **Demo:** `set_sandbox_mode(True)` adds `x-simulated-trading: 1`.
- **Default REST host** is `www.okx.com` (option `hostname`), which is still supported [S72]. Regional users must override it.
- **Client order IDs:** if you pass no `clientOrderId`, ccxt generates `brokerId + uuid16` (broker id `6b9ad766b55dBCDE`) **and sets `tag` to its broker id**.
- **`createOrder` uses the batch endpoint by default.** `options['createOrder']` = `privatePostTradeBatchOrders`, so one order is sent as a one-element batch. OKX counts a one-order batch against the single-order budget [S14].
- **Spot `tgtCcy`:** for non-margin spot orders ccxt always sends `tgtCcy`, defaulting to `base_ccy`. That differs from OKX's own default of `quote_ccy` for market buys [S17].
- **`reduceOnly`:** ccxt passes `reduceOnly` straight through to the request unless the caller turns on ccxt's own `hedged` param/option, in which case it drops `reduceOnly` and sets `posSide` instead. ccxt does **not** read the account's real `posMode`; its `hedged` default is off (the `'hedged': True` in its source is only the `features` capability map). So an account in `long_short_mode` with ccxt left at default would send `reduceOnly` without `posSide`, which OKX rejects (`51000`) [S17][S82]. Read in code (4.5.85 tag and wheel), not tested. Confirm it on demo.
- **Sizes:** `amount` is sent as `sz` directly, so **amount means contracts for swaps** (`market['contractSize']` = `ctVal`).
- **Timeframes (corrected):**
  - REST `fetch_ohlcv` has `options['fetchOHLCV']['timezone'] = 'UTC'` by default, which **appends `utc` for bars ≥ 6h**. So `'1d'` is requested as `1Dutc` (UTC-aligned).
  - ccxt.pro `watch_ohlcv` has **no such logic**: `'1d'` subscribes to `candle1D` (**UTC+8**).
  - ccxt has no `'3d'` key for OKX. Pass `params={'bar': '3Dutc'}` (the request is `extend`ed with params).
- **ccxt.pro:**
  - **Hosts in the released 4.5.85 use port 8443:** `wss://ws.okx.com:8443/ws/v5` and `wss://wspap.okx.com:8443/ws/v5` (checked in the PyPI wheel and the `v4.5.85` tag) [S83][S84]. OKX stops accepting port 8443 on **2026-10-31** [S64], so ccxt.pro 4.5.85 will fail to connect to OKX after that date. ccxt `master` already uses `:443`, but that change was committed after the 4.5.85 upload, and no newer release existed on 2026-10-10 [S83][S84]. If ccxt.pro is ever used for OKX: pin a release that contains the `:443` fix, or override `urls['api']['ws']` and `urls['test']['ws']` at startup. There is no regional host override in the defaults.
  - `watchOrderBook` defaults to `books` and **validates `seqId`/`prevSeqId`, not the checksum**. A mismatch drops the book and rejects with `InvalidNonce` (see the WS section).
  - Supports `watchTrades`, `watchOHLCV`, `watchFundingRate`, `watchOrders`, `watchMyTrades`, `watchPositions`, `watchBalance`, `createOrderWs` (sends `instIdCode`), `editOrderWs` and `cancelOrderWs`.
  - `createOrderWs` defaults to `op: "batch-orders"` (like REST `createOrder`), not `op: "order"` [S83].
  - **`cancelAllOrdersWs` is OKX `mass-cancel`**, which only applies to options in Portfolio-margin mode with MMP. It raises otherwise, so it is **not** a general cancel-all.
  - Uses a text ping (`keepAlive` 18 s).

---

## Adapter plan for this terminal

**Recommendation: use ccxt async for REST reads, a native WebSocket client for every stream, and native signed calls for order entry.**

- **ccxt** is the spec default for CEXes. It handles signing, the demo header, pagination and instrument parsing for metadata, candles, funding and history.
- **Native WS** (the `websockets` library) gives us our own `seqId` book builder, our own heartbeat and "last heard" timer, and direct `orders`/`positions` handling with the dedupe rules above. It is also a small surface.
- **Order entry (Phase 6)** goes through our own thin signer, about 30 lines for HMAC plus headers, or WS `op:"order"`. That gives exact control over `tdMode`, `post_only`, `reduceOnly`, numeric `clOrdId` (no ccxt auto-tag), `expTime`, base↔contract conversion and `instIdCode`.
- **python-okx is not needed.** It is self-described as unofficial, its REST client is synchronous, and it duplicates ccxt.
- **ccxt defaults to override if ccxt is ever used for orders:** the batch-endpoint `createOrder` (and `batch-orders` op in `createOrderWs`), auto broker `clOrdId`/`tag`, spot `tgtCcy=base_ccy`, the `www.okx.com` host, the `hedged` option vs the account's real `posMode`, UTC+8 `watch_ohlcv` bars, and **the ccxt.pro `:8443` WS hosts in 4.5.85, which stop working on 2026-10-31** [S82][S83][S64].

| VenueAdapter method | OKX implementation |
|---|---|
| `connect()` | 0. Pick the host set (global / US-AU / EEA, production or demo) from account config, never mixed [S1][S78]. 1. `GET /public/time`: record clock skew and refuse to trade if it exceeds 5 s (ours; OKX rejects at 30 s [S3]). 2. `GET /account/config` per sub-account key: **refuse if `perm` contains `withdraw`**, warn if `ip` is empty, record `acctLv`/`posMode`, and in live mode refuse order entry if `kycLv` < 2 (orders would fail with `59113`) [S53][S92]. 3. Load `public/instruments` (SPOT, SWAP) and `account/instruments`. 4. Open the public, business and private sockets (private: one per sub-account, login [S6]). 5. Subscribe to `instruments` and `status`. In demo mode: `wspap` hosts plus the REST header, and instruments are loaded from demo, because `instIdCode` differs [S11][S15]. |
| `close()` | Unsubscribe and close the sockets. **Do not** cancel orders here; the order manager and kill switch decide that. |
| health / heartbeat | Track `last_msg_ts` per socket. Send `ping` after 25 s of silence and expect `pong` [S4]. Reconnect immediately on a `64008` notice [S8]. Watch the `status` channel [S61]. Expose latency from `inTime`/`outTime` and book `ts`. |
| `subscribe_book(symbol, depth)` | depth 1 → `bbo-tbt`. depth ≤5 → `books5`. Otherwise `books` (400 levels, 100 ms deltas) with `seqId`/`prevSeqId` checks and resubscribe on a gap [S38]. `books50-l2-tbt`/`books-l2-tbt` only if the account is VIP4+ and logged in. Convert `sz` from contracts to base units with `ctVal` before publishing. |
| `subscribe_trades(symbol)` | `trades` (public, aggregated, has `count`) or `trades-all` (business, one per trade) [S40]. Convert contracts to base. |
| `get_candles(symbol, tf)` | ccxt `fetch_ohlcv` already sends `…utc` bars for ≥6h by default (`timezone='UTC'`). For 3d pass `params={'bar':'3Dutc'}`. Alternatively use raw `/market/candles` plus `/market/history-candles` for backfill [S35][S82]. Live updates come from our **native** `candle{bar}` subscription on **business**, explicitly using `candle12Hutc`/`candle1Dutc`/`candle3Dutc`/`candle1Wutc` [S39]. Do **not** use ccxt.pro `watch_ohlcv('1d')`, which subscribes to UTC+8 `candle1D` [S83]. A unit test should assert that REST and WS bar names match. |
| `get_funding(symbol)` | `/public/funding-rate` (ccxt `fetch_funding_rate`) plus the `funding-rate` WS. Interval = `nextFundingTime − fundingTime`. History from `/public/funding-rate-history` [S42][S43][S44]. For an all-market scan with `instId=ANY`, keep only `instType == "SWAP"` rows (X-Perp FUTURES are mixed in) [S42][S85]. |
| `place_order(side, price, size, post_only, reduce_only, client_id)` | `POST /trade/order` or WS `order` [S17][S33]. Steps: (1) Validate `state=live`. (2) Price: round to `tickSz` (passive side for post-only) and check `price-limit`. (3) Size: base → contracts (`/ctVal`), round down to `lotSz`, require `≥ minSz` and the notional floor. (4) `ordType = post_only` if post_only, else `limit`. (5) `tdMode`: `cash` for spot, `cross` for swap (isolated perps are UNVERIFIED, see Trading). (6) `reduceOnly` only for SWAP in net mode; reject it for spot cash. Locally check that open reduce-only orders + this one ≤ position, or OKX rejects it (aggregate rule). (7) `clOrdId = client_id`, numeric ≤ 2^63−1 (our `ClientId` is a positive integer below 2^48, DECISIONS D-041). (8) For spot, send `tradeQuoteCcy` from `tradeQuoteCcyList` when needed, and handle `54109`. (9) Optional `expTime`. Treat `sCode=0` as `pending` until `orders` pushes `live`, or `canceled` with `cancelSource=31` → **rejected (post-only would cross)** [S68]. |
| `cancel(order)` | `POST /trade/cancel-order` or WS `cancel-order` (`instIdCode`). Confirm through the `orders` channel [S19][S33]. |
| `cancel_all(symbol=None)` | **Emulated:** page through `GET /trade/orders-pending`, then `POST /trade/cancel-batch-orders` in chunks of 20 per `instId`, respecting 300 orders/2 s. Repeat until the list is empty [S20][S27]. The **kill switch** also sets `cancel-all-after timeOut=10` per sub-account as a backstop [S24]. |
| `amend(order, new_price?, new_size?)` | `POST /trade/amend-order` with `newPx`/`newSz` (**total size**), `cxlOnFail` (our default `false`) and `reqId`. Keep ≤3 in flight per order [S21][S14]. |
| balances / positions / open orders / fills | REST snapshot on connect and every N s (`/account/balance`, `/account/positions`, `/trade/orders-pending`, `/trade/fills`), plus WS `balance_and_position`, `positions` and `orders` (fills come via `orders` unless VIP4+ `fills`) [S27][S29][S31][S50][S51][S57]. Funding payments from `/account/bills`, subType 173/174 [S52]. |
| sub-account selection | One `OkxCredentials(key, secret, passphrase)` per sub-account, one private socket each, and a separate rate budget each [S14]. A master key is optional, read-only, for `subaccount/list` and balances [S58][S60]. |
| metadata | `tickSz`, `lotSz`, `minSz`, `ctVal`, `lever`, `state`, `upcChg` and `instIdCode` from instruments [S15]. Fees from `/account/trade-fee` + `groupId` [S55]. Tiers from `/public/position-tiers` [S48]. **Rate budget:** a static table (above) with local token buckets per (User ID, endpoint, instId), plus `/trade/account-rate-limit` [S25]. No headers are documented. |
| paper / testnet | OKX Demo Trading [S11]. For the paper simulator, use **production** public market data (no key needed). |

**Unsupported or missing:**

- Native cancel-all (we emulate it).
- Cancel-on-disconnect (CAA timer only).
- Rate-limit headers.
- A min-notional field.
- `fills` channel and tick-by-tick books below VIP4.
- USDC-margined and USD_UM perps (none listed on 2026-10-09, including SOL).
- ccxt.pro general cancel-all (`cancelAllOrdersWs` is options-MMP only).
- ccxt.pro 4.5.85 against OKX after 2026-10-31 without a host override (its WS URLs use port 8443).
- Per-request sub-account selection.

---

## Gotchas

1. **Contracts, not coins, on SWAP.**
   - `sz`, `lotSz`, `minSz`, book sizes, trade sizes and candle `vol` are in **contracts**. 1 contract = `ctVal` base units (BTC-USDT-SWAP: 0.01 BTC) [S15][S34][S36].
   - Inverse swaps have `ctVal` in USD.
   - ccxt `amount` is also contracts for swaps [S82].
2. **No cancel-all.** `mass-cancel` is options/MMP only [S23]. Emulate it, and keep Cancel All After armed while the engine is armed [S24].
3. **The book checksum is dead.** It is fixed to 0 since 2026-06-23. Validate with `seqId`/`prevSeqId`, and treat `seqId == prevSeqId` (heartbeat) and `seqId < prevSeqId` (reset after maintenance) as normal [S70][S38].
4. **WS order ops need `instIdCode`**, and the code differs between demo and production. Other rules can differ as well (observed: SOL-USDT-SWAP `lever` 100 live vs 50 demo). Load instruments from the same environment you trade in [S15][S33][S73][S85].
5. **Mandatory self-trade prevention across all sub-accounts** (default cancel_maker) [S17]. An arb taker hitting our own grid's resting order will cancel the grid order, not fill it. Strategies on different sub-accounts can silently cancel each other's orders.
6. **Post-only crossing returns success** (`sCode=0`), then a `canceled` with `cancelSource=31`. Since 2026-08-20 there is no `live` event first [S17][S31][S68].
7. **`sCode=0` ≠ done.** Cancel and amend acks mean "accepted"; the result comes on the `orders` channel [S19][S21].
8. **The `orders` channel sends no snapshot** on subscribe [S31]. Always pull `orders-pending` over REST after (re)connect to reconcile.
9. **Cancelled orders with no fills disappear from `orders-history` after 2 hours** [S28]. Reconcile promptly after outages.
10. **Amend `newSz` is the total size**, not the remainder. At most 3 amends can be in flight [S21][S14].
11. **`reduceOnly` restrictions** [S17]:
    - It works only for SWAP/FUTURES in **net mode** and for MARGIN, in **Futures or Multi-currency margin** account modes.
    - It is not for spot cash.
    - Oversized reduce-only orders are rejected, not trimmed.
    - Recommended setup: account mode **Futures (acctLv 2)** + **net_mode**. The first switch of account mode must be done on the Web/App [S9].
12. **`clOrdId` and the `fills` channel:** the channel only echoes numeric clOrdIds (≤ 2^63−1) [S32]. Uniqueness is enforced only among *pending* orders [S17].
13. **Candles ≥6H default to UTC+8 boundaries.** Use the `…utc` bars [S35].
    - ccxt REST `fetch_ohlcv('1d')` already requests `1Dutc` by default.
    - ccxt.pro `watch_ohlcv('1d')` subscribes to `candle1D` (UTC+8).
    - Mixing the two gives misaligned daily candles [S82][S83].
14. **Two timestamp formats:** REST signing uses ISO-8601 ms UTC; WS login uses Unix **seconds**. A 30 s skew gives `50102` [S3][S6].
15. **Regional hosts:** `openapi.okx.com` fails for US/AU (`us.okx.com`, WS `wsus`/`wsuspap`) and EU (`eea.okx.com`, WS `wseea`/`wseeapap`) users [S1][S78]. ccxt and python-okx default to `www.okx.com` and the global WS hosts [S80][S82][S83].
16. **Port 8443 dies on 2026-10-31.** Never hard-code `:8443` [S64]. The released ccxt.pro 4.5.85 still hard-codes `:8443` for OKX, so it needs a newer release or a URL override after that date [S83][S84].
17. **Keys without an IP binding** that have trade permission **expire after 14 days of inactivity**, and WS activity after login does not count [S2]. Bind the VPS IP.
18. **The Trade permission includes "funding transfer"** [S2]. A trade-only key can still move funds between accounts, but cannot withdraw. Keep master keys out of the engine.
19. **Price bands:** out-of-band prices are rejected (`51006`) unless `pxAmendType=1` [S17][S62]. We keep `0` and validate locally against `price-limit` [S47].
20. **Spot market-order traps:**
    - A spot market buy sizes in **quote** by default (`tgtCcy`).
    - `banAmend=false` silently shrinks the order.
    - `slippagePct` (max slippage, 0–5%) defaults to 0.00%. Whether that means "no cap" or "zero tolerance" is **not stated** [S17].
    - The grid should use limit/post-only orders. Exits that must be market orders need explicit params.
21. **The `instruments` channel can push partial lists** since 2026-09-30 [S66]. Merge by `instId`.
22. **USD spot pairs were merged into USDC books.** Use `X-USDC` + `tradeQuoteCcy` [S67].
23. **Pending-order caps:** 500 per instrument and 4,000 in total [S12]. The grid editor should warn before exceeding them.
24. **Cool-off period:** when the user has one active, non-reduce-only SWAP orders are rejected with `54094` [S69]. Surface this in the UI.
25. **Funding interval varies per contract** (8/6/4/2/1 h). Always derive it from the timestamps [S42].
26. **Reduce-only ladders are capped by position size.** The sum of resting reverse-direction reduce-only orders cannot exceed the position. Grid take-profits sent as reduce-only beyond that are rejected [S17].
27. **Demo market data is not live market data.** OKX says demo prices are unrelated to live conditions [S77]. The paper simulator must read production books. Demo is only for exercising the order flow.
28. **USDC spot pairs may need activation.** Error `54109` → `POST /api/v5/account/activate-feature` (`feature=1`). Do this once, by explicit operator action, not silently in a loop [S67][S88].
29. **ccxt defaults that differ from OKX:**
    - `createOrder` goes through `batch-orders` (and `createOrderWs` through WS `batch-orders`).
    - `reduceOnly`/`posSide` follow ccxt's `hedged` option, not the account's real `posMode`.
    - Spot `tgtCcy` defaults to `base_ccy`.
    - With no `clientOrderId`, ccxt injects its own broker `clOrdId` and `tag`.
    - We always pass our own numeric `clOrdId` and `tag` [S82].
30. **Sub-account keys with Trade permission can probably transfer funds out to the master** (the default transfer-out permission). This is not a withdrawal, but it is still a fund movement. Keep that in mind when scoping keys [S2][S87].
31. **Isolated margin on perps is documented inconsistently** (the REST place-order docs list only `cross` for SWAP). Use `cross` [S17].
32. **KYC Level 2 gates live API orders** (`59113`); demo is not affected [S92]. A demo-green adapter can still fail on its first live order. Check `kycLv` from `GET /account/config` at startup (for sub-account keys it reports the master's level) [S53].
33. **HTTP 429 does not always mean our rate limit.** `50011` is a rate-limit breach, but `50013` "Systems are busy" also returns 429 [S62]. Branch on the `code`.
34. **`funding-rate?instId=ANY` mixes in X-Perp FUTURES** (237 of 737 rows on 2026-10-10). Filter on `instType == "SWAP"` [S42][S85].

---

## Open questions

1. **Which OKX entity is the owner registered with** (global, US/AU or EEA)? This decides REST/WS hosts and product availability, for example whether perps are available. `51024` variants cover regional restrictions [S1][S62].
2. **Owner's VIP tier.** It gates the `fills` channel and `books(50)-l2-tbt` (VIP4+), and fill-ratio rate limits (VIP5+). The VIP4-vs-VIP5 conflict for `books-l2-tbt` is resolved: the 2026-04-07 changelog sets VIP4, and the best-practice page is stale [S91][S74]. Still open: the demo help page says demo has "no tier distinctions", yet the SBE section says demo needs VIP1+ for SBE `trades`/`books-l2-tbt` [S77][S65b].
3. **Did the Hong Kong → Tokyo migration complete**, and is any colocation or cross-connect available to non-DMM clients? Official confirmation was not found [S75]. Third-party reports say it did, in early August 2026 [S89].
4. **Minimum order amount / notional:** `51020`/`51120` exist, but no field or threshold is documented [S62].
5. **Tick rounding for SPOT/SWAP:** rounding rules are documented only for OPTION. We will always pre-round. Confirm OKX's behaviour on demo [S17].
6. **"Transfer privilege"** is mentioned on the sub-account transfer endpoint [S60] and on `POST /api/v5/asset/transfer` [S87], but it is not one of the three documented key permissions [S2]. Does a Read+Trade key carry it? This matters because sub-accounts can transfer out to the master by default [S87].
7. **Multi-account WS login:** the login `args` is an array ("List of account to login") and private pushes include `uid` [S6][S31]. Can one private socket serve several sub-accounts? Not documented. We assume one socket per sub-account.
8. **Demo vs live market data:** how far do demo prices and books diverge from live [S77]? This matters if we ever compare demo fills against live books.
9. **ccxt `reduceOnly` forwarding:** the code shows it is passed through unchanged unless ccxt's own `hedged` option is set, and ccxt never reads the account's `posMode` [S82]. This was read, not tested. Test it on demo before relying on ccxt for orders.
10. **API Agreement:** the docs say continued use constitutes acceptance [S1]. The owner should read it before creating keys. We cannot accept it on the owner's behalf.
11. **Isolated margin on SWAP:** the REST place-order reference lists only `cross` for FUTURES/SWAP, while the WS reference and error `54025` still mention isolated perps [S17][S33][S62]. Is isolated still supported for perps? This does not block us, because we plan `cross`.
12. **USDC/USD_UM-margined swaps:** they are documented as formats, but none were listed on 2026-10-09 or 2026-10-10 [S12][S85]. Were they delisted, or are they region-gated? (The `USD_UM` family does appear as X-Perp FUTURES, e.g. `XAU-USD_UM_XPERP-310502`.)
13. **ccxt release with `:443` OKX WS hosts:** `master` has it, the latest release (4.5.85) does not [S83][S84]. If Phase 6 ever uses ccxt.pro for OKX, pin the first release that includes it, or override the URLs.
14. **Demo instrument rules:** demo `lever` and `maxMktSz` differed from production for SOL-USDT-SWAP [S85]. Which other rules differ, and how often, is not documented.
15. **Fill-fee sign on the `orders` channel.** REST fills document `fee` as negative when charged [S29]. The `orders` channel's per-fill fee (`fillFee`, with `fillFeeCcy`) is assumed to follow the same sign, but its field description was not re-checked (added 2026-10-10; the docs page was too long to fetch that section). Before Phase 6 trading: confirm it in the Order channel reference [S31] and record a demo maker and taker fill as the adapter's fill-fee fixture (ARCHITECTURE §8.10, D-031).

---

## Sources — URL — what it supports — accessed 2026-10-09

API v5 reference sections are anchors of `https://www.okx.com/docs-v5/en/`. Every source below was re-accessed on 2026-10-10 during the second fact-check, and all URLs resolved (S81 is still a 404). S76, S86, S89 and S90 were checked for reachability only; their content was not re-read.

| # | URL | Supports |
|---|---|---|
| S1 | https://www.okx.com/docs-v5/en/#overview | Regional domain requirement (us/eea), API Agreement notice, Python SDK link |
| S2 | https://www.okx.com/docs-v5/en/#overview-api-key-creation | Passphrase, Read/Trade/Withdraw permissions, 20-IP whitelist, 14-day expiry, demo keys don't expire |
| S3 | https://www.okx.com/docs-v5/en/#overview-rest-authentication | Headers, HMAC-SHA256 pre-hash, ISO timestamp, 30 s skew / 50102 |
| S4 | https://www.okx.com/docs-v5/en/#overview-websocket-connect | 3 conn/s per IP, 480 sub/unsub/login per hour, 30 s idle, text ping/pong |
| S5 | https://www.okx.com/docs-v5/en/#overview-websocket-connection-count-limit | 30 connections per private channel per sub-account |
| S6 | https://www.okx.com/docs-v5/en/#overview-websocket-login | WS login format, `/users/self/verify`, seconds timestamp, 60009 |
| S7 | https://www.okx.com/docs-v5/en/#overview-websocket-subscribe | Subscribe shape, 64 KB args limit, public vs private |
| S8 | https://www.okx.com/docs-v5/en/#overview-websocket-notification | `notice` 64008 sent 60 s before an upgrade disconnect |
| S9 | https://www.okx.com/docs-v5/en/#overview-account-mode | 4 account modes; first switch must be done on Web/App |
| S10 | https://www.okx.com/docs-v5/en/#overview-production-trading-services | Production REST/WS URLs |
| S11 | https://www.okx.com/docs-v5/en/#overview-demo-trading-services | Demo URLs, `x-simulated-trading: 1`, demo key creation steps, unsupported functions |
| S12 | https://www.okx.com/docs-v5/en/#overview-general-info | 500/instrument and 4,000 total pending caps; 1,000-maker match cap; uly/instFamily/instId table |
| S13 | https://www.okx.com/docs-v5/en/#overview-transaction-timeouts | `expTime` deadline (REST header / WS field) |
| S14 | https://www.okx.com/docs-v5/en/#overview-rate-limits | Rate-limit model, 50011, per-instId trading limits, shared REST/WS, 3 amends in flight (51513), sub-account cap 1000/2 s (50061), fill-ratio tiers |
| S15 | https://www.okx.com/docs-v5/en/#public-data-rest-api-get-instruments | Instrument fields (tickSz, lotSz, minSz, ctVal, lever, state, instIdCode, upcChg, price-limit pcts) |
| S16 | https://www.okx.com/docs-v5/en/#trading-account-rest-api-get-instruments | Account-scoped instruments (tradeQuoteCcyList) |
| S17 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-post-place-order | Place order params, ordType/post_only, reduceOnly rules (incl. aggregate rule), clOrdId rules, tdMode table (SWAP: cross only), slippagePct, tradeQuoteCcy, mandatory STP, px rounding (options only) |
| S18 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-post-place-multiple-orders | Batch place: 20 per request, 300 orders/2 s |
| S19 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-post-cancel-order | Cancel; sCode=0 is acceptance only |
| S20 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-post-cancel-multiple-orders | Batch cancel: 20 per request |
| S21 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-post-amend-order | Amend: newSz total, cxlOnFail, reqId |
| S22 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-post-amend-multiple-orders | Batch amend: 20 per request |
| S23 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-post-mass-cancel-order | Mass cancel is options/MMP only |
| S24 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-post-cancel-all-after | Cancel All After (0 or 10–120 s), 1 request/s, tag-level, heartbeat advice |
| S25 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-get-account-rate-limit | Current sub-account order rate cap |
| S26 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-get-order-details | Order states (live/partially_filled/filled/canceled/mmp_canceled) |
| S27 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-get-order-list | Pending orders, 100 per page |
| S28 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-get-order-history-last-7-days | 7-day history; unfilled cancels kept only 2 h |
| S29 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-get-transaction-details-last-3-days | Fills fields (fee sign, execType) |
| S30 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-get-transaction-details-last-3-months | 3-month fills, 10 requests/2 s |
| S31 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-ws-order-channel | Orders channel: no initial push, cancelSource codes (20, 31, 32), dedupe rules |
| S32 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-ws-fills-channel | Fills channel VIP4+ (64003), numeric-only clOrdId echo, future 20-connection cap |
| S33 | https://www.okx.com/docs-v5/en/#order-book-trading-trade-ws-place-order (also `-ws-place-multiple-orders`, `-ws-cancel-order`, `-ws-amend-order`) | WS order ops use `instIdCode`, `id` required, shared limits |
| S34 | https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-order-book (and `-get-full-order-book`) | REST books (400 / 5000 levels), level format, contract units |
| S35 | https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-candlesticks (and `-get-candlesticks-history`) | Bar values incl. UTC+8 vs `utc`, 1,440-bar window, 300 per call, row format |
| S36 | https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-trades (and `-get-trades-history`) | REST trades limits |
| S37 | https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-tickers | Tickers |
| S38 | https://www.okx.com/docs-v5/en/#order-book-trading-market-data-ws-order-book-channel | Book channels, VIP4 gating, seqId/prevSeqId rules, deprecated checksum field |
| S39 | https://www.okx.com/docs-v5/en/#order-book-trading-market-data-ws-candlesticks-channel | Candle channel names, `/business` |
| S40 | https://www.okx.com/docs-v5/en/#order-book-trading-market-data-ws-trades-channel (and `-ws-all-trades-channel`) | `trades` (public, aggregated) vs `trades-all` (business) |
| S41 | https://www.okx.com/docs-v5/en/#order-book-trading-market-data-ws-tickers-channel | Tickers WS cadence |
| S42 | https://www.okx.com/docs-v5/en/#public-data-rest-api-get-funding-rate | Funding fields, variable interval, `instId=ANY` covers perps and X-Perp FUTURES |
| S43 | https://www.okx.com/docs-v5/en/#public-data-rest-api-get-funding-rate-history | Funding history (3 months, realizedRate) |
| S44 | https://www.okx.com/docs-v5/en/#public-data-websocket-funding-rate-channel | `funding-rate` channel, 30–90 s |
| S45 | https://www.okx.com/docs-v5/en/#public-data-websocket-instruments-channel | `instruments` channel triggers |
| S46 | https://www.okx.com/docs-v5/en/#public-data-rest-api-get-mark-price (and `#public-data-websocket-mark-price-channel`) | Mark price REST/WS |
| S47 | https://www.okx.com/docs-v5/en/#public-data-websocket-price-limit-channel (and `#public-data-rest-api-get-limit-price`) | Price-limit band (WS and `GET /api/v5/public/price-limit`, 20 requests/2 s) |
| S48 | https://www.okx.com/docs-v5/en/#public-data-rest-api-get-position-tiers | Leverage tiers |
| S49 | https://www.okx.com/docs-v5/en/#public-data-rest-api-get-system-time | Server time |
| S50 | https://www.okx.com/docs-v5/en/#trading-account-rest-api-get-balance | Balance |
| S51 | https://www.okx.com/docs-v5/en/#trading-account-rest-api-get-positions | Positions |
| S52 | https://www.okx.com/docs-v5/en/#trading-account-rest-api-get-bills-details-last-7-days (and `-get-bill-types`) | Bills; subType 173/174 funding fee |
| S53 | https://www.okx.com/docs-v5/en/#trading-account-rest-api-get-account-configuration | acctLv, posMode, key `perm` and `ip`, acctStpMode, `kycLv` (master's level for sub-accounts) |
| S54 | https://www.okx.com/docs-v5/en/#trading-account-rest-api-set-leverage (and `-get-leverage`) | Leverage set/get |
| S55 | https://www.okx.com/docs-v5/en/#trading-account-rest-api-get-fee-rates | Fee groups, sign convention, zero-fee caveat |
| S56 | https://www.okx.com/docs-v5/en/#trading-account-rest-api-adjust-demo-account-balance | Demo balance top-up limits |
| S57 | https://www.okx.com/docs-v5/en/#trading-account-websocket-account-channel (and `-positions-channel`, `-balance-and-position-channel`) | Private account/position channels |
| S58 | https://www.okx.com/docs-v5/en/#sub-account-rest-api-get-sub-account-list (and `-create-sub-account`) | Sub-account list and creation |
| S59 | https://www.okx.com/docs-v5/en/#sub-account-rest-api-create-an-api-key-for-a-sub-account | Sub-account keys: read_only/trade only, IP list |
| S60 | https://www.okx.com/docs-v5/en/#sub-account-rest-api-get-sub-account-trading-balance (and `-master-accounts-manage-the-transfers-between-sub-accounts`) | Master views (6 requests/2 s) and sub-account transfers (1 request/s); "Transfer privilege" wording |
| S61 | https://www.okx.com/docs-v5/en/#status-get-status (and `#status-ws-status-channel`) | Maintenance status REST/WS |
| S62 | https://www.okx.com/docs-v5/en/#error-code-rest-api (and `#error-code-websocket`) | 50011 (HTTP 200 or 429), 50013 (HTTP 429, systems busy), 50061, 50101, 50102, 50110, 51000, 51001, 51006, 51008_*, 51016, 51020, 51024, 51120, 51121, 51511, 51513, 54025, 54094, 54109, 60008, 60009, 60014, 64001, 64002, 64003, 64008 |
| S63 | https://www.okx.com/docs-v5/log_en/ | Changelog index (newest 2026-09-30) |
| S64 | https://www.okx.com/docs-v5/log_en/#upcoming-changes-websocket-port-8443-discontinuation | Port 8443 off on 2026-10-31; "Colo connections" mentioned |
| S65 | https://www.okx.com/docs-v5/log_en/#upcoming-changes-sbe-order-entry-and-private-data | Planned SBE order entry / private data |
| S65b | https://www.okx.com/docs-v5/en/#order-book-trading-sbe-market-data-overview (and `-general-information`, `-integration-information`, `-sbe-order-book`) | SBE market data: bbo-tbt any tier + login; trades/books-l2-tbt VIP4+ live, VIP1+ demo; header login; opcode-9 ping every 20 s; `instIdCode` changes on relist; SBE book sync procedure |
| S66 | https://www.okx.com/docs-v5/log_en/#2026-09-30-instruments-channel-push-optimization | Incremental instruments pushes |
| S67 | https://www.okx.com/docs-v5/log_en/#2026-09-30-usd-spot-trading-pair-migration | USD→USDC spot book merge, tradeQuoteCcy |
| S68 | https://www.okx.com/docs-v5/log_en/#2026-08-20-websocket-orders-channel-push-behavior-adjustment | Post-only `live` push timing |
| S69 | https://www.okx.com/docs-v5/log_en/#2026-07-07-cool-off-period-order-rejection | Error 54094 |
| S70 | https://www.okx.com/docs-v5/log_en/#2026-06-23-deprecation-of-checksum-field-in-order-book-channels | Checksum fixed to 0 |
| S71 | https://www.okx.com/docs-v5/log_en/#2026-06-11-websocket-service-upgrade-disconnect-notification-extended-to-business-channel | 64008 on business |
| S72 | https://www.okx.com/docs-v5/log_en/#2026-05-20-new-rest-api-domain-openapi-okx-com | openapi.okx.com; www.okx.com stays; regional domains |
| S73 | https://www.okx.com/docs-v5/log_en/#2026-04-07-deprecate-instid-request-parameter-in-ws-order-operation-channels | instId ignored in WS amend/cancel |
| S74 | https://www.okx.com/docs-v5/trick_en/ | Best practices: market data cadence, tbt login/VIP note, fill↔position reconciliation |
| S75 | https://www.okx.com/help/okx-trading-server-migration-announcement-hong-kong-tokyo | HK→Tokyo migration of latency-sensitive services |
| S76 | https://www.okx.com/status | Web status page |
| S77 | https://www.okx.com/help/how-to-use-demo-trading | Demo funds/reset; demo and live "completely separate", market data not a reference across the two; sub-accounts only created live; "no tier distinctions" |
| S78 | https://app.okx.com/docs-v5/en/ and https://my.okx.com/docs-v5/en/ | Regional docs, reviewed only for production/demo REST and WS URLs (`us.okx.com`/`wsus`/`wsuspap`, `eea.okx.com`/`wseea`/`wseeapap`) |
| S79 | https://pypi.org/project/python-okx/ (and `https://pypi.org/pypi/python-okx/json`) | python-okx 0.4.4 (uploaded 2026-09-07), Python ≥3.7, demo flag |
| S80 | https://github.com/okxapi/python-okx (incl. `okx/okxclient.py`, `okx/consts.py`, `okx/websocket/`) | README "unofficial Python wrapper"; sync httpx REST client, default `flag='1'`, default host www.okx.com; async WS classes; repo stats via GitHub API |
| S81 | https://github.com/okxapi/okx-sample-market-maker | Linked from docs; **404 on 2026-10-09** |
| S82 | https://github.com/ccxt/ccxt/blob/v4.5.85/python/ccxt/async_support/okx.py (released tag; master read on 2026-10-09) | ccxt `has` flags, `hedged` option (not auto-detected), sandbox header, clOrdId/tag default, createOrder via batch-orders, spot tgtCcy default, reduceOnly pass-through, contracts as amount, timeframes + `fetchOHLCV.timezone='UTC'` |
| S83 | https://github.com/ccxt/ccxt/blob/v4.5.85/python/ccxt/pro/okx.py (released tag) and https://github.com/ccxt/ccxt/blob/master/python/ccxt/pro/okx.py | ccxt.pro hosts (**`:8443` in 4.5.85, `:443` only on master**), books default, seqId validation + InvalidNonce, instIdCode in createOrderWs, `createOrderWs` default op `batch-orders`, `watch_ohlcv` without utc suffix, `cancelAllOrdersWs` = options-only mass-cancel, text ping |
| S84 | https://pypi.org/project/ccxt/ (and `https://pypi.org/pypi/ccxt/json`, plus the 4.5.85 wheel `ccxt-4.5.85-py3-none-any.whl`, read without installing) | ccxt 4.5.85 uploaded 2026-10-01T06:38Z, latest release on 2026-10-10, Python ≥3.10; wheel's `ccxt/pro/okx.py` uses `:8443` hosts |
| S85 | https://openapi.okx.com/api/v5/public/instruments?instType=SWAP&instId=SOL-USDT-SWAP (also `instId=BTC-USDT-SWAP`, `SOL-USDC-SWAP`, `BTC-USDC-SWAP`, `BTC-USD_UM-SWAP`, `instFamily=BTC-USDC`, full `instType=SWAP` list, `instType=SPOT&instId=LIT-USDC`, the same SOL query with `x-simulated-trading: 1`, `/api/v5/public/funding-rate?instId=SOL-USDT-SWAP`, and on 2026-10-10 also `instId=ETH-USDC-SWAP`, `/api/v5/market/tickers?instType=SWAP` and `/api/v5/public/funding-rate?instId=ANY`) | **Observed** instrument values, demo `instIdCode`/`lever`/`maxMktSz`, absence of USDC/USD_UM swaps (500 swaps in both instruments and tickers), 8 h SOL funding interval, X-Perp FUTURES inside `instId=ANY` (all UNVERIFIED as contract) |
| S86 | https://status.tardis.dev/incidents/bv68jvpj10z9 | **Non-official** third-party report: Tokyo recorders, colocation limited to DMM/DMT (UNVERIFIED) |
| S87 | https://www.okx.com/docs-v5/en/#funding-account-rest-api-funds-transfer (and `#sub-account-rest-api-set-permission-of-transfer-out`) | "Transfer privilege" wording on funds transfer; sub-accounts can transfer out to master by default |
| S88 | https://www.okx.com/docs-v5/en/#trading-account-rest-api-activate-feature | `POST /api/v5/account/activate-feature` (`feature=1` USDC order-book trading), only after `54109` |
| S89 | https://www.tronweekly.com/okx-moves-trading-infrastructure-to-tokyo-with/ | **Non-official** report (2026-08-06, citing Glassnode) that the Tokyo migration finished (UNVERIFIED) |
| S90 | https://www.okx.com/docs-v5/agent_en/ | OKX Agent Trade Kit (MCP/CLI) intro; uses the account's API keys |
| S91 | https://www.okx.com/docs-v5/log_en/#2026-04-07-trading-fee-tier-requirement-changes | JSON `books-l2-tbt`, `books50-l2-tbt`, `fills` and SBE `trades`/`books-l2-tbt` lowered to VIP4+; 60029/60030 → 64003 |
| S92 | https://www.okx.com/docs-v5/log_en/#2026-04-07-kyc-level-2-required-for-placing-orders | KYC Level 2 required for API order placement in live; error 59113; demo unaffected |

---

## Verification log

### Pass 1 — 2026-10-09

An independent fact-check on 2026-10-09 treated every safety-relevant claim as wrong until it was re-confirmed. (One of its "confirmed" items, the ccxt.pro `:443` hosts, was wrong for the released package. Pass 2 below corrects it.)

**Method.** The full API reference (`https://www.okx.com/docs-v5/en/`, a single ~5 MB page), the changelog (`/docs-v5/log_en/`) and the best-practice page (`/docs-v5/trick_en/`) were fetched with `curl`, converted to text and searched section by section. Help pages and third-party pages were read with WebFetch. SDK facts were read from the PyPI JSON API, the GitHub API and the raw source files on GitHub `master`. Instrument facts were re-checked with anonymous public `GET` calls only: no API key, nothing signed, no orders. All 62 API-reference anchors and 10 changelog anchors cited in Sources were checked against the live pages' anchor lists, and all exist.

**Confirmed unchanged** (text matches the official source):

- **Verdict:** full.
- **Auth:**
  - Headers and HMAC-SHA256/Base64 pre-hash.
  - ISO-ms REST timestamp and 30 s / `50102`.
  - WS login in Unix seconds signing `GET/users/self/verify`, `60009` [S3][S6].
- **Keys:**
  - Read/Trade/Withdraw.
  - Trade includes "funding transfer".
  - 20 IPs.
  - 14-day expiry for unbound trade/withdraw keys, WS login only counts as use.
  - Demo keys don't expire [S2].
  - `account/config` returns `perm` and `ip` [S53].
- **URLs:** production and demo URLs, the demo header and demo key path [S10][S11]. Port 8443 ends 2026-10-31 [S64]. `openapi.okx.com` and regional domains [S72].
- **Rate-limit model:**
  - `50011` with HTTP 200 or 429, shared REST/WS, per-instId, independent place/amend/cancel.
  - 3 in-flight amends (`51513`).
  - 1000/2 s sub-account cap (`50061`), with spot/margin exempt.
  - Fill-ratio tiers for VIP5+ only [S14].
  - Every per-endpoint number in the table was re-checked and matches.
- **WS limits:** 3 conn/s per IP, 480 ops/h, 30 s idle, text ping, 30 connections per private channel per sub-account, 64 KB subscribe, 64008 [S4][S5][S7][S8].
- **Book channels:**
  - `books`/`books5`/`bbo-tbt`/`books(50)-l2-tbt`.
  - VIP4+ + login for tbt.
  - `seqId`/`prevSeqId` rules incl. heartbeat and reset.
  - Checksum fixed to 0 since 2026-06-23 [S38][S70].
- **Candles:** bar lists, the 1,440-bar window, 300/call, business path for `candle*` and `trades-all` [S35][S39][S40].
- **Trading:**
  - post_only semantics and `cancelSource` 20/31/32.
  - The 2026-08-20 `live` push change.
  - clOrdId rules and numeric-only echo on `fills`.
  - Amend `newSz` = total.
  - Batches of 20 / 300 per 2 s.
  - All-or-nothing batch in Portfolio margin.
  - mass-cancel is options/MMP only.
  - Cancel All After 0 or 10–120 s at 1/s with tag rules.
  - `expTime`.
  - WS ops use `instIdCode` with `id` required.
  - Mandatory STP at master level [S17]–[S24][S31]–[S33][S68][S73].
- **Exchange caps:** 4,000 total, 500 per instrument, and the 1,000-maker cap [S12].
- **Instruments:** fields, `upcChg`, `instIdCode` differing per environment, price-limit pcts [S15].
- **Funding:** fields, the "currently set at 8 hours" text, 3-month history, `realizedRate`, bills 173/174 [S42][S43][S52].
- **Fees:** sign convention and the zero-fee caveat [S55].
- **Sub-accounts:**
  - Own UID.
  - Subaccount apikey: master only, IP-bound master key, read_only/trade, 1/s [S59].
  - Demo top-up limits and the all-or-nothing rule [S56].
  - Demo help on sub-accounts [S77].
- **Migration notice:** the wording, the 2026-05-14 publish date, the 2026-06-12 reschedule, the end-of-July target, and no completion statement [S75]. The tardis.dev incident wording also matches [S86].
- **python-okx:** 0.4.4 on 2026-09-07, Python ≥3.7, the "unofficial" README, 863 stars [S79][S80].
- **ccxt `has` flags:**
  - `cancelAllOrders: False`, `cancelAllOrdersAfter: True`.
  - The sandbox header.
  - The brokerId clOrdId + tag default.
  - ccxt.pro `books` default, seqId check, `instIdCode` in createOrderWs, text ping [S82][S83]. (The `:443` hosts were read from `master`; the released 4.5.85 uses `:8443`. See Pass 2.)
- **Observed instruments:** values for SOL-USDT-SWAP, BTC-USDT-SWAP and LIT-USDC, and `51001` for SOL-USDC-SWAP. All re-fetched and identical [S85].

**Corrected:**

1. **ccxt timeframes.** The earlier text said ccxt `'1d'` maps to `'1D'` (UTC+8). This is wrong for REST: `fetch_ohlcv` defaults `timezone='UTC'` and appends `utc` for bars ≥ 6h. It is right only for ccxt.pro `watch_ohlcv`. The SDK section, Adapter plan and Gotcha 13 were rewritten [S82][S83].
2. **ccxt.pro `cancelAllOrdersWs`.** It was listed as plain support. It is OKX `mass-cancel` (options/MMP only) and raises for other markets. Fixed in the SDK section and the Unsupported list [S83].
3. **ccxt release year.** It was marked UNVERIFIED. PyPI shows 4.5.85 uploaded on 2026-10-01 and `requires_python >=3.10` [S84].
4. **SBE access.** "public-sbe needs VIP1+" was wrong (VIP1+ is the demo rule). Live: `bbo-tbt` is any tier with login; `trades`/`books-l2-tbt` need VIP4+ [S65b].
5. **Wrong-path WS error.** "returns 64002" was incomplete. `64001` means moved to `/business`, `64002` means not supported on `/business`, and `60008` means the endpoint doesn't support the channel [S62].
6. **"No protocol-level ping".** Clarified: the JSON sockets document only text ping. The SBE socket documents opcode-9 ping frames [S65b].
7. **Sub-account "sharing".** The claim that the API Agreement and fee tier are shared had no source. It was removed (agreement) and marked UNVERIFIED (fee tier). Only STP is documented as master-level [S17].
8. **"Transfer privilege" location.** It appears on `POST /api/v5/asset/transfer` as well as on the sub-account transfer endpoint. Added that sub-accounts can transfer out to the master by default [S87].
9. **USDC / USD_UM swaps.** They were presented as product rows. They are documented formats only: none are listed (observed). The tables, mapping and Unsupported list were updated [S85].
10. **python-okx.** "7 open issues" was replaced with the GitHub API figure (11 issues + PRs). "Async REST: Not documented" became REST sync (`httpx.Client`) with async WS classes. Added that `OkxClient` defaults to demo `flag='1'` [S80].
11. **Market-maker sample repo.** It was listed as a source. It is a 404 [S81].
12. **ccxt `reduceOnly`.** It was UNVERIFIED. The code shows pass-through in net mode (still to be tested on demo) [S82].
13. **`tdMode` for SWAP.** "cross or isolated" was stated as fact. The REST reference now lists only `cross` for SWAP, so isolated perps are marked UNVERIFIED [S17].
14. **VIP4 vs VIP5 for `books-l2-tbt`.** This was an open question. The 2026-04-07 changelog lowered it to VIP4; the best-practice page is stale [S91].
15. **`maxMktSz`/`maxLmtAmt`.** They were described as "USD caps for spot". Per [S15], `maxMktSz` for SPOT/MARGIN is in USDT, `maxLmtAmt` is a general USD cap for limit orders, and `maxMktAmt` is SPOT/MARGIN only.

**Gaps filled:**

- US/AU and EEA REST + WS URLs (production and demo) [S78].
- Demo market data "can't be used as a reference" for live [S77].
- Observed demo `instIdCode` for SOL-USDT-SWAP [S85].
- `instIdCode` changes on relist [S65b].
- The reduce-only aggregate rule and `cancelSource` 22/23 [S17][S31].
- `slippagePct` semantics; `tradeQuoteCcy`; `54109` + `activate-feature` [S17][S67][S88].
- `state=test`; `upcChg` minSz→lotSz coupling [S15].
- `volCcy` is base currency for derivatives [S35].
- Funding bills use `pnl` for the amount [S52].
- `books-rpi` [S38].
- ccxt `createOrder` via batch-orders, and spot `tgtCcy` default `base_ccy` [S82].
- Third-party (non-official) reports that the Tokyo migration finished [S89].
- Agent Trade Kit clarification [S90].
- **KYC Level 2 required for live API order placement (`59113`)** [S92].

**Still UNVERIFIED / not documented after this pass:**

- Hong Kong → Tokyo completion (officially).
- Tick-rounding behaviour for SPOT/SWAP.
- The min-notional threshold behind `51020`/`51120`.
- What "Transfer privilege" maps to.
- Multi-account WS login.
- Isolated perps.
- Whether USDC/USD_UM swaps will return.
- How far demo market data diverges from live.
- ccxt `reduceOnly` behaviour in practice.
- Rate-limit penalties.
- Cancel-on-disconnect.

### Pass 2 — 2026-10-10

A second independent fact-check (resumed after an interruption) again assumed every safety-relevant claim was wrong until re-confirmed. It did not rely on pass 1's notes or files.

**Method.**

- **Docs.** The API reference (`/docs-v5/en/`, about 5.2 MB), the changelog (`/docs-v5/log_en/`, newest entry still 2026-09-30) and the best-practice page (`/docs-v5/trick_en/`) were downloaded with `curl` and converted to text with a small stdlib script. Each cited section was then read by anchor.
- **Regional docs.** `app.okx.com/docs-v5/en/` and `my.okx.com/docs-v5/en/` were downloaded the same way.
- **Help pages.** The demo-trading and migration pages were read with WebFetch. An extra web search looked for an official Tokyo-completion notice.
- **SDKs.** PyPI JSON for both packages. Raw python-okx files plus GitHub API stats. ccxt `async_support/okx.py` and `pro/okx.py` at the **`v4.5.85` tag**, ccxt `master`, and the **published 4.5.85 wheel** (opened as a zip without installing or importing it).
- **Market data.** Anonymous public `GET`s only: no key, nothing signed, no orders.

**Re-confirmed against the official text** (no change needed):

- **Verdict and auth.** Verdict full. Key permissions Read/Trade/Withdraw, with Trade including "funding transfer". 20 IPs per key. 14-day expiry for unbound trade/withdraw keys, where only WS login counts as use. Demo keys don't expire. REST headers and pre-hash, ISO-ms timestamp, 30 s / `50102`. WS login in Unix seconds signing `GET/users/self/verify`, 30 s expiry, `60009` [S2][S3][S6].
- **Environments.** Production and demo URLs, the `x-simulated-trading: 1` header and the demo key path [S10][S11]. US/AU and EEA REST and WS hosts for production and demo [S78]. `openapi.okx.com` and the regional-domain rule [S1][S72]. Port 8443 ends 2026-10-31 [S64].
- **Rate limits.**
  - Model: per User ID / IP / connection; per-instId for trading; independent place/amend/cancel; shared REST/WS; one-order batch counts as single.
  - `51513` (3 amends in flight); 1000/2 s sub-account cap with `50061`, spot/margin exempt; fill-ratio tiers VIP5+ only, 1,000 to 10,000.
  - `50011` with HTTP 200 or 429 [S14][S62].
  - **Every number in the per-endpoint table** was re-extracted from the endpoint headings and matches.
- **WS limits.** 3 conn/s per IP, 480 ops/h, 30 s idle, text ping/pong, 30 connections per private channel per sub-account plus `channel-conn-count-error`, 64 KB subscribe [S4][S5][S7]. `64008` on public/private, extended to business in the changelog [S8][S71].
- **Order book.**
  - Channel list and cadences; VIP4+ for `books(50)-l2-tbt` [S38][S91]; the best-practice page still says VIP5 (stale) [S74].
  - `seqId`/`prevSeqId` rules: snapshot `-1`, heartbeat `seqId == prevSeqId`, reset `seqId < prevSeqId`. Checksum fixed to 0 [S38][S70].
  - Subscription conflict; SBE access rules and opcode-9 ping [S65b].
- **Market data.** REST book 400 levels / 50 ms, books-full 5000 / 1 s [S34]. Candles: 1,440 bars, 300 per call, UTC+8 vs `utc` bar lists, row format, `vol`/`volCcy` units [S35]. WS candle names on `/business`; `trades` (aggregated, `count`, `seqId`) vs `trades-all` (business) [S39][S40]. Ticker / mark-price / price-limit / funding cadences [S41][S44][S46][S47]. Incremental instruments pushes [S66].
- **Place order.**
  - `ordType` list; post-only semantics; `tdMode` table (SWAP: `cross` only in the REST table).
  - `reduceOnly` scope, aggregate rule and no auto-trim.
  - `clOrdId` rules; `tag` 16 characters; `tgtCcy`, `banAmend`, `pxAmendType`, `slippagePct` and `tradeQuoteCcy` text.
  - Tick rounding documented only for OPTION.
  - Mandatory master-level STP with the taker's mode deciding [S17].
- **Other trading.**
  - Batches: 20 per request, 300/2 s; Portfolio-margin batch all-or-nothing [S18][S20][S22].
  - `sCode=0` is acceptance only [S19][S21].
  - Amend `newSz` is the total, and `newSz` ≤ filled makes the order `filled`; `cxlOnFail`; `reqId` [S21].
  - mass-cancel options/MMP only [S23].
  - CAA: `0` or `[10,120]` s, 1/s, tag-level, max 20 tag timers, heartbeat advice [S24].
- **WS order entry and private channels.**
  - WS order entry: `instIdCode` integer, `id` required, shared limits [S33][S73].
  - `orders`: no initial push; `cancelSource` 20/22/23/31/32; dedupe rules [S31].
  - `fills`: VIP4+, numeric-only `clOrdId` echo, future 20-connection cap [S32].
  - Post-only `live` push change [S68].
- **Instruments.** `tickSz`, `lotSz` (`51121`), `minSz`, `ctVal` (linear base / inverse USD), `lever`, `maxMktSz` in USDT for spot, `maxLmtAmt`, `maxMktAmt`, the `state` list incl. `post_only` and `test`, `upcChg` with the minSz→lotSz coupling, and `instIdCode` differing per environment [S15]. 500 / 4,000 pending caps and the 1,000-maker cap [S12].
- **Funding, account and fees.**
  - Funding: "currently set at 8 hours" with 6/4/2/1 h; derive the interval from the timestamps; history 3 months, max 400 per call, `realizedRate` [S42][S43].
  - Bills: 173/174, read `pnl` [S52].
  - Fees: positive = rebate, the zero-fee caveat [S55].
  - `orders-history`: unfilled cancels kept 2 h; `orders-pending`: 100 per page [S27][S28].
- **Sub-accounts and demo.**
  - Sub-account API key: master only, IP-bound master key, `read_only`/`trade`, 20 IPs, 1/s [S59]. Sub-account balances 6/2 s [S60].
  - "Transfer privilege" wording; transfer out to master by default [S60][S87].
  - Demo top-up: BTC 1 / ETH 1 / USDT 5000 / OKB 100, 3 increases per day, all-or-nothing [S56].
  - Demo help: separate market data, no tier distinctions, sub-accounts created live then usable in demo [S77].
  - KYC Level 2 changelog [S92].
- **Latency.** The migration notice still has no completion statement (published 2026-05-14, rescheduled 2026-06-12, metadata modified 2026-08-19) [S75]. A web search found no official completion notice, only third-party reports [S86][S89].
- **SDKs.**
  - python-okx 0.4.4 (2026-09-07, ≥3.7); README "unofficial"; sync `httpx.Client`; `flag='1'` default; `www.okx.com`; 863 stars, 11 open issues + PRs [S79][S80]. The sample market-maker repo is still 404 [S81].
  - ccxt 4.5.85 (2026-10-01, ≥3.10) [S84].
  - ccxt REST `has` flags, `hostname`, the batch `createOrder`, broker `clOrdId`/`tag`, `tgtCcy` default and `timezone='UTC'` logic. The 4.5.85 tag and the wheel agree [S82].
- **Observed values.** SOL-USDT-SWAP, BTC-USDT-SWAP and LIT-USDC values, demo `instIdCode`, `51001` for SOL-USDC-SWAP and BTC-USD_UM-SWAP, `51000` for `instFamily=BTC-USDC`, and the 8 h SOL interval. All identical on re-fetch [S85].

**Corrected:**

1. **ccxt.pro OKX WebSocket hosts (safety-relevant).** The doc said ccxt.pro uses `wss://ws.okx.com:443/ws/v5` and that "port 443 is fine after the 8443 shutdown", and pass 1 listed this as confirmed. That was read from `master`. The **released** 4.5.85 (the PyPI wheel and the `v4.5.85` tag) hard-codes `wss://ws.okx.com:8443/ws/v5` and `wss://wspap.okx.com:8443/ws/v5`, which OKX stops accepting on 2026-10-31 [S64][S83][S84]. The `:443` change landed on master after the 4.5.85 upload, and no newer release existed on 2026-10-10. Fixed in the SDK section, the Adapter plan override list, the Unsupported list, Gotcha 16, Open question 13 and Sources S83/S84. It is not blocking, because the plan uses a native WS client.
2. **`funding-rate?instId=ANY`.** The doc said it "returns all perps". The docs say it covers perpetuals **and X-Perp FUTURES**. Observed: 737 rows, of which 237 were `FUTURES` [S42][S85]. Fixed in Market data (REST), Funding, the Adapter plan (`get_funding`) and Gotcha 34.
3. **ccxt `reduceOnly` nuance.** "dropped only in hedged mode" implied ccxt detects the account mode. It follows ccxt's own `hedged` param/option (default off) and never reads `posMode`. The `'hedged': True` in ccxt's source is only its `features` capability map [S82]. Fixed in the SDK section, Gotcha 29 and Open question 9.

**Gaps filled:**

- `kycLv` in `GET /account/config` (the master's level for sub-account keys), with a startup check before live orders [S53]. Added to Authentication, the Account table, `connect()` and Gotcha 32.
- HTTP 429 also carries `50013` "Systems are busy", so branch on `code` [S62]. Added to Rate limits and Gotcha 33.
- `instIdCode` can be `null` when not generated, so there is no WS order entry for such instruments [S15].
- Demo instrument rules besides `instIdCode` differ (SOL-USDT-SWAP `lever` 50 vs 100, `maxMktSz` 10000 vs 39000, observed) [S85]. Added to Environments, Gotcha 4 and Open question 14.
- `cancelSource` 27 (price-limit check) and 33 (max matches per taker) [S31].
- ccxt.pro `createOrderWs` defaults to WS `batch-orders` [S83].
- Swap count cross-checked: 500 swaps in both `/public/instruments` and `/market/tickers`, and no USDC or USD_UM swap in either [S85].

**Still UNVERIFIED / not documented after pass 2:** the same list as pass 1, plus when ccxt will release the `:443` fix and which other demo instrument rules differ from production.
