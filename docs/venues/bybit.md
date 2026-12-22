# Bybit — API research

> Researched 2026-10-09 for Phase 1. Every trading-safety claim cites a source; anything not confirmed in official docs is marked **UNVERIFIED**.

Reference tags such as [S3] point to the numbered list in **Sources** at the bottom. All of them are official Bybit pages (API docs, help center or official SDK source) unless the list says otherwise. "Observed" means we saw it in an anonymous public market-data call (`GET https://api.bybit.com/v5/market/...`, no API key) on 2026-10-09. That is real venue behaviour, but it is not a documented contract, so it is also marked **UNVERIFIED**. The v5 changelog's newest entry is 2026-09-30, so the docs are current [S8].

This file was **independently fact-checked twice on 2026-10-09 (UTC)** against the live official pages (raw HTML read, not summaries). The second pass ran at about 19:00 UTC (2026-10-10 local time) and re-downloaded every cited page. Corrections from both passes are listed in the **Verification log** at the end.

---

## Verdict — usable public trading API? **full**

Bybit has a complete, documented public trading API (**V5**). One REST and WebSocket specification covers spot, USDT/USDC linear perpetuals and futures, inverse contracts and options. You pick the product with a `category` parameter (`spot`, `linear`, `inverse`, `option`) [S2]. Everything this terminal needs is documented:

- **Market data:** instrument rules (tick, qty step, min qty, min notional, max leverage, funding interval), order books up to 1000 levels by WebSocket with snapshot and delta messages, trades, klines, tickers with funding.
- **Trading:** `PostOnly` time-in-force, `reduceOnly`, client order IDs (`orderLinkId`), amend, cancel, cancel-all and batch endpoints.
- **Private streams:** orders, executions, positions and wallet.
- **Rate limits:** per-UID, per-endpoint limits, with the remaining budget returned in response headers.
- **Testing:** both a **testnet** and a mainnet **demo-trading** environment.

The classic account mode is "now unavailable"; current accounts are Unified Trading Accounts (UTA 1.0 or UTA 2.0). Accounts registered in 2025 or later are UTA 2.0 [S48]. **Sub-accounts work by giving each sub-UID its own API key**; there is no per-request sub-account parameter [S50][S53].

Three safety items need design work:

1. The exchange-side dead-man switch, **DCP, is only available to institutional clients** [S18]. Our own kill switch and cancel-all must be the safety net.
2. **REST order acks are asynchronous.** A post-only order that would cross is cancelled *after* the REST ack. Only the private WebSocket order stream tells you this [S11][S55].
3. **Futures orders priced outside the price band are silently re-priced by default.** This is a per-account setting; the documented default for futures is "automatically adjust the price", and for spot it is "reject" [S74][S75]. The adapter must read the setting at `connect()` and stay disarmed unless it is "reject" (see Trading → Price band).

## Official sources — docs, API reference, SDKs, status page, changelog URLs

| What | URL | Notes |
|---|---|---|
| V5 docs home / intro | https://bybit-exchange.github.io/docs/v5/intro | [S2] |
| Integration guide (hosts, auth, signing) | https://bybit-exchange.github.io/docs/v5/guide | [S1] |
| Rate-limit rules | https://bybit-exchange.github.io/docs/v5/rate-limit | [S3]. VIP: [S4]. PRO: [S5] |
| WebSocket connect | https://bybit-exchange.github.io/docs/v5/ws/connect | [S31] |
| Demo trading | https://bybit-exchange.github.io/docs/v5/demo | [S6] |
| FAQ (server location, testnet funds, key expiry) | https://bybit-exchange.github.io/docs/faq | [S7] |
| Changelog | https://bybit-exchange.github.io/docs/changelog/v5 | [S8]. Newest entry 2026-09-30 |
| Enums / error codes | https://bybit-exchange.github.io/docs/v5/enum · https://bybit-exchange.github.io/docs/v5/error | [S55][S56] |
| API explorer | https://bybit-exchange.github.io/docs/api-explorer/v5/account/account | Interactive. Linked from the docs site map |
| Status | `GET /v5/system/status` and WS `system.status` on `wss://stream.bybit.com/v5/public/misc/status` | [S57][S58]. Short (<10 s) maintenance and WS disconnects are **not** announced there. A separate status web page is **Not documented**. |
| Announcements API | `GET /v5/announcements/index` | [S68] |
| Help center: futures trading rules (price limit) | https://www.bybit.com/en/help-center/article/Futures-Trading-Rules | [S71] |
| Price-band behaviour setting | https://bybit-exchange.github.io/docs/v5/account/set-price-limit · https://bybit-exchange.github.io/docs/v5/account/get-user-setting-config | [S74][S75] |
| Announcements site | https://announcements.bybit.com/en/ | Official. Price-limit formula changes are announced here [S76][S77][S78] |
| Official Python SDK | https://github.com/bybit-exchange/pybit · https://pypi.org/project/pybit/ | [S62][S63][S73] |
| Other official SDKs | Go, Rust, Ruby, JS, PHP, Java, .NET under https://github.com/bybit-exchange | Listed in [S1]. The Node.js `bybit-api` package is a **community** SDK, not official [S1] |
| ccxt | id `bybit`. https://pypi.org/project/ccxt/ | [S64][S65][S66] |

## Products & symbols — perp/spot, native symbol format, mapping to our normalised format (`SOL-PERP`, `LIT/USDC`)

**Categories** [S2][S9][S48]: `spot`, `linear` (USDT perpetual, USDC perpetual, USDT and USDC dated futures), `inverse` (coin-margined perpetual and futures), `option`. Symbols are **uppercase with no separator**, and every request also needs `category` [S11].

| Product | Native symbol (example) | `category` | Settle | ccxt unified symbol |
|---|---|---|---|---|
| USDT perpetual | `SOLUSDT` | `linear` | USDT | `SOL/USDT:USDT` |
| USDC perpetual | `SOLPERP` (observed) | `linear` | USDC | `SOL/USDC:USDC` |
| USDT dated future | `SOLUSDT-16OCT26` (observed) | `linear` | USDT | ccxt adds an expiry suffix |
| Inverse perpetual | `SOLUSD` (observed) | `inverse` | SOL | `SOL/USD:SOL` |
| Spot | `SOLUSDT`, `SOLUSDC`, `LITUSDT` (observed) | `spot` | — | `SOL/USDT` |

ccxt builds unified symbols as `base/quote` and appends `:settle` for contracts [S65].

**Documented query quirk:** when you query instruments by `baseCoin`, the result contains USDT, USDC **and inverse** contracts "regardless of if category=`linear` or `inverse`" [S9]. Spot ignores `baseCoin` (it "applies to `linear`, `inverse`, `option` only") [S9]. So always filter the result locally by `contractType` and `settleCoin`.

**Observed 2026-10-09** (`GET /v5/market/instruments-info`, **UNVERIFIED** as a stable contract):

- `category=linear&baseCoin=SOL` returned `SOLPERP` (USDC perp), `SOLUSD` (inverse perp, because of the quirk above), `SOLUSDT` (USDT perp) and four `SOLUSDT-<date>` futures.
- Spot has `SOLUSDT` and `SOLUSDC`.
- **There is no `LITUSDC` spot pair** (empty list), and `LITPERP` (a LIT USDC perp) is rejected as "symbol invalid". LIT only trades as `LITUSDT` spot and `LITUSDT` USDT perpetual.
- The same native string (`SOLUSDT`) exists in both `spot` and `linear`. **The symbol alone is ambiguous, so always carry `category`.**

**Mapping to our normalised format** (decided in `docs/DECISIONS.md` D-027; USDT default confirmed by the owner 2026-10-10):

- `SOL-PERP` → `category=linear`, `symbol=SOLUSDT`, `settleCoin=USDT` (the USDT-margined perp). Bybit also lists a USDC perp (`SOLPERP`), so the venue symbol map must store `settleCoin` explicitly and check it. A `SOL-PERP` that silently resolves to the wrong margin coin would be a real-money bug. Under D-027 the USDC perp (`SOLPERP`) is **not representable yet**: the adapter leaves it out of `get_markets()` and never falls back to it. Trading it may also need a different key permission (see Authentication).
- `SOL/USDT` → `category=spot`, `symbol=SOLUSDT`. `SOL/USDC` → `SOLUSDC`.
- `LIT/USDC` → **not listed on Bybit** (observed). The nearest pair is `LIT/USDT` → `LITUSDT`. The adapter must raise "unknown symbol" and must never fall back to another quote coin.
- Map instruments by `symbolId` where the venue says names can change. The docs say this for TradFi options after corporate actions [S9].

## Environments — mainnet/testnet REST + WS URLs, how to get testnet funds

| Env | REST | Public WS | Private WS | WS order entry |
|---|---|---|---|---|
| **Mainnet** | `https://api.bybit.com` (alt: `https://api.bytick.com`, "both endpoints are available") [S1] | `wss://stream.bybit.com/v5/public/{spot\|linear\|inverse\|option}` [S31] | `wss://stream.bybit.com/v5/private` [S31] | `wss://stream.bybit.com/v5/trade` [S31][S43] |
| **Testnet** | `https://api-testnet.bybit.com` [S1] | `wss://stream-testnet.bybit.com/v5/public/{spot\|linear\|inverse\|option}` [S31] | `wss://stream-testnet.bybit.com/v5/private` [S31] | `wss://stream-testnet.bybit.com/v5/trade` [S31][S43] |
| **Demo trading** (mainnet prices) | `https://api-demo.bybit.com` [S6] | Use **mainnet** public streams. The demo WS host "only supports the private streams" [S6] | `wss://stream-demo.bybit.com/v5/private` (host from [S6]; its endpoint table lists "WS Private … /v5/private") | **Not supported on demo** [S6][S43] |

- **Regional hosts** exist for accounts registered on regional sites. REST lists TR, KZ, GE, AE, EU, ID, JP (`api.manepa.jp`) and HK (`api.spark-fintech.com`) [S1]; the WS connect page lists TR, ID, KZ, GE, JP and HK only [S31]. Examples are `api.bybit.kz` / `stream.bybit.kz`. Brazil and Argentina international accounts use the global hosts [S1][S31]. We assume a global (bybit.com) account. The Netherlands domain was removed on 2026-09-22 [S8].
- **Testnet instrument parameters differ from mainnet.** Observed 2026-10-09 (**UNVERIFIED** as a contract): testnet `SOLUSDT` has `fundingInterval` 240 min and `priceLimitRatioX/Y` 0.98/0.99, while mainnet has 480 min and 0.05/0.1. Always load metadata from the environment you trade on; never copy it across environments.
- **Geo-block:** "IP addresses located in the US or Mainland China are restricted and will return a 403 Forbidden error" [S1][S56]. **Do not host the VPS in the US.**
- **Keys are per environment.** A mainnet key fails on testnet with `10003`, and the reverse is also true. The error page lists four environments: mainnet, testnet, mainnet-demo, testnet-demo [S56]. Demo keys are created on mainnet while in Demo Trading mode, and the demo account has its own UID [S6][S7]. Do not use Demo Trading on testnet [S6][S7].
- **Testnet funds:** register at `https://testnet.bybit.com` (PC browser only). Then go to Assets → Assets Overview → **Request Test Coins**. You get 10,000 USDT + 1 BTC into the Spot account, once every 24 h [S61]. The FAQ confirms you request from the master account's asset page [S7]. Testnet liquidity is thin and market orders often fail; the FAQ recommends "Demo Trading on Production" for a more liquid environment [S7].
- **Demo funds:** `POST /v5/account/demo-apply-money` on `api-demo.bybit.com` (1 req/min). Coins: BTC, ETH, USDT, USDC. Max per request: 15 BTC, 200 ETH, 100,000 USDT, 100,000 USDC [S6].
- **Demo limits** [S6]:
  - Orders are kept 7 days. Default rate limit, "not upgradable".
  - Only the listed endpoints work: all market data; create/amend/cancel/cancel-all/open orders/order history/trade history; position list, set leverage and other position settings; wallet balance, account info, transaction log and some account settings.
  - **Batch endpoints work on demo for `linear` and `option` only, not spot.**
  - **`GET /v5/account/fee-rate`, `GET /v5/account/instruments-info`, `GET /v5/account/user-setting-config` and `POST /v5/account/set-limit-px-action` are not in the demo list** (**UNVERIFIED** whether they fail or just are not promised). So on demo we may not be able to read the price-band setting.
  - Demo private WS topics: `order`, `execution`, `position`, `wallet`, `greeks`. `execution.fast` and `dcp` are not listed.
  - `GET /v5/user/query-api` ("Get Demo Account API Key Info") works on `api-demo.bybit.com` with the demo key, so our key self-check also runs on demo.
  - WS trade (order entry) is not supported.

