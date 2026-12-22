# Binance — API research

> Researched 2026-10-09 for Phase 1. Every trading-safety claim cites a source; anything not confirmed in official docs is marked **UNVERIFIED**.

Scope: **Binance Spot** (ccxt id `binance`) and **Binance USDⓈ-M Futures** (ccxt id `binanceusdm`). COIN-M futures, margin, options and Portfolio Margin are out of scope.

How to read this file:

- Tags like [S15] point to the numbered list in **Sources** at the bottom. Sources are official Binance docs, Binance's official GitHub repos and Binance help-centre pages unless the list says otherwise.
- **Observed** means we saw it ourselves on 2026-10-09 with an anonymous public call (no API key), for example `GET https://fapi.binance.com/fapi/v1/exchangeInfo` [S48]. That is real venue behaviour but not a documented promise, so values can change. Always re-read them at runtime.
- The newest Spot changelog entry is 2026-09-18 [S8]. The newest USDⓈ-M entry in the Derivatives changelog is 2026-09-28 [S32]. Several 2025–2026 changes break older code (see **Gotchas**).
- This file was independently fact-checked twice on 2026-10-09 (UTC). The **Verification log** at the bottom lists what was re-checked, against which source, and what changed in each pass.

---

## Verdict — usable public trading API? **full**

Binance has a complete, documented public trading API for both Spot and USDⓈ-M perpetual futures, with REST, a WebSocket API for order entry, and WebSocket market and user-data streams [S1][S6][S15][S23]. Everything this terminal needs is documented:

- **Market data:** instrument rules (`exchangeInfo` filters), order books with a documented snapshot-plus-diff resync procedure, trades, klines, mark price and funding.
- **Trading:** post-only orders (`GTX` on futures, `LIMIT_MAKER` on spot), reduce-only (futures), client order IDs, amend, cancel, cancel-all per symbol and batch endpoints (futures).
- **Exchange-side dead-man switch:** `countdownCancelAll`, on futures only [S28].
- **Rate limits:** a weight budget per IP plus an order-count budget per account. Both are reported in response headers [S2][S15].
- **Paper trading:** a **Demo Trading** environment for spot and futures [S13][S43], plus the older Spot Testnet [S14].

Things to plan around:

1. **Sub-accounts** are supported, but you can't pick one per request. Each sub-account needs its own API key [S40][S42].
2. **The IP weight budget is per IP, not per key** [S1][S15]. Every sub-account trading from our one VPS shares it.
3. **The 2026 WebSocket changes are breaking.** Futures streams moved to `/public`, `/market` and `/private` paths. Legacy paths stopped delivering market and private data after 2026-04-23 [S18][S32]. The Spot `listenKey` user stream was retired on 2026-02-20 [S8].
4. **Spot has no reduce-only, no dead-man switch, and no batch order placement** in REST or the WebSocket API (Not documented) [S3][S6].
5. **The futures test environment is not a mirror of mainnet.** Demo futures has a different symbol list, a different weight budget (6,000/min vs 2,400/min) and its own prices and funding rates (observed [S48]). Use it to test order flow, not to calibrate signals or rate limits.
6. **Futures position mode is shared with COIN-M** since the COIN-M/USDⓈ-M integration. Changing it flips both, and it is rejected while either has open orders or positions [S34].

## Official sources — docs, API reference, SDKs, status page, changelog URLs

| What | URL | Notes |
|---|---|---|
| Developer portal | https://developers.binance.com/en | New "catalog" URLs (`/en/docs/catalog/...`) appear alongside older `/docs/...` URLs. Both were live on 2026-10-09. |
| Spot docs (rendered) | https://developers.binance.com/docs/binance-spot-api-docs | [S1][S2][S4] |
| Spot docs (source of truth, Markdown) | https://github.com/binance/binance-spot-api-docs | Official repo. `rest-api.md`, `web-socket-api.md`, `web-socket-streams.md`, `user-data-stream.md`, `filters.md`, `enums.md`, `errors.md`, `faqs/` [S3][S5][S6][S7][S11][S12] |
| Spot changelog | https://github.com/binance/binance-spot-api-docs/blob/master/CHANGELOG.md | [S8]. Last updated 2026-09-18 |
| USDⓈ-M Futures docs | https://developers.binance.com/docs/derivatives/usds-margined-futures/general-info | [S15]. Common definitions [S16] |
| USDⓈ-M API catalog | https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade | [S29]. WS stream pages [S21][S22] |
| Derivatives changelog | https://developers.binance.com/docs/derivatives/change-log | [S32]. Newest entry 2026-09-28 |
| Futures error codes | https://developers.binance.com/docs/derivatives/usds-margined-futures/error-code | [S31] |
| Spot Demo Mode / Spot Testnet | https://developers.binance.com/docs/binance-spot-api-docs/demo-mode/general-info · https://developers.binance.com/docs/binance-spot-api-docs/testnet/general-info | [S13][S14] |
| Official Python SDKs | https://github.com/binance/binance-connector-python | Modular packages `binance-sdk-spot`, `binance-sdk-derivatives-trading-usds-futures`, `binance-sdk-sub-account` [S33][S36][S37][S42]. Docstrings link to the new catalog URLs and are often the easiest machine-readable copy of the futures docs. |
| Status | `GET https://api.binance.com/sapi/v1/system/status` → `{"status":0,"msg":"normal"}` | [S45]. Observed returning `normal` [S48]. The docs give only the example value 0 = "normal"; other values are Not documented. A status web page is **Not documented**. |
| Help centre (keys, sub-accounts, demo) | https://www.binance.com/en/support/faq | [S39][S40][S43] |

## Products & symbols — perp/spot, native symbol format, mapping to our normalised format (`SOL-PERP`, `LIT/USDC`)

**Native format.** Base and quote are concatenated with no separator: `SOLUSDT`, `SOLUSDC` [S48]. Never split the string to find base and quote. Read `baseAsset` and `quoteAsset` from `exchangeInfo` [S48]. Stream names use the **lowercase** symbol (`solusdt@aggTrade`) [S17].

**USDⓈ-M futures** (`GET /fapi/v1/exchangeInfo`, `futuresType: U_MARGINED`). Observed 2026-10-09 [S48]:

| `contractType` | Count | Examples | Use in this terminal |
|---|---|---|---|
| `PERPETUAL` | 703 | `SOLUSDT`, `SOLUSDC`, `1000PEPEUSDT` | Yes |
| `TRADIFI_PERPETUAL` | 217 | `XAUUSDT`, `TSLAUSDT` | Not initially. These have trading sessions (`GET /fapi/v1/tradingSchedule` [S32]). This contract type is **not** listed in the Common Definition page [S16], so the docs lag the live API. |
| `CURRENT_QUARTER` / `NEXT_QUARTER` | 2 + 2 | `BTCUSDT_261225`, `BTCUSDT_270326` | No (dated futures) |