## Authentication — key type, signing scheme, API/agent keys, can keys be trade-only with withdrawals disabled? IP whitelist?

- **Key types** [S1]:
  - "System-generated" keys use **HMAC-SHA256**. The signature is lowercase hex.
  - "Self-generated" keys use **RSA-SHA256**. You upload only the public key, and the signature is base64.
- **REST headers** [S1]: `X-BAPI-API-KEY`, `X-BAPI-TIMESTAMP` (ms), `X-BAPI-SIGN`, `X-BAPI-RECV-WINDOW` (default 5000 ms). The optional `cdn-request-id` header helps with network diagnosis.
- **String to sign** [S1]: GET is `timestamp + apiKey + recvWindow + queryString`. POST is `timestamp + apiKey + recvWindow + jsonBodyString`. The signed body string must be byte-for-byte the body you send.
- **Clock rule** [S1]: `server_time - recv_window <= timestamp < server_time + 1000`. A local clock that runs **more than 1 s fast** is rejected (`10002`) [S56]. Bybit recommends using local time and keeping it NTP-synced [S1]. `GET /v5/market/time` returns server time [S28].
- **WebSocket auth** [S31]: send `{"op":"auth","args":[apiKey, expires, signature]}`. The signature is hex `HMAC_SHA256(secret, "GET/realtime" + expires)` and `expires` is a future ms timestamp. WS order entry uses the same auth message [S43]. WS auth for RSA keys is **Not documented** on the connect page.
- **Permission groups** (from `GET /v5/user/query-api`) [S49][S50][S51][S52]: `readOnly` (0 = read/write, 1 = read-only) plus:
  - `ContractTrade: [Order, Position]`
  - `Spot: [SpotTrade]`
  - `Derivatives: [DerivativesTrade]` (described as "Permission of Unified account")
  - `Options: [OptionsTrade]`. The docs describe this as "Permission of USDC Contract. It supports trade option and **USDC perpetual**." So a key that trades the USDC perp `SOLPERP` may need `OptionsTrade` (**UNVERIFIED** for UTA).
  - `Wallet: [AccountTransfer, SubMemberTransfer (master) / SubMemberTransferList (sub), Withdraw (master only)]`
  - `Exchange: [ExchangeHistory]` (convert) and `Earn: [Earn]` (earn products). Both can be granted to sub-keys [S50]. Neither is needed for trading.
  - Master-only or special groups: `FiatP2P`, `FiatBitPay`, `FiatConvertBroker`, `BitCard`, `ByXPost`, `BlockTrade`, `Affiliate` ("not applicable to subaccount") [S49]. The official response example also shows a `FiatGlobalPay` group that the field table does not list [S49], so the list of groups is not closed.
  - The response also has `type` (1 = personal key, 2 = "connected to the third-party app") and `isFixApi` (added 2026-09-01) [S49][S8].
- **Withdrawals can be excluded.** `Withdraw` is listed as a **master-account-only** wallet permission. Sub-account key creation does not offer it at all [S49][S50].
  - ⚠ Sub-account keys **can** still be given `Wallet: ["AccountTransfer","SubMemberTransferList"]` [S50][S51]. That moves funds between wallets/accounts, which our engine never needs. **A trade-only key must have an empty `Wallet` list**, not just "no Withdraw".
  - A sub-key that holds a transfer right can also call `POST /v5/user/update-sub-api` **on itself**, which changes its own IP binding and permissions [S51]. That is one more reason the `Wallet` list must be empty.
  - A **sub-account key with only `ContractTrade` (+ `Spot` if needed) and every other group empty is trade-only by construction.** Because the set of permission groups grows over time (see `FiatGlobalPay` above), our gate should be an **allowlist**: only `ContractTrade`, `Spot`, `Derivatives` and (if USDC perps are ever enabled) `Options` may be non-empty.
  - Which permission is strictly required to trade `linear` under UTA (`ContractTrade` vs `Derivatives`) is **not stated** in the docs (**UNVERIFIED**). Check on testnet with `GET /v5/user/query-api`.
- **IP whitelist** [S50][S51][S7]: set via the `ips` field (comma-separated) or the website. Not passing `ips`, or passing `*`, means no bind.
  - **Keys with no IP bound expire after 90 days** [S50][S7].
  - **Password change:** the create-sub-key page says a key **without** an IP bind becomes invalid 7 days after the account password is changed [S50]. The modify-sub-key page says "api key will be invalid after 7 days once the account password is changed", without the IP condition [S51]. The docs disagree, so we **assume any key may expire 7 days after a password change** (**UNVERIFIED** which page is right).
  - `GET /v5/user/query-api` returns `ips`, `deadlineDay` and `expiredAt`. Per the docs, `deadlineDay`/`expiredAt` apply "only for those api key with no IP bound or the password has been changed" [S49]. The official example shows an IP-bound key with `deadlineDay: -2` and `expiredAt: 1970-01-01`, so **a negative `deadlineDay` does not mean "expired"**.
  - A request from a non-whitelisted IP fails with `10010 Unmatched IP` [S56].
- **Key self-check endpoint:** `GET /v5/user/query-api` works with any permission (10 req/s) [S49][S3]. It returns `readOnly`, `permissions`, `ips`, `isMaster`, `parentUid`, `userID`, `uta` and expiry fields [S49]. **We will use it at `connect()` to refuse to arm with an unsafe key** (see Adapter plan).
- "Agent keys" (as on Hyperliquid) are **Not documented**: Bybit describes only HMAC system-generated and RSA self-generated keys [S1]. Broker `Referer` headers are irrelevant to us [S1].

## Sub-accounts — support, how to select one per request

- **Supported.** Sub-UIDs are created with `POST /v5/user/create-sub-member` (`memberType` 1 = normal, 6 = custodial) and listed with `GET /v5/user/query-sub-members`. Both need a **master** key with at least one of the "Account Transfer", "Subaccount Transfer" or "Withdrawal" permissions [S53][S54]. **Our engine must never hold such a key.** Create sub-accounts and their keys by hand on the website.
- **Selecting one per request:** **not possible with a parameter.** Each sub-UID gets its **own API key/secret** [S50]. Trading and account calls act on the UID that owns the key. Selecting a sub-account in our terminal therefore means picking which key pair the adapter instance uses.
  - A master key can query a sub-account's balances with `memberId` on the asset balance endpoints (`/v5/asset/transfer/query-account-coin(s)-balance`) [S7]. We do not plan to use master keys.
- **Margin is per UID.** `GET /v5/account/info` returns the account-wide `marginMode` (`ISOLATED_MARGIN`, `REGULAR_MARGIN` = cross, `PORTFOLIO_MARGIN`) [S70]. In cross or portfolio margin, margin is shared across all trades of that UID [S48]. One grid per sub-UID therefore also isolates margin, which is what the product spec wants.
- **Rate limits are per UID** [S3]. A new sub-account gets the default budget (10/s futures, 10/s options, 20/s spot), separate from the master's [S5]. One grid per sub-account therefore also isolates rate budgets.
- Bybit monitors the **daily (UTC) order count summed across the master and all sub-accounts**. The platform "will reserve the right to remind, warn, and impose necessary restrictions". No number is published [S11][S15]. **UNVERIFIED** threshold.

## Rate limits — exact budget model, weights, WS limits, what happens on breach

**1. IP limit (HTTP)** [S3]:

- **600 requests per 5-second window per IP**, across `api.bybit.com` and regional hosts. The page also names "api.bybick.com", probably a typo for bytick (**UNVERIFIED** whether bytick shares the budget).
- On breach you get HTTP **403 "access too frequent"**. You must **terminate all HTTP sessions and wait ≥ 10 minutes**; the ban lifts automatically.
- HTTP 403 has other documented causes too: a GET request sent with an empty JSON body, or a US IP [S56]. So the client must never attach a body to GET requests, and a 403 is not always a rate-limit ban.
- Public market-data endpoints have no per-UID table. Only this IP limit is documented for them.

**2. Per-UID, per-endpoint limit** [S3]:

- A **rolling 1-second window per UID**, counted per endpoint. For batch endpoints "the configuration of business lines is independent", i.e. each category column has its own budget.
- On breach: `retCode 10006 "Too many visits!"`.
- Every response carries these headers, so **the UI can show the real budget**:
  - `X-Bapi-Limit` (current limit)
  - `X-Bapi-Limit-Status` (remaining)
  - `X-Bapi-Limit-Reset-Timestamp` (reset time if you exceeded the limit; otherwise just the current time)

Trade endpoints (default limits). The table header is "UTA2.0 Pro". Inverse and linear share one cell [S3]:

| Endpoint | linear / inverse | option | spot | Upgradable |
|---|---|---|---|---|
| `POST /v5/order/create` | 10/s | 10/s | 20/s | Y |
| `POST /v5/order/amend` | 10/s | 10/s | 10/s | Y |
| `POST /v5/order/cancel` | 10/s | 10/s | 20/s | Y |
| `POST /v5/order/cancel-all` | 10/s | 1/s | 20/s | Y |
| `POST /v5/order/create-batch` / `amend-batch` / `cancel-batch` | 10/s | 10/s | 20/s | Y |
| `POST /v5/order/disconnected-cancel-all` (DCP) | 5/s (one cell for all) | | | N |
| `GET /v5/order/realtime`, `/v5/order/history`, `/v5/execution/list` | 50/s (one cell for all) | | | N |
| `GET /v5/position/list` | 50/s | 50/s | — | N |
| `POST /v5/position/set-leverage` | 10/s | — | — | N |
| `GET /v5/account/wallet-balance` (`accountType=UNIFIED`) | 50/s (one limit, not split by category) | | | N |
| `GET /v5/account/info` | 50/s | | | N |
| `GET /v5/account/fee-rate` | 5/s | | | N |
| `GET /v5/account/transaction-log` | 25/s | | | N |
| `GET /v5/account/instruments-info` | 10/s | | | N |
| `GET /v5/account/user-setting-config` (price-band behaviour) | 50/s | | | N |
| `POST /v5/account/set-limit-px-action` | 10/s | | | N |
| `GET /v5/user/query-api` | 10/s | | | N |

**Reading the configured budget:** `GET /v5/apilimit/query?uids=<own uid>` (50/s) returns the per-second limit per business type; "a subaccount can only query its own API rate limit" [S80]. The page sits under "Rules for PROs", so whether it works for a default (non-PRO) account is **UNVERIFIED**. The response headers above remain the primary source.

**Batch accounting** [S3]:

- Batch endpoints have **their own budget**, separate from single-order endpoints.
- For linear, spot and inverse, a batch **consumes one unit per order in the batch**.
- If a batch exceeds the remaining budget, **the orders beyond the budget fail and the rest succeed** (example on the page: 5 left, 8-order batch → orders 6–8 fail). The adapter must handle partial batch results.
- The rate-limit page says batch APIs allow "1-10 orders/request"; the batch pages say up to 20 for linear (see Trading).
- WS order entry: "The account rate limit is shared between websocket and http batch orders" [S43]. For single WS orders, the response headers report "the total rate limit of the current account for this op type", which implies a shared budget, but that is not stated outright (**UNVERIFIED** for single orders). Assume shared.

**VIP / PRO uplifts** [S4][S5]:

- VIP 1–5 raise futures to 20–60/s and spot to 25–40/s.
- PRO tiers go up to 1200/s per UID, under an institution-wide aggregate cap.
- Treat the default 10/s (linear) / 20/s (spot) as our budget.

**WebSocket limits** [S3][S31]:

- ≤ **500 new connections per 5 minutes**, counted per WS domain.
- ≤ **1,000 market-data connections per IP**, counted separately for spot, linear, inverse and option [S3].
- Avoid frequent connect/disconnect cycles.
- Public `args` array per connection must be ≤ **21,000 characters**.
- **Spot: max 10 args per subscribe request.** Options: ≤ 2000 args per connection. Futures: no args limit "for now".
- A limit on the number of private connections per UID is **Not documented**.

**WS order entry** [S43][S56]:

- `10003` = "Too many sessions under the same UID". It is listed under the error page's "WS OE General code" (order entry) table, not as a general private-stream code; the session count is **Not documented** [S56].
- `10403` = IP limit "3000 requests per second per IP".
- `10429` = system-level frequency protection.
- `20003` = too frequent requests on the same session.
- `20006` = duplicate `reqId`; `10019` = WS trade service restarting (open a new connection).

**Other breach codes** [S56]:

- HTTP `429` / retCode `429` = system-level protection, retry.
- `10018` = exceeded IP rate limit.
- `170005` / `170222` = spot "too many new orders / requests".

## Market data (REST) — instruments/metadata, order book, trades, candles + supported timeframes, funding (current + history)

| Need | Endpoint | Key facts |
|---|---|---|
| Instruments / metadata | `GET /v5/market/instruments-info?category=` | Linear has >500 symbols. Default page size 500, max 1000, paginated by `cursor`. **Spot is not paginated** (`limit`/`cursor` invalid). By default linear/inverse return `Trading` and `PendingOpen` symbols. `baseCoin` queries mix USDT, USDC and inverse contracts [S9]. Fields are listed under Instrument rules. |
| Account-specific instruments | `GET /v5/account/instruments-info` (auth, 10/s) | Instrument specs for pairs "available to users", plus RPI flags (`myRpiPermission` is deprecated). Default 200 per page. Not supported for custodial sub-accounts [S10]. Not in the demo endpoint list [S6] |
| Order book snapshot | `GET /v5/market/orderbook?category&symbol&limit` | Spot & contracts: up to **1000** levels per side (defaults: spot 1, linear 25). Option: 25. Returns `ts`, `u` (update ID, "always in sequence", matches the 1000-level WS stream), `seq`, `cts` (matching-engine timestamp). **RPI orders are excluded** [S23] |
| Full-depth snapshot | `GET /v5/market/full_orderbook?category&symbol` | Up to 10,000 levels per side. Spot, linear, inverse. Used to seed the WS `orderbook.full` stream [S24] |
| Recent trades | `GET /v5/market/recent-trade` | Spot limit max 60. Others max 1000 (default 500). Fields: `execId`, `price`, `size`, `side` (taker), `time`, `isBlockTrade`, `isRPITrade`, `seq` [S27] |
| Candles | `GET /v5/market/kline?category&symbol&interval&start&end&limit` | Intervals **`1,3,5,15,30,60,120,240,360,720,D,W,M`**. Limit max 1000 (default 200). **Returned newest-first.** Each row is `[startTime, open, high, low, close, volume, turnover]`. Volume is in base coin for USDT/USDC contracts. **`category` defaults to `linear` if omitted**, so always pass it [S22] |
| Current funding | `GET /v5/market/tickers?category=linear&symbol=` | `fundingRate`, `nextFundingTime`, `fundingIntervalHour`, `fundingCap`, plus `markPrice`, `indexPrice`, `bid1/ask1`, `volume24h`, `turnover24h` [S25] |
| Funding history | `GET /v5/market/funding/history?category&symbol&startTime&endTime&limit` | Limit max 200. Passing only `startTime` errors. Linear and inverse perps only. Returns **settled** rates (e.g. at UTC 12 with an 8 h interval it returns the rate settled at UTC 8) [S26] |
| Risk tiers (max leverage by size) | `GET /v5/market/risk-limit` | `riskLimitValue`, `maxLeverage`, IM/MM per tier. 15 symbols per page for linear [S29] |
| Price band | `GET /v5/market/price-limit?category&symbol` | `buyLmt` ("Highest Bid Price"), `sellLmt` ("Lowest Ask Price"). `category` defaults to `linear` if omitted [S30] |
| Server time | `GET /v5/market/time` | `timeSecond`, `timeNano` [S28] |

**Our UI timeframes vs Bybit:**

| Ours | Bybit | Note |
|---|---|---|
| `1m` | `1` | |
| `15m` | `15` | |
| `1h` | `60` | |
| `4h` | `240` | |
| `12h` | `720` | |
| `1d` | `D` | |
| `3d` | — | **Not native.** We aggregate it from `D` ourselves. |
| `1w` | `W` | |

## Market data (WebSocket) — channels, subscribe message shape, ping/heartbeat, snapshot vs delta, sequence numbers + resync

**Subscribe / unsubscribe** [S31]:

```json
{"req_id": "optional-id", "op": "subscribe",   "args": ["orderbook.50.SOLUSDT", "publicTrade.SOLUSDT"]}
{"req_id": "optional-id", "op": "unsubscribe", "args": ["publicTrade.SOLUSDT"]}
```

The ack shape differs: private and linear/inverse return `ret_msg:""`, spot returns `ret_msg:"subscribe"`, option/spread return `type:"COMMAND_RESP"` with `successTopics`/`failTopics` [S31].

**Heartbeat** [S31]:

- Send `{"op":"ping"}`. The docs recommend **every 20 s**.
- Pong formats differ: spot and linear/inverse return `ret_msg:"pong"` (with `op:"ping"`); option, spread and private return `op:"pong"`.
- "If there is no ping-pong and no stream data sent from server end, the connection will be cut off after 10 minutes." This sentence sits in the private/order-entry section; whether public connections use the same idle timeout is not stated. `max_active_time` (30 s–600 s) can be set in the URL for private and order-entry connections; it is checked on a 30 s scan, so it is approximate.

**Public topics:**

| Topic | Format | Push | Notes |
|---|---|---|---|
| Order book | `orderbook.{depth}.{symbol}` | Linear, inverse & spot: L1 10 ms, **L50 20 ms**, L200 100 ms, L1000 200 ms. Option: L25 20 ms, L100 100 ms | See snapshot/delta rules below. Level 500 for futures was removed on 2025-09-11 [S8]. **RPI orders excluded.** PreLaunch contracts have no feed until continuous trading [S32] |
| Full book | `orderbook.full.{symbol}` | 200 ms | **Delta-only, no snapshot.** Seed it from REST `full_orderbook`. `u` is "always incremental within a session"; `u=1` is a re-init signal (service restart, delist, auction→continuous, tick/lot change) [S33]. **New:** spot since 2026-07-16, futures since 2026-08-11 [S8] |
| Trades | `publicTrade.{symbol}` | real-time | Up to 1024 trades per message, and several messages can share one `seq`. Fields `T` (fill ms), `S` (taker side), `v`, `p`, `i`, `BT`, `RPI`, `seq` [S34] |
| Ticker | `tickers.{symbol}` | Derivatives & options 100 ms, spot 50 ms | Linear/inverse use **snapshot + delta: "If a response param is not found in the message, then its value has not changed"**, so merge into a cached object. Spot and option are snapshot-only. Includes `fundingRate`, `nextFundingTime`, `fundingIntervalHour`, `fundingCap` (perps only), mark/index, `bid1/ask1`, `cs` (cross sequence) [S35] |
| Kline | `kline.{interval}.{symbol}` | 1–60 s | Same intervals as REST. `confirm=true` means the candle is closed [S36] |
| System status | `system.status` on `/v5/public/misc/status` | event | [S58] |

**Order-book snapshot/delta rules** [S32]:

1. After a successful subscribe you receive a `snapshot`, then `delta`s.
2. **Any new `snapshot` → reset the local book.** Bybit re-sends a snapshot when there is a problem on its side.
3. Applying a delta: size `0` deletes the level; an unknown price inserts it; a known price updates it.
4. **`u == 1` means the service restarted.** Overwrite the local book.
5. Level 1 (linear, inverse, spot) is **snapshot-only**. It re-pushes with the same `u` if nothing changed for 3 s.
6. `seq` is a cross sequence for **ordering across depth levels**. `cts` is the matching-engine timestamp and correlates with trade `T`.

**Gap detection: Not documented.** The docs never state that delta `u` values are contiguous (prev + 1). REST says `u` "is always in sequence" [S23], and the full-book stream says "always incremental within a session" [S33]; neither promises +1 steps. Even pybit's reference book handler (`_process_delta_orderbook`) applies deltas with **no sequence or gap check** [S73]. Our plan: require the first message after (re)subscribe to be a snapshot; treat any `u` that is not greater than the last `u` (other than `u=1`/snapshot) as corruption; and on any doubt, **unsubscribe/resubscribe to force a fresh snapshot**. Whether `u` increments by exactly 1 is **UNVERIFIED**. Measure it on testnet before relying on it.

**Latency measurement:** `cts` (book) and `T` (trades) are matching-engine timestamps [S32][S34]. `local_receive_ms - cts` gives feed latency, which is only meaningful with an NTP-synced host. That is exactly what the latency-arb page needs.

## Trading — order types, TIF incl. post-only, reduce-only, client order ids, amend, cancel, cancel-all, batch, dead-man switch / cancel-on-disconnect

**Place:** `POST /v5/order/create` [S11]

- `orderType`: `Limit` or `Market`. Market orders are converted to **IOC limit orders inside a slippage band** and may be cancelled or partially filled if liquidity is thin [S11][S7]. Optional `slippageToleranceType`/`slippageTolerance` apply. Spot market **buys** are by quote value by default (`marketUnit`) [S11]; we only use limit orders.
- `timeInForce`: `GTC` (default), `IOC`, `FOK`, **`PostOnly`**, `RPI` (assigned market makers only) [S11][S55]. **A PostOnly order that would execute immediately "will be cancelled"**, and also if it "cannot [be] entrust[ed] … to the order book due to price changes" [S11]. The reason code is `rejectReason=EC_PostOnlyWillTakeLiquidity`, which the enum page describes as "…and so was rejected" [S55]. Whether the order stream then shows `orderStatus=Cancelled` or `Rejected` is **UNVERIFIED**, so handle both as "not resting". Market orders cannot be PostOnly (`EC_MarketOrderCannotBePostOnly`) [S55].
- `reduceOnly`: **valid for linear, inverse and option only, not spot.** TP/SL cannot be attached when `reduceOnly=true`. A reduce-only order larger than the max order qty is split into several orders [S11]. Spot take-profits are plain sell orders.
- **`orderLinkId` (client order ID)** [S11]:
  - Max **36 characters**: letters, digits, `-` and `_`. "Always unique"; optional for futures, perps and spot, required for options.
  - A duplicate fails with `110072 OrderLinkedID is duplicate` [S56]. Spot uses `170141 Duplicate clientOrderId`.
  - If both `orderId` and `orderLinkId` are sent, `orderId` wins [S11].
  - The **scope of uniqueness** (forever vs only among open orders) is **UNVERIFIED**, so we always generate globally unique IDs.
- `positionIdx`: 0 = one-way (the system default), 1/2 = hedge buy/sell [S11][S59].
- `isLeverage` (spot margin), TP/SL fields and conditional (`triggerPrice`) orders exist. We will not use them in Phase 4–6.
- **Asynchronous acknowledgement.** "This request is asynchronous so please use the websocket to confirm the order status" [S11]. **A `retCode 0` from REST is NOT "resting".**
- **Open-order caps** [S11]:
  - Perps/futures: **500 active orders per symbol per account**, plus 10 active conditional orders per symbol.
  - Spot: 500 orders in total, including ≤30 open TP/SL and ≤30 open conditional orders per symbol.
  - The grid's "max open orders" must stay below these.
- **Order states that matter for the order manager** [S55]: open = `New`, `PartiallyFilled`, `Untriggered`; closed = `Rejected`, `Filled`, `Cancelled`, `PartiallyFilledCanceled` (**spot only**), `Deactivated`. In derivatives, **a `Cancelled` order may have an executed qty**. Never assume "cancelled" means "no fill".

**Amend:** `POST /v5/order/amend` with `orderId` or `orderLinkId` and new `qty` and/or `price` (or trigger/TP/SL) [S12]

- Only unfilled or partially filled orders can be amended. Categories: linear, inverse, spot, option. The ack is also async.
- **V5 amend semantics (queue priority, same `orderId`, PostOnly re-check) are Not documented (UNVERIFIED).** Partial evidence:
  - Bybit's **FIX** amend page (spot only) says: moving the price closer to the best bid/offer improves queue position; **increasing qty loses queue position**; decreasing qty keeps it [S69].
  - The `execution.fast` page mentions "a maker order in the orderbook is converted to taker (by price amend)" [S39]. So **a price amend can cross the book and fill as taker**; whether a PostOnly order is protected on amend is unknown.
- Until verified on testnet, our order manager treats amend as "may lose priority, may take", and confirms via the WS order stream. The grid uses cancel + new.

**Cancel:** `POST /v5/order/cancel` with `orderId` or `orderLinkId` [S13]. `category` and `symbol` are **required** as well (the same holds for amend [S12]), so the order manager must store the symbol with every client ID. `orderId` wins if both IDs are sent and they disagree. Only unfilled or partially filled orders can be cancelled. Async ack.

**Margin pre-check:** `POST /v5/order/pre-check` takes a create-order body and returns the account's IMR/MMR before and after (linear, inverse, option; cross or portfolio margin only; not isolated) [S79]. It does **not** validate tick, lot or notional rules, so it does not replace our local validation.