- **Quote / margin assets** (observed): USDT 879, USDC 39, USD1 3, U 2, BTC 1 [S48].
- **Status** (observed): `TRADING` 789, `SETTLING` 134 (delisted or settling), `PENDING_TRADING` 1 [S48]. Only symbols with `status == "TRADING"` can be traded.
- **Non-ASCII symbols:** Chinese-character symbols exist since 2025-10-09. They must be UTF-8 percent-encoded in REST requests [S32]. Observed: some live symbols are non-ASCII [S48].
- **1000× contracts:** symbols such as `1000PEPEUSDT` (base `1000PEPE`) quote the price of 1000 units [S48]. Cross-venue arbitrage must apply that multiplier when comparing with spot `PEPEUSDT` or another venue. (The ×1000 meaning comes from the base-asset name; Binance doesn't document it explicitly. **UNVERIFIED**.)

**Spot** (`GET /api/v3/exchangeInfo`). Symbols are `BASEQUOTE`, for example `SOLUSDT` and `SOLUSDC` [S48]. Spot symbols have `status` values, including `CANCEL_ONLY` since 2026-07 [S8].

**Mapping** (decided in `docs/DECISIONS.md` D-027; USDT default confirmed by the owner 2026-10-10):

| Binance | Our normalised symbol | Rule |
|---|---|---|
| Futures `SOLUSDT` (PERPETUAL, margin USDT) | `SOL-PERP` | Default perp = the USDT-margined contract. Only USDⓈ-M markets with `contractType=PERPETUAL` and `status=TRADING` are mapped. |
| Futures `SOLUSDC` (PERPETUAL, margin USDC) | `SOL-USDC-PERP` for BTC, ETH, SOL, HYPE, LIT, PRL only (D-055) | Binance lists **two** perps for many bases, so D-027 fixes `SOL-PERP` to the USDT one. Since Phase 2 the USDC-margined perp of an allowlisted base is `BASE-USDC-PERP` (on 2026-10-10 Binance listed it for BTC, ETH and SOL only). Every other USDC-margined perp stays out of `get_markets()` and raises "unknown symbol"; the adapter never falls back to the other contract. The symbol map is keyed by (symbol, market type), because `SOLUSDC` is both this perp and spot `SOL/USDC`. |
| Futures `1000PEPEUSDT` | `1000PEPE-PERP` + `contract_multiplier=1000` in metadata | Keep the venue's base name; never silently rescale prices. `contract_multiplier` is added to `MarketMeta` by Phase 7 at the latest (D-027). |
| Futures `TRADIFI_PERPETUAL`, dated futures | **not representable yet** | Left out of `get_markets()` (D-027). |
| Spot `SOLUSDC` | `SOL/USDC` | `baseAsset/quoteAsset` |
| Spot `SOLUSDT` | `SOL/USDT` | same |

For reference, ccxt's unified symbols are `SOL/USDT:USDT` (USDT-margined perp) and `SOL/USDT` (spot) [S47].

## Environments — mainnet/testnet REST + WS URLs, how to get testnet funds

| Environment | REST | WS market streams | WS API (order entry) | Source |
|---|---|---|---|---|
| **Spot mainnet** | `https://api.binance.com` (also `api-gcp`, `api1`–`api4`) · public data only: `https://data-api.binance.vision` | `wss://stream.binance.com:9443` or `:443` · public data only: `wss://data-stream.binance.vision` | `wss://ws-api.binance.com:443/ws-api/v3` (port 9443 also) | [S1][S5][S6] |
| **Spot Demo Mode** | `https://demo-api.binance.com/api` | `wss://demo-stream.binance.com/ws` and `/stream` (port 9443 also) | `wss://demo-ws-api.binance.com/ws-api/v3` | [S13][S33] |
| **Spot Testnet** | `https://testnet.binance.vision/api` (also `api1.testnet.binance.vision`) | `wss://stream.testnet.binance.vision` (port 9443 also) | `wss://ws-api.testnet.binance.vision/ws-api/v3` | [S14][S33] |
| **USDⓈ-M mainnet** | `https://fapi.binance.com` | `wss://fstream.binance.com/public`, `/market`, `/private` (see the WebSocket section) | `wss://ws-fapi.binance.com/ws-fapi/v1` | [S15][S18][S23] |
| **USDⓈ-M "testnet" per General Info** | `https://demo-fapi.binance.com` | `wss://demo-fstream.binance.com` | Not documented (no demo WS API host in the SDK constants; ccxt uses `wss://testnet.binancefuture.com/ws-fapi/v1` in demo mode [S47]) | [S15] |
| **USDⓈ-M legacy testnet** | `https://testnet.binancefuture.com` | `wss://fstream.binancefuture.com` (SDK constant; the changelog set it on 2024-01-24 [S32]) | `wss://testnet.binancefuture.com/ws-fapi/v1` | [S23][S32][S33] |

**Futures test environment is inconsistent in the docs.** The General Info page calls `demo-fapi.binance.com` "testnet" [S15]. The official SDK constants define `testnet.binancefuture.com` as TESTNET and `demo-fapi.binance.com` as DEMO (REST only) [S33]. The WS API page still lists `testnet.binancefuture.com` [S23]. ccxt now refuses futures sandbox mode ("testnet/sandbox mode is not supported for futures anymore … consider using the demo trading instead") [S47].

**What we observed on 2026-10-09** [S48]:

- All of these hosts answered `GET .../ping` with HTTP 200.
- `demo-fapi.binance.com` and `testnet.binancefuture.com` returned **identical** `premiumIndex` and `exchangeInfo` responses (same mark price, funding rate and 742-symbol list). They look like two names for one backend.
- Demo futures is **not** a copy of mainnet:
  - `REQUEST_WEIGHT` is **6,000/min**, versus 2,400/min on mainnet. ORDERS limits match (300/10 s, 1,200/min).
  - It lists 742 symbols, including contract types mainnet doesn't show (`CURRENT_WEEK`, `CURRENT_QUARTER DELIVERING`). Mainnet lists 924.
  - Mark price and funding rate differ from mainnet at the same moment.
- Spot Demo matched mainnet: same rate limits, same SOLUSDT filters, same last price.
- `demo-fstream.binance.com` and `fstream.binancefuture.com` deliver `markPrice` on both the routed (`/market/ws/...`) and the legacy unrouted (`/ws/...`) path.

**Recommendation:** use **Demo Trading** (`demo-api` / `demo-fapi`) as our "testnet". For spot, Binance says Demo Mode "always has the same features as the live exchange" and has realistic prices, while Testnet can preview features and has independent market data [S13]. For futures, Demo is good for order-flow testing. Don't use it to calibrate rate-limit pacing or signal thresholds.

**Demo and testnet keys and funds**

- **Demo Trading:** log in to Binance, open Demo Trading (`demo.binance.com`) and create an API key on its API Management page [S13][S43]. Demo covers Spot, USDⓈ-M and COIN-M [S43]. Balances can be reset at any time from the UI (Assets → Reset, separately for Spot and Futures). Pending orders must be cancelled first [S43]. Demo is available only in some countries and regions [S43]. Demo may differ from live in chart data, order-book pricing and execution [S43]. Spot Demo has the same IP limits, unfilled-order count and filters as live; during Demo maintenance you can't place or cancel orders [S13].
- **Spot Testnet:** generate keys at `https://testnet.binance.vision/`. New users get balances automatically. Funds are virtual. The testnet resets about monthly without notice (orders wiped, balances refreshed, keys kept since Aug 2020). Only `/api` endpoints work, **no `/sapi`** [S14].
- **Legacy futures testnet funding:** Not documented in the sources read.
- **`/sapi` on Demo:** not available. Observed: `GET https://demo-api.binance.com/sapi/v1/system/status` returns an nginx **404**, while the same path on `api.binance.com` returns `{"status":0,"msg":"normal"}` [S48]. ccxt's source says the same ("demotrading does not support sapi endpoints") [S47]. Binance's Demo docs don't mention `/sapi` either way [S13]. So sub-account, key-permission and system-status calls can't be tested on Demo.

## Authentication — key type, signing scheme, API/agent keys, can keys be trade-only with withdrawals disabled? IP whitelist?

**Key types and signing**

- **Header:** `X-MBX-APIKEY: <api key>` on every keyed request. Signed endpoints also take `timestamp` and `signature` parameters [S1][S15].
- **HMAC-SHA256:** "system-generated" keys. Hex signature of `query string + body` using the secret [S1][S39]. Binance's key-type FAQ calls HMAC **deprecated** and recommends asymmetric keys [S10].
- **RSA:** PKCS#8 keys. RSASSA-PKCS1-v1_5 with SHA-256, base64-encoded [S1][S15].
- **Ed25519:** "self-generated" keys. Recommended by Binance for performance and security; base64 signature [S1][S10].
  - `session.logon` accepts **only Ed25519** keys, on both the spot WS API [S6] and the futures WS API [S23].
  - The spot user stream via `userDataStream.subscribe.signature` works with **any** key type [S8].
  - Futures **REST** with Ed25519: the futures General Info page describes only HMAC and RSA [S15]. The official futures SDK README says "You can use `RSA` or `ED25519` keys for signing requests" on the REST API [S51]. Treat it as supported, and confirm on Demo before relying on it.
- **Encoding:** non-ASCII characters must be percent-encoded before signing. Non-conforming requests are rejected with `-1022` since about 2026-01-15 [S1][S8].

**Timing**

- `timestamp` is in milliseconds (spot also accepts microseconds). `recvWindow` defaults to 5000 ms [S1][S15]. Max is 60000: spot states it in General Info [S1]; for futures it appears only in per-endpoint parameter tables (e.g. Modify Order) [S25].
- Futures accepts a request only if `timestamp < serverTime + 1000` and `serverTime − timestamp <= recvWindow` [S15]. Otherwise you get `-1021`. A separate matching-engine check returns `-5028` [S31].
- → Keep the clock NTP-synced and track the offset to `GET /fapi/v1/time` and `GET /api/v3/time`.

**Permissions and IP whitelist** (key safety policy)

- **Readable flags.** `GET /sapi/v1/account/apiRestrictions` returns `ipRestrict`, `enableReading`, `enableSpotAndMarginTrading`, `enableFutures`, `enableWithdrawals`, `enableInternalTransfer`, `permitsUniversalTransfer`, `enableMargin`, `enableVanillaOptions`, `enableFixApiTrade`, `enableFixReadOnly`, `enablePortfolioMarginTrading` [S38]. This is mainnet only (`/sapi`).
- **Trade-only with withdrawals disabled: yes.** Withdrawals are a separate permission, and "Adding IP access (IPv4 format) restrictions is mandatory to enable withdrawal permission" [S39].
- **IP whitelist: yes (IPv4).** Since 2023-01-30, system-generated (HMAC) keys **without** IP restriction can only have **Enable Reading** [S39]. In practice, a trading HMAC key must be IP-whitelisted to our VPS, which matches our policy.
  - That rule is stated **only for HMAC keys** [S39]. Whether a self-generated Ed25519/RSA key can trade without an IP restriction is **UNVERIFIED**. So our own `ipRestrict` check (below) is the real safeguard, not Binance's rule.
- **Other asset-moving flags.** Besides withdrawals, a key can carry `enableInternalTransfer` and `permitsUniversalTransfer` [S38], and a sub-account key can be created with `canUniversalTransfer` [S42]. These move funds between accounts and wallets. A trade-only key should have them off.
- **Futures permission caveat.** A key created *before* the futures account was opened, or with Portfolio Margin active, can't get the Futures permission [S39]. Create keys after enabling futures.
- **Endpoint security types (futures):** `NONE`, `TRADE`, `USER_DATA`, `USER_STREAM`, `MARKET_DATA`. `TRADE` and `USER_DATA` need a signature; `USER_STREAM` and `MARKET_DATA` need only the API key [S15]. Spot has `NONE`, `TRADE`, `USER_DATA`, `USER_STREAM`, and every type except `NONE` is signed [S3].
- **Agent / delegated trading keys:** Not documented. There is no Hyperliquid-style "agent key" concept. Sub-account keys are covered below.

**Adapter rule (our policy, not a Binance rule).** On `connect()` against mainnet, call `GET /sapi/v1/account/apiRestrictions` (IP weight 1 [S38]).

- **Refuse to arm** if `enableWithdrawals`, `enableInternalTransfer` or `permitsUniversalTransfer` is `true`, or `ipRestrict` is `false`.
- **Warn** if `enableMargin` or `enableVanillaOptions` is `true`; the terminal never needs them. (On a spot-trading sub-account key, margin comes bundled with `canTrade` [S42], so this warning is expected there.)
- Whether a **sub-account's own key** can call `apiRestrictions` is **UNVERIFIED**. If it can't, the master can read the key's IP restriction (`GET /sapi/v1/sub-account/subAccountApi/ipRestriction`) and the sub-account's key list (`GET /sapi/v1/sub-account/subAccountApi`) [S42]. Whether that list includes the permission flags is **UNVERIFIED**.

## Sub-accounts — support, how to select one per request

- **Supported.** Regular users are limited to **5** sub-accounts. The cap rises with VIP level: personal accounts get 5 (Regular, VIP 1), 10 (VIP 2–3), 20 (VIP 4–6), 30 (VIP 7–9); entity accounts get 5 (Regular, VIP 1), then 30–100 (VIP 2–8) and 200 (VIP 9) [S40].
- **Eligibility:** "available to all Binance users who complete identity verification and enable Two-Factor Authentication (2FA)" on the master [S40]. Sub-accounts are created automatically for eligible VIP 1+ accounts [S40]. A sub-account itself doesn't require 2FA (it verifies email on first login), but the FAQ recommends enabling it [S40].
- **Per-request selection: not supported.** There is no header or parameter for this. Each sub-account has its own API keys, **up to 30 per sub-account** [S40]. The master can create and edit sub-account keys in its API Management UI [S40].
- **Master-only endpoints** (all `/sapi`, mainnet only) [S42]:
  - `GET /sapi/v1/sub-account/list`
  - `POST /sapi/v1/sub-account/virtualSubAccount`
  - `POST /sapi/v1/sub-account/futures/enable`
  - Transfers: `POST /sapi/v1/sub-account/universalTransfer`, `POST /sapi/v1/sub-account/futures/internalTransfer`
  - Futures summaries and positions: `GET /sapi/v2/sub-account/futures/accountSummary`, `GET /sapi/v2/sub-account/futures/positionRisk`
- **Sub-account API keys by API** [S41][S42]:
  - Create: `POST /sapi/v1/sub-account/subAccountApi`. UID weight 3000.
    - Permission flags (all default `false`): `canTrade`, `canMarginLoanRepay`, `canFuturesTrade`, `canUniversalTransfer`, `canVanillaOptions`. There is **no withdrawal flag**. For our use, set only `canTrade` and/or `canFuturesTrade`.
    - `canTrade` is described as "Spot & Margin trading permission" [S42], so on these keys spot trading can't be granted without margin trading. Expect `enableMargin` to read `true` on a spot-trading sub-account key (see the arm policy in **Authentication**).
    - IP `status`: 1 = unrestricted, 2 = trusted IPs (needs `ipAddress`), 3 = third-party IP restriction (needs `thirdPartyName`).
    - Optional Ed25519 `publicKey`. "The caller must pass the KYC IP restriction check." Asset sub-accounts are not supported.
  - Also: query (`GET /sapi/v1/sub-account/subAccountApi`), change permissions (`POST /sapi/v1/sub-account/subAccountApiPermission`), delete (`DELETE /sapi/v1/sub-account/subAccountApi`). All UID weight 3000.
  - IP restriction: `POST /sapi/v2/sub-account/subAccountApi/ipRestriction`, read with `GET /sapi/v1/sub-account/subAccountApi/ipRestriction`.
  - These sit under the "VIP and institutional sub-account" catalog. Whether a regular (non-VIP) master can call them is **UNVERIFIED**.
- **Transfers and withdrawals:** the FAQ answers "Can I withdraw assets from my sub-account?" with "No, only the master account can manage asset transfers" [S40]. That is a help-centre statement, not an API contract, so our `apiRestrictions` check still runs on every key.
- **Rate limits per sub-account:** the API **order** limits for each sub-account are the same as for the master. Futures: 300 orders / 10 s and 1,200 / min. Spot: 100 / 10 s and 200,000 / 24 h [S40]. The spot unfilled-order count is tracked "by (sub)account" and shared across all IPs, keys and APIs of that account [S9].
- **IP weight is not split per sub-account.** Weight is per IP ("based on the IPs, not the API keys") [S1][S15]. So all sub-accounts trading from our VPS share one weight budget. (Inference from those two statements; Binance doesn't spell out the sub-account case.)
- **Spot user data for several sub-accounts on one socket:** a single spot WS API connection can hold `userDataStream.subscribe.signature` subscriptions for several accounts (one per account, up to 1,000 active and 65,535 over the session's lifetime), each signed with that account's key [S6]. The futures WS API has no equivalent method (only `userDataStream.start` / `.ping` / `.stop` for listenKeys [S34]), so each futures account needs its own `listenKey`. `/private/stream` does accept several listenKeys on one connection [S18].

**Design consequence:** one adapter instance per (sub-account API key, product). The master key, if stored at all, should be read-only. Grids-per-sub-account is capped by the owner's sub-account allowance (5 for a regular user).

## Rate limits — exact budget model, weights, WS limits, what happens on breach

**Live budgets** (from `exchangeInfo.rateLimits`, observed 2026-10-09 [S48]; read them at runtime, don't hardcode):

| Product | Limiter | Window | Limit | Scope |
|---|---|---|---|---|
| Spot | `REQUEST_WEIGHT` | 1 min | 6,000 | per IP [S2] |
| Spot | `ORDERS` (unfilled orders) | 10 s | 100 | per account [S2][S9] |
| Spot | `ORDERS` (unfilled orders) | 1 day | 200,000 | per account |
| Spot | `RAW_REQUESTS` | 5 min | 300,000 | per IP (raised 2026-04-02 [S8]) |
| USDⓈ-M | `REQUEST_WEIGHT` | 1 min | 2,400 | per IP [S15] |
| USDⓈ-M | `ORDERS` | 10 s | 300 | per account [S15] |
| USDⓈ-M | `ORDERS` | 1 min | 1,200 | per account |

**How usage is reported**

- Headers `X-MBX-USED-WEIGHT-1M` (weight used by this IP) and `X-MBX-ORDER-COUNT-10S` / `-1M` / `-1D` (order count for the account). Rejected orders are not guaranteed to carry the order-count header [S2][S15]. Observed: `x-mbx-used-weight-1m` is present on public responses [S48].
- Windows are **fixed**, not rolling. A 10 s window resets at :00, :10, :20… of each minute, and 1 DAY at 00:00 UTC [S6]. This is documented for spot. For futures it is not stated (**UNVERIFIED**; assume the same).
- WS API responses carry a `rateLimits` array (weight is "accumulated per IP address and is shared by all connections from that address") [S6]. Opening a spot WS API connection costs 2 weight [S6]; a futures WS API handshake costs 5 [S23].
- Query current usage: spot `GET /api/v3/rateLimit/order` (weight 40) and futures `GET /fapi/v1/rateLimit/order` (weight 1) [S34][S35].

**Spot unfilled-order model** [S9]

- Each successful new order adds 1 to the unfilled count. **Orders that get filled reduce it**, so "so long as your orders trade, you can keep trading."
  - Maker orders that fill later can reduce the count by **more than 1** (the FAQ example shows −5).
  - **Cancelling does not reduce it**, and neither does expiry. A grid that places and cancels without fills burns the 10 s budget.
  - Fills never create credit below zero.
- Exceeding the limit returns HTTP 429 with `-1015 "Too many new orders"`.
- `cancelReplace` counts 1 even when the new order is `NOT_ATTEMPTED` [S3]. `order/amend/keepPriority` counts 0 [S3].

**Weight-0 for successful spot orders.** Since 2026-04-02, successful `POST /api/v3/order`, `DELETE /api/v3/order`, `DELETE /api/v3/openOrders`, `cancelReplace`, order-list placement and their WS API equivalents cost **0 weight**. Failed requests are still charged. Exception: `amend/keepPriority` is weight 0 only when the amendment causes the order to expire; otherwise it costs its normal 4 [S8].

**Futures order endpoints use the order budget, not IP weight** [S24][S25][S26][S34]:

| Request | 10 s order count | 1 min order count | IP weight |
|---|---|---|---|
| `POST /fapi/v1/order` (new order) | 1 | 1 | 0 |
| `PUT /fapi/v1/order` (modify) | 1 | 1 | 0 |
| `POST` / `PUT /fapi/v1/batchOrders` | 5 | 1 | 5 |
| `POST /fapi/v1/algoOrder` (since 2026-06-20 [S32]) | 1 | 1 | 0 |

**Other weights we'll use** [S34][S35][S3]:

| Endpoint | Weight |
|---|---|
| Futures `GET /fapi/v1/depth` | 2 (limit 5–50), 5 (100), 10 (500), 20 (1000) |
| Futures `GET /fapi/v1/klines` | 1 / 2 / 5 / 10 by limit [1,100) / [100,500) / [500,1000] / >1000 |
| Futures `aggTrades` / `trades` | 20 / 5 |
| Futures `historicalTrades` | 200 (raised 2026-07-29); data only for the last **1 month** since 2026-03-19 [S32][S34] |
| Futures `premiumIndex` | 1 per symbol, 10 for all |
| Futures `fundingRate` + `fundingInfo` | share a separate 500 / 5 min / IP budget; `fundingInfo` itself is weight 0 [S34] |
| Futures `exchangeInfo` | 1 |
| Futures `account` v3 / `balance` v3 / `positionRisk` v3 | 5 each |
| Futures `openOrders` | 1 per symbol, **40** for all |
| Futures `userTrades` / `income` / `commissionRate` | 5 / 30 / 20 |
| Futures `allOpenOrders` (cancel-all) / cancel / batch cancel / `listenKey` | 1 each |
| Futures `countdownCancelAll` | 10 |
| Spot `GET /api/v3/depth` | 5 (limit 1–100), 25 (101–500), 50 (501–1000), **250** (1001–5000) |
| Spot `klines` / `aggTrades` | 2 / 4 |
| Spot `account` / `myTrades` | 20 / 20 (5 with `orderId`) |
| Spot `openOrders` | 6 per symbol, **80** for all |
| Spot `account/commission` | 20 |
| Spot `order/amend/keepPriority` | 4 |

Futures `ticker/bookTicker` and `v2/ticker/price`: the weight header "is not accurate from this endpoint, please ignore" [S34].

**On breach** [S1][S2][S15][S31]

- **HTTP 429**: back off. Error `-1003` (weight) or `-1015` (orders).
  - Spot REST sends a `Retry-After` header (a number of **seconds**) on 429 and 418 [S1][S2]. The spot WS API returns a `retryAfter` field instead, and that one is a **Unix timestamp in ms** (when the request may be retried, or when a ban lifts) [S6]. Parse them differently.
  - The futures General Info page doesn't mention `Retry-After` (**UNVERIFIED** for futures). Fall back to waiting for the next window boundary.
- **Ignoring 429s → HTTP 418**, an automatic **IP ban** of 2 minutes up to 3 days for repeat offenders [S2][S15].
- **HTTP 403**: a WAF rule was hit. On spot this "can indicate a rate limit violation or a security block" [S1]. Binance warns that **SQL keywords in requests** can trigger the WAF [S1], so keep them out of client order IDs and other free-text fields.
- **Futures `-1008`** (system-level throttling, sent with HTTP 503) [S15]:
  - A definite failure ("100% failure"); retry with backoff and lower concurrency. Not counted toward rate limits.
  - It applies to `POST /fapi/v1/order`, `POST /fapi/v1/batchOrders` and `POST /fapi/v1/order/test`.
  - Exposure-reducing orders are "not affected or prioritized": `closePosition=true`, `positionSide=BOTH` with `reduceOnly=true`, `LONG`+`SELL`, `SHORT`+`BUY`.
  - The page is inconsistent: one bullet says "Close-position, reduce-only, and cancel orders are exempt", while the detailed section says only "not affected or prioritized" and doesn't list cancel endpoints. Treat the exemption as best effort. A kill switch must still retry its cancels.

**WebSocket limits**

| Connection | Limits | Source |
|---|---|---|
| Spot streams | 5 incoming messages / s; 1,024 streams per connection; 300 connection attempts / 5 min / IP; valid 24 h; server ping every **20 s**, pong due within **1 min** | [S5] |
| Spot WS API | 300 connections / 5 min; a connection costs 2 weight; valid 24 h; ping 20 s / pong 1 min | [S6] |
| Futures streams | **10** incoming messages / s (over that = disconnect; repeated = possible IP ban); 1,024 streams per connection; valid 24 h; server ping every **3 min**, pong due within **10 min**. Connection-attempt limit: Not documented. | [S17] |
| Futures WS API | valid 24 h; ping 3 min / pong 10 min; max 5 ping/pong frames / s; a handshake costs 5 weight. `ORDERS` is per UID and shared with REST. `REQUEST_WEIGHT` is per IP and separate from REST, **except** order place/modify/cancel, which share it. | [S23] |

## Market data (REST) — instruments/metadata, order book, trades, candles + supported timeframes, funding (current + history)

| Need | USDⓈ-M futures | Spot |
|---|---|---|
| Instruments and rules | `GET /fapi/v1/exchangeInfo` (all symbols, weight 1) [S34] | `GET /api/v3/exchangeInfo?symbol=` / `symbols=` [S3] |
| Order book snapshot | `GET /fapi/v1/depth?limit=5,10,20,50,100,500,1000`. Excludes RPI orders. `GET /fapi/v1/rpiDepth` includes them [S34]. | `GET /api/v3/depth?limit=1..5000` [S35] |
| Recent trades | `GET /fapi/v1/trades` (excludes insurance-fund and ADL trades) [S34] | `GET /api/v3/trades` [S3] |
| Aggregate trades | `GET /fapi/v1/aggTrades`: past **48 h** only; `startTime`–`endTime` < 1 h [S34] | `GET /api/v3/aggTrades` (weight 4) [S8] |
| Candles | `GET /fapi/v1/klines`. Also `markPriceKlines`, `indexPriceKlines`, `premiumIndexKlines`, `continuousKlines` [S34] | `GET /api/v3/klines` (default 500, **max 1000**, optional `timeZone`) and `uiKlines` [S3] |
| Kline intervals | `1m 3m 5m 15m 30m 1h 2h 4h 6h 8h 12h 1d 3d 1w 1M` [S34] | `1s 1m 3m 5m 15m 30m 1h 2h 4h 6h 8h 12h 1d 3d 1w 1M` [S3] |
| Mark / index / current funding | `GET /fapi/v1/premiumIndex` → `markPrice`, `indexPrice`, `lastFundingRate`, `nextFundingTime`, `interestRate` [S34][S48] | n/a |
| Funding history | `GET /fapi/v1/fundingRate`. With no time range it returns the latest 200 records, ascending; field `rateType` = `Regular` / `Special` since 2026-07-23 [S32][S34] | n/a |
| Funding caps and interval | `GET /fapi/v1/fundingInfo` → `adjustedFundingRateCap`, `adjustedFundingRateFloor`, `fundingIntervalHours`. The docs say it lists "symbols that had … adjustment" [S34]. Observed: it listed **every** TRADING perpetual (all 568 `PERPETUAL` and all 217 `TRADIFI_PERPETUAL`), including SOLUSDT and BTCUSDT, plus 20 symbols that are no longer in `exchangeInfo` [S48]. | n/a |
| Server time / ping | `GET /fapi/v1/time`, `/fapi/v1/ping` | `GET /api/v3/time`, `/api/v3/ping` |

**Candle checks.** Our UI timeframes (1m 15m 1h 4h 12h 1d 3d 1w) are supported on both products. Observed on futures: `interval=1s` returns `-1120 Invalid interval`, `limit=1500` works and `limit=1501` returns `-1130` [S48]. So the futures kline max is **1500**, and futures has **no 1s candles**, even though the Common Definition page lists `1s` [S16]. On spot, `limit=1001` is **silently capped** to 1000 rows, with no error (observed [S48]). Pagination code must not assume "fewer rows than asked = end of data".

## Market data (WebSocket) — channels, subscribe message shape, ping/heartbeat, snapshot vs delta, sequence numbers + resync

### USDⓈ-M futures (routed endpoints, mandatory since 2026-04-23)

| Base | Streams | Source |
|---|---|---|
| `wss://fstream.binance.com/public` | `<symbol>@depth` (250 ms), `@depth@500ms`, `@depth@100ms` (diff book) · `<symbol>@depth<5\|10\|20>[@100ms\|@500ms]` (partial book) · `<symbol>@bookTicker`, `!bookTicker` · `<symbol>@rpiDepth@500ms` | [S18][S21] |
| `wss://fstream.binance.com/market` | `<symbol>@aggTrade` (100 ms) · `<symbol>@markPrice` (3 s) or `@markPrice@1s` · `!markPrice@arr[@1s]` · `<symbol>@kline_<interval>` (250 ms) · `continuousKline`, `miniTicker`, `ticker`, `forceOrder`, `!contractInfo` and others | [S18][S22] |
| `wss://fstream.binance.com/private` | user data, by listenKey (see Account) | [S18] |

**URL forms and subscribing**

- Raw stream: `.../market/ws/solusdt@aggTrade`. Combined: `.../market/stream?streams=solusdt@aggTrade/solusdt@markPrice@1s`. Combined messages are wrapped as `{"stream": "<name>", "data": {...}}` [S17].
- Legacy `wss://fstream.binance.com/ws` and `/stream` **stopped pushing `/market` and `/private` data after 2026-04-23**. Only `/public` streams still arrive there [S17][S18][S32]. The notice also says the legacy paths "will no longer be available", so don't build on them at all [S18]. **This failure is silent:** the socket stays open but goes quiet.
- **Observed on 2026-10-09** (7-second public probes [S48]):

  | URL | Messages |
  |---|---|
  | `fstream.binance.com/ws/solusdt@markPrice@1s` (legacy) | **0**, socket open |
  | `fstream.binance.com/market/ws/solusdt@markPrice@1s` | 6 |
  | `fstream.binance.com/ws/solusdt@depth@100ms` (legacy) | 62 |
  | `fstream.binance.com/public/ws/solusdt@depth@100ms` | 62 |
  | `fstream.binance.com/public/ws/solusdt@aggTrade` (**wrong route**) | **0**, socket open |
  | `fstream.binance.com/market/ws/solusdt@aggTrade` | 33 |

  Subscribing a stream on the wrong route fails the same way: the socket opens, no error, no data. The adapter must hard-code which route each stream belongs to and alarm on silence.
- Live subscribe [S19]:

  ```json
  {"method": "SUBSCRIBE", "params": ["solusdt@depth@100ms"], "id": 1}
  ```

  Reply: `{"result": null, "id": 1}`. Also available: `UNSUBSCRIBE`, `LIST_SUBSCRIPTIONS`, and `SET_PROPERTY` / `GET_PROPERTY` for `combined`. `id` must be an unsigned integer [S19]. (The websocket-market-streams overview page shows a string `id` in its example [S17]; use integers.)

**Heartbeat.** The server sends a ping frame every 3 minutes. Reply with a pong carrying the same payload within 10 minutes. Unsolicited pongs are allowed [S17]. Expect a disconnect at 24 h [S17].

**Diff-depth event fields** [S21]:

| Field | Meaning |
|---|---|
| `e` | `depthUpdate` |
| `E` | event time |
| `T` | transaction time |
| `s` | symbol |
| `U` | first update ID in this event |
| `u` | final update ID in this event |
| `pu` | final update ID of the previous event |
| `b`, `a` | `[price, qty]` pairs to set |
| `ps`, `st` | appended after the 2026 COIN-M/USDⓈ-M integration [S21][S32] |

RPI orders are excluded from depth and bookTicker [S21].

**Futures order-book sync procedure (official)** [S20]:

1. Open `wss://fstream.binance.com/public/stream?streams=<symbol>@depth` (we'll use `@100ms`) and buffer the events.
2. Fetch the snapshot `GET /fapi/v1/depth?symbol=X&limit=1000` and note its `lastUpdateId`.
3. Drop buffered events with `u < lastUpdateId`.
4. The first event to apply must satisfy `U <= lastUpdateId` **and** `u >= lastUpdateId`. (The page doesn't say what to do if no buffered event satisfies this. Our rule: re-snapshot.)
5. For every later event, check `pu == previous event's u`. **If not, resync from step 2.**
6. Quantities are absolute. Quantity 0 means remove the level. A removal for a level you don't have is normal.

**Other futures payloads** [S22]

- `aggTrade`: `p`, `q` (includes RPI trades), `nq` (excludes RPI trades, since 2025-12-31), `T`, `m` (buyer is maker), `a`, `f`, `l`.
- `markPriceUpdate`: `p` mark, `i` index, `P` estimated settle price, `r` funding rate, `T` next funding time, `ap` mark-price moving average (since 2026-03-16 [S32]).
- `kline`: `k.x == true` when the candle is closed.

### Spot

- **URLs:** `wss://stream.binance.com:9443/ws/<stream>` or `/stream?streams=a/b`. Public-data-only mirror: `wss://data-stream.binance.vision` [S5].
- **Streams** [S5]:
  - `<symbol>@depth` (1000 ms) / `@depth@100ms` (diff, fields `U`, `u`)
  - `<symbol>@depth<5|10|20>[@100ms]` (partial)
  - `<symbol>@aggTrade`, `<symbol>@trade`, `<symbol>@bookTicker`
  - `<symbol>@kline_<interval>`: pushes every 1000 ms for `1s`, every 2000 ms for others. Timezone variant `@kline_1h@+08:00`.
- **Retired stream:** `!ticker@arr` was retired 2026-03-26 [S8].
- **Subscribe** shape is the same as futures [S5]. Add `timeUnit=MICROSECOND` to the URL for µs timestamps [S5].
- **Heartbeat:** server ping every **20 s**. Pong due within **1 min**, echoing the ping's payload. Unsolicited pongs are allowed "but will not prevent disconnection", so answer every ping. Ping and pong frames count toward the 5 messages/s limit [S5].
- **`serverShutdown` event:** sent 10 minutes before the server disconnects (streams and WS API, since 2026-05-08). Open a new connection straight away [S5][S8].
- **Spot order-book sync procedure (official)** [S5]:
  1. Open `@depth` and buffer events, noting the `U` of the first one.
  2. Snapshot `GET /api/v3/depth?symbol=X&limit=5000`. If `lastUpdateId` < that first `U`, re-snapshot.
  3. Drop events with `u <= lastUpdateId`.
  4. Apply events in order. If an event's `U > local_update_id + 1`, **events were missed: discard and restart**. Ignore events with `u < local_update_id`.
  5. Snapshots cap at 5000 levels per side. Deeper levels are unknown until they change.
  - Note: a `limit=5000` snapshot costs **250** weight [S3]. For our top-50 depth needs, `limit=100` (weight 5) is enough (our choice, not Binance's recommendation). Caveat: levels beyond the snapshot that later change get inserted by diffs, so the book below level ~100 has gaps. Only trust the top N levels you snapshotted.
  - Spot `@depth` without a suffix is **1000 ms**; use `@depth@100ms` [S5].

## Trading — order types, TIF incl. post-only, reduce-only, client order ids, amend, cancel, cancel-all, batch, dead-man switch / cancel-on-disconnect

### USDⓈ-M futures

- **Order types on `POST /fapi/v1/order`:** `LIMIT`, `MARKET` [S24].
  - Conditional types (`STOP`, `STOP_MARKET`, `TAKE_PROFIT`, `TAKE_PROFIT_MARKET`, `TRAILING_STOP_MARKET`) **moved to the Algo Service on 2025-12-09**. Use `POST /fapi/v1/algoOrder`; the old endpoint returns `-4120` [S31][S32].
  - Conditional orders are capped at **200 across all symbols** [S32].
- **Time in force:** `GTC`, `IOC`, `FOK`, **`GTX` = post-only**, `GTD` (`goodTillDate` must be > now + 600 s; second precision), `RPI` (post-only, matches only App/Web orders; added 2025-11-18) [S16][S24][S32]. Observed: symbols list `GTC IOC FOK GTX GTD` in `exchangeInfo.timeInForce`; `RPI` isn't listed [S48].
  - **GTC is not forever:** "GTC order validity is 1 year from placement" [S16]. A long-lived grid rung must be re-placed before then.
  - `GTD` auto-cancel "might be delayed" in extreme markets [S34].
- **Post-only rejection:** error `-5022` "Due to the order could not be executed as maker, the Post Only order will be rejected" [S31]. The New Order notes also say that with `newOrderRespType=RESULT`, a "LIMIT order with special `timeInForce`" returns its final status, "FILLED or EXPIRED" [S34]. So a crossing GTX order may show up either as a `-5022` reject or as an `EXPIRED` order. Which one happens when is **UNVERIFIED**; the order manager must handle both.
- **`exchangeInfo.orderTypes` is stale:** it still lists `STOP`, `STOP_MARKET`, `TAKE_PROFIT`, `TAKE_PROFIT_MARKET`, `TRAILING_STOP_MARKET` for every symbol (observed [S48]), but `POST /fapi/v1/order` rejects them with `-4120` [S31][S32]. Don't use that list to decide what the order endpoint accepts.
- **Reduce-only:** `reduceOnly=true`. **Can't be sent in Hedge Mode** [S24]; `closePosition` exists only on algo orders, and the two can't be combined [S34]. Errors: `-2022` REDUCE_ONLY_REJECT, `-4062` REDUCE_ONLY_CONFLICT, `-4118` REDUCE_ONLY_MARGIN_CHECK_FAILED, `-2026` order type not supported with reduceOnly [S31]. Reduce-only orders are exempt from the min-notional check (the `-4164` message says "unless you choose reduce only") [S31].
- **Too many open orders:** `-2025` MAX_OPEN_ORDER_EXCEEDED, "Reach max open order limit." [S31].
- **Client order ID:** `newClientOrderId` must be unique among *open* orders and match `^[\.A-Z\:/a-z0-9_-]{1,36}$` [S24]. Binance's own forced orders use prefixes like `autoclose-` and `adl_autoclose` (from a search-result excerpt of the Event Order Update page; **UNVERIFIED**).
- **Other parameters** [S24]:
  - `priceMatch` (`OPPONENT`, `OPPONENT_5`, `QUEUE`, `QUEUE_5/10/20`) can't be combined with `price`. `OPPONENT_10/20` were temporarily removed 2025-10-23 [S32].
  - `selfTradePreventionMode` = `EXPIRE_TAKER` / `EXPIRE_MAKER` (default) / `EXPIRE_BOTH`. It's only effective with `IOC`, `GTC` or `GTD`.
  - `newOrderRespType` defaults to **`ACK`**, so the REST reply doesn't tell you about fills. The user stream does.
- **Amend:** `PUT /fapi/v1/order` (by `orderId` or `origClientOrderId`) [S25]:
  - **LIMIT orders only.** **Both `quantity` and `price` are required.**
  - The modified order "will be reordered in the match queue" (**queue priority is lost**).
  - If the new price or qty fails `PRICE_FILTER` / `PERCENT_PRICE` / `LOT_SIZE`, the amend is rejected and **the order stays as it was**. Our state must not assume the amend happened until it's confirmed.
  - If the order is partially filled and the new qty ≤ executed qty, it is **cancelled**.
  - A GTX order whose new price would cross is **cancelled** (not rejected).
  - Fewer than 10,000 modifications per order (`maxMoveOrderLimit` 10000 in `exchangeInfo`, observed [S48]).
  - Optional `modifyId` (since 2026-07-30; returned as-is, not checked for uniqueness; `ORDER_TRADE_UPDATE` gains field `M`) [S32].
  - Optional `reduceOnly` (since 2026-09-15) is **validation only**: `true` skips the min-notional check if the original order was reduce-only, `-5047` if it wasn't. It never changes the order's reduce-only flag [S25][S32].
  - Batch amend: `PUT /fapi/v1/batchOrders`, max 5 [S34]. History: `GET /fapi/v1/orderAmendment` [S34].
- **Cancel:** `DELETE /fapi/v1/order` (`orderId` or `origClientOrderId`) [S34]. An unknown order gives `-2011` / `-2013` [S31].
- **Cancel all:** `DELETE /fapi/v1/allOpenOrders?symbol=` (symbol **required**, weight 1) [S29]. Algo orders: `DELETE /fapi/v1/algoOpenOrders` [S34]. **There is no single all-symbols cancel**, so the kill switch must loop over every symbol with open orders.
  - The response carries only `code` and `msg` (the official SDK's `CancelAllOpenOrdersResponse` model has no other fields, checked 2026-10-10 [S34]). It names no orders and gives no count, so it is not proof that anything was cancelled: confirm with `GET /fapi/v1/openOrders` (ARCHITECTURE §8.9, "Order outcomes").
- **Batch:**
  - `POST /fapi/v1/batchOrders`: **max 5** orders. Results come back in submission order with a per-order `code`/`msg`. Orders are processed concurrently, and matching order isn't guaranteed [S26].
  - `DELETE /fapi/v1/batchOrders`: up to 10 `orderIdList` or `origClientOrderIdList` entries [S27].
- **Dead-man switch:** `POST /fapi/v1/countdownCancelAll` with `symbol`, `countdownTime` in ms (`0` disables) [S28]:
  - It is **per symbol**.
  - The docs' example heartbeats every 30 s with a 120 s countdown. The system checks about every 10 ms, and the page advises leaving "sufficient redundancy" rather than very short countdowns.
  - Weight 10.
  - It says "all open orders of the specified symbol". Whether that includes **algo (conditional) orders** is not stated; they have their own `DELETE /fapi/v1/algoOpenOrders` (**UNVERIFIED**; test on Demo).
- **Cancel-on-WebSocket-disconnect:** Not documented.
- **Unknown outcomes.** HTTP 5xx, `-1007` timeout ("Send status unknown; execution status unknown"), or 503 "Unknown error…" mean the order **may have executed**. Don't treat these as failures. Check the user stream or query the order before retrying. Plain "Service Unavailable" and `-1008` are definite failures [S1][S15][S31].
- **Account setup calls:** position mode `POST /fapi/v1/positionSide/dual` (weight 1; query with `GET`, weight 30), leverage `POST /fapi/v1/leverage`, margin type `POST /fapi/v1/marginType` [S34][S55].
  - Position mode applies to **every symbol**, and since the COIN-M migration "UM and CM share the same `dualSidePosition` setting. Calling this endpoint flips both". It's rejected with `-4067` (open orders exist) or `-4068` (open position exists) on either side [S34][S31][S55].
  - The changelog also introduced `-4531` ("Position mode change requires syncing UM and CM") on 2026-05-13 for COIN-M positions or orders, described as temporary for about a month [S32]. The error-code page doesn't list it. Treat any of the three codes as "can't switch now".
- **WS API (order entry):** `order.place`, `order.modify`, `order.cancel`, `order.status`, `algoOrder.place`, `algoOrder.cancel`, `account.position`, `account.balance`, `account.status`, plus `userDataStream.start` / `.ping` / `.stop` for the listenKey, on `ws-fapi` [S34]. There is no WS API cancel-all.

### Spot

- **Order types** (observed for SOLUSDT): `LIMIT`, `LIMIT_MAKER`, `MARKET`, `STOP_LOSS`, `STOP_LOSS_LIMIT`, `TAKE_PROFIT`, `TAKE_PROFIT_LIMIT` [S48]. Pegged orders (`pegPriceType` `PRIMARY_PEG` / `MARKET_PEG`) are also available [S3].
- **Time in force:** `GTC`, `IOC`, `FOK` [S12].
- **Post-only:** use `type=LIMIT_MAKER`. It's rejected with `-2010` "Order would immediately match and take." [S3][S11].
- **Reduce-only:** not applicable on spot. Not documented.
- **Client order ID:** `newClientOrderId` must be unique among open orders. "Orders with the same `newClientOrderID` can be accepted only when the previous one is filled, otherwise the order will be rejected" [S3]. The allowed length and charset aren't stated in the sources read (**UNVERIFIED**; use the futures rule, ≤ 36 of `[A-Za-z0-9_-]`, to be safe).
- **Amend:**
  - `PUT /api/v3/order/amend/keepPriority` **only reduces quantity** (`newQty` < current qty) and **keeps queue priority**. Weight 4 [S3]. Max **10 amends per order** (`MAX_NUM_ORDER_AMENDS`, `-2038`) [S4][S48].
  - **The amend changes the client order ID** unless you send `newClientOrderId`: "If not sent, one will be randomly generated. It is possible to reuse the current clientOrderId by sending it as the `newClientOrderId`" [S3]. Always send our current ID, or the order manager loses track of the order.
  - To change price, use `POST /api/v3/order/cancelReplace` (`cancelReplaceMode` `STOP_ON_FAILURE` / `ALLOW_FAILURE`). HTTP **409** means the cancel failed but the new order was placed [S1][S35].
- **Per-symbol switches:** `exchangeInfo` has `amendAllowed` and `cancelReplaceAllowed` flags per symbol; the docs' example shows both `false` [S3]. Check them before using either feature. Observed: both `true` on SOLUSDT [S48].
- **Cancel:** `DELETE /api/v3/order` (optional `cancelRestrictions` = `ONLY_NEW` / `ONLY_PARTIALLY_FILLED`) [S35].
  - **A cancel gets its own client ID.** The request's `newClientOrderId` is "Used to uniquely identify this cancel. Automatically generated by default." The reply returns it as `clientOrderId` and our order's ID as `origClientOrderId` [S3]. In the user stream's `executionReport`, `c` is that cancel ID and `C` is "the ID of the order being canceled" [S7]. **Match spot cancel events on `C` (or `orderId`), not `c`.**
- **Cancel all:** `DELETE /api/v3/openOrders?symbol=`. Symbol required. This also cancels order lists [S35].
- **Batch:** no general batch placement. Only order lists (OCO / OTO / OTOCO / OPO / OPOCO), capped by `MAX_NUM_ORDER_LISTS` (20 on SOLUSDT) [S3][S48]. Not documented otherwise.
- **Dead-man switch / cancel-on-disconnect:** Not documented for spot REST, the WS API or the FIX API (all three searched) [S3][S6][S54].
- **STP:** modes `EXPIRE_TAKER`, `EXPIRE_MAKER` (default), `EXPIRE_BOTH`, `DECREMENT`, `TRANSFER` (observed on SOLUSDT) [S48].
- **Price Range Execution Rule** (spot) [S53]:
  - A taker order may only execute within a band around the symbol's **reference price**. The rule is "enforced at the time of order execution" (filters, by contrast, reject at placement). A taker order that would trade outside the band is **expired** (`EXPIRED`, expiry reason `EXECUTION_RULE_PRICE_RANGE_EXCEEDED`, field `eR` in the user stream).
  - Read the band with `GET /api/v3/executionRules?symbol=` (weight 2) and the reference price with `GET /api/v3/referencePrice` (weight 2) or the `<symbol>@referencePrice` stream [S3][S53].
  - Observed on SOLUSDT: bid and ask limits ×0.85 to ×1.15 of the reference price [S48].
  - Matters for arbitrage taker legs in a fast move: an IOC can come back `EXPIRED` with nothing or only part filled, leaving the hedge open.
- **WS API methods:** `order.place`, `order.cancel`, `order.cancelReplace`, `order.amend.keepPriority`, `openOrders.cancelAll`, `order.status` [S6].
- **Unknown outcomes:** same rule as futures. 5xx and `-1007` mean status UNKNOWN [S1].

## Account — balances, positions, open orders, fills, funding payments

| Need | USDⓈ-M futures | Spot |
|---|---|---|
| Balances | `GET /fapi/v3/balance` (5), `GET /fapi/v3/account` (5) [S34] | `GET /api/v3/account` (20) [S35] |
| Positions | `GET /fapi/v3/positionRisk` (5). Returns only symbols with a position or open orders; pair it with the `ACCOUNT_UPDATE` stream [S34] | n/a |
| Open orders | `GET /fapi/v1/openOrders` (1 per symbol / 40 for all) [S34] | `GET /api/v3/openOrders` (6 / 80) [S35] |
| Order by client ID | `GET /fapi/v1/order?origClientOrderId=` (1). **Not found** once it is `CANCELED`/`EXPIRED` with no fills and older than 3 days, or once it is older than 90 days [S34]. `GET /fapi/v1/openOrder` returns "Order does not exist" once the order is filled or cancelled [S34]. | `GET /api/v3/order` [S3] |
| Fills | `GET /fapi/v1/userTrades` (5). Range ≤ 7 days, **only the past 3 months** [S32][S34] | `GET /api/v3/myTrades` (20; 5 with `orderId`). Range ≤ 24 h [S3] |
| Funding payments | `GET /fapi/v1/income?incomeType=FUNDING_FEE` (30; default last 7 days; "only contains data for the last three months"; `SPECIAL_FUNDING_FEE` since 2026-09-10) [S32][S34] | n/a |
| Fees | `GET /fapi/v1/commissionRate` (20) [S34] | `GET /api/v3/account/commission` (20) [S35] |

### Futures user data stream (listenKey)

- **listenKey lifecycle** [S30]:
  - `POST /fapi/v1/listenKey`. "If the account has an active `listenKey`, that `listenKey` will be returned and its validity will be extended for 60 minutes" [S34]. Effectively there is one per account.
  - It expires after 60 min without keepalive (`PUT /fapi/v1/listenKey`). Binance recommends a keepalive "about every 60 minutes" [S34]; we use 30.
  - The futures WS API can manage it too (`userDataStream.start` / `.ping` / `.stop`) [S34].
  - `DELETE` closes it.
  - `-1125` on `PUT` means the key is gone; `POST` a new one [S31].
- **Connect:** `wss://fstream.binance.com/private/ws?listenKey=<key>&events=ORDER_TRADE_UPDATE/ACCOUNT_UPDATE`. In `stream` mode, multiple listenKeys are allowed (`/private/stream?listenKey=<k1>&events=…&listenKey=<k2>&events=…`) [S18]. ccxt uses the `/private/ws?listenKey=` form [S47]. (An earlier draft also cited a `/private/ws/<listenKey>` form; we couldn't confirm it, so don't use it.)
- **Events** (official SDK models [S34]):

  | Event | What it carries |
  |---|---|
  | `ORDER_TRADE_UPDATE` | order state and fills: `c` client ID, `X` status, `x` exec type incl. `AMENDMENT`, `l`/`L` last fill qty/price, `n`/`N` commission, `t` trade ID, `m` maker, `R` reduce-only, `rp` realised PnL, `ps`, `pm`, `gtd`, `er` expiry reason |
  | `TRADE_LITE` | lower-latency, trade-only version |
  | `ACCOUNT_UPDATE` | balances and positions; reason `FUNDING_FEE` (field `S` = symbol since 2026-08-07 [S32]) |
  | `MARGIN_CALL` | |
  | `ACCOUNT_CONFIG_UPDATE` | |
  | `ALGO_UPDATE` | |
  | `STRATEGY_UPDATE`, `GRID_UPDATE` | |
  | `listenKeyExpired` | |
  | `CONDITIONAL_ORDER_TRIGGER_REJECT` | deprecated 2025-12-15 [S32] |

- Orders expired by STP show status `EXPIRED_IN_MATCH` [S16].

### Spot user data stream

- **The REST `listenKey` endpoints were retired on 2026-02-20** [S8].
- Subscribe on the WS API instead [S6][S7]:
  - `userDataStream.subscribe` after `session.logon`, or
  - `userDataStream.subscribe.signature` (no logon, **any key type**).
  - One subscription per account per connection. Up to 1,000 active subscriptions per session.
- **Events:** `outboundAccountPosition`, `balanceUpdate`, `executionReport` (`c` client ID, `C` original client ID on cancels, `X`, `x`, `r` reject reason, `l`, `L`, `n`, `N`, `t`, `m`, `eR` expiry reason), `listStatus`, `eventStreamTerminated`, `externalLockUpdate` [S7][S53].

## Instrument rules — tick size, lot size, min size / min notional, max leverage, precision rules, where to fetch them

**Where:** `exchangeInfo → symbols[].filters` for both products [S4][S16].

**Futures filters** [S16]

| Filter | Rule |
|---|---|
| `PRICE_FILTER` | `minPrice` ≤ price ≤ `maxPrice` and **`(price − minPrice) % tickSize == 0`**, so the tick grid starts at `minPrice`, not at zero. `minPrice == 0` disables that bound. |
| `LOT_SIZE` | `minQty` ≤ qty ≤ `maxQty` and **`(qty − minQty) % stepSize == 0`** (grid starts at `minQty`) |
| `MARKET_LOT_SIZE` | the same checks, MARKET orders only |
| `MAX_NUM_ORDERS` | open orders per symbol. The Common Definition page says algo orders count too [S16]. That page predates the Algo Service migration (it still describes `MAX_NUM_ALGO_ORDERS`, which was removed from `exchangeInfo` on 2025-12-29 [S32]), so whether algo orders still count is **UNVERIFIED**. |
| `MIN_NOTIONAL` | `notional`, checked as price × qty. MARKET orders use the mark price. |
| `PERCENT_PRICE` | relative to **mark price**: BUY price ≤ mark × `multiplierUp`; SELL price ≥ mark × `multiplierDown`. Varies per symbol (observed 0.95/1.05 on SOLUSDT, 0.85/1.15 on 1000PEPEUSDT [S48]). |
| `POSITION_RISK_CONTROL` | observed (`positionControlSide: NONE`) but **Not documented** in the sources read [S48] |
| (no filter) | Conditional (algo) orders: max **200 across all symbols** [S32] |

**Observed futures values** (2026-10-09) [S48]:

| Symbol | tickSize | stepSize / minQty | Min notional | `PERCENT_PRICE` | `MAX_NUM_ORDERS` | Precision |
|---|---|---|---|---|---|---|
| SOLUSDT | 0.0100 | 0.01 | **5** | 0.95 / 1.05 | 200 | `pricePrecision` 4, `quantityPrecision` 2 |
| BTCUSDT | 0.10 | 0.001 | **50** | 0.95 / 1.05 | 200 | |

Min notional varies per symbol. Never hardcode it.

**`exchangeInfo` can be served from a cache.** Observed: the futures response's `serverTime` was 07:16:04 UTC in a response fetched at 12:07 UTC (about 4 h 51 min old), and was **still the same value at 18:50 UTC** (about 11.5 h old), with `x-response-time: 0ms` [S48]. Whether the filters inside can lag the same way is **UNVERIFIED**. Don't use its `serverTime` for clock sync (use `GET /fapi/v1/time`). Refresh `exchangeInfo` periodically, and re-fetch after any `-4014`, `-4023` or `-4164` rejection.

**Precision rule (ours).** Round with `Decimal`, using the documented formula for each product: futures anchors the grid at `minPrice` / `minQty` [S16], spot anchors it at zero [S4]. Observed on 2026-10-09: every TRADING futures symbol had `minPrice` and `minQty` that are exact multiples of `tickSize` and `stepSize`, so both formulas give the same result today [S48]. The validator should still use the documented one, so an off-grid minimum can't slip through. Binance doesn't document how `pricePrecision` and `quantityPrecision` relate to `tickSize`. They don't match: BTCUSDT futures has `pricePrecision` 2 but `tickSize` 0.10 (observed [S48]). Treat the filters as authoritative and ignore the precision fields.

**Max leverage.** Not in public `exchangeInfo`. Use `GET /fapi/v1/leverageBracket` (signed, weight 1): the notional brackets with max leverage per bracket. Set leverage with `POST /fapi/v1/leverage` [S34]. The meaning of the observed `requiredMarginPercent` field is Not documented.

**Spot filters** [S4]

| Filter | Rule |
|---|---|
| `PRICE_FILTER` | `minPrice` ≤ price ≤ `maxPrice` and **`price % tickSize == 0`** (grid anchored at zero, unlike futures) |
| `LOT_SIZE` | `minQty` ≤ qty ≤ `maxQty` and **`qty % stepSize == 0`** (anchored at zero) |
| `MIN_NOTIONAL` or **`NOTIONAL`** | min and max notional, `applyMinToMarket`, `avgPriceMins` |
| `PERCENT_PRICE` or **`PERCENT_PRICE_BY_SIDE`** | separate bid and ask bands around a reference / average price |
| `MAX_NUM_ORDERS` | |
| `MAX_NUM_ALGO_ORDERS` | |
| `MAX_NUM_ORDER_AMENDS` | |
| `MAX_NUM_ORDER_LISTS` | |
| `ICEBERG_PARTS`, `TRAILING_DELTA`, `MARKET_LOT_SIZE` | |
| Exchange-level `EXCHANGE_MAX_*` | account-wide caps |

- Since 2026-05-08 (announced 2026-05-06), the percent-price and notional filters use the symbol's **reference price** when one exists [S4][S8].
- Account-specific filters: `GET /api/v3/myFilters` (weight 40). It is the only endpoint that shows an account-level `MAX_ASSET` filter [S3][S4].
- **Execution rules are separate from filters.** `GET /api/v3/executionRules` returns the `PRICE_RANGE` band, which is applied when a taker order executes, not when it is placed (see **Trading → Spot**) [S3][S53].

**Observed spot SOLUSDT** (2026-10-09) [S48]:

| Filter | Value |
|---|---|
| tickSize | 0.01 |
| stepSize / minQty | 0.001 |
| `NOTIONAL` | min **5**, max 9,000,000 |
| `PERCENT_PRICE_BY_SIDE` | bid ×0.5–×1.2, ask ×0.8–×2 vs the 5-min average |
| `MAX_NUM_ORDERS` | 200 |
| `MAX_NUM_ORDER_AMENDS` | 10 |
| `MAX_NUM_ALGO_ORDERS` | 5 |
| `MAX_NUM_ORDER_LISTS` | 20 |
| `ICEBERG_PARTS` | 100 |

SOLUSDT uses `NOTIONAL` and `PERCENT_PRICE_BY_SIDE`, **not** `MIN_NOTIONAL` / `PERCENT_PRICE`. Our validator must handle every variant. The live `exchangeFilters` lists were empty for both products [S48].

**Safety rule 8 (never place an order without validated tick, lot and min notional)** maps to the filters above. The validator runs before every `place_order` and `amend`.

## Fees — maker/taker, how to fetch

- **Spot "Regular User"** (the base tier; the page has no row named VIP 0): 0.100% maker / 0.100% taker. With BNB 25% off: 0.075% / 0.075% [S44]. The page shows USDC rows as "Standard / 0.095%" (0.07125% taker with BNB); the meaning of "Standard" there is **UNVERIFIED**.
- **USDⓈ-M base tier:** the futures fee table (`https://www.binance.com/en/fee/futureFee`) still rendered "No records found" for us. The official futures fee FAQ (updated 2026-05-01) uses **0.02% maker / 0.05% taker** for a Regular User, but only in a worked example that it calls "hypothetical fee rates" [S52]. Paying fees in BNB gives a **10%** discount on USDⓈ-M (the BNB must sit in the USDⓈ-M account) [S52]. USDC-margined rates were not found. Treat the 0.02% / 0.05% as a planning default only. The real rate must come from `commissionRate`.
- **Fetch the real per-account rate:**
  - Futures: `GET /fapi/v1/commissionRate?symbol=` (maker / taker; RPI commission since 2025-11-26) [S32][S34].
  - Spot: `GET /api/v3/account/commission?symbol=` [S35].
  - Every fill also reports the actual commission and asset (`n` / `N`) [S7][S34].
- **BNB fee burn on futures** can be toggled (`toggle_bnb_burn_on_futures_trade` in the official SDK) [S34]. If it's on, fees are charged in BNB, which changes PnL accounting.

## Funding — interval, where to read current/predicted rate

- **Interval is per symbol, and 8 h is NOT a safe default.** Read `fundingIntervalHours` from `GET /fapi/v1/fundingInfo` [S34].
  - Observed on 2026-10-09 [S48]: `fundingInfo` covered every TRADING perpetual. Of the 568 crypto `PERPETUAL` contracts, **435 are on 4 h**, 132 on 8 h and 1 on 1 h. The 217 `TRADIFI_PERPETUAL` contracts are 184 on 8 h and 33 on 4 h. SOLUSDT and BTCUSDT are 8 h (their history is 8 h apart); LPTUSDT is 4 h.
  - `fundingInfo` also returned 20 symbols that are no longer in `exchangeInfo`. Join it to `exchangeInfo`, don't iterate it on its own.
  - The docs describe `fundingInfo` as covering only "symbols that had … adjustment" [S34]. If a symbol is ever missing, derive the interval from the spacing of `fundingRate` history. Never assume a value.
  - Caps and floors are per symbol (observed SOLUSDT ±0.375%, BTCUSDT ±0.3%, LPTUSDT ±2%) [S48].
- **Current rate and next time:** `GET /fapi/v1/premiumIndex` → `lastFundingRate`, `nextFundingTime`, plus `markPrice`, `indexPrice`, `estimatedSettlePrice`, `interestRate` [S34][S48]. Or stream `<symbol>@markPrice@1s` → `r`, `T` [S22].
- **Predicted rate:** Binance doesn't label any field as "predicted". Whether `lastFundingRate` / `r` is the live estimate for the next settlement is **UNVERIFIED**. Treat it as the best available estimate and show it as such in the UI.
- **History:** `GET /fapi/v1/fundingRate` with `rateType` `Regular` / `Special` [S32][S34]. `Special` is "the additional funding rate generated by stock dividends" (TradFi perps) [S32]; it arrives as `SPECIAL_FUNDING_FEE` income. Crypto perps only showed `Regular` (observed on SOLUSDT [S48]).
- **Our payments:** `GET /fapi/v1/income?incomeType=FUNDING_FEE` and `ACCOUNT_UPDATE` events with reason `FUNDING_FEE` [S32][S34].

## Latency & infrastructure — documented server region / matching-engine location (matters for latency arb)

- **Official:** **Not documented.** No Binance source we read states the matching-engine region or offers co-location.
- **Observed** on 2026-10-09 from our dev machine (**UNVERIFIED**) [S48][S49]:
  - The WebSocket hosts `stream.binance.com`, `ws-api.binance.com`, `ws-fapi.binance.com` and `fstream.binance.com`, plus all demo and testnet hosts, resolved to **AWS EC2 IPs in `ap-northeast-1` (Tokyo)**, per AWS's published `ip-ranges.json`.
  - REST `api.binance.com` and `fapi.binance.com` are fronted by **CloudFront**: an `X-Amz-Cf-Pop` header was returned and the IP is in the CLOUDFRONT range. REST TCP therefore terminates at the nearest edge, not at the origin.
  - DNS answers can differ by location.
- **Re-checked on 2026-10-09** (our dev machine; CloudFront POP `BKK50`, Bangkok) [S48][S49]: `stream`, `ws-api`, `fstream`, `ws-fapi`, `demo-fapi` and `demo-fstream` all resolved to EC2 `ap-northeast-1` ranges. `api` and `fapi` resolved to the global CLOUDFRONT range.
- **Third-party measurement (UNVERIFIED):** a ccxt blog post dated 2026-07-16 measured `api.binance.com/api/v3/depth` median TTFB of **8 ms from Tokyo**, 58 ms Hong Kong, 73 ms Singapore, 107 ms Sydney, 229 ms London, 230 ms Frankfurt. New York was marked blocked: HTTP 451 on 3 of 5 samples [S50].
- **For latency arb** (Binance as leader): put the VPS in **AWS Tokyo (ap-northeast-1)**. Measure WS feed lag as `local_receive_time − E` (event time) with an NTP-synced clock. Futures depth events also carry `T` (transaction time) [S21]. Order entry over the WS API (`ws-fapi`, a direct EC2 host) avoids the CloudFront REST hop; that is our inference, to be measured in Phase 8.

## SDK / ccxt support — package names, versions, maintenance status, which features ccxt covers

**Official Binance Python SDKs** (modular, actively released) [S33][S36][S37]:

- `binance-sdk-derivatives-trading-usds-futures` **17.6.0**, released 2026-10-06.
- `binance-sdk-spot` **13.1.0**, released 2026-10-06.
- Both need Python **>=3.10, <3.15**, so they run on our 3.11 (dev) and 3.12 (Docker).
- Both cover REST, WS API and WS Streams, with built-in constants for prod / testnet / demo URLs. The futures SDK has a DEMO constant for REST only; its WS constants are prod and testnet [S33].
- The futures SDK supports RSA and Ed25519 private keys for REST and WS API signing [S51].
- `binance-sdk-sub-account` **8.3.0**, released 2026-10-06, Python >=3.10, <3.15 [S42].
- Major versions bump frequently (17 majors so far for futures), so **pin exact versions**. (Versions and dates re-checked on PyPI on 2026-10-09.)

**ccxt 4.5.85** (released 2026-10-01, Python >=3.10) [S46]. Exchange ids `binance` (spot and all) and `binanceusdm` (defaultType `swap`). `ccxt.pro` (async WebSocket) ships inside the same package [S47].

What the ccxt source shows [S47]:

- **REST features flagged as supported:** `createPostOnlyOrder`, `createReduceOnlyOrder`, `createOrders`, `editOrder`, `editOrders`, `cancelAllOrders`, `cancelOrders` (contracts), `fetchFundingRate`, `fetchFundingRateHistory`, `fetchFundingHistory`, `fetchTradingFees`, `fetchLeverageTiers`, `fetchPositions`, `sandbox`.
- **Demo:** `enable_demo_trading(True)` switches to `demo-api` / `demo-fapi`. It can't be combined with sandbox. **Futures sandbox mode now raises `NotSupported`** ("testnet/sandbox mode is not supported for futures anymore"), so use demo for futures.
- **Post-only mapping:** spot → `LIMIT_MAKER`; futures → `timeInForce=GTX`.
- **`editOrder`:** spot → `cancelReplace` with `STOP_ON_FAILURE`; futures → `PUT /fapi/v1/order`.
- **Implicit endpoints:** `countdownCancelAll`, `fundingInfo`, `commissionRate`, `leverageBracket`, `algoOrder`, `account/apiRestrictions`.
- **WS:** `watchOrderBook` (implements the `U`/`u`/`pu` snapshot sync), `watchTrades`, `watchOHLCV`, `watchMarkPrice(s)`, `watchBalance`, `watchOrders`, `watchMyTrades`, `watchPositions`, `createOrderWs`, `editOrderWs`, `cancelAllOrdersWs`.
- **Already handles the 2026 changes:**
  - Futures streams are routed to `/public` (`depth`, `rpiDepth`, `bookTicker`, `trade`) or `/market` (everything else). `get_ws_url` rewrites any futures base URL ending in `/ws` into `/<category>/ws`, including the demo base.
  - The private URL is `/private/ws?listenKey=...`.
  - The spot user stream uses `userDataStream.subscribe.signature`.
- **Demo WS (resolved):** ccxt's futures demo WS base is `wss://fstream.binancefuture.com/ws`, which it rewrites to the routed form. We observed that host deliver data on both routed and unrouted paths [S48], so this is not a gap.

## Adapter plan for this terminal

**Recommendation.** Follow the spec: **ccxt (async) for REST plus our own native WebSocket client**, behind our `VenueAdapter` interface.

- **ccxt REST covers:** metadata, candles, funding, account queries, order placement, amend and cancel. It already tracks Binance's endpoint churn (Algo API, demo hosts, routed WS). Pin `ccxt==4.5.85` or newer, exactly.
- **Native WS covers:** books, aggTrades, markPrice, klines and user data. We need exact control of:
  - sequence checks and resync (`pu`, `U`, `u`)
  - per-message latency stamps (`E`, `T`)
  - the 2026 routed paths
  - silent-stream detection (a socket that stays open but stops delivering)
- `ccxt.pro` is a ready fallback, and the official SDK is a reference implementation for message shapes.
- For **Phase 8** latency-arb order entry, evaluate the futures **WS API** (`ws-fapi`, Ed25519 key) instead of REST.

| VenueAdapter method | USDⓈ-M futures (`binanceusdm`) | Spot (`binance`) |
|---|---|---|
| `connect()` | `exchangeInfo` + `fundingInfo` (funding interval per symbol); clock offset from `/fapi/v1/time`, never from `exchangeInfo.serverTime` [S48]; mainnet: `GET /sapi/v1/account/apiRestrictions` and refuse to arm per the key policy in **Authentication** [S38][S39]; `GET /fapi/v1/positionSide/dual` and **require One-way mode** (reduce-only needs it [S24]). If it's in Hedge Mode, **don't auto-switch**: the switch also flips COIN-M and fails with open orders or positions [S34]. Instead refuse to arm and tell the owner. Create `listenKey` [S30]; open `/public` + `/market` + `/private` sockets [S18] | `exchangeInfo`; clock offset (`/api/v3/time`); `apiRestrictions`; open the stream socket plus a WS API socket with `userDataStream.subscribe.signature` [S6] |
| `close()` | Close sockets. **Don't `DELETE` the listenKey** if another process might share it: it's one per account [S30]. Let it expire. | `userDataStream.unsubscribe`, close sockets [S6] |
| health / heartbeat | Auto-pong pings (3 min / 10 min) [S17]; "last heard" = latest event `E` per stream, with an alarm on silence (a stream on the wrong route is silent, not an error [S48]); listenKey `PUT` every 30 min (doc allows 60 [S30]); reconnect before 24 h; `GET /fapi/v1/ping` | pings every 20 s / 1 min [S5]; `serverShutdown` triggers a reconnect [S5]; `/api/v3/ping`; `/sapi/v1/system/status` [S45] |
| `subscribe_book(symbol, depth)` | `/public` `<s>@depth@100ms` + snapshot `GET /fapi/v1/depth?limit=1000` (weight 20) with the `pu` chain check [S20]; rate-limit resyncs | `<s>@depth@100ms` + snapshot `GET /api/v3/depth?limit=100` (weight 5) with the `U == last+1` check [S5] |
| `subscribe_trades(symbol)` | `/market` `<s>@aggTrade` [S22] | `<s>@aggTrade` or `<s>@trade` [S5] |
| `get_candles(symbol, tf)` | `GET /fapi/v1/klines` (≤ 1500, no `1s`) [S34][S48]; live candles: `/market` `<s>@kline_<tf>` | `GET /api/v3/klines` (≤ 1000) [S3]; `<s>@kline_<tf>` |
| `get_funding(symbol)` | `premiumIndex` + `fundingInfo` (interval, cap, floor) + `fundingRate` history [S34]; live: `<s>@markPrice@1s` | unsupported (spot) |
| `place_order(side, price, size, post_only, reduce_only, client_id)` | `POST /fapi/v1/order` `type=LIMIT`, `timeInForce=GTX` if post_only else `GTC`, `reduceOnly`, `newClientOrderId` [S24]. Handle `-5022` **and** `EXPIRED` for GTX [S31][S34] | `POST /api/v3/order` `type=LIMIT_MAKER` if post_only else `LIMIT`+`GTC`; **`reduce_only=True` → raise `Unsupported`** [S3] |
| `cancel(client_id)` | `DELETE /fapi/v1/order?origClientOrderId=` [S34] | `DELETE /api/v3/order?origClientOrderId=` [S3]. Match the resulting `executionReport` on `C` / `orderId`, because `c` is the cancel's own auto-generated ID [S3][S7] |
| `cancel_all(symbol=None)` | per symbol `DELETE /fapi/v1/allOpenOrders` (+ `algoOpenOrders`); with no symbol: list symbols via `GET /fapi/v1/openOrders` (weight 40), then loop [S29][S34] | per symbol `DELETE /api/v3/openOrders`; with no symbol: `GET /api/v3/openOrders` (weight 80), then loop [S35] |
| `amend(client_id, price, size)` | `PUT /fapi/v1/order` (price **and** qty; **loses priority**; a failed filter check leaves the old order in place; may **cancel** the order instead, see Trading) [S25] | only if the symbol's `amendAllowed` / `cancelReplaceAllowed` flag is `true` [S3]. Qty-down only: `PUT /api/v3/order/amend/keepPriority` with `newClientOrderId=<current id>` (keeps priority; otherwise Binance assigns a random new ID) [S3]; price change: `cancelReplace`, which the order manager treats as cancel + new with a **new** client ID [S3] |
| balances / positions / open orders / fills | REST in the Account table + `ORDER_TRADE_UPDATE`, `ACCOUNT_UPDATE` (stream is the primary source; REST for reconciliation) | REST in the Account table + `executionReport`, `outboundAccountPosition` |
| sub-account selection | one adapter instance per sub-account API key; no per-request switch [S40] | same |
| metadata | filters (tick, step, min notional, percent price, max orders), `leverageBracket`, `commissionRate`, `exchangeInfo.rateLimits` [S16][S34] | filters incl. `NOTIONAL` / `PERCENT_PRICE_BY_SIDE` variants, `amendAllowed` / `cancelReplaceAllowed` flags, `executionRules` price band + `referencePrice`, `account/commission` [S3][S4][S35][S53] |
| rate-limit budget (for the UI) | parse `X-MBX-USED-WEIGHT-1M` and `X-MBX-ORDER-COUNT-10S/1M` on every response; WS API `rateLimits` field [S15][S23] | `X-MBX-USED-WEIGHT-1M` and `X-MBX-ORDER-COUNT-10S/1D` [S2] |
| exchange-side dead-man switch | `POST /fapi/v1/countdownCancelAll` per active symbol every 30 s with 120 s countdown (per the docs' example) [S28] | none; rely on our kill switch |
| paper / testnet | Demo Trading `demo-fapi` [S15][S33]. Read the rate limits from Demo's own `exchangeInfo` (6,000/min weight there vs 2,400 on mainnet [S48]) | Demo Mode `demo-api` [S13] |

**Unsupported / missing pieces**

- Spot reduce-only.
- Spot dead-man switch.
- Spot batch placement.
- Spot price-amend that keeps priority.
- Per-request sub-account selection.
- An all-symbols cancel in one call (both products).
- `/sapi` on Demo/Testnet: we can't test sub-account or permission calls there (observed 404 on Demo [S48]).
- An explicitly labelled "predicted funding" field.

## Gotchas

1. **Silent WebSocket death after the 2026 routing change.** Legacy futures `/ws` and `/stream` URLs still connect, but since 2026-04-23 they only deliver `/public` streams. `markPrice`, `aggTrade`, `kline` and user data just stop [S18]. Putting a stream on the wrong routed path (e.g. `aggTrade` on `/public`) is just as silent (observed [S48]). Use `/public`, `/market` and `/private`, and alarm on "no events for N seconds".
2. **Spot `listenKey` is gone** (REST endpoints retired 2026-02-20) [S8]. Older tutorials and libraries break. Use the WS API `userDataStream.subscribe.signature`.
3. **The futures test environment is ambiguous:** `demo-fapi` vs `testnet.binancefuture.com` (see Environments) [S15][S23][S33]. They appear to be one backend, with its own prices and a 6,000/min weight limit (observed [S48]).
4. **IP weight is per IP** [S1][S15]. All sub-accounts on our VPS share 2,400/min (futures) and 6,000/min (spot). Snapshot resync storms are expensive: a futures `depth?limit=1000` costs 20, and a spot `limit=5000` costs 250 [S34][S3].
5. **Order budgets are per account and use fixed windows** [S6][S15]. Futures: 300 / 10 s. Spot: 100 *unfilled* / 10 s. Every new order counts, and a later cancel does **not** give it back; only fills do [S9]. Grid re-arms must be paced.
6. **Unknown execution status.** On 5xx, `-1007` or 503 "Unknown error", the order may exist [S1][S15]. Never blindly re-send. Query by client order ID, or wait for the user stream, then reconcile.
7. **The default `newOrderRespType=ACK` on futures** means the REST reply doesn't show fills [S24]. The user stream is the source of truth.
8. **Client-ID rules differ.** Futures IDs must be unique among open orders, ≤ 36 chars, regex in [S24]. Spot reuse is allowed only after the previous order filled [S3]. Generate globally unique IDs (e.g. a short prefix + base32 UUID, ≤ 36 chars, letters/digits/`-`/`_` only). Keep SQL keywords out of IDs, because they can trip the WAF (HTTP 403) [S1].
9. **Futures amend loses queue priority; spot keep-priority amend can only reduce qty** (max 10 per order) [S25][S3][S48]. Choosing cancel+new vs amend is a real trade-off for grids. A spot keep-priority amend also **replaces the client order ID** unless you pass `newClientOrderId` [S3]. A futures amend can **cancel** the order (partial fill with new qty ≤ filled, or GTX that would cross) [S25].
10. **Min notional differs per symbol** (observed SOLUSDT 5, BTCUSDT 50) [S48]. Futures reduce-only orders are exempt [S31].
11. **Price bands.** Futures `PERCENT_PRICE` is ±5% around **mark** for SOLUSDT/BTCUSDT and ±15% for 1000PEPEUSDT [S16][S48]. Spot `PERCENT_PRICE_BY_SIDE` for SOLUSDT: bids must be 0.5×–1.2× and asks 0.8×–2× the reference/average price [S4][S48]. Very wide grids or "park far exits" logic can be rejected. Validate against the band before sending.
12. **200 open orders per symbol** (`MAX_NUM_ORDERS`, observed both products) [S48]. On futures, whether algo orders still count toward it is **UNVERIFIED** (see Instrument rules). Conditional (algo) orders have their own cap of 200 across all symbols [S32]. Over the limit: `-2025` [S31].
13. **GTX can reject (`-5022`)** [S31], and the docs also describe special-TIF limit orders ending `EXPIRED` [S34]. Handle both.
14. **`reduceOnly` is illegal in Hedge Mode** [S24]. Each sub-account must be in One-way mode. Position mode is account-wide and shared with COIN-M, and can't be changed with open orders or positions (`-4067` / `-4068`) [S34][S31]. Set it once by hand before arming; never flip it automatically.
15. **Stop orders moved to the Algo API** (`-4120` on the old endpoint) [S31][S32]. Any exchange-native stop-loss must use `/fapi/v1/algoOrder`.
16. **Symbols are messy:** `1000PEPEUSDT` multipliers, non-ASCII symbols that need URL-encoding [S32], `TRADIFI_PERPETUAL` contracts with trading sessions, and 134 `SETTLING` (delisted) symbols in `exchangeInfo` [S48].
17. **Futures klines have no `1s`** and max 1500; spot max is 1000, and larger spot limits are silently capped [S48][S3].
18. **Payloads gain fields over time** (e.g. `st` / `ps` after the COIN-M/USDⓈ-M integration, `nq`, `ap`, `er`) [S21][S22][S32]. Pydantic models must ignore unknown fields.
19. **One listenKey per account.** `POST` returns the existing key; `DELETE` kills it for every consumer [S30].
20. **Key permissions:**
    - Unrestricted-IP **HMAC** keys are read-only [S39]. The same rule is not documented for Ed25519/RSA keys, so check `ipRestrict` ourselves.
    - The Futures permission can't be added to a key created before the futures account existed, or while Portfolio Margin is active [S39].
    - Sub-accounts can't withdraw: "only the master account can manage asset transfers" [S40]. Still check `enableWithdrawals`, `enableInternalTransfer` and `permitsUniversalTransfer` on every key [S38].
    - A sub-account key with `canTrade` also gets margin trading (the flag is "Spot & Margin") [S42].
21. **History windows are short:** futures `userTrades` 3 months, `income` 3 months, `historicalTrades` 1 month, `aggTrades` REST 48 h [S32][S34]. `GET /fapi/v1/order` forgets unfilled cancelled/expired orders after 3 days and every order after 90 days [S34]. Persist fills, funding and order history ourselves from day one, and reconcile often.
22. **Geo restrictions (UNVERIFIED).** A third party saw HTTP 451 from New York [S50]. Check the VPS jurisdiction and Binance's terms before choosing a host.
23. **Sub-account cap:** a regular user gets only 5 sub-accounts [S40]. "One grid per sub-account" may hit this.
24. **24-hour forced disconnects and `serverShutdown`** [S5][S17]. Always reconcile orders and positions after every reconnect (this is already a spec requirement).
25. **Funding interval is not 8 h by default.** Most crypto USDⓈ-M perps were on **4 h** when observed (435 of 568) [S48]. Read `fundingIntervalHours` per symbol from `fundingInfo`. A funding-arb strategy that assumes 8 h will mis-annualise rates by 2×.
26. **Futures GTC orders expire after 1 year** [S16]. Long-lived grid rungs need a re-place before then.
27. **`exchangeInfo` can be hours stale** (futures `serverTime` was 5 h, and later 11.5 h, old in our fetches [S48]). Don't use it as a clock, and refresh it after any filter rejection.
28. **`exchangeInfo.orderTypes` lies about stop orders on futures.** It still lists STOP/TAKE_PROFIT types that the order endpoint rejects with `-4120` [S48][S31].
29. **Spot cancel events carry a different client ID.** In a cancel's `executionReport`, `c` is the cancel request's auto-generated ID and `C` is our order's ID [S3][S7]. An order manager keyed on `c` never sees its spot orders get cancelled. The futures cancel endpoint takes no cancel-side client ID [S34], so this should not apply there (confirm on Demo).
30. **Spot taker orders can expire on a price band, not just get rejected.** The Price Range Execution Rule expires a taker order that would trade outside the reference-price band (`EXECUTION_RULE_PRICE_RANGE_EXCEEDED`; SOLUSDT band ±15% when observed) [S53][S48]. An arb leg can come back `EXPIRED` with nothing filled.
31. **Tick and lot grids are anchored differently.** Futures: `(price − minPrice) % tickSize == 0` and `(qty − minQty) % stepSize == 0` [S16]. Spot: `price % tickSize == 0` and `qty % stepSize == 0` [S4]. They agree today because every futures minimum sits on the grid (observed [S48]), but the validator should implement each documented rule.
32. **`-1008` cancel exemption is ambiguous.** The futures General Info page says cancels are exempt in one place and only lists exposure-reducing *orders* in another [S15]. The kill switch must retry cancels with backoff and confirm by querying open orders.

## Open questions

1. Futures test environment: is `testnet.binancefuture.com` being retired in favour of Demo (`demo-fapi`)? Not documented. Partly answered by observation [S48]: both REST hosts return identical data (one backend), and `demo-fstream` serves both routed and unrouted market streams. Still open: listenKey user data on `demo-fstream` `/private` (needs a Demo key), and whether a demo WS API host exists.
2. ~~Normalised symbol for USDC-margined perps (`SOLUSDC`) and 1000× contracts.~~ Decided in `docs/DECISIONS.md` D-027 (USDT default confirmed by the owner 2026-10-10): `SOL-PERP` is the USDT-margined perp, and `1000PEPE-PERP` keeps its name plus a `contract_multiplier`. ~~Still open: whether USDC-margined perps are needed.~~ Answered by the owner 2026-10-10 (D-055): only for BTC, ETH, SOL, HYPE, LIT and PRL, written `SOL-USDC-PERP`.
3. The owner's Binance account tier: how many sub-accounts (5 for regular users [S40])? Can the master create sub-account API keys by API, or only in the UI?
4. Futures base-tier maker/taker for USDT-M and USDC-M. The official fee page didn't render a table; fetch it via `commissionRate` on Demo/mainnet with a read-only key.
5. Does futures **REST** accept Ed25519 keys? The official futures SDK README says yes [S51]; the futures General Info page mentions only HMAC/RSA [S15]. Confirm on Demo in Phase 2.
6. Is `premiumIndex.lastFundingRate` / stream `r` the estimate for the *next* settlement? Not labelled in the docs.
7. When does a crossing GTX order come back as `-5022` versus `EXPIRED`? Both paths are documented [S31][S34]. Test on Demo.
8. Spot: is `REQUEST_WEIGHT` shared between REST and the WS API from the same IP? The WS API page says weight is shared by all *WS* connections from an IP [S6]; the REST/WS split isn't stated.
9. ~~What default funding interval applies to symbols not in `fundingInfo`?~~ Answered by observation: every TRADING perp was listed; most crypto perps are on 4 h (435 of 568) [S48]. Remaining question: is that coverage guaranteed? The docs say it lists only adjusted symbols [S34].
10. What is the futures WebSocket connection-attempt limit per IP? Not documented on the Connect page.
11. Where will the VPS be hosted? Tokyo is best for Binance latency; we need to confirm the jurisdiction is allowed.
12. Can a self-generated Ed25519/RSA key have trading permission **without** an IP whitelist? The rule is documented for HMAC only [S39].
13. Can a sub-account's own key call `GET /sapi/v1/account/apiRestrictions`? If not, the master must audit sub-account keys [S42].
14. On futures, do algo (conditional) orders still count toward `MAX_NUM_ORDERS` after the Algo Service migration? [S16][S32]
15. Futures: are rate-limit windows fixed (like spot), and is `Retry-After` sent on 429/418? Neither is stated on the futures General Info page [S15].
16. Does `countdownCancelAll` also cancel algo (conditional) orders on that symbol? The page only says "all open orders" [S28]. Test on Demo.
17. On futures, are cancel requests really exempt from `-1008`? The General Info page contradicts itself [S15].
18. What does `ORDER_TRADE_UPDATE.c` contain for a cancelled futures order? Expected: the original client ID (no cancel-side ID exists [S34]). Confirm on Demo.

## Sources — URL — what it supports — accessed 2026-10-09

| # | URL | What it supports |
|---|---|---|
| S1 | https://developers.binance.com/docs/binance-spot-api-docs/rest-api/general-api-information | Spot base URLs (api, api-gcp, api1–4, data-api.binance.vision); HTTP 403/409/429/418/5xx semantics; unknown execution status; 10 s timeout `-1007`; recvWindow; HMAC / RSA / Ed25519 signing; `X-MBX-APIKEY`; limits per IP |
| S2 | https://developers.binance.com/docs/binance-spot-api-docs/rest-api/limits | Spot weight and order-count headers, per IP vs per account, 429 → 418 bans 2 min–3 days, `Retry-After` |
| S3 | https://github.com/binance/binance-spot-api-docs/blob/master/rest-api.md | Spot endpoints: new order (types, LIMIT_MAKER = post-only, `newClientOrderId` reuse rule, pegged orders), cancel, cancel-all, cancelReplace, amend keepPriority, klines (max 1000, intervals), depth, order lists |
| S4 | https://developers.binance.com/docs/binance-spot-api-docs/filters | Spot symbol and exchange filter definitions |
| S5 | https://github.com/binance/binance-spot-api-docs/blob/master/web-socket-streams.md (also https://developers.binance.com/docs/binance-spot-api-docs/web-socket-streams) | Spot stream URLs, 24 h, ping 20 s / pong 1 min, 5 msg/s, 1024 streams, 300 conn / 5 min, `serverShutdown`, stream names, local order-book procedure, demo stream hosts |
| S6 | https://github.com/binance/binance-spot-api-docs/blob/master/web-socket-api.md | Spot WS API base URLs, key types, ping, rate-limit windows, weight shared per IP, order count per account, `userDataStream.subscribe(.signature)`, method list |
| S7 | https://github.com/binance/binance-spot-api-docs/blob/master/user-data-stream.md | Spot user-data events and `executionReport` fields |
| S8 | https://github.com/binance/binance-spot-api-docs/blob/master/CHANGELOG.md (mirror https://developers.binance.com/docs/binance-spot-api-docs/CHANGELOG) | listenKey retirement 2026-02-20; RAW_REQUESTS 300k / 5 min and weight-0 successful orders (2026-04-02); ping 20 s; `!ticker@arr` retired; reference-price filters; amend limits; percent-encoding signing; CANCEL_ONLY |
| S9 | https://github.com/binance/binance-spot-api-docs/blob/master/faqs/order_count_decrement.md | Spot unfilled-order-count model, `-1015` |
| S10 | https://github.com/binance/binance-spot-api-docs/blob/master/faqs/api_key_types.md | Ed25519 recommended, HMAC deprecated, RSA sizes |
| S11 | https://github.com/binance/binance-spot-api-docs/blob/master/errors.md | `-2010` "Order would immediately match and take." |
| S12 | https://github.com/binance/binance-spot-api-docs/blob/master/enums.md | Spot timeInForce GTC / IOC / FOK |
| S13 | https://developers.binance.com/docs/binance-spot-api-docs/demo-mode/general-info | Spot Demo Mode endpoints, keys, resets, Demo vs Testnet |
| S14 | https://developers.binance.com/docs/binance-spot-api-docs/testnet/general-info | Spot Testnet endpoints, keys, funds, monthly reset, no `/sapi` |
| S15 | https://developers.binance.com/docs/derivatives/usds-margined-futures/general-info | fapi base URL; "testnet" = demo-fapi / demo-fstream; per-IP weight, per-account orders, headers, 429 / 418 / 403; HMAC / RSA signing; timestamp rule; unknown-status and `-1008` semantics; security types |
| S16 | https://developers.binance.com/docs/derivatives/usds-margined-futures/common-definition | Contract types, order statuses (incl. EXPIRED_IN_MATCH), TIF incl. GTX / GTD / RPI, priceMatch, STP modes, intervals, futures filter rules (PERCENT_PRICE vs mark, MIN_NOTIONAL) |
| S17 | https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/Connect (also https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams) | Routed endpoints, ws / stream modes, 24 h, ping 3 min / pong 10 min, 10 msg/s, 1024 streams; unrouted connections receive only `/public` data. (The earlier claim that it lists `wss://stream.binancefuture.com` was not confirmed on re-read.) |
| S18 | https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/Important-WebSocket-Change-Notice | Stream → `/public` / `/market` / `/private` mapping; private URL with `?listenKey=&events=`; legacy decommission 2026-04-23 |
| S19 | https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/Live-Subscribing-Unsubscribing-to-streams | SUBSCRIBE / UNSUBSCRIBE / LIST_SUBSCRIPTIONS / SET_PROPERTY shapes and errors |
| S20 | https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/How-to-manage-a-local-order-book-correctly | Futures book sync procedure (U / u / pu, limit=1000) |
| S21 | https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/public | Diff and partial depth fields and speeds; RPI exclusion; st / ps |
| S22 | https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/market | aggTrade (nq), markPrice (r, T, ap), kline payloads |
| S23 | https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-api-general-info | ws-fapi URLs (mainnet, testnet), session.logon Ed25519-only, limits, ping |
| S24 | https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api | New Order: weights, params, reduceOnly (not in Hedge Mode), newClientOrderId regex, priceMatch, STP, GTD, ACK default |
| S25 | https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/Modify-Order | Amend rules, priority loss, GTX cancel, 10,000 cap, reduceOnly `-5047` |
| S26 | https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/Place-Multiple-Orders | Batch place, max 5, weights, ordering |
| S27 | https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/Cancel-Multiple-Orders | Batch cancel, max 10 ids |
| S28 | https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/Auto-Cancel-All-Open-Orders | countdownCancelAll dead-man switch |
| S29 | https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade | Cancel All Open Orders (symbol required, weight 1); userTrades limits |
| S30 | https://developers.binance.com/docs/derivatives/usds-margined-futures/user-data-streams | listenKey create / keepalive / close, 60 min, same-key-returned rule |
| S31 | https://developers.binance.com/docs/derivatives/usds-margined-futures/error-code | `-1003`, `-1007`, `-1008`, `-1015`, `-1021`, `-1022`, `-1125`, `-2011`, `-2013`, `-2015`, `-2021`, `-2022`, `-2025`, `-2026`, `-4014`, `-4023`, `-4062`, `-4067`, `-4068`, `-4118`, `-4120`, `-4164`, `-5022`, `-5028`, `-5047` |
| S32 | https://developers.binance.com/docs/derivatives/change-log | 2025–2026 futures changes: Algo Service, RPI, routed WS, decommission date, modifyId, reduceOnly on modify, rateType, historicalTrades weight, data windows, non-ASCII symbols, CM-UM integration |
| S33 | https://github.com/binance/binance-connector-python (constants: https://github.com/binance/binance-connector-python/blob/master/common/src/binance_common/constants.py) | Official SDK; prod / testnet / demo URL constants |
| S34 | https://github.com/binance/binance-connector-python/tree/master/clients/derivatives_trading_usds_futures | Official futures SDK docstrings: endpoint paths and weights (depth, klines, aggTrades, historicalTrades, premiumIndex, fundingRate / fundingInfo, account, balance, positionRisk, openOrders, income, commissionRate, leverageBracket, cancel, cancel-all, batch modify, countdownCancelAll, listenKey), New Order / Modify / Algo Order notes, query-order retention (3 / 90 days), position mode shared with COIN-M (`-4067`/`-4068`), stream speeds, WS API methods, user-data event models, kline interval enum |
| S35 | https://github.com/binance/binance-connector-python/tree/master/clients/spot | Official spot SDK docstrings: depth / klines / account / openOrders / myTrades / commission weights, cancel-all, amend keepPriority, cancelReplace |
| S36 | https://pypi.org/project/binance-sdk-derivatives-trading-usds-futures/ | Version 17.6.0 (2026-10-06), Python >=3.10 <3.15 |
| S37 | https://pypi.org/project/binance-sdk-spot/ | Version 13.1.0 (2026-10-06), Python >=3.10 <3.15, RSA / Ed25519 support |
| S38 | https://developers.binance.com/docs/wallet/account/api-key-permission | `GET /sapi/v1/account/apiRestrictions` fields |
| S39 | https://www.binance.com/en/support/faq/how-to-create-api-keys-on-binance-360002502072 | HMAC vs Ed25519 / RSA keys; unrestricted-IP HMAC keys read-only; IP restriction mandatory for withdrawals; futures-permission caveat |
| S40 | https://www.binance.com/en/support/faq/binance-sub-account-functions-and-frequently-asked-questions-360020632811 | Sub-account eligibility (identity verification + 2FA), per-VIP caps (5 for regular users), 30 keys each, "Can I withdraw assets from my sub-account?" → "No", master-only transfers, per-sub-account order limits (updated 2026-09-29) |
| S41 | https://developers.binance.com/docs/sub_account/api-management/Add-IP-Restriction-for-Sub-Account-API-key | Sub-account API key IP restriction endpoints (master only) |
| S42 | https://github.com/binance/binance-connector-python/tree/master/clients/sub_account (PyPI: https://pypi.org/project/binance-sdk-sub-account/) | Official sub-account SDK: endpoint list, create / query / modify / delete sub-account API key params (permission flags, IP status 1/2/3), virtual sub-account, futures enable; version 8.3.0 (2026-10-06) |
| S43 | https://www.binance.com/en/support/faq/detail/9be58f73e5e14338809e3b705b9687dd | Demo Trading products, API keys, resets, regional availability, differences from live |
| S44 | https://www.binance.com/en/fee/trading (futures: https://www.binance.com/en/fee/futureFee, rendered no table) | Spot "Regular User" fee and BNB discount |
| S45 | https://developers.binance.com/docs/wallet/others/system-status | `GET /sapi/v1/system/status` |
| S46 | https://pypi.org/project/ccxt/ | ccxt 4.5.85 (2026-10-01), Python >=3.10 |
| S47 | https://github.com/ccxt/ccxt/blob/master/python/ccxt/pro/binance.py · https://github.com/ccxt/ccxt/blob/master/python/ccxt/binance.py · https://github.com/ccxt/ccxt/blob/master/python/ccxt/binanceusdm.py | ccxt feature flags, demo / sandbox URLs, post-only mapping, editOrder routes, WS routing, spot user-stream method (third-party library source) |
| S48 | Observed public calls (no key), 2026-10-09. REST: `https://api.binance.com/api/v3/exchangeInfo?symbol=SOLUSDT`, `https://fapi.binance.com/fapi/v1/exchangeInfo`, `/fapi/v1/premiumIndex?symbol=SOLUSDT`, `/fapi/v1/fundingRate?symbol=SOLUSDT`, `/fapi/v1/fundingInfo`, `/fapi/v1/klines` and `/api/v3/klines` probes, `/fapi/v1/depth`, `/sapi/v1/system/status` (mainnet and demo-api), `.../ping`, `.../time`, `premiumIndex` and `exchangeInfo` on demo-fapi and testnet.binancefuture.com, `exchangeInfo` + `ticker/price` on demo-api, testnet.binance.vision. WS (7-second read-only probes): legacy vs routed `fstream.binance.com` paths for `markPrice`, `depth`, `aggTrade`; `demo-fstream`, `fstream.binancefuture.com`, `stream.binance.com`, `demo-stream`. Second pass (18:50 UTC): the same `exchangeInfo`, `fundingInfo`, `premiumIndex`, `fundingRate`, kline and demo/testnet calls, plus `/api/v3/executionRules?symbol=SOLUSDT` and `/api/v3/referencePrice?symbol=SOLUSDT` | Live rate limits, filters, TIF and order-type lists, symbol counts and types, funding intervals and coverage, kline limits, host reachability, demo-vs-mainnet differences, stale `exchangeInfo.serverTime`, `/sapi` 404 on demo, WS routing behaviour, response headers. Real behaviour but **not a documented contract** |
| S49 | https://ip-ranges.amazonaws.com/ip-ranges.json | Mapping resolved Binance IPs to AWS ap-northeast-1 / CloudFront (observation; **UNVERIFIED** as a statement of Binance's matching-engine location) |
| S50 | https://docs.ccxt.com/blog/how-far-is-your-exchange | Third-party latency measurements, post dated 2026-07-16 (Tokyo 8 ms; New York HTTP 451 on 3 of 5 samples). Not official, **UNVERIFIED** |
| S51 | https://github.com/binance/binance-connector-python/blob/master/clients/derivatives_trading_usds_futures/README.md | Official futures SDK README: REST and WS API accept RSA or ED25519 private keys for signing |
| S52 | https://www.binance.com/en/support/faq/360033544231 | Official futures fee FAQ (updated 2026-05-01): worked example with 0.02% maker / 0.05% taker for a Regular User, labelled "hypothetical fee rates"; 10% BNB discount on USDⓈ-M |
| S53 | https://github.com/binance/binance-spot-api-docs/blob/master/faqs/price_range_execution_rules.md | Spot Price Range Execution Rule: reference-price band, taker orders expired with `EXECUTION_RULE_PRICE_RANGE_EXCEEDED`, `executionRules` / `referencePrice` endpoints |
| S54 | https://github.com/binance/binance-spot-api-docs/blob/master/fix-api.md | Spot FIX API (searched: no cancel-on-disconnect) |
| S55 | https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/Change-Position-Mode (and `.../account/rest-api/Get-Current-Position-Mode`) | Position mode is per account, shared UM/CM, `-4067` / `-4068`, POST weight 1, GET weight 30 |

## Verification log

Independent fact-check, 2026-10-09. Method:

- **Spot docs:** downloaded the official Markdown from `raw.githubusercontent.com/binance/binance-spot-api-docs/master/` (rest-api, web-socket-api, web-socket-streams, user-data-stream, filters, enums, errors, CHANGELOG, two FAQs) and read the relevant sections.
- **Futures, wallet and help-centre pages:** `developers.binance.com` blocks plain `curl` (HTTP 202 bot check), so we read them with WebFetch. Exact weights and parameter notes were cross-checked against the official SDK docstrings, which carry the same text.
- **Live behaviour:** checked with anonymous, read-only public REST calls and 7-second WebSocket probes. No API key was used and no order was placed.

| Claim area | Checked against | Result / change |
|---|---|---|
| Verdict "full" | S3, S6, S15, S24–S28, S34 | Confirmed. Added: futures Demo isn't a mainnet mirror; position mode shared with COIN-M. |
| Spot limits 6000 / 100 per 10 s / 200k per day / RAW 300k per 5 min; futures 2400 / 300 per 10 s / 1200 per min | live `exchangeInfo` (S48), S3, S15 | Confirmed. |
| Fixed windows | S6 | Confirmed for spot only; marked **UNVERIFIED** for futures. |
| `Retry-After` | S3, S15 | Confirmed for spot. Not on the futures General Info page → **UNVERIFIED** for futures. |
| 403 meaning | S1 | Added: on spot it can also mean a rate-limit violation; SQL keywords can trip the WAF. |
| Spot unfilled-order model | S9 | **Fixed:** "place/cancel churn counts" was imprecise. A new order counts, a cancel does not refund, and maker fills can refund more than 1. |
| Weight-0 successful spot orders | S8 | Confirmed (announced 2026-03-27, effective 2026-04-02). Added the `amend/keepPriority` exception (2026-04-02 clarification). |
| Futures weights (order 1/1/0, batch 5/1/5, algoOrder, depth, klines, account, income, commissionRate, countdown, cancel-all, listenKey) | S34, S25, S26, S28 | Confirmed. Added: `fundingInfo` weight 0; `historicalTrades` limited to 1 month. |
| Futures `-1008` exemptions | S15 | Confirmed (reduce-only, close-position, cancel). |
| Post-only (`GTX` / `-5022`; `LIMIT_MAKER` / `-2010`) | S31, S11, S3 | Confirmed. Added: New Order notes document an `EXPIRED` final status for special-TIF limit orders, so both outcomes must be handled. |
| reduceOnly | S24, S34, S31 | Confirmed (not in Hedge Mode). **Fixed:** `closePosition` is now an algo-order parameter, not a New Order one. Added reduce-only error codes and `-2025`. |
| Client order IDs | S24, S34, S3 | Futures regex confirmed. Spot length/charset not documented (still **UNVERIFIED**). |
| Futures amend | S25, S34 | Confirmed. Added: a failed filter leaves the order unchanged; `reduceOnly` on modify is validation-only. |
| Spot amend | S3 | Confirmed. **Added a gap:** `keepPriority` generates a new client ID unless `newClientOrderId` is sent. |
| Cancel-all symbol required; batch 5 / cancel 10 | S34, S3, S26, S27 | Confirmed. |
| `countdownCancelAll` | S28, S34 | Confirmed: per symbol, weight 10, 30 s / 120 s example, ~10 ms check. |
| Algo migration, `-4120`, 200 cap, `MAX_NUM_ALGO_ORDERS` removed | S32, S31 | Confirmed. **Fixed:** "algo orders count toward MAX_NUM_ORDERS" is now **UNVERIFIED**, because the Common Definition page predates the migration. Added: `exchangeInfo.orderTypes` still lists stop types (S48). |
| Futures GTC validity | S16 | **Added:** GTC orders are valid for 1 year. |
| WS routing and decommission | S17, S18, S32, live probes | Confirmed. Legacy `/ws` markPrice: 0 messages; `/public` aggTrade: 0 messages (wrong route is also silent); routed paths deliver. |
| Futures book sync | S20 | Confirmed. Snapshot stream URL updated to `/public/stream`. |
| Spot book sync, ping 20 s / pong 1 min, 5 msg/s, 1024 streams, 300 conn / 5 min | S5 | Confirmed. |
| Futures WS limits, WS API Ed25519-only logon, 5-weight handshake | S17, S23 | Confirmed. Added: spot WS API connection costs 2 weight; spot `session.logon` is also Ed25519-only. |
| Spot listenKey retirement 2026-02-20; `subscribe.signature` works with any key type | S8 | Confirmed. |
| Testnet / demo URLs | S13, S14, S15, S33, live pings | Confirmed. **Removed** the unconfirmed `wss://stream.binancefuture.com` mention. Added: demo-fapi and testnet.binancefuture.com return identical data; demo futures weight is 6,000 per min with 742 symbols and its own prices; `/sapi` is a 404 on demo-api (upgraded from **UNVERIFIED** to observed). |
| ccxt futures sandbox | S47 | **Added:** it now raises `NotSupported`. The "ccxt demo WS gap" was **resolved**: ccxt rewrites `/ws` to routed paths, and the demo hosts serve both. |
| Key safety | S39, S38 | Confirmed: HMAC without IP = read-only; IP mandatory for withdrawals; `apiRestrictions` fields. Added: the IP rule is stated for HMAC only; the arm policy now also checks transfer flags. |
| Futures REST Ed25519 | S15, S51 | Open question narrowed: the official futures SDK README says REST accepts Ed25519. |
| Sub-accounts | S40, S42 | 5 cap, 30 keys and per-sub-account order limits confirmed; VIP table added. **Fixed:** "identity verification + 2FA" eligibility and the blanket "sub-accounts can't withdraw" are now marked **UNVERIFIED** (the FAQ says only the master manages transfers). *Reverted in the second pass: both are stated on the FAQ.* Added the full create-key flags and IP status 3. |
| Filters | live `exchangeInfo`, S4, S16 | SOLUSDT / BTCUSDT values confirmed; 1000PEPEUSDT ±15% band, `MAX_NUM_ORDER_LISTS` 20 and `myFilters` / `MAX_ASSET` added. |
| Stale `exchangeInfo` | S48 | **Added:** futures `serverTime` was about 4 h 51 min old (served from a cache). |
| Klines | S48, S3 | Futures: no `1s`, max 1500 confirmed. **Added:** spot silently caps `limit` above 1000. |
| Funding interval | S48, S34 | **Fixed:** the doc said `fundingInfo` lists only adjusted symbols and implied an 8 h default. Observed: it lists all 785 TRADING perps, and 468 of them are on 4 h. *Corrected in the second pass: the 785 included 217 TradFi perps; crypto perps are 435 of 568 on 4 h.* |
| Account history windows | S34 | Confirmed `userTrades` / `income` 3 months. Added the query-order retention (3 / 90 days) and `historicalTrades` 1 month. |
| Fees | S44 | Spot base tier confirmed (named "Regular User", not VIP 0). Futures page still renders no table (still **UNVERIFIED**). |
| Latency | S48, S49, S50 | Re-resolved DNS: WS hosts on EC2 ap-northeast-1, REST on CloudFront. The ccxt post is dated 2026-07-16, with 451 on 3 of 5 NY samples. |
| SDK and ccxt versions | PyPI JSON API | Confirmed: futures SDK 17.6.0, spot SDK 13.1.0, sub-account SDK 8.3.0 (all 2026-10-06, Python >=3.10,<3.15); ccxt 4.5.85 (2026-10-01, >=3.10). |
| ccxt feature flags, post-only mapping, editOrder routes, implicit endpoints | S47 source | Confirmed. |

Not re-checked (left as written, with their original citations): the `st` field on depth events [S21], `TRADIFI_PERPETUAL` trading sessions [S32], the futures `autoclose-` client ID prefixes (already **UNVERIFIED**), and the spot `executionReport` field list [S7].

### Second pass (2026-10-09, about 18:50 UTC)

A fresh skeptical pass, run because the first pass's own conclusions had not been checked by anyone else. Method:

- **Spot:** re-downloaded the official Markdown into a new, empty folder (unchanged since the first pass), plus `fix-api.md`, `faqs/price_range_execution_rules.md` and `faqs/order_amend_keep_priority.md`.
- **Futures:** WebFetch for the docs pages. Weights were cross-checked against the current official SDK source (`trade_api.py`, `market_data_api.py`, `account_api.py`, WS API modules, `constants.py`).
- **Live:** the same anonymous, read-only public calls as before. No key was used and no order was placed.

| Claim area | Checked against | Result / change |
|---|---|---|
| Spot rate limits, 429/418/403, `Retry-After`, SQL/WAF, per-IP vs per-account | S1, live `exchangeInfo` | Confirmed. **Fixed:** the spot WS API `retryAfter` is a ms timestamp, not seconds like the REST header [S6]. |
| Futures General Info (testnet URL, limits, 418 range, 403, signing, timestamp rule, security types) | S15 | Confirmed. Still no `Retry-After` and no Ed25519 on that page. |
| Futures `-1008` | S15 | **Rewritten:** the page lists the affected endpoints and exposure-reducing order shapes ("not affected or prioritized") and contradicts itself on cancels. Added Gotcha 32 and Open question 17. |
| New Order / Modify / batch / cancel-multiple / countdown | S24, S25, S26, S27, S28, S34 | Confirmed (regex, Hedge Mode rule, `ACK` default, `FILLED or EXPIRED` note, amend rules, max 5 / max 10, per-symbol countdown). **Added:** countdown coverage of algo orders is not stated (**UNVERIFIED**, Open question 16). |
| Futures error codes (26 codes) | S31 | All present with the quoted meanings. |
| Position mode | S55, S32, S31 | `-4067` / `-4068` confirmed. **Added:** POST weight 1, and the temporary `-4531` from the 2026-05-11 changelog entry, which the error page doesn't list. |
| Common Definition (TIF incl. GTC 1 year, statuses, intervals, STP, filters) | S16 | Confirmed. **Fixed:** futures `PRICE_FILTER` / `LOT_SIZE` are `(price − minPrice) % tickSize` and `(qty − minQty) % stepSize`; spot is `price % tickSize` [S4]. The doc said "a multiple of tickSize" for both. Added Gotcha 31. |
| WS routing, Connect limits, book sync, WS API | S17, S18, S20, S23 | Confirmed word for word (incl. "will only receive data from the Public endpoint", `pu` rule, Ed25519-only logon, REST/WS weight split). |
| Depth / aggTrade / markPrice / kline payloads incl. `st`, `ps`, `nq`, `ap` | S21, S22 | Confirmed. This closes the first pass's "not re-checked" `st` item. |
| Derivatives changelog dates (19 entries) | S32 | All dates in the doc confirmed. Added the meaning of `rateType=Special` (stock-dividend funding). |
| Futures weights (depth, klines, aggTrades, trades, historicalTrades, premiumIndex, fundingRate/Info, account, balance, positionRisk, openOrders, userTrades, income, commissionRate, cancel, cancel-all, batch, countdown, listenKey, leverageBracket) | S34 source | All confirmed. |
| Spot order entry: `LIMIT_MAKER` / `-2010`, client-ID reuse, amend keepPriority (weight 4, new random ID), `-2038`, cancelReplace 409 and `NOT_ATTEMPTED`, weight-0 successful orders | S3, S8, S11, S9 | Confirmed. **Added:** per-symbol `amendAllowed` / `cancelReplaceAllowed` flags. |
| Spot cancel client IDs | S3, S7 | **Gap filled:** `c` on a cancel `executionReport` is the cancel's own ID; the order's ID is in `C`. Added to Trading, Account, the adapter `cancel` row and Gotcha 29. Futures cancel takes no cancel-side ID [S34]; Open question 18. |
| Spot Price Range Execution Rule | S53, live `executionRules` | **Gap filled:** taker orders outside the reference-price band expire (`EXECUTION_RULE_PRICE_RANGE_EXCEEDED`). SOLUSDT band ±15% observed. Added to Trading, metadata and Gotcha 30. |
| Spot dead-man switch | S3, S6, S54 | Confirmed absent, now including the FIX API. |
| Spot streams (ping 20 s / pong 1 min, 5 msg/s, 1024, 300 conn / 5 min, book sync) and `serverShutdown` | S5, S8 | Confirmed. **Added:** unsolicited pongs don't prevent disconnection; `serverShutdown` comes 10 min before disconnect. |
| Spot `executionReport` fields | S7 | Confirmed. This closes the first pass's "not re-checked" item. Added `C`, `r` and `eR`. |
| Spot user stream (`listenKey` retired 2026-02-20, `subscribe.signature` any key type, 1,000 subscriptions) | S8, S6 | Confirmed. **Added:** one WS API connection can carry user data for several (sub-)accounts. |
| Key safety (HMAC unrestricted = read-only since 2023-01-30, IPv4 for withdrawals, futures-permission caveat, `apiRestrictions` fields, weight 1) | S39, S38, S10 | Confirmed. HMAC is called deprecated in S10, not on the help-centre page. |
| Sub-accounts | S40, S42 | **Fixed (reverting the first pass):** eligibility "identity verification and enable Two-Factor Authentication" and "Can I withdraw…? No" are both on the FAQ. VIP table re-read, entity tiers added. **Added:** `canTrade` = "Spot & Margin" on sub-account keys, so the margin warning is expected there. |
| Demo / testnet | S13, S14, S43, S33, live | Confirmed: URLs, resets, no `/sapi` on Spot Testnet, `/sapi` 404 on demo-api, demo futures 6,000/min and 742 symbols on both futures test hosts. |
| Live filters and limits | live `exchangeInfo` | Confirmed SOLUSDT / BTCUSDT values. **Added:** BTCUSDT `pricePrecision` 2 vs `tickSize` 0.10, proof that the precision fields can't be used for rounding. |
| Funding interval counts | live `fundingInfo` + `exchangeInfo` | **Fixed:** the first pass counted 217 TradFi perps as crypto perps. Correct: 568 crypto perps (435 × 4 h, 132 × 8 h, 1 × 1 h) + 217 TradFi (184 × 8 h, 33 × 4 h). `fundingInfo` also lists 20 symbols missing from `exchangeInfo`. |
| Stale `exchangeInfo` | live | Re-observed: still `serverTime` 07:16:04 UTC at 18:50 UTC (about 11.5 h). |
| Klines (futures no `1s`, 1500 max; spot silently caps at 1000) | live | Re-confirmed. |
| Fees | S44, S52 | Spot confirmed. **Updated:** futures 0.02% / 0.05% now cited from the official FAQ, with its "hypothetical" caveat; BNB discount 10% on USDⓈ-M. |
| Latency | S49 (fresh copy), DNS | Re-confirmed: WS and demo hosts in EC2 ap-northeast-1, REST on CloudFront. Still **UNVERIFIED** as an engine location. |
| SDK and ccxt | PyPI, ccxt master source | Versions unchanged. ccxt sandbox `NotSupported`, demo URLs, routed WS rewrite and `subscribe.signature` all still in the source. |

Still not re-checked: `TRADIFI_PERPETUAL` trading sessions [S32] (out of scope for now) and the futures `autoclose-` client-ID prefixes (still **UNVERIFIED**).

### Phase 2 build findings (2026-10-10)

From building and testing the read-only market data adapter against the public mainnet endpoints (the Binance builder's report and the integration run). No key was used and no order was placed.

- **Routed WebSocket paths confirmed live.** `wss://fstream.binance.com/public/stream` and `/market/stream` (no `?streams=`) accept a later `SUBSCRIBE` and answer `{"result":null,"id":1}`. An `aggTrade` subscription on `/public` is silent: only the ack arrives (Gotcha 1).
- **Weights, re-checked** against the official futures SDK source and the spot `rest-api.md`:
  - Futures: depth-1000 20; klines 1 / 2 / 5 / 10 by `limit`; `ticker/24hr` (all) 40; `bookTicker` (all) 5, whose weight header "is not accurate ... please ignore"; `premiumIndex` 1 per symbol, 10 for all; `fundingInfo` 0, sharing 500 per 5 min with `fundingRate`; `exchangeInfo` 1; `time` 1.
  - Spot: depth 501-1000 = 50; `exchangeInfo` 20 (`symbolStatus` cannot be combined with `symbol` / `symbols`); `ticker/24hr` (all) 80; `bookTicker` (all) 4; klines 2; `time` 1.
  - `X-MBX-USED-WEIGHT-1M` matched all of these except futures klines with `limit=100`, which cost 1 instead of the documented 2.
- **`type=MINI`** confirmed. Its fields: `symbol`, `openPrice`, `highPrice`, `lowPrice`, `lastPrice`, `volume`, `quoteVolume`, `openTime`, `closeTime`, `firstId`, `lastId`, `count`.
- **Spot `serverShutdown`** in combined mode arrives as `{"stream":"!serverShutdown","data":{"e":"serverShutdown","E":...}}`. The docs don't say whether it must be subscribed. Ping and pong frames count toward the spot limit of 5 messages a second.
- **Payload extras:**
  - Futures `aggTrade` carries an undocumented `st` besides `nq`.
  - Futures depth events carry `ps`.
  - The futures kline `k` object has spaces after commas.
  - A new spot kline with no trades yet has `f` and `L` = -1 and volume 0.
- **Closing a WebSocket:** Binance never answers our close frame, so every close lasts the client's full close timeout (measured 2.0 s with a 2 s timeout). The engine now gives up after 1 s (D-068).
- **`fundingInfo`** returned 805 rows, including COIN-M symbols (`BCHUSD_PERP`, `FILUSD_PERP`). A symbol missing from it gets no funding rate, never an assumed 8 h.
- **Counts at 2026-10-10 14:4x UTC:**
  - 523 USDⓈ-M perps and 758 spot pairs mapped (1281 markets).
  - No futures market had `marginAsset != quoteAsset`, and none was off-grid (D-061) or failed to parse.
  - USDC perps: BTC, ETH and SOL only.
  - Spot: 1375 TRADING pairs, none with `isSpotTradingAllowed` false and none with only `MIN_NOTIONAL`.
- **Funding intervals seen live:** BTC, ETH and SOL USDT and USDC perps on 8 h; HYPE, LIT and PRL on 4 h. `SOLUSDC` read `0.00010000` per 8 h.
- **`PRLUSDT` is a different coin from Lighter's PRL.** On 2026-10-10 Binance's `PRLUSDT` (an "Alpha" listing) traded near 0.112 USDT and Lighter's PRL (market 4097) near 1.40 USDC, about 12.5 times apart; `BBUSDT` (0.009465) and Lighter's BB (8.8176) were about 930 times apart. Both get their own asset id (`PRL@binance`, `BB@binance`) and never pair across venues (DECISIONS D-069).
- **Integration run (Windows dev machine, 2026-10-10):**
  - Ping round trip 93-344 ms over the three links.
  - About 9 book updates a second per pinned book; 0 resyncs and 0 parse errors in about 15 minutes.
  - The hub's REST budget stayed above 1085 of 1200 a minute.