**Cancel-all:** `POST /v5/order/cancel-all` [S14]

- **linear/inverse must pass `symbol`, `baseCoin` or `settleCoin`.** Option can cancel everything without one.
- **Spot without a filter cancels only normal orders** (`orderFilter` defaults to `Order`). TP/SL, conditional and OCO spot orders need their own `orderFilter` value.
- Linear/inverse without `orderFilter` cancel all kinds, including conditional and TP/SL orders.
- **Futures cancel at most 500 orders per call, picked at random** if you have more. Spot and option have no limit.
- The response has a `success` field ("1" success, "0" fail) [S14].
- Kill switch plan: call `linear` + `settleCoin=USDT`, `linear` + `settleCoin=USDC`, then `spot`. **Loop until `GET /v5/order/realtime` shows zero.**

**Batch:** `POST /v5/order/create-batch`, `amend-batch`, `cancel-batch` [S15][S16][S17]

- Per-endpoint pages: max **20 orders (linear), 20 (inverse), 10 (spot), 5 (option)** per request. The option size was cut to 5 on **2026-08-25** [S8].
- ⚠ The rate-limit page still says batch accepts "1-10 orders/request" [S3]. **We cap at 10** until the larger linear batch is tested.
- The response has two parallel lists (per-order result + order info), so **partial success is normal**.
- Batch amend does not support conditional orders [S16].

**WebSocket order entry** (`/v5/trade`) [S43]:

- Ops: `order.create`, `order.amend`, `order.cancel`, `order.create-batch`, `order.amend-batch`, `order.cancel-batch`. **No cancel-all.**
- Single ops accept "one item only for now" in `args`. Optional `reqId` (≤36 chars) must not repeat (`20006`).
- Same request bodies as REST. A `header` object carries `X-BAPI-TIMESTAMP`/`X-BAPI-RECV-WINDOW`. Responses carry the `X-Bapi-Limit*` values.
- **Not available on demo trading.**

**Dead-man switch / cancel-on-disconnect (DCP):** `POST /v5/order/disconnected-cancel-all` plus a private-WS subscription to `dcp.future`/`dcp.spot`/`dcp.option` [S18][S42]

- If every private connection subscribed to `dcp` stays dead longer than `timeWindow` (3–300 s, default 10 s), all orders of that product are cancelled (`cancelType=CancelByDCP`) [S55].
- **"DCP feature is only available for Ins clients. VIP clients cannot access this feature"** [S18]. **Assume DCP is unavailable to us.**
- A cancel-after timer (like Binance's `countdownCancelAll`) other than DCP is **Not documented**.
- Our engine's kill switch and reconnect-reconcile loop are therefore the only protection.

**Price band** [S30][S74][S75][S76][S77][S78][S71]:

- `GET /v5/market/price-limit` returns `buyLmt` (the **highest** allowed buy price) and `sellLmt` (the **lowest** allowed sell price) [S30]. The band only limits the **aggressive** side: the official formulas define only a "Maximum Buy Price" and a "Minimum Sell Price" [S74][S76]. Passive grid rungs (bids below mid, asks above mid) are not limited by it; for linear they are limited by `priceFilter.minPrice/maxPrice` [S9].
- **Formulas** [S74][S76]. X and Y are `riskParameters.priceLimitRatioX/Y` from instruments-info [S9]:
  - Futures (since 2026-05-26): Max buy = `min(Mark×(1+Y), max(Index, Mark×(1+X) + α×max(0, Premium_avg)))`; Min sell = `max(Mark×(1−Y), min(Index, Mark×(1−X) + α×min(0, Premium_avg)))`. `Premium_avg` is the 30-second average of (mid − mark); α defaults to 1 and "Bybit may dynamically adjust" it. (The `user-setting-config` page still shows the older formula without the premium term [S75][S77].)
  - Spot (since 2025-01-14): built from the Index price and a 2-minute average premium. In the first 5 minutes after a new listing, different rules apply (buy ≤ opening price × 100) [S78].
  - Observed 2026-10-09 (**UNVERIFIED**): `SOLUSDT` linear had X = 0.05, mark 109.343 and `buyLmt` 114.810 = mark × 1.05, so X/Y are **fractions** (5 %), not percent.
  - Because α and the premium move, **always fetch `price-limit` live** instead of recomputing the band.
- **Out-of-band behaviour is a per-account setting** [S74][S75]:
  - Set it with `POST /v5/account/set-limit-px-action` (`category`, `modifyEnable`: `true` = let the system modify the price, `false` = reject). Setting `linear` or `inverse` sets it for all futures.
  - Read it with `GET /v5/account/user-setting-config` → `lpaSpot`, `lpaPerp`.
  - **Documented defaults: spot rejects; futures auto-adjust the price** to the highest bid or lowest ask allowed. The help center gives the same rule with a worked example, adding "(if the Price Correction Feature has been turned on)" [S71].
  - ⚠ **The two flags have opposite polarity**: `lpaSpot = true` means "adjust", but `lpaPerp = true` means "reject" [S75]. The "Corresponds to" lines on the set page are also garbled [S74]. Confirm the mapping on testnet before trusting it (**UNVERIFIED**).
  - Neither endpoint is in the demo endpoint list [S6]. The permission needed for `set-limit-px-action` is **Not documented**.
- Rejection codes: derivatives `110003 Order price exceeds the allowable range`; `110120`/`110121` "Order price cannot be smaller/higher than xxxx, the price limitation"; spot `170193 Buy order price cannot be higher than %s` / `170194 Sell order price cannot be lower than %s` [S56]. Which code each case returns is **Not documented**.
- **Rule for our engine:** a silently changed price is a money bug. Check the band locally before every order, **and** at `connect()` require the futures setting to be "reject" (stay disarmed otherwise; changing it with `set-limit-px-action` is an account-setting change the owner must approve once).

## Account — balances, positions, open orders, fills, funding payments

| Need | REST | WS (private `wss://…/v5/private`) |
|---|---|---|
| Balances | `GET /v5/account/wallet-balance?accountType=UNIFIED` (50/s). Zero-balance coins are omitted by default [S44] | `wallet`. **No snapshot on subscribe**, so seed from REST. Unrealised-PnL changes alone do not trigger a push [S41] |
| Positions | `GET /v5/position/list?category=linear&settleCoin=USDT` (linear needs `symbol` or `settleCoin`; with only `settleCoin` it returns non-zero positions; page max 200) [S45] | `position` / `position.linear`. A message is pushed on every create/amend/cancel even with no change [S40] |
| Open orders | `GET /v5/order/realtime` (linear needs `symbol`/`baseCoin`/`settleCoin`; page max 50; `openOnly=1` returns the last 500 closed orders, **wiped on a Bybit service restart**; `openOnly` is ignored when you query by `orderId`/`orderLinkId`) [S19] | `order` / `order.linear` / `order.spot`. You can receive **two `Filled` messages** when a cancel races a fill [S37] |
| Order history | `GET /v5/order/history`. **Fully cancelled/rejected/deactivated orders are only queryable for 24 h**; other closed orders for 7 days; after 7 days only orders with fills [S20] | — |
| Fills | `GET /v5/execution/list` (window ≤ 7 days; page max 100; sort by `execId+orderId+leavesQty` when `execTime` ties) [S21] | `execution` (`execFee`, `feeRate`, `isMaker`, `execId`, `seq`) [S38]. `execution.fast` is lower latency but `execType=Trade` only, with fewer fields, and **`orderLinkId` is always `""` for maker fills** [S39] |
| Funding payments | `GET /v5/account/transaction-log?accountType=UNIFIED&category=linear&type=SETTLEMENT` (`funding` field: positive = received, the opposite sign of `execFee` in trade history; default window 24 h, max 7 days per query; up to 2 years back) [S47][S55]. For the **USDC perp**, one `SETTLEMENT` record holds both funding and the 8-hour session settlement: read `funding` for funding and `cashFlow` for the session P&L [S47][S55]. Also `execution/list` with `execType=Funding` [S21][S55] | — |
| Account mode | `GET /v5/account/info` → `unifiedMarginStatus` (1 classic, 3/4 UTA1.0, 5 UTA2.0, 6 UTA2.0 Pro) and `marginMode` [S48][S70] | — |

The all-in-one topic (`order`) and categorised topics (`order.linear`) **cannot be in the same subscribe request** [S37][S38][S40]. The FAQ's best practice: rely on WS, then fill gaps from REST after disconnects [S7]. The website only shows up to 50 open orders; the rest are still queryable by API [S7].

## Instrument rules — tick size, lot size, min size / min notional, max leverage, precision rules, where to fetch them

Source: `GET /v5/market/instruments-info` [S9]. Numbers are strings, so parse them with `Decimal`, never `float`.

| Rule | Linear perp field | Spot field |
|---|---|---|
| Price tick | `priceFilter.tickSize` (also `minPrice`, `maxPrice`) | `priceFilter.tickSize` (spot has **no** min/max price) |
| Qty step | `lotSizeFilter.qtyStep` | **No `qtyStep`.** Use `lotSizeFilter.basePrecision` ("the precision of base coin"); `quotePrecision` also exists |
| Min qty | `lotSizeFilter.minOrderQty` | `minOrderQty` is **deprecated and no longer checked** |
| Min notional | `lotSizeFilter.minNotionalValue` | `lotSizeFilter.minOrderAmt` (quote amount) |
| Max qty | `maxOrderQty` (Limit & PostOnly), `maxMktOrderQty` (Market) | `maxLimitOrderQty`, `maxMarketOrderQty`, `postOnlyMaxLimitOrderSize` (post-only/RPI max = 5× `maxLimitOrderQty`) |
| Leverage | `leverageFilter.minLeverage/maxLeverage/leverageStep` (the effective max depends on the risk tier, see [S29]). Set it with `POST /v5/position/set-leverage` (10/s); in one-way mode `buyLeverage` must equal `sellLeverage` [S60][S3] | n/a (spot margin is out of scope) |
| Funding | `fundingInterval` (minutes), `upperFundingRate`, `lowerFundingRate` | n/a |
| Price band params | `riskParameters.priceLimitRatioX/Y` | same |
| Status | `PreLaunch` (pre-market); `PendingOpen` (futures, **cannot place orders**, added 2026-09-01); `Trading`; `Delivering`; `Closed` [S55][S8] | `Trading` |

- **Spot max sizes change twice a month** (3rd and 17th, 08:00 UTC+8), so **never hard-code them**. Refresh metadata at least daily and on reconnect [S9][S10]. A `u=1` on `orderbook.full` can also signal a tick/lot change [S33].
- `postOnlyMaxOrderQty` (linear) is deprecated; use `maxOrderQty` [S9].
- **Effective minimum (derivatives)** per the help center: `Min order qty = max(minOrderQty, minNotionalValue / order price)`, rounded **up** to the min-size precision. **Closing orders are not restricted by the minimum notional value**, but still need the minimum order size [S71]. So a reduce-only close below `minNotionalValue` is accepted by the venue. Our validator stays stricter (Safety rule 8), which means a position remainder worth less than the min notional cannot be closed by the grid; surface it in the UI rather than leaving dust silently.
- **Observed 2026-10-09** (**UNVERIFIED**, will change; every row re-checked in the second pass and unchanged):

  | Symbol | Tick | Qty step / precision | Min qty | Min notional | Max leverage | Funding interval |
  |---|---|---|---|---|---|---|
  | `SOLUSDT` linear | 0.010 | 0.1 | 0.1 | 5 | 100 | 480 min |
  | `SOLPERP` linear (USDC) | 0.010 | 0.1 | 0.1 | 5 | 66.67 | 480 min |
  | `SOLUSDT` spot | 0.01 | basePrecision 0.0001 | (deprecated) | `minOrderAmt` 5 | — | — |
  | `LITUSDT` spot | 0.001 | basePrecision 0.01 | (deprecated) | `minOrderAmt` 5 | — | — |
  | `LITUSDT` linear | 0.0010 | 0.1 | 0.1 | 5 | 75 | **240 min** |

  Funding intervals are per symbol.
- **Validation order before every order (Safety rule 8):**
  1. Round price to `tickSize` (bids down, asks up).
  2. Floor qty to `qtyStep`/`basePrecision`.
  3. Check qty ≥ `minOrderQty` (linear).
  4. Check `price*qty` ≥ `minNotionalValue`/`minOrderAmt`.
  5. Check qty ≤ the max for the order type.
  6. Check price inside `minPrice`/`maxPrice` (linear) and the `price-limit` band (buys ≤ `buyLmt`, sells ≥ `sellLmt`) [S9][S30]. The band moves with mark/index, so use a fresh value. This local check is the first line of defence; the account setting "reject out-of-band prices" (see Trading → Price band) is the second [S74][S75].
  7. Check the instrument `status == Trading`.

  The relevant rejections:
  - `170134` price decimal too long; `170137` qty decimal too long; `170136` qty below min; `170140` value below limit; `170193`/`170194` buy above / sell below the price limit (spot)
  - `110094` notional below limit; `110017` qty truncated to zero; `110003` price outside the allowed range; `110120`/`110121` price below/above the price limitation (derivatives) [S56]

## Fees — maker/taker, how to fetch

- `GET /v5/account/fee-rate?category=linear|spot&symbol=` (auth, **5/s**) returns `makerFeeRate`, `takerFeeRate` and `rpiMakerFeeRate` for **this account** [S46][S3]. For contracts, linear and inverse return the same list.
- **Not in the demo endpoint list** [S6]. On demo, treat fees as unknown until a fill reports them (**UNVERIFIED** whether the call fails there).
- Every fill reports the actual `execFee` and `feeRate`. On the execution stream `isMaker` says maker or taker [S38][S21].
- Grouped fee structures (`GET /v5/market/fee-group-info`) apply only to Pro / market-maker clients, not retail [S67].
- Bybit's published default fee numbers are **Not documented in the API docs**. Fetch them per account at `connect()` and cache them; never hard-code them.

## Funding — interval, where to read current/predicted rate

- **Interval is per symbol:** `fundingInterval` in minutes on instruments-info [S9], and `fundingIntervalHour` on tickers (whole hours only) [S25][S35]. Observed: SOLUSDT 8 h, LITUSDT 4 h (**UNVERIFIED**, can change).
- **Current rate:**
  - REST `GET /v5/market/tickers` and WS `tickers.{symbol}` return `fundingRate`, `nextFundingTime` and `fundingCap` [S25][S35].
  - The docs label `fundingRate` simply "Funding rate". **Whether it is the predicted rate for `nextFundingTime` is not stated (UNVERIFIED).** The history endpoint explicitly returns settled rates [S26].
  - Observed 2026-10-09 ~19:00 UTC (**UNVERIFIED** as a contract): the `SOLUSDT` ticker showed `fundingRate` 0.00006777 with `nextFundingTime` 2026-10-10 00:00 UTC, while the last settled rate in `funding/history` (16:00 UTC) was −0.00001062. So the ticker value is **not** the last settled rate; it behaves like a live estimate for the next settlement. Confirm by comparing the ticker just before a settlement with the history row just after it before using it for funding-arb decisions.
  - A separate "predicted funding" endpoint is **Not documented**.
- **Caps:** `upperFundingRate` / `lowerFundingRate` on instruments-info [S9]; `fundingCap` on tickers [S25].
- **History:** `GET /v5/market/funding/history` (≤200 per page) [S26].
- **Payments:** transaction-log `type=SETTLEMENT` (field `funding`) [S47].

## Latency & infrastructure — documented server region / matching-engine location (matters for latency arb)

- **Official:** "Where are Bybit's servers located? **AWS Singapore, Availability Zone ID apse1-az2 & az3**" [S7]. These are **AZ IDs**, not AZ names. AZ names (`ap-southeast-1a` etc.) map to different IDs in each AWS account, so pick the subnet by **AZ ID** when placing a VPS.
- Alternative mainnet REST host: `api.bytick.com` [S1]. Its routing and latency difference are **Not documented**.
- `cts` (book) and `T` (trade) are matching-engine timestamps, so a co-located VPS can measure true feed latency [S32][S34].
- `execution.fast` reduces private fill latency [S39].
- SBE binary market data and order entry exist, but "All SBE-based feeds … are available only via the Market Maker WebSocket (MMWS) / Market Maker Gateway (GW) infrastructure" [S72]. **Not available to us.**
- Other venues' regions are recorded in their own venue docs. If they are not in AWS ap-southeast-1, a single VPS cannot be close to all of them.

## SDK / ccxt support — package names, versions, maintenance status, which features ccxt covers

**pybit (official Python SDK)** [S62][S63][S73]

- PyPI `pybit` **5.17.0**, released 2026-07-14. Requires Python ≥3.10, so it runs on 3.11 and 3.12. Dependencies: `requests`, `websocket-client`, `pycryptodome`. Repo last pushed 2026-09-30, not archived; the README says it is "now maintained by Bybit employees".
- It is **synchronous**: HTTP uses `requests`, and WS uses `websocket-client` with `threading`. There is **no asyncio API**, which is a poor fit for our asyncio engine.
- It supports `testnet=True` and `demo=True` [S7], and it maintains the order book for you [S7]. Its handler (`_process_delta_orderbook`) has **no gap check**, and it **appends new price levels to the end of the list without re-sorting** (there is no sort anywhere in `_websocket_stream.py`) [S73]. So `book["b"][0]` is not guaranteed to be the best bid after a delta. Do not use it for top-of-book.
- With `testnet=True, demo=True` it targets `api-demo-testnet`, which Bybit says not to use ("Do not use Demo Trading on Testnet") [S73][S7].

**ccxt** (`ccxt` on PyPI **4.5.85**, released 2026-10-01; requires Python ≥3.10) [S64]

From `python/ccxt/bybit.py` and `pro/bybit.py` on master, read 2026-10-09 [S65][S66]:

- **REST (async via `ccxt.async_support`):**
  - Markets, order book, trades, OHLCV, tickers
  - `fetchFundingRate` is **emulated**; `fetchFundingRates`, `fetchFundingRateHistory` and `fetchFundingHistory` are supported
  - Create/edit (amend)/cancel order, `createOrders`/`editOrders`/`cancelOrders` (batch), `cancelAllOrders`, `cancelAllOrdersAfter` (it calls the DCP endpoint, so it is **institution-only** per [S18])
  - Balance, positions, open orders, my trades, trading fees, leverage tiers, `setLeverage`
  - `createPostOnlyOrder` and `createReduceOnlyOrder`
- **Timeframes:** `1m 3m 5m 15m 30m 1h 2h 4h 6h 12h 1d 1w 1M`. There is **no 3d**.
- **Environments:** `set_sandbox_mode(True)` switches to the testnet URLs, and `enable_demo_trading(True)` switches to `api-demo` (REST) and `stream-demo` (private WS), with mainnet public WS.
  - ⚠ ccxt.pro's demo config points WS order entry at `wss://stream-demo.bybit.com/v5/trade`, but Bybit says WS trade is **not supported on demo** [S6][S43]. **Do not use `createOrderWs` on demo.**
  - `enable_demo_trading(True)` raises `NotSupported` when sandbox mode is on, which matches Bybit's "do not use Demo Trading on Testnet" [S65][S7].
- **ccxt.pro WS:**
  - `watchOrderBook` (limits 1/50/200/1000; options 25/100), `watchTrades`, `watchOHLCV`, `watchTicker(s)`, `watchBidsAsks`
  - `watchOrders`, `watchMyTrades`, `watchPositions`, `watchBalance`
  - `createOrderWs`, `editOrderWs`, `cancelOrderWs`. There is no `cancelOrdersWs` or `cancelAllOrdersWs`.
- ccxt 4.5.85 pins several dependencies exactly (for example `certifi`, `typing_extensions`, `orjson`, `aiohttp-fast-zlib`, `winloop`/`uvloop`) [S64]. Check for conflicts with our other packages before adding it. The ccxt repo was last pushed 2026-10-08 (GitHub API), so it is actively maintained.
- Whether ccxt exposes the `X-Bapi-Limit-*` headers reliably under concurrent async calls is **UNVERIFIED**. ccxt keeps only `last_response_headers`.

## Adapter plan for this terminal

Our environment config: `mainnet` | `testnet` | `demo`. This picks the REST host, the public WS host (demo uses mainnet public) and the private WS host.

| VenueAdapter method | Bybit implementation |
|---|---|
| `connect()` | See the numbered steps below the table. |
| `close()` | Unsubscribe and close all WS connections. Cancel nothing implicitly; cancelling is the kill switch's job. |
| `health` / "last heard" | Per connection: time of the last message and the pong RTT (ping every 20 s) [S31]. Plus `system.status` WS and `GET /v5/system/status` [S57][S58]. Also the latest `X-Bapi-Limit-Status` per endpoint. |
| `subscribe_book(symbol, depth)` | `orderbook.{d}.{sym}` with `d` = the smallest of {1, 50, 200, 1000} that is ≥ the requested depth. Use **50** for the "% of book" stat. Apply the snapshot/delta/`u=1` rules. Resubscribe on any sequence doubt [S32]. |
| `subscribe_trades(symbol)` | `publicTrade.{sym}` [S34] |
| `get_candles(symbol, tf)` | `GET /v5/market/kline` (always pass `category`; ≤1000 per page, newest-first, so reverse it). Aggregate 3d from `D` [S22]. Live updates via `kline.{i}.{sym}` [S36]. |
| `get_funding(symbol)` | Current: tickers REST/WS `fundingRate`, `nextFundingTime`, `fundingIntervalHour`, `fundingCap`. History: `/v5/market/funding/history` [S25][S26][S35] |
| `place_order(side, price, size, post_only, reduce_only, client_id)` | Run the validation list (incl. price band) first. Then `POST /v5/order/create`: `orderType=Limit`, `timeInForce=PostOnly` if `post_only` else `GTC`, `reduceOnly` (linear only; **reject reduce_only for spot locally**), `orderLinkId=client_id` (≤36 chars, `[A-Za-z0-9_-]`), `positionIdx=0`. The local state stays **`pending`** until the WS `order` message says `New` (→ resting) or `Cancelled`/`Rejected` (read `rejectReason`, e.g. `EC_PostOnlyWillTakeLiquidity`; check `cumExecQty` because a cancelled derivatives order can have fills) [S11][S37][S55]. |
| `cancel(client_id)` | `POST /v5/order/cancel` by `orderLinkId`, plus the stored `category` and `symbol` (both required) [S13] |
| `cancel_all(symbol?)` | `POST /v5/order/cancel-all` per (category, symbol or settleCoin). Repeat until `/v5/order/realtime` is empty, because of the 500-per-call random cap on futures. For spot, pass `orderFilter` if we ever use non-normal orders [S14][S19]. |
| `amend(client_id, price?, size?)` | `POST /v5/order/amend` by `orderLinkId` [S12]. Queue-priority and PostOnly semantics are **UNVERIFIED**; until tested, the grid uses cancel + new. |
| balances | `/v5/account/wallet-balance?accountType=UNIFIED` + WS `wallet` [S44][S41] |
| positions | `/v5/position/list?category=linear&settleCoin=…` + WS `position` [S45][S40] |
| open orders | `/v5/order/realtime` (paginate with `cursor`) + WS `order` [S19][S37]. After a crash, look up unknown client IDs with `orderLinkId=` (works for recent closed orders too) [S19] |
| fills | `/v5/execution/list` + WS `execution` (dedupe by `execId`). If we use `execution.fast`, map maker fills by `orderId`, because `orderLinkId` is empty there [S21][S38][S39] |
| sub-account selection | **One key pair per sub-UID**, chosen by our `account` config. No request parameter [S50] |
| metadata | instruments-info (tick, step, min qty, min notional, max qty, leverage, funding interval, status, band params) + risk-limit + fee-rate (not on demo) + price-limit + the account's price-band behaviour (`user-setting-config`). Rate budget: static default table + live headers (+ `/v5/apilimit/query` if it works for our tier) [S9][S29][S46][S30][S75][S3][S80] |

**`connect()` steps:**

1. `GET /v5/market/time`: compute the clock offset; **refuse to trade if the local clock is ≥ 500 ms ahead** (the hard limit is +1000 ms) [S1][S28].
2. `GET /v5/user/query-api` safety gate (works on mainnet, testnet and demo) [S49][S6]. **Stay disarmed** if any of these fail:
   - `readOnly == 1` (the key cannot trade; market data still works)
   - `permissions.Wallet` is **not empty** (any transfer or withdraw right)
   - any permission group **outside the allowlist** (`ContractTrade`, `Spot`, `Derivatives`, optionally `Options`) is non-empty, e.g. `Exchange` or `Earn`. Unknown new groups count as "outside" [S49]
   - `ips` is empty or contains `*`
   - `isMaster` is true (warn; prefer sub-keys)
   - `expiredAt` is a real date (not 1970) and `deadlineDay` is low (e.g. < 14). Do **not** treat a negative `deadlineDay` on an IP-bound key as expired [S49].
   - the permissions needed for the configured products are missing (`ContractTrade` for linear, `Spot` for spot; possibly `Options` for USDC perps, **UNVERIFIED**).
3. `GET /v5/account/info`: expect `unifiedMarginStatus` 5 or 6 and record `marginMode` [S48][S70].
   - `GET /v5/account/user-setting-config`: **stay disarmed for futures unless out-of-band prices are rejected** (per the docs that is `lpaPerp == true`; polarity **UNVERIFIED**, confirm on testnet first). Also require spot to reject (`lpaSpot == false`). If the setting is wrong, tell the owner; flipping it with `POST /v5/account/set-limit-px-action` (`modifyEnable=false`) changes an account setting and needs the owner's one-time approval [S74][S75]. On demo the endpoint may not exist (not in the demo list [S6]); then rely on the local band check and show a warning.
4. Load instruments (linear with `cursor`, spot unpaginated) [S9].
5. Open public WS (linear, spot) and private WS; authenticate; subscribe `order`, `execution`, `position`, `wallet` [S31].
6. Reconcile: open orders, positions and wallet over REST [S7].

**Unsupported or limited:**

- DCP / cancel-on-disconnect (institution-only).
- Per-request sub-account selection.
- Native 3d candles.
- Documented book gap detection.
- WS order entry on demo.
- Spot batch on demo; fee-rate and the price-band setting endpoints on demo (not listed).
- Spot `reduceOnly`.
- SBE feeds (market-maker gateway only).

**Paper/testnet** (Safety rule 4): Bybit offers both.

- **Demo trading** has mainnet prices and liquidity, a separate UID, and orders kept 7 days. It is the best real-venue "paper" check.
- **Testnet** has thin liquidity. Use it for API smoke tests.
- Our own paper simulator (Phase 4) still applies.

**Recommendation:** **raw (native) async client for both WS and REST trading paths, with ccxt (async) as a secondary helper.** Why:

1. **pybit is sync/threaded** and does not fit our asyncio engine.
2. We need exact control of `orderLinkId`, `PostOnly`, the per-response rate-limit headers (the budget UI), `u`/`seq`/`cts` book handling and latency timestamps, and testnet/demo host selection. ccxt.pro's demo WS-trade URL is wrong per the docs.
3. Signing is simple HMAC [S1], and we need only about 15 endpoints.

ccxt's async REST is fine for metadata and candle back-fill, and as a cross-check in tests. This matches the project default ("ccxt + native WebSocket") and moves order placement to native as well. Record this in `DECISIONS.md` when Phase 6 starts.

## Gotchas

1. **REST `retCode 0` ≠ order resting.** Create, amend and cancel are async. Confirm on the WS `order` stream [S11][S12][S13]. A PostOnly order that would cross is acked and then cancelled, with reason `EC_PostOnlyWillTakeLiquidity` [S11][S55]. The final `orderStatus` value (`Cancelled` vs `Rejected`) is **UNVERIFIED**.
2. **`Cancelled` can include fills** in derivatives, and spot has a separate `PartiallyFilledCanceled` status [S55]. Always read the executed qty.
3. **Cancel/fill race:** you can get two `Filled` messages. The second carries `cancelType=CancelByUser, rejectReason=EC_OrigClOrdIDDoesNotExist` [S37].
4. **No dead-man switch for us.** DCP is institutional-only [S18]. `ccxt.cancelAllOrdersAfter` calls DCP and will not protect us.
5. **Futures cancel-all caps at 500 random orders**, and linear/inverse need `symbol`/`baseCoin`/`settleCoin`. **Spot cancel-all without `orderFilter` only cancels normal orders** [S14]. Loop and verify.
6. **US and Mainland-China IPs get 403** [S1]. Hosting on a US VPS breaks the venue.
7. **IP ban** = 403, then wait ≥10 min [S3]. A runaway retry loop can lock us out for 10 minutes. Back off on 403 and 10006 and never hammer.
8. **Clock ahead by >1 s → every signed request fails** (`10002`) [S1][S56].
9. **Key expiry:** keys without an IP whitelist expire after 90 days [S50][S7]. After a password change, keys become invalid after 7 days; the docs disagree on whether IP-bound keys are affected, so assume they are [S50][S51]. Surface `deadlineDay`/`expiredAt` in the UI [S49].
10. **Sub-keys can hold transfer rights** (`AccountTransfer`, `SubMemberTransferList`), and such a key can modify its own IP binding and permissions via `update-sub-api`. "No Withdraw" is not enough; require an empty `Wallet` list and use a permission **allowlist** [S49][S50][S51].
11. **Keys are environment-specific** (mainnet, testnet, demo) → `10003` [S56][S7]. Note that `10003` also means "Too many sessions under the same UID" on WS order entry; interpret it by context [S56].
12. **Same symbol string in spot and linear** (`SOLUSDT`), and a USDC perp named `SOLPERP` (observed). Always key by (category, symbol). Instrument queries by `baseCoin` return USDT, USDC and inverse contracts together [S9].
13. **Spot instruments have no `qtyStep`/`minPrice`.** Use `basePrecision` and `minOrderAmt`; spot `minOrderQty` is no longer checked [S9]. Max sizes change twice a month [S9].
14. **Linear instruments list is paginated** (>500 symbols); spot is not. `baseCoin` is ignored for spot (it returned all spot symbols when we tried) [S9].
15. **`category` silently defaults to `linear`** on kline and price-limit if you forget it [S22][S30]. A spot chart would then show perp candles.
16. **Order-book level 1 is snapshot-only**, `u=1` means a service restart, and RPI orders are invisible to the API [S32]. Book gap detection via `u` is **not documented**.
17. **Linear ticker WS sends deltas with missing fields = unchanged.** Merge them; never overwrite with nulls [S35].
18. **`wallet` WS has no initial snapshot** [S41]. Recent closed orders in `/v5/order/realtime?openOnly=1` are wiped on Bybit restarts [S19]. Cancelled no-fill orders appear in history for only 24 h [S20]. Reconciliation must run promptly after reconnect.
19. **`execution.fast` has no client ID for maker fills** (`orderLinkId` is `""`) [S39]. Grid fills are mostly maker, so map by `orderId`.
20. **Batch size docs disagree:** 20 (linear) on the batch pages vs "1-10" on the rate-limit page [S15][S3]. Partial batch success happens when the budget runs out mid-batch [S3].
21. **Kline REST returns newest-first.** Timeframes have no 3d [S22].
22. **Market orders are IOC limits inside a slippage band** and can fail on thin books, especially on testnet [S11][S7].
23. **500 active orders per symbol** (perps) and 500 total (spot) [S11]. Big grids with many rungs on one symbol must respect this. The website shows only 50 open orders [S7].
24. **Daily order-count surveillance** across master + subs has an unpublished threshold [S11].
25. **Funding interval varies per symbol** (4 h vs 8 h observed). Never assume 8 h when comparing funding across venues [S9][S25].
26. **USDC perp `SETTLEMENT` rows mix funding and session P&L** [S47]. Read the `funding` field, not `change`.
27. **Price band:** whether an out-of-band buy/sell is rejected or **silently re-priced** to the band edge is a **per-account setting**. The documented default is re-price for futures and reject for spot, and the two read-back flags (`lpaSpot`, `lpaPerp`) have opposite polarity [S74][S75][S71]. Check the band locally, and require "reject" at `connect()`.
28. **Demo trading:** no WS order entry, batch only for linear and option, no fee-rate endpoint in the list, public data comes from mainnet hosts, separate UID and keys [S6].
29. Bybit says short maintenance (<10 s) and WS disconnects are **not announced** on the status feed [S57]. Reconnect logic must be routine, not exceptional.
30. **Never send a body with a GET request.** "GET request with an empty json body" is a documented cause of HTTP 403, the same status as an IP ban [S56].
31. **Cancel and amend need `category` + `symbol`**, not just the client ID [S12][S13]. Persist the symbol with every order.
32. **Testnet metadata differs from mainnet** (observed: `SOLUSDT` funding interval 4 h on testnet vs 8 h on mainnet; very wide testnet price bands). Never reuse metadata across environments.
33. **Closing orders are exempt from min notional on the venue**, but our validator is not. Expect dust remainders below `minNotionalValue` and show them [S71].

## Open questions

1. ~~**`SOL-PERP` normalisation.**~~ Decided in `docs/DECISIONS.md` D-027 (USDT default confirmed by the owner 2026-10-10): `SOL-PERP` is the USDT perp (`SOLUSDT`), and the USDC perp `SOLPERP` is not representable yet (`SOL-USDC-PERP` is reserved for later). Still open: whether USDC perps are needed. Cross-venue arb must then compare a USDT-settled Bybit perp against USDC-settled DEX perps.
2. **`LIT/USDC`** is not listed on Bybit (only `LITUSDT` spot/perp, observed). Should Bybit grids on LIT use `LIT/USDT`, or is LIT simply unavailable on Bybit for this terminal?
3. **Amend semantics** on V5 (queue priority, orderId kept, PostOnly re-check on amend): the FIX spot page says a qty increase loses priority, and a price amend can turn an order into a taker [S69][S39]. Test on testnet in Phase 6. Until then, cancel + new.
4. **Is ticker `fundingRate` the predicted next rate?** A 2026-10-09 observation shows it is **not** the last settled rate (see Funding). Still to confirm: that the ticker value just before a settlement equals the settled history row, so it can be used as the predicted rate.
5. **Book delta `u` contiguity:** does `u` increase by exactly 1 per delta? If so, we get hard gap detection. Measure it on testnet/mainnet.
6. **Minimum key permission set for UTA trading:** `ContractTrade[Order,Position]` vs `Derivatives[DerivativesTrade]` for USDT perps, and whether `Options[OptionsTrade]` is needed for USDC perps. Confirm with a testnet sub-key.
7. **orderLinkId uniqueness scope:** forever, or only among open orders? Irrelevant if we always use fresh UUID-based IDs, but it affects how we recover after a crash.
8. **Batch size:** is 20 per linear batch actually accepted, and how is it counted against the 10/s budget?
9. **Price band setting:** partly resolved. Behaviour is a per-account setting (`set-limit-px-action` / `user-setting-config`; default futures = re-price, spot = reject) [S74][S75]. Still open: confirm the `lpaPerp`/`lpaSpot` polarity on testnet, which key permission `set-limit-px-action` needs, which error code a rejected order returns (`110003` vs `110120`/`110121`), and whether the owner approves switching futures to "reject" on every sub-account.
10. **Password change and IP-bound keys:** does a password change also invalidate IP-bound keys after 7 days? The docs disagree.
11. **Do we want institutional/VIP status later** (DCP, higher limits)? This is a business question for the owner.
12. **VPS placement:** for latency arb with Bybit as the leader venue, should the VPS be AWS ap-southeast-1 in AZ ID apse1-az2/az3 [S7]? That depends on where the follower venues are (see their docs).

## Sources — URL — what it supports — accessed 2026-10-09

All accessed 2026-10-09.

1. [S1] https://bybit-exchange.github.io/docs/v5/guide — REST hosts (mainnet, testnet, bytick, regional), HMAC/RSA signing, headers, recv_window and timestamp rule, US/China 403, official SDK list (community Node.js SDK flagged)
2. [S2] https://bybit-exchange.github.io/docs/v5/intro — V5 unified API, categories, product coverage
3. [S3] https://bybit-exchange.github.io/docs/v5/rate-limit — IP limit 600/5 s and 10-min ban, per-UID per-endpoint tables (trade, position, account, user), headers, 10006, batch accounting, WS connection limits incl. 1,000 market-data connections per IP
4. [S4] https://bybit-exchange.github.io/docs/v5/rate-limit/rules-for-vips — VIP rate tiers
5. [S5] https://bybit-exchange.github.io/docs/v5/rate-limit/rules-for-pros/introduction — PRO/MM tiers, institution cap, default sub-account limits
6. [S6] https://bybit-exchange.github.io/docs/v5/demo — demo trading hosts, rules, available endpoints (no fee-rate), demo funds endpoint, no WS trade, demo key info via query-api
7. [S7] https://bybit-exchange.github.io/docs/faq — **server location AWS Singapore apse1-az2/az3**, key/domain mismatch (10003), testnet funds from master asset page, 90-day key expiry for no-IP keys, market-order/testnet liquidity, data-resilience advice, memberId balance queries, website shows 50 orders
8. [S8] https://bybit-exchange.github.io/docs/changelog/v5 — recent changes (newest 2026-09-30; NL domain removed 2026-09-22; PendingOpen 2026-09-01; option batch size 5 on 2026-08-25; full orderbook spot 2026-07-16, futures 2026-08-11; L500 removal 2025-09-11)
9. [S9] https://bybit-exchange.github.io/docs/v5/market/instrument — instruments-info fields, pagination, baseCoin mixing, spot field differences, bi-monthly max-size changes, riskParameters
10. [S10] https://bybit-exchange.github.io/docs/v5/account/instrument — account-level instruments info (available pairs, RPI flags, custodial subs unsupported)
11. [S11] https://bybit-exchange.github.io/docs/v5/order/create-order — order types, TIF incl. PostOnly, orderLinkId rules, reduceOnly scope, async ack, open-order caps, daily-order surveillance
12. [S12] https://bybit-exchange.github.io/docs/v5/order/amend-order — amend params and async ack
13. [S13] https://bybit-exchange.github.io/docs/v5/order/cancel-order — cancel by orderId/orderLinkId
14. [S14] https://bybit-exchange.github.io/docs/v5/order/cancel-all — cancel-all scope, spot default orderFilter, 500-order random cap, success field
15. [S15] https://bybit-exchange.github.io/docs/v5/order/batch-place — batch sizes 20/20/10/5, surveillance notice
16. [S16] https://bybit-exchange.github.io/docs/v5/order/batch-amend — batch amend sizes, no conditional orders
17. [S17] https://bybit-exchange.github.io/docs/v5/order/batch-cancel — batch cancel sizes
18. [S18] https://bybit-exchange.github.io/docs/v5/order/dcp — DCP, **institutional clients only**, time window 3–300 s
19. [S19] https://bybit-exchange.github.io/docs/v5/order/open-order — open orders query rules, openOnly history wiped on restart, openOnly ignored for orderId/orderLinkId lookups
20. [S20] https://bybit-exchange.github.io/docs/v5/order/order-list — order-history retention (24 h for cancelled/rejected/deactivated)
21. [S21] https://bybit-exchange.github.io/docs/v5/order/execution — fills query, 7-day window, execType filter
22. [S22] https://bybit-exchange.github.io/docs/v5/market/kline — kline endpoint, intervals, limits, ordering, default category linear
23. [S23] https://bybit-exchange.github.io/docs/v5/market/orderbook — REST order book depth, u/seq/cts, RPI excluded
24. [S24] https://bybit-exchange.github.io/docs/v5/market/full-ob — full-depth REST snapshot
25. [S25] https://bybit-exchange.github.io/docs/v5/market/tickers — tickers incl. funding fields
26. [S26] https://bybit-exchange.github.io/docs/v5/market/history-fund-rate — funding history (settled rates)
27. [S27] https://bybit-exchange.github.io/docs/v5/market/recent-trade — recent trades
28. [S28] https://bybit-exchange.github.io/docs/v5/market/time — server time
29. [S29] https://bybit-exchange.github.io/docs/v5/market/risk-limit — risk tiers / max leverage by size
30. [S30] https://bybit-exchange.github.io/docs/v5/market/order-price-limit — buyLmt (highest bid) / sellLmt (lowest ask), default category linear
31. [S31] https://bybit-exchange.github.io/docs/v5/ws/connect — WS hosts, auth, ping/pong, subscribe/ack formats, args limits, max_active_time, 10-min idle cut
32. [S32] https://bybit-exchange.github.io/docs/v5/websocket/public/orderbook — book depths and push rates, snapshot/delta rules, u=1, seq, cts
33. [S33] https://bybit-exchange.github.io/docs/v5/websocket/public/full-ob — delta-only full book, u incremental, reset scenarios
34. [S34] https://bybit-exchange.github.io/docs/v5/websocket/public/trade — publicTrade topic, fields
35. [S35] https://bybit-exchange.github.io/docs/v5/websocket/public/ticker — tickers topic, snapshot+delta merge, funding fields
36. [S36] https://bybit-exchange.github.io/docs/v5/websocket/public/kline — kline topic, confirm flag
37. [S37] https://bybit-exchange.github.io/docs/v5/websocket/private/order — order stream, double-Filled race
38. [S38] https://bybit-exchange.github.io/docs/v5/websocket/private/execution — execution stream fields
39. [S39] https://bybit-exchange.github.io/docs/v5/websocket/private/fast-execution — fast execution stream, empty orderLinkId on maker fills, amend can convert maker to taker
40. [S40] https://bybit-exchange.github.io/docs/v5/websocket/private/position — position stream behaviour
41. [S41] https://bybit-exchange.github.io/docs/v5/websocket/private/wallet — wallet stream, no snapshot
42. [S42] https://bybit-exchange.github.io/docs/v5/websocket/private/dcp — dcp topic trigger rules
43. [S43] https://bybit-exchange.github.io/docs/v5/websocket/trade/guideline — WS order entry ops, one arg per single op, shared rate limit for batch, not on demo, error codes
44. [S44] https://bybit-exchange.github.io/docs/v5/account/wallet-balance — wallet balance
45. [S45] https://bybit-exchange.github.io/docs/v5/position — position list
46. [S46] https://bybit-exchange.github.io/docs/v5/account/fee-rate — maker/taker fee rates
47. [S47] https://bybit-exchange.github.io/docs/v5/account/transaction-log — funding payments (SETTLEMENT, `funding` and `cashFlow` fields, 24 h default window, 2 years history)
48. [S48] https://bybit-exchange.github.io/docs/v5/acct-mode — account modes, classic unavailable, unifiedMarginStatus values
49. [S49] https://bybit-exchange.github.io/docs/v5/user/apikey-info — key self-inspection: permissions, Withdraw is master-only, Options covers USDC perp, ips, deadlineDay/expiredAt semantics, isMaster
50. [S50] https://bybit-exchange.github.io/docs/v5/user/create-subuid-apikey — sub-key permissions (no Withdraw; Wallet transfer rights possible), IP bind, 90-day rule, 7-day password rule for no-IP keys
51. [S51] https://bybit-exchange.github.io/docs/v5/user/modify-sub-apikey — sub-key permission and IP fields; 7-day password rule without the IP condition
52. [S52] https://bybit-exchange.github.io/docs/v5/user/modify-master-apikey — master-key permission groups
53. [S53] https://bybit-exchange.github.io/docs/v5/user/create-subuid — create sub-UID (master key only)
54. [S54] https://bybit-exchange.github.io/docs/v5/user/subuid-list — list sub-UIDs, account mode
55. [S55] https://bybit-exchange.github.io/docs/v5/enum — timeInForce, orderStatus (incl. PartiallyFilledCanceled, Cancelled with fills), rejectReason (EC_PostOnlyWillTakeLiquidity), cancelType (CancelByDCP), execType, instrument status, transaction-log types
56. [S56] https://bybit-exchange.github.io/docs/v5/error — HTTP/WS/UTA error codes (403 incl. "GET request with an empty json body", 429, 10002, 10003 (two meanings), 10006, 10010, 10018, 20003, 20006, 110003, 110017, 110072, 110094, 110120/110121, 170005, 170134/136/137/140/141, 170193/170194, 170222)
57. [S57] https://bybit-exchange.github.io/docs/v5/system-status — REST system status; short maintenance not announced
58. [S58] https://bybit-exchange.github.io/docs/v5/websocket/system/system-status — WS system status topic
59. [S59] https://bybit-exchange.github.io/docs/v5/position/position-mode — one-way default, hedge mode
60. [S60] https://bybit-exchange.github.io/docs/v5/position/leverage — set-leverage rules (buy = sell leverage in one-way mode)
61. [S61] https://www.bybit.com/en/help-center/article/How-to-Request-Test-Coins-on-Testnet — official help center: testnet registration via PC browser, 10,000 USDT + 1 BTC to the Spot account, once every 24 h
62. [S62] https://github.com/bybit-exchange/pybit — official Python SDK README (requests + websocket-client, Python ≥3.10, maintained by Bybit employees)
63. [S63] https://pypi.org/project/pybit/ — pybit 5.17.0, released 2026-07-14 (also read via https://pypi.org/pypi/pybit/json)
64. [S64] https://pypi.org/project/ccxt/ — ccxt 4.5.85, released 2026-10-01, Python ≥3.10, pinned dependencies (also read via https://pypi.org/pypi/ccxt/json)
65. [S65] https://github.com/ccxt/ccxt/blob/master/python/ccxt/bybit.py — ccxt REST capability flags, timeframes, testnet/demo URLs, symbol construction, cancelAllOrdersAfter → DCP
66. [S66] https://github.com/ccxt/ccxt/blob/master/python/ccxt/pro/bybit.py — ccxt.pro WS capability flags, order-book limits, demo WS URLs
67. [S67] https://bybit-exchange.github.io/docs/v5/market/fee-group-info — grouped fees apply to Pro/MM only
68. [S68] https://bybit-exchange.github.io/docs/v5/announcement — announcements endpoint
69. [S69] https://bybit-exchange.github.io/docs/fix-api/amend-order — FIX amend (spot only): queue-priority rules for price and qty changes
70. [S70] https://bybit-exchange.github.io/docs/v5/account/account-info — `unifiedMarginStatus`, account-wide `marginMode`
71. [S71] https://www.bybit.com/en/help-center/article/Futures-Trading-Rules — official help center: derivatives price limit formula, out-of-band orders auto-adjusted to the band edge "(if the Price Correction Feature has been turned on)", effective min qty = max(min size, min notional / price), closing orders exempt from min notional
72. [S72] https://bybit-exchange.github.io/docs/v5/sbe/sbe-basic-info — SBE feeds are Market Maker WebSocket / Gateway only
73. [S73] https://github.com/bybit-exchange/pybit/blob/master/pybit/_websocket_stream.py and `_http_manager.py` — pybit uses `threading` + `websocket-client` and `requests`; `_process_delta_orderbook` has no sequence check and appends new levels unsorted; demo/testnet host names (incl. `api-demo-testnet`)
74. [S74] https://bybit-exchange.github.io/docs/v5/account/set-price-limit — `POST /v5/account/set-limit-px-action` (`modifyEnable`), spot and futures band formulas, default: spot rejects, futures auto-adjusts
75. [S75] https://bybit-exchange.github.io/docs/v5/account/get-user-setting-config — `GET /v5/account/user-setting-config`: `lpaSpot` (true = adjust) and `lpaPerp` (true = reject), `smpType`
76. [S76] https://announcements.bybit.com/en/article/update-contract-price-limit-enhancement-bltf9ebdcebe3089641/ — official announcement (2026-05-25): futures price-limit formula with premium term, effective 2026-05-26; only Maximum Buy / Minimum Sell prices are bounded
77. [S77] https://announcements.bybit.com/en/article/adjustments-to-bybit-s-derivative-trading-limit-order-mechanism-blt469228de1902fff6/ — official announcement (2024-12-27): derivatives band moved to index/mark benchmarks on 2025-01-02; X/Y in instruments-info
78. [S78] https://announcements.bybit.com/en/article/title-adjustments-to-bybit-s-spot-trading-limit-order-mechanism-blt786c0c5abf865983/ — official announcement (2024-12-20): spot band formula from 2025-01-14, first-5-minutes listing rule
79. [S79] https://bybit-exchange.github.io/docs/v5/order/pre-check-order — margin pre-check (IMR/MMR before and after), not a rules validator
80. [S80] https://bybit-exchange.github.io/docs/v5/rate-limit/rules-for-pros/apilimit-query — `GET /v5/apilimit/query`, a sub-account can query its own limit
81. [Observed] `https://api.bybit.com/v5/market/instruments-info?category=linear&baseCoin=SOL`, `…?category=spot&symbol=SOLUSDT`, `…?category=spot&symbol=SOLUSDC`, `…?category=spot&symbol=LITUSDC` (empty), `…?category=spot&symbol=LITUSDT`, `…?category=linear&symbol=LITUSDT`, `…?category=linear&symbol=LITPERP` (symbol invalid), `https://api.bybit.com/v5/market/tickers?category=linear&symbol=SOLUSDT` and `…&symbol=LITUSDT`, `https://api.bybit.com/v5/market/funding/history?category=linear&symbol=SOLUSDT&limit=3`, `https://api.bybit.com/v5/market/price-limit?category=linear&symbol=SOLUSDT`, `https://api.bybit.com/v5/market/orderbook?category=linear&symbol=SOLUSDT&limit=1`, `https://api-testnet.bybit.com/v5/market/instruments-info?category=linear&symbol=SOLUSDT`, plus `GET /v5/market/time` on `api-demo.bybit.com`, `api.bytick.com` and `api-testnet.bybit.com` (all HTTP 200) — live public data: symbol names, sample tick/step/min values, max leverage, funding intervals, band ratios, ticker vs settled funding, testnet vs mainnet differences, LIT pairs. Anonymous GETs, no keys. **UNVERIFIED** as a stable contract.

## Verification log

Independent fact-check on 2026-10-09. Method: downloaded each cited official page with `curl`, converted the raw HTML to text with a small table-aware script (so table columns and merged cells could be read exactly), and compared every safety-relevant claim. SDK facts came from the PyPI JSON API, the GitHub API and the SDK source files. Live venue facts came from anonymous public GETs. No API keys were used and no orders were placed.

| Area | Checked against | Result / change |
|---|---|---|
| Verdict "full" | [S2][S11][S3][S6] | Confirmed. Softened "all accounts are UTA": classic is unavailable, but old accounts may still be UTA 1.0 (status 3/4) [S48]. |
| REST/WS hosts, regional hosts, geo-block | [S1][S31][S43] | Confirmed. Checked `api-demo` and `api.bytick.com` respond. |
| Demo environment | [S6] | Confirmed hosts, funds, 7-day retention, batch linear/option only, no WS trade. **Added:** fee-rate and account instruments-info are not in the demo endpoint list; demo private topics exclude `execution.fast`/`dcp`; query-api works on demo. |
| Testnet funds | [S61][S7] | Confirmed 10,000 USDT + 1 BTC, every 24 h, PC browser, Spot account, from the master asset page. |
| Signing, headers, clock rule, WS auth | [S1][S31][S43] | Confirmed. Added that WS auth for RSA keys is not documented. |
| Key permissions | [S49][S50][S51][S52] | Confirmed Withdraw is master-only. **Added:** sub-keys can hold `AccountTransfer`/`SubMemberTransferList`, so the gate now requires an empty `Wallet` list; `Options` permission covers USDC perps. |
| Key expiry | [S49][S50][S51][S7] | **Corrected:** the old text said any key dies 7 days after a password change; [S50] limits that to no-IP keys while [S51] does not. Now recorded as a doc conflict. FAQ [S7] does not mention the 7-day rule, so it is no longer cited for it. **Added:** `deadlineDay` is only meaningful for no-IP or password-changed keys (example shows −2 on an IP-bound key); connect gate updated. |
| "Agent keys do not exist" | [S1] | Reworded to "Not documented" (only HMAC and RSA keys are described). |
| Sub-accounts | [S53][S54][S50][S5][S7] | Confirmed. **Added** account-wide `marginMode` from `/v5/account/info` [S70]. |
| Rate limits (IP, UID, headers, table, batch accounting) | [S3] (raw table with merged cells read cell by cell) | Confirmed every number, including the inverse/linear merged column. **Added** `/v5/account/info` 50/s and `/v5/user/query-api` 10/s rows. Clarified that the 1,000 market-data connections limit is on [S3], not [S31]. |
| VIP / PRO tiers | [S4][S5] | Confirmed. |
| WS order entry sharing the HTTP budget | [S43] | **Corrected scope:** the page states sharing for **batch** orders only; single-order sharing is implied by headers, now marked UNVERIFIED. Added one-arg limit, `20006`, `10019`. |
| WS ping, idle timeout, args limits, ack formats | [S31] | Confirmed. Clarified that the 10-min idle cut sits in the private/order-entry section. Added exact ack shapes. |
| Order book WS rules, `u`, `seq`, `cts`, RPI | [S32][S23][S33] | Confirmed. **Added:** `orderbook.full` is new (spot 2026-07-16, futures 2026-08-11); its `u` is "always incremental within a session"; pybit's reference handler has no gap check [S73]. |
| Trades, ticker, kline WS | [S34][S35][S36] | Confirmed. |
| REST market data (kline, orderbook, trades, tickers, funding history, risk limit, time) | [S22]–[S29] | Confirmed. **Added:** kline and price-limit default `category=linear`; funding history returns settled rates. |
| Price band | [S30][S56][S71] | **Corrected:** the old text said far-from-mid grid rungs can hit the band. The band only caps aggressive buys (≤ `buyLmt`) and sells (≥ `sellLmt`). **Added** the doc conflict (reject `110003` vs help-center auto-adjust) and `riskParameters`. |
| Instruments fields, pagination, status values | [S9][S10][S55][S8] | Confirmed. **Added:** `baseCoin` queries mix USDT/USDC/inverse contracts (this explains why `SOLUSD` appeared under `linear`); spot ignores `baseCoin` (now documented, was UNVERIFIED); `PendingOpen` date. Corrected [S10]: it lists available pairs plus RPI flags, not a per-account "may trade" flag. |
| PostOnly, reduceOnly, orderLinkId, async ack, caps, surveillance | [S11][S55][S56] | Confirmed. **Added** order states: `Cancelled` with fills (derivatives) and spot `PartiallyFilledCanceled`. |
| Amend | [S12][S69][S39] | Confirmed V5 text. **Added** partial evidence from the FIX spot page and the `execution.fast` note that a price amend can make an order a taker. Still UNVERIFIED for V5. |
| Cancel / cancel-all | [S13][S14] | **Corrected:** spot cancel-all without a filter cancels only normal orders (old text said spot cancels everything). Added the `success` field. |
| Batch sizes and dates | [S15][S16][S17][S8] | Confirmed 20/20/10/5. **Corrected date:** option batch cut to 5 on **2026-08-25** (old text said 2025-08-25). L500 removal on 2025-09-11 confirmed. |
| DCP | [S18][S42] | Confirmed institutional-only, 3–300 s window. |
| Account endpoints (wallet, positions, open orders, history, fills, transaction log) | [S19]–[S21][S40][S41][S44][S45][S47] | Confirmed. **Added:** `execution.fast` has empty `orderLinkId` on maker fills; USDC perp `SETTLEMENT` mixes funding and session P&L; transaction-log default window is 24 h; `openOnly` is ignored for `orderLinkId` lookups (useful after a crash). |
| Error codes | [S56] | Confirmed every cited code. |
| Fees | [S46][S67][S6] | Confirmed. **Added** that fee-rate is not on the demo list. |
| Server location | [S7] | Confirmed "AWS Singapore, Availability Zone ID apse1-az2 & az3". |
| SBE | [S72] | **Resolved UNVERIFIED:** SBE is Market Maker WebSocket / Gateway only. |
| pybit | [S62][S63][S73], PyPI JSON, GitHub API | Confirmed 5.17.0 (2026-07-14), Python ≥3.10, repo pushed 2026-09-30, not archived, sync `requests`/`websocket-client` + `threading`, no asyncio. |
| ccxt / ccxt.pro | [S64][S65][S66], PyPI JSON | Confirmed 4.5.85 (2026-10-01), Python ≥3.10, capability flags, timeframes (no 3d), testnet/demo URLs, demo WS-trade URL conflict, `cancelAllOrdersAfter` → DCP, order-book limits. **Added** the pinned-dependency note and that `cancelOrdersWs` is also unsupported. |
| Observed symbols and rules | Live public GETs | Re-ran every observed query; all values matched. **Filled** the `LITUSDT` linear row (tick 0.0010, step 0.1, min 0.1, min notional 5, max leverage 75) and added a `SOLPERP` row. Confirmed `LITUSDC` spot is absent and `LITPERP` is invalid. |
| Changelog freshness | [S8] | Confirmed newest entry 2026-09-30 and NL domain removal on 2026-09-22. |

### Second pass — 2026-10-09 ~19:00 UTC (2026-10-10 local)

Method: an independent re-check that did not reuse the first pass's files. Re-downloaded all 65 cited official doc pages with `curl` (byte sizes were identical to the first pass, so the docs had not changed), converted them with a separately written table-aware HTML-to-text script, and re-read each safety-relevant claim. Also read three official announcements (body text taken from the page's embedded JSON), two help-center pages, fresh PyPI JSON, the GitHub API and fresh SDK source. Live facts came from anonymous public GETs only. No API keys were used and no orders were placed.

| Area | Checked against | Result / change |
|---|---|---|
| Hosts, regional hosts, geo-block, signing, clock rule, WS auth | [S1][S31][S43] | Confirmed. **Refined** the regional list: AE/EU appear only for REST; JP and HK use `manepa.jp` / `spark-fintech.com`; BR/AR use global hosts. |
| Demo environment | [S6][S7] | Confirmed. **Added** that `user-setting-config` and `set-limit-px-action` are not in the demo endpoint list. |
| Testnet funds | [S61] | Confirmed (10,000 USDT + 1 BTC, Spot account, once per 24 h, PC browser only). |
| Key permissions | [S49][S50][S51][S52] | Confirmed the first pass. **Added:** `Exchange`/`Earn` groups are grantable to sub-keys and are not trade permissions; the official example has a group (`FiatGlobalPay`) that the field table omits; a sub-key with transfer rights can modify itself via `update-sub-api`; `type` and `isFixApi` fields. Changed the connect gate from "Wallet empty" to a permission **allowlist**. |
| Rate limits, VIP/PRO, batch accounting, WS limits | [S3][S4][S5][S31] | Re-confirmed every number. **Added** `user-setting-config` 50/s, `set-limit-px-action` 10/s and `/v5/apilimit/query` [S80] (works for non-PRO: UNVERIFIED). **Added** the other documented 403 causes (GET with empty JSON body; US IP). |
| `10003 Too many sessions` | [S56] | **Corrected scope:** the code sits in the "WS OE General code" table (order entry), not under private streams in general. Noted that `10003` also means "API key is invalid" on REST. |
| **Price band** | [S30][S74][S75][S76][S77][S78][S71][S56] | **Major correction.** The first pass recorded "reject vs auto-adjust" as an unresolved doc conflict. The docs actually make it a **per-account setting** (`POST /v5/account/set-limit-px-action`, read with `GET /v5/account/user-setting-config`), and the **default for futures is to silently re-price** to the band edge (spot default: reject). Documented the inverted `lpaSpot`/`lpaPerp` polarity, the formulas (futures formula effective 2026-05-26), extra rejection codes (`110120`/`110121`, `170193`/`170194`), and added a `connect()` gate. The help center's "if the Price Correction Feature has been turned on" wording matches. Confirmed with the official announcements that only a max buy and a min sell price exist (aggressive side only), and with live data that X/Y are fractions (`buyLmt` = mark × 1.05 for `SOLUSDT`). |
| Instruments, kline, orderbook, full book, trades, tickers, funding history, risk limit, time | [S9][S10][S22]–[S29][S32]–[S36] | Confirmed. **Added** the help-center rule that closing orders are exempt from min notional and the effective-min-qty formula [S71]. |
| Create / amend / cancel / cancel-all / batch / DCP | [S11]–[S18][S42][S55] | Confirmed. **Added** that cancel and amend require `category` + `symbol`, and the `/v5/order/pre-check` margin endpoint [S79]. Noted (not added to the body, options are out of scope) that the WS order-entry page still says 20 orders per option batch while the changelog cut it to 5 on 2026-08-25 [S43][S8]. |
| Private streams, account endpoints, transaction log, account modes | [S19]–[S21][S37]–[S41][S44]–[S48][S70] | Confirmed; no changes. |
| Error codes | [S56] | Confirmed every cited code; added `110120`/`110121`/`170193`/`170194`. |
| Funding (current rate) | [S25][S26] + live GETs | **Added observation:** ticker `fundingRate` (0.00006777) ≠ last settled rate (−0.00001062), so the ticker is not the last settled value. Narrowed open question 4. |
| Server location, SBE, fee groups, FIX amend, system status | [S7][S72][S67][S69][S57][S58] | Confirmed; no changes. |
| pybit | [S62][S63][S73], PyPI JSON, GitHub API | Re-confirmed 5.17.0 (2026-07-14), Python ≥3.10, repo pushed 2026-09-30, not archived, no asyncio. **Added:** the book handler appends new levels unsorted, and `testnet=True, demo=True` targets `api-demo-testnet`. |
| ccxt / ccxt.pro | [S64][S65][S66], PyPI JSON, GitHub API | Re-confirmed 4.5.85 (2026-10-01), flags, timeframes, URLs, demo WS-trade conflict, DCP mapping, book limits. **Added** that `enable_demo_trading` refuses to run in sandbox mode, and more pinned dependencies. |
| Observed symbols and rules | Live public GETs | Re-ran every query; all table values unchanged. **Added** testnet-vs-mainnet differences (`SOLUSDT` funding interval 240 vs 480 min; band ratios 0.98/0.99 vs 0.05/0.1). |
| Changelog freshness | [S8] | Newest entry still 2026-09-30. |
