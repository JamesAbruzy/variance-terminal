# RISEx — API research

> Researched 2026-10-09 for Phase 1. Every trading-safety claim cites a source; anything not confirmed in official docs is marked **UNVERIFIED**.

Reference links such as [S4] point to the numbered list in **Sources** at the bottom. There are two official doc sites, and they sometimes disagree. **developer.rise.trade** is the API reference (OpenAPI pages). **docs.risechain.com** has the product docs, contract docs and older API guides. Where they conflict, this file says so and picks the safer value.

"Observed" means we saw it ourselves on 2026-10-09 and re-checked it on 2026-10-10, using only anonymous public `GET` calls and read-only WebSocket subscriptions (no keys, no signatures, no orders) [S75][S78]. Observed behaviour is not a documented contract, so it is also marked **UNVERIFIED**. This file was fact-checked twice: on 2026-10-09, and independently on 2026-10-10 against freshly downloaded copies of all 123 developer-reference pages and the full docs.risechain.com text. See **Verification log** at the bottom.

---

## Verdict — usable public trading API? **full (beta, with important caveats)**

RISEx has a **public, documented REST + WebSocket trading API** and a **public testnet**. You can place post-only and reduce-only limit orders with client order IDs, cancel one order, and cancel all orders in a market. You can read open orders, order history, fills, positions, balances and funding payments [S3][S4][S5][S6][S7]. Market data is complete: a full-depth order book over WS with a CRC32 checksum (we checked the algorithm live: 195 of 195 mainnet updates matched over two days [S78]), trades, oracle mark/index prices, candles and funding history [S11][S12][S13][S14][S36][S37][S38]. Orders are signed locally with **EIP-712** by a registered **signer (session) key**, so the wallet that holds the funds never has to be on our server. The API server builds the transaction and **pays the gas** [S2]. Matching and settlement run **on-chain** on RISE Chain, an OP-Stack L2 [S64][S67].

The caveats are serious enough to stop it being "first venue to go live":

1. The API reference calls itself a work in progress and warns of big changes in the coming weeks [S1].
2. There is **no official SDK** and **no ccxt support** (see SDK section).
3. Mainnet is **gated**: you need an access code [S64][S65].
4. New accounts get **artificial latency bumps** (Click Trader: 300 ms taker / 200 ms maker). The API Trader tier (100 ms taker, temporarily 200 ms; 10 ms maker) is granted after a review of your trading, via a Discord ticket [S58][S66].
5. Signer keys get **all permissions by default, including fund movement** [S48][S49]. **IP whitelisting is not documented**. So our "trade-only, withdrawals disabled, IP-whitelisted" key rule cannot be fully met today.
6. There is **no amend, no batch orders, no dead-man switch and no API sub-accounts** (see Trading and Sub-accounts). GTT orders with a 5-minute TTL unit are the closest thing to an auto-expiry [S50].
7. **Our orders and positions are public.** The REST account endpoints need no auth [S7][S23]. On WS, the channel pages say `orders`/`positions`/`funding` require auth [S35][S39][S40], but the connection page says auth only "pins the stream to your own account" on those three [S32]. Observed (both days): unauthenticated subscriptions are accepted and stream **every account's** orders and positions [S78].
8. The documented testnet WebSocket URL `wss://ws.testnet.rise.trade/ws` **failed** with HTTP 525 on 2026-10-09 and again on 2026-10-10. The alternative `wss://api.testnet.rise.trade/ws/` from the WS auth page worked both days [S34][S78].

**Decision:** RISEx is buildable as a real adapter in **Phase 6**, testnet first, as the spec plans. For Phase 1–5 it needs only a **stub** (metadata + read-only market data at most). Do not use it as a latency-arb follower, because of the latency bumps and ~1 s blocks.

## Official sources — docs, API reference, SDKs, status page, changelog URLs

| What | URL | Notes |
|---|---|---|
| API reference (REST + WS) | https://developer.rise.trade/reference/general-information | Marked work in progress [S1]. Page index for tools: https://developer.rise.trade/llms.txt [S3]. Every page is also available as raw Markdown by appending `.md` |
| Integration guide (signing, nonces, base URLs) | https://developer.rise.trade/reference/integration | Includes a full Python example on testnet; says it was checked against mainnet contracts on 2026-08-07 [S2] |
| WebSocket reference | https://developer.rise.trade/reference/ws-overview | Plus connection, messages, auth and per-channel pages [S31]–[S42] |
| Product docs | https://docs.risechain.com/docs/risex | Trading rules, fees, funding, markets, contracts [S44] |
| API guides (older) | https://docs.risechain.com/docs/risex/api | Rate limits, signer registration, "important notes" [S45][S46][S47][S48] |
| Contract addresses | https://docs.risechain.com/docs/risex/contracts/deployments | Mainnet list. **Testnet list is stale.** Use `GET /v1/system/config` instead [S43][S51][S75] |
| Full docs dump (machine-readable) | https://docs.risechain.com/llms-full.txt | Used to read the docs.risechain.com pages as text [S70] |
| Status / maintenance (human) | https://t.me/risexmainnet (Telegram) | The docs name this group as the canonical place for maintenance and incidents [S59]. **No status page is documented.** |
| Status / maintenance (machine) | `GET /v1/system/config` | Has `is_maintenance_mode`, `maintenance_phase` (`none`/`scheduled`/`active`), `maintenance_time`, `maintenance_end_time`, `maintenance_message` and per-market `market_warning` [S15][S75]. Poll it. |
| Support | RISE Discord `#support-ticket` | Also how you request the API Trader tier and fee trials [S53][S58][S66] |
| Official SDK | **None.** | The product docs link a community TS SDK and say it is unofficial and not endorsed [S45]. The developer reference points to the same package without that warning (see SDK section) [S2] |
| API changelog | **Not documented** | Deprecations appear only as notes inside endpoint pages (for example, `available`/`visible` removed from `/v1/markets`) [S3][S10] |

## Products & symbols — perp/spot, native symbol format, mapping to our normalised format

- **Products:** USDC-margined **perpetuals only** today. Categories are crypto, stocks, commodity and index_etf [S10][S52]. RWA (stock/commodity) perps trade **24/7**, including when the real market is closed [S61]. **Spot is on the roadmap (V1.1)** [S63]. A `SpotManager` contract is deployed [S51], but **no spot API is documented** [S3].
- **Market identity:** every API call and every WS filter uses a numeric **`market_id`** (uint16). No channel accepts a symbol [S4][S10][S33].
- **Native name format (observed, UNVERIFIED):** `config.name` is `BASE/USDC` on both mainnet and testnet, e.g. `SOL/USDC`, `LIT/USDC`, `XAU/USDC` [S75]. The product docs' market table uses the same `BASE/USDC` form [S52]. The OpenAPI examples say `BTC-PERP` and `base_asset_symbol: "BTC"` [S10][S35]. Live, `base_asset_symbol` is also `"SOL/USDC"`, not `"SOL"` [S75]. **Do not rely on any name format.** Retired markets keep their row with a suffix like `DOGE/USDC [deprecated-1779958099]` (observed [S75]).
- **IDs differ between networks (observed):** SOL is id 4 on both, but LIT is **12 on mainnet and 27 on testnet**. Testnet has **four `AAVE/USDC` rows** (ids 10, 32, 33, 34; only 34 is unlocked), two `DOGE/USDC` rows (5 deprecated, 30 live) and a locked `LIT/USD` (id 23) [S75]. Never hard-code ids.
- **Mapping to our format:**
  - Perp: take `config.name`, drop any ` [deprecated-…]` suffix, take the part before `/`, then build `f"{base}-PERP"` (`SOL/USDC` → `SOL-PERP`, `XAU/USDC` → `XAU-PERP`). Only map markets with **both** `active=true` **and** `config.unlocked=true`. Checking one flag is not enough, because the deprecated DOGE rows fail in opposite ways: testnet id 5 is `active=true, unlocked=false`, and mainnet id 13 is `active=false, unlocked=true` (observed [S75]). If two tradable rows still share a base, **refuse to map it** and log an error instead of guessing.
  - Spot `LIT/USDC`: **N/A** (no spot). Watch out: RISEx's *perp* is literally named `LIT/USDC`, which is our *spot* format. The mapper must always tag RISEx instruments `kind="perp"`.
  - Cross-venue arb needs an alias table for RWA tickers (`CL`, `BZ`, `XAU`, `SPCX`, `DRAM`…), because other venues use different codes. Note that RWA markets are **priced in USDT** today even though they are named `/USDC` [S52][S61].

## Environments — mainnet/testnet REST + WS URLs, how to get testnet funds

| Env | REST | WebSocket | Chain | Source |
|---|---|---|---|---|
| Mainnet | `https://api.rise.trade` | `wss://ws.rise.trade/ws` (observed working). `wss://api.rise.trade/ws/` also answered the WS handshake (undocumented, observed). | RISE Mainnet, chain id **4153**, RPC `https://rpc.risechain.com/` | [S2][S32][S68]; chain id confirmed live [S75] |
| Testnet | `https://api.testnet.rise.trade` | **Use `wss://api.testnet.rise.trade/ws/`** (trailing slash required, otherwise HTTP 404) [S34][S79]. The URL on the overview, connection, channel-list and integration pages, `wss://ws.testnet.rise.trade/ws` [S2][S31][S32][S35], returned **HTTP 525** (Cloudflare origin SSL failure) on 4 attempts on 2026-10-09 and 2 more on 2026-10-10 (observed [S78]). | RISE Testnet, chain id **11155931**, RPC `https://testnet.riselabs.xyz` | [S2][S15][S83]; confirmed live [S75] |

- **Make the WS URL a config value**, and on testnet try `wss://api.testnet.rise.trade/ws/` first.
- **Contract addresses:** fetch them at runtime from `GET /v1/system/config` (router, auth, orders manager, operator hub, USDC…) and the EIP-712 domain from `GET /v1/auth/eip712-domain` [S2][S15]. The docs say not to hard-code them, because they "change on redeploys" [S2]. **Every RISEx address in the docs' testnet table differs from live testnet** (PerpsManager, Auth, USDC, Oracle, Deposit, Fee Manager; only Multicall3 matches) (observed [S51][S75]). On mainnet, the live router, auth, perps manager, orders manager, collateral manager, fee manager, oracle and OperatorHub all match the docs [S51][S75]. The live `stork` field is documented as the *third-party* Stork contract (same address on both networks), so it is a different contract from the docs' `RISExStork`, not a mismatch [S15][S51][S75]. The live mainnet `deposit` address is the zero address (observed [S75]).
- **Testnet funds:** `POST /v1/account/deposit` is a faucet, and the API pays the gas. Normal wallets get **exactly 1000 USDC, first deposit only**; "bot/RLP" wallets have no limit [S22]. Testnet ETH comes from https://faucet.testnet.riselabs.xyz [S83]. We need **no ETH for trading**: the API server builds and submits every order, cancel and leverage transaction and pays the gas [S2][S29].
- **Mainnet funding:** deposit **USDC on Arbitrum, min $20**. Withdrawals go back through LayerZero with a **$1 fee** plus bridge gas [S66]. A new account is **not usable until its first collateral deposit lands**; until then orders fail with `FailedPrecondition … not registered` [S2][S4].
- **Mainnet access:** gated; you need an access code from an existing user or a direct invite from the team [S64][S65].
- **Paper mode (Safety rule 4):** the public testnet works for real-API tests. Note that testnet market params (ids, ticks, leverage, post-only modes) differ from mainnet [S75], so testnet tests do not prove mainnet tick/lot handling.

## Authentication — key type, signing scheme, API/agent keys, trade-only? IP whitelist?

- **Two keys** [S2]:
  - **Account**: the EVM wallet that owns the funds. It signs only setup actions (register/revoke signer, enable permissions, allowances, JWT login).
  - **Signer (session key)**: a separate secp256k1 key that signs every order and cancel. The web app can create one as an "API Wallet" under **API** in the header [S45].
  - **Only the signer key should ever live on our server.**
- **Signing scheme:** EIP-712 typed data. Domain: `name="RISEx"`, `version="1"`, `chainId` = 4153 or 11155931, `verifyingContract` = the **Authorization contract** (`addresses.auth`), not the router [S2][S75].
  - Each state-changing call builds an **action hash** (keccak256 over `abi.encode` of a fixed selector hash plus the fields, each padded to 32 bytes).
  - The signer signs `VerifyWitness(account, target, hash, nonceAnchor, nonceBitmap, deadline)` with `target` = the **RISExUniversalRouter** address (`addresses.router`) [S2][S4][S5].
  - Over REST the `permit.signature` is **base64** (64-byte EIP-2098 compact or 65-byte), not hex. The setup signatures (`account_signature`, `signer_signature`, login) are **0x hex** [S2][S4].
- **Signer registration:** `POST /v1/auth/register-signer`. The account signs `RegisterSigner`, and the signer signs `VerifySigner` [S2][S17]. The older guide says only the account signature is needed [S48] (conflict; follow [S2], which says it was checked against mainnet contracts). It is idempotent [S17]. Check status with `GET /v1/auth/session-key-status` [S2]. Revoking is signed by the account only [S2].
- **Expiry:** each signer has an `expiration` (uint32 Unix seconds). The guides say "typically 7 days" [S46][S48]; the contract and integration examples use 30 days [S2][S49]. The maximum is **Not documented**. When a signer expires, every order fails until a human re-signs with the account wallet. So the engine must **watch expiry, alert ahead of time, and disarm** when it lapses.
  - `GET /v1/auth/session-key-status` returns only `status` (0 NotExist / 1 Active / 2 Revoked) and a description. **It does not return the expiry** [S84].
  - The expiry and the permission set *are* readable on-chain. The Authorization contract (`addresses.auth`) has `sessionKeys(account, signer)` → `(expiration, permissionBitmap, status)` and `hasPermission(account, signer, permission)` [S49]. The engine can read these with a plain `eth_call` to the chain RPC from `/v1/system/config`; no key is needed. How `Permission.All` is encoded in `permissionBitmap` is **Not documented**.
- **Nonces (replay protection):** each permit uses an `(anchor uint48, bit index)` pair, and each pair is single-use [S2].
  - Valid bit indexes are **0–207**; 208+ reverts with `InvalidNonceIndex` [S2][S4][S18]. Older pages say 256 [S46][S49]; use 0–207.
  - `GET /v1/nonce-state/{account}` returns `nonce_anchor`, `current_bitmap_index` and the full `bitmap`. When the index is 208, the anchor is full: move to `anchor+1`, index 0 [S18]. The contract accepts the current anchor or anchor+1. The integration guide recommends **signing with `nonce_anchor + 1` from bit 0** so you cannot collide with a permit already in flight [S2].
  - So **one process must own the nonce allocator per account.** Two engines on one account will collide.
- **Permit deadline:** uint32 Unix **seconds**; the server rejects expired permits [S2]. The older guides suggest about 7 days [S46]; the official example uses 1 hour [S2]. **We should use a short deadline (e.g. 60 s)** so a delayed signed order cannot land much later (our choice, not a venue rule).
- **Trade-only keys? Partially, UNVERIFIED.** The Authorization contract has a permission enum `None, All, Perps, Spot, MoveFund`; `MoveFund` covers deposit/withdraw [S49]. **Signers get `Permission.All` by default** [S48][S49]. `enablePermission` needs an account signature; `disablePermission` needs a **signer** signature [S49]. So a stolen signer key cannot grant itself more, but anyone holding it can remove permissions. The docs do **not** explain how `All` interacts with removing `MoveFund`, and the REST API has no permission endpoint [S3]. Until we test this on testnet, **treat a RISEx signer key as able to move funds.** Once tested, the engine should check `hasPermission(account, signer, MoveFund)` on-chain at connect and refuse to arm if it is `true` [S49]. The REST API has no withdraw endpoint [S3]; withdrawals are documented only through the web app [S66]. But the error catalogue has `E0601_WithdrawalSuspended` [S75], and a signed permit could in principle be sent to the router on-chain without our API, so "no REST endpoint" is **not** a safety guarantee.
- **IP whitelist: Not documented.**
- **Alternative auth (avoid):** `POST /v1/auth/login` returns a JWT [S19]. JWT orders draw on an **OperatorHub allowance**: a notional-USD budget (WAD, uint96) the account grants to the operator with `PermitSingle`, so the backend can place orders without per-order signatures. Each executed order uses up `size × price` of the budget [S2][S19][S20]. You cannot overwrite an active allowance; the emergency revoke is `lockdownAllowance(operator)` called by the account on the Authorization contract [S20]. It is a standing delegation, so we should **not** use it. `GET /v1/auth/allowance-status?account=` is public and returns `active` / `expired` / `not_approved` plus `allowance_expiry` [S85]. Check it at connect and **alert** if it is `active`, because then RISEx's OperatorHub can place orders for the account (within the budget) without our signer. Exceptions:
  - `GET /v1/user/fees` needs a JWT [S16]. Login can be signed by a registered session key on behalf of the account (documented for smart-contract wallets [S19]); whether this works for a normal EOA account is **UNVERIFIED**.
  - **Venue-side TP/SL orders need this delegation** ("Required for TPSL orders") [S20][S56]. So our stop-losses should run in our engine, not as RISEx TP/SL.
- **Public reads need no auth.** Positions, open orders, order history, fills, funding payments and transfer history take any `account` address and have no security scheme [S7][S23][S24][S27][S28][S80]. Anyone can read our account (it is on-chain anyway). On the plus side, reconciliation needs no secrets.

## Sub-accounts — support, how to select one per request

- **No API sub-accounts today.** No request has a sub-account field; everything is keyed by the `account` address [S4][S7].
- **RIP-1 "Modular Sub-accounts"** is a **Draft** standard. It describes per-user sub-account contracts with an owner (full control, can withdraw) / manager (can trade, cannot withdraw) model, deployed by a `SubAccountFactory` [S62]. It is scheduled for **V1.1** [S63]. The repo it links (`github.com/risechain/risex-subaccounts`) returns 404 to an anonymous request, and the `risechain` GitHub org lists no such repo [S74]. Whether it is private or does not exist yet is **UNVERIFIED**. If RIP-1 ships, its owner/manager split is exactly the "trade-only" model we want. Revisit then.
- **Our plan (UNVERIFIED that the venue allows it):** one EVM wallet per "sub-account". Each wallet has its own signer key, own deposit and own nonce allocator, and `account` = that wallet. Each wallet may need its own access code and must make its own first deposit (min $20 on mainnet) [S65][S66]. Cross vs isolated margin is per market position, not a sub-account [S60].

## Rate limits — exact budget model, weights, WS limits, what happens on breach

The two official sites **disagree**. Use the stricter numbers.

| Limit | Value | Source |
|---|---|---|
| REST per IP | **500 requests / 10 s** | developer reference [S1] |
| REST at the edge (Cloudflare), all endpoints | **200 requests / 10 s** → HTTP `429` before reaching RISEx | API guide [S47] |
| **→ Budget we use** | **200 / 10 s per IP**, shared across all RISEx accounts on the VPS | stricter of the two |
| WebSocket requests per IP | **10 requests / s** | [S1] |
| Order quota (per address, lifetime) | Starts at **10,000 TX**. Every **$5 of lifetime volume adds 1 TX**, forever. **Place order = 1 TX, place TP/SL = 1 TX, cancel = free.** | [S47] |
| Order quota exhausted | Soft throttle: **1 order request per 10 s** until volume earns more headroom. The error message starts with `tx quota exceeded` | [S47] |
| Quota headers | Every successful order response returns `X-Address-Quota-Earned` and `X-Address-Quota-Remaining` | [S47] |
| API Trader tier | "Lower latency, higher rate limits", granted after review. **The higher limits are Not documented.** | [S66] |

- **Weights: Not documented.** The live error catalogue does have `E0502_RequestWeightExceeded` (observed [S75]).
- **Error codes on breach (observed live from the documented `GET /v1/error-codes` [S21][S75], UNVERIFIED triggers):** `E0501_RateLimitExceeded`, `E0502_RequestWeightExceeded`, `E0503_OrderRateLimitExceeded`, `E0505_RequestTooFrequent` (all HTTP 429, retry allowed) and **`E0504_APIQuotaExceeded` ("Daily API quota exceeded", retry not allowed)**. No daily quota is documented anywhere else.
- **Max open orders per account:** the error catalogue has `E0210_OrderLimitExceeded` ("You have reached the maximum number of open orders") [S75]. **The limit is Not documented.** This matters for grids with many rungs.
- **WS connection / subscription limits: Not documented** [S32][S35].
- **Rate-limit headers on normal REST responses:** none seen (observed: only `Server: cloudflare`, `CF-RAY`) [S75].
- **Grid impact:** every cancel+replace costs 1 TX, because there is no amend. Dynamic re-centring and "park far exits" burn quota. Show `X-Address-Quota-Remaining` in the UI next to the rate budget.

## Market data (REST)

All timestamps are **nanoseconds** unless a field says otherwise [S1]. Live responses are wrapped as `{"data": …, "request_id": …}`, which the OpenAPI schemas do not show (observed [S75]; the integration guide's examples show it [S2]).

| Need | Endpoint | Notes |
|---|---|---|
| Instruments / metadata | `GET /v1/markets` (`market_ids`, `force_refresh`) | Server-cached **5 min** unless `force_refresh=true` [S10]. See Instrument rules. |
| Order book | `GET /v1/orderbook?market_id=&limit=` | `limit` default **50**, max **250** per side. Levels have `price`, `quantity`, `order_count`, plus `total_bids`/`total_asks` [S11]. The schema says "decimal string, 18 decimals", but live prices are human decimals, e.g. `"111.149"` (observed [S75]). |
| Trades | `GET /v1/markets/id/{market_id}/trade-history` | `start_time`/`end_time` ns, `page` (1-based), `limit` default 100, ≤ **1000**. Fields: `id`, `maker_side`, `price`, `size`, `time`, `block_number`, `log_index` [S12]. Here `maker_side` is the **string** `"BUY"`/`"SELL"` (schema enum, seen live), while the WS `trades` channel sends it as a **number** 0/1 [S12][S37][S75]. |
| Candles | `GET /v1/markets/id/{market_id}/trading-view-data?interval=&from=&to=` | **All three in nanoseconds.** Defaults: 1 h interval, last 1 h [S13]. Max bars per call: **Not documented** (observed: one call returned 43,197 bars [S75]). |
| Funding (current) | inside `GET /v1/markets` | `current_funding_rate` (18-dec string), `funding_rate_8h` (= current × 8, so current is per hour), `funding_interval` (ns), `next_funding_time` (ns), `accumulated_funding`. `predicted_funding_rate` is **deprecated** [S10]. |
| Funding (history) | `GET /v1/markets/id/{market_id}/funding-rate-history` | `start_time`/`end_time` ns (default last 7 days), `page`, `limit` ≤ 1000. Records: `funding_rate`, `accumulated_funding`, `index_price`, `start_time`, `end_time`, `block_number`, `block_time`, `tx_hash` [S14] |
| Mark / index | inside `GET /v1/markets` (`mark_price`, `index_price`) and WS `oracle` | [S10][S38] |

**Candle timeframes:** the API takes any nanosecond `interval`. Each candle carries an `interval` string field whose description gives `1m, 5m, 15m, 1h, 1d, 1w` as examples, but there is no enum [S13]. **Observed (UNVERIFIED), checked on SOL mainnet on 2026-10-09 and again on 2026-10-10:**
- Real candles come back for **1m, 5m, 15m, 1h, 4h, 1d, 1w**.
- **12h, 3d and 30m silently return 1m candles.** Each candle's `interval` says `"1m"`. A request for 3 bars returned 2,160 (12h), 12,960 (3d) and 90 (30m) one-minute bars [S75]. An earlier check found the same for 2h, 6h and 8h.
- Our UI's 12h and 3d must therefore be **aggregated locally** (12h from 1h/4h, 3d from 1d). The adapter must **assert every candle's `interval` label** matches what it asked for.

## Market data (WebSocket)

- **URLs:** see Environments (testnet URL problem!). The mainnet root path `wss://ws.rise.trade` is documented as equivalent [S32] (observed working). The server sends no greeting on connect [S32]. **The WS is read-only.** Placing and cancelling over WS is "coming soon" [S31][S32].
- **Channels** [S35] plus what we observed with anonymous, read-only subscriptions [S78]:

| Channel | Documented auth | Observed without auth | Snapshot? | Filters | Notes |
|---|---|---|---|---|---|
| `orderbook` | public | works | **yes**, full book, one per market | `market_ids` | Then deltas with only the changed levels [S36] |
| `trades` | public | — | no | `market_ids` | Every match, no batching or throttling. Has `fee_maker`/`fee_taker` [S37] |
| `oracle` | public | works (~1 msg/s observed) | no (first msg on next block) | `market_ids` | Mark + index **in wei (1e18)**, one message per block, keyed by market id in `data.prices`; `market_id` is `null` [S38] |
| `orders` | "Required" on the channel pages [S35][S39]; the connection page says auth only "pins the stream to your own account" [S32] | **accepted; streamed every account's orders** (unfiltered: a snapshot of 3,191 open orders, then ~860 updates in 4 s; filtered to SOL: ~70 rows, ~80 updates in 12 s) | yes (open orders) | `market_ids`, `makers` | Statuses `ORDER_STATUS_OPEN/FILLED/CANCELLED`, `filled_size`, `client_order_id`, `cancel_reason` [S39] |
| `positions` | as `orders` [S32][S35][S40] | **accepted; streamed every account's positions.** The `market_ids` filter is applied, but the snapshot includes **flat rows**: 4,381 SOL rows, of which 4,204 had `size:"0"` (2026-10-10) | yes | `market_ids`, `makers` | Signed `size`; a closed position arrives with `size:"0"` [S40] |
| `funding` | as `orders` [S32][S35][S42] | accepted (subscribe `success`; no settlement seen in the 15 s window) | no | `market_ids`, `makers` | Your funding settlements; positive = you paid [S42] |
| `fills` | required [S41] | **rejected**: "no authenticated account for fills channel" | no | `market_ids` | `liquidity_indicator` MAKER/TAKER, `fee`, `client_order_id`, `realized_pnl`, `data.time` = block time [S41] |
| `expected_funding_rate` | public (named only on the connection page) [S32] | **works**: array per market with `market_id`, `next_funding_time` (ns), `next_funding_in` (s), `estimated_rate`. On 2026-10-10 SOL's `estimated_rate` (0.0000056) was the same order of magnitude as the hourly `current_funding_rate` (0.0000076), so it is probably a per-hour rate | — | `market_ids` | **No reference page; semantics and units UNVERIFIED** |
| `account` | required [S2][S32] | rejected: "no authenticated account for account channel" | — | — | **No reference page; payload UNVERIFIED** |
| `ticker` | named only in the community-SDK guide [S45] | **"invalid channel: ticker"** | — | — | Does not exist (observed). Do not use. |

- **Subscribe:** `{"method":"subscribe","params":{"channel":"orderbook","market_ids":[1]}}`. Omitting `market_ids` means all markets. The reply has `type:"subscribed"` **even on failure**, so check `status` and the echoed `data` filter [S32][S33]. **Unknown market ids are accepted with a success reply and never produce data** [S38]. Unknown `params` keys are silently ignored (you then get all markets), and malformed JSON or an unknown `method` gets no reply at all [S33].
- **Re-subscribe semantics differ per channel:** the orderbook page says a repeat subscribe **merges** markets and sends snapshots only for new ones [S36]; the channel overview says it **replaces** the filter [S35]. Observed on 2026-10-10: on `orderbook`, subscribing to market 1 after market 4 kept both streaming and sent a snapshot only for market 1 (merge). On `oracle`, the same sequence stopped market 4 (replace). Other channels are untested [S78]. Safe approach for every channel: unsubscribe, then subscribe once with the full list.
- **Unsubscribe:** `{"method":"unsubscribe","params":{"channel":"orderbook"}}`. It removes all markets for that channel [S32].
- **Heartbeat:** the server sends a protocol **ping frame every 30 s** and **closes after 60 s with no inbound traffic**. Standard WS libraries answer pings automatically. Optional JSON keep-alive: `{"method":"ping"}` → `{"method":"pong"}` [S32][S33].
- **Disconnect:** a plain close frame with no JSON reason. Subscriptions are **not restored**: reconnect, re-auth, re-subscribe [S32].
- **Auth:** send `auth_v2` before private subscriptions. Get a one-time nonce from `GET /v1/auth/nonce` (32-byte hex, expires in 5 min, single use). The **signer** signs EIP-712 `RegisterV2(signer, message, nonce)`. The server checks on-chain that the session key status is `1` (Active) [S34]. Legacy `auth` uses a Unix-seconds nonce within 60 s of server time [S34][S35].
- **Sequence numbers: none** [S33][S36].
  - Order messages by `(block_number, log_index)`.
  - Orderbook updates carry a **`checksum` = CRC32 of the whole book after the update**. The input string is every price and quantity × 10^18 as integers, bids and asks interleaved (`bids[0], asks[0], bids[1], …`), joined by `:`, CRC32-IEEE [S36]. **Verified live:** our implementation of this algorithm matched 74 of 74 mainnet updates on 2026-10-09 and 121 of 121 on 2026-10-10 [S78]. On mismatch: stop trading off the local book, unsubscribe and resubscribe for a fresh snapshot [S36].
  - **A snapshot arrives before the `subscribed` ack** (documented for `orderbook` [S36]; observed on `orderbook`, `orders` and `positions` [S78]), so buffer messages from connect time.
  - Level delete = `quantity:"0"` and `order_count:0` [S36].
- **Timestamps:** messages carry `worker_timestamp` (server time, ns) and no block timestamp. For trade time, use REST or `data.time` in fills [S35][S36][S37][S41]. Our "last heard" clock should use local receive time.

## Trading — order types, TIF, post-only, reduce-only, client ids, amend, cancel, cancel-all, batch, dead-man switch

| Feature | Support | Source |
|---|---|---|
| Place | `POST /v1/orders/place`. Fields: `market_id`, `size_steps` (uint32), `price_ticks` (uint24, max 16,777,215), `side` (0 buy / 1 sell), `order_type` (0 market / 1 limit), `time_in_force`, `post_only`, `reduce_only`, `stp_mode`, `client_order_id`, `ttl_units`, `permit`, `no_retry`, builder fields | [S4] |
| Order types | **Market, Limit.** Market orders **must use IOC or FOK** (GTC and GTT are rejected), and their `price_ticks` is the slippage bound. TP/SL are separate conditional orders (`POST /v1/orders/tpsl`), stored off-chain by RISEx, always reduce-only, trigger on mark or last price, and need the OperatorHub delegation. TP/SL rejects FOK, and a market TP/SL must use IOC | [S2][S4][S20][S30][S56] |
| TIF | **GTC=0, GTT=1, FOK=2, IOC=3** | [S2][S4][S55] |
| GTT expiry | `ttl_units` (uint16) in **5-minute units** (contract docs; the REST page does not give the unit). The order objects carry `expiry` in ns. Whether the TTL counts from the placement block is **UNVERIFIED** | [S4][S50][S39] |
| Post-only | Yes (`post_only`). An order that would cross is **cancelled** (product docs) / **reverts** (contract docs). Either way it does not rest: treat it as rejected | [S4][S50][S55] |
| Reduce-only | Yes (`reduce_only`); an order that would flip the position is **rejected** | [S4][S55] |
| Self-trade prevention | `stp_mode` 0 ExpireMaker / 1 ExpireTaker / 2 ExpireBoth | [S2][S4][S57] |
| Client order id | `client_order_id`: **uint64 sent as a string** (0 = none). Echoed in open orders, order history, the `orders`/`fills` channels and account trade history | [S4][S7][S8][S39][S41][S27] |
| Response | `order_id` (composite), `tx_hash`, `block_number`, `sc_order_id`. IOC orders also get `filled_quantity` (WAD) and `filled_percent`. The page does not say so outright, but `block_number` and `sc_order_id` in the response mean it only returns after the transaction is in a block (inference) | [S4] |
| Check a transaction | `GET /v1/tx/{tx_hash}` decodes any transaction: `success`, plus the revert's error name, signature and parameters on failure. Useful to reconcile a timed-out order or cancel when we have its hash | [S86] |
| Amend / modify | **Not documented** (no endpoint in the index) → cancel + place | [S3][S5] |
| Cancel | `POST /v1/orders/cancel` with the composite `order_id`. The signed action hash uses the **`resting_order_id`** from `GET /v1/orders/open`, not the `order_id` string. Response: `tx_hash`, `block_number`, `success` ("true if receipt.Status == 1", so the reply waits for the mined receipt) | [S2][S5] |
| Cancel by client id | **Not documented.** There is also no server-side filter by `client_order_id` on `GET /v1/orders` or `/v1/orders/open` (only `order_ids`), so match it locally | [S3][S7][S8][S9] |
| Cancel-all | `POST /v1/orders/cancel-all` — **one market per call** (`market_id` > 0). TP/SL orders have their own `POST /v1/orders/tpsl/cancel-all`, also per market. It cancels only *accepted* TP/SL orders and leaves already-triggered ones untouched. List them with `GET /v1/orders/tpsl`; cancel one with `POST /v1/orders/tpsl/cancel` | [S6][S81][S87] |
| Batch place/cancel | **Not documented** | [S3] |
| Dead-man switch / cancel-on-disconnect | **Not documented** | [S3][S31] |
| Leverage | `POST /v1/account/leverage`: integer 1–255 (uint8) per market, signed action (`permit_params`, not `permit`). The contract caps it at the market's max leverage | [S2][S29][S50] |
| Margin mode | `POST /v1/account/margin-mode` (0 cross / 1 isolated), signed action. Switching needs **no open position or orders** in that market; with a position it reverts `OpenPositionExists`. Isolated margin is topped up or reduced with `POST /v1/account/isolated-margin` (same `permit_params` scheme) | [S2][S60][S82] |

**Venue modes that reject orders:**
- **Maintenance:** the venue goes **post-only**. Taking orders (market orders, crossing limits) are rejected; cancels still work [S59]. `GET /v1/system/config` shows `is_maintenance_mode` / `maintenance_phase` [S15], and the error catalogue has `E0705_SystemMaintenance` (HTTP 503) [S75]. Read **`maintenance_phase`**, not `maintenance_time`. The schema says `maintenance_time` is `-1` when nothing is scheduled [S15], but on 2026-10-10 mainnet still reported a past window (2026-07-06 08:00–08:15 UTC) with phase `none` (observed [S75]).
- **Per market:** `post_only=true` mode, `reduce_only=true` mode (only resting GTC/GTT reduce-only orders are accepted; FOK and IOC are unaffected), and `active=false` (the API rejects orders) [S10]. Observed: some testnet markets are in post-only mode today [S75].
- **Price band:** each market has a band (2% or 5%) [S52], called `matchPriceBandBps` on-chain [S50]. What happens to an order outside the band is **UNVERIFIED**.
- **Stale oracle:** if a market's Stork feed has no update for **1 hour**, new orders and liquidations on that market are blocked [S61].

**Maker definition:** only **post-only** limit orders get the maker latency. Any other limit order is treated as a taker for the latency bump, even if it rests [S58]. → **Grid rungs must always be post-only.**

## Account — balances, positions, open orders, fills, funding payments

| Need | REST | WS | Source |
|---|---|---|---|
| Equity / margin / free collateral / liq price / uPnL | `GET /v1/portfolio/details?account=` (`summary.total_account_value`, `free_collateral`, `usdc_balance`, `risk_level`, `in_liquidation`; per-position `liquidation_price`, `unrealized_pnl`) | — | [S24] |
| Cross-margin balance | `GET /v1/account/cross-margin-balance?account=` (int256 string, can be negative, **units Not documented**) | — | [S25] |
| Token balance | `GET /v1/account/balance?account=&token=` (uint256 string, **decimals Not documented**) | — | [S26] |
| Positions | `GET /v1/positions?account=&market_id=&page=&page_size=` (≤1000; `account` required). Rows carry `unsettled_funding`. Treat `size:"0"` rows as flat: the WS snapshot includes thousands of them (observed) | `positions` | [S23][S40][S78] |
| Open orders | `GET /v1/orders/open?account=&market_id=&start_index=&limit=&order_ids=` (default 100) — integer `size_steps`/`price_ticks`, `resting_order_id`, `client_order_id`. **No filled size or status field.** | `orders` | [S7][S39] |
| Order history / one order | `GET /v1/orders` (status filter, `order_ids` filter, ≤1000) and `GET /v1/orders/by-id/{order_id}` | `orders` | [S8][S9] |
| Fills | `GET /v1/trade-history?account=` (`fee`, `liquidity_indicator`, `client_order_id`, `realized_pnl`, ≤1000/page) | `fills` | [S27][S41] |
| Funding payments | `GET /v1/account/funding-payments?account=` (settled + unsettled hourly rows, sign: positive = paid) | `funding` | [S28][S42] |
| Deposits / withdrawals | `GET /v1/account/transfer-history?account=` | — | [S80] |
| Venue TP/SL orders | `GET /v1/orders/tpsl` (we should see none, since we do not use venue TP/SL) | — | [S87] |
| Signer / delegation state | `GET /v1/auth/session-key-status` (status only), `GET /v1/auth/allowance-status` (OperatorHub allowance), on-chain `sessionKeys()` for expiry + permissions | — | [S49][S84][S85] |
| Fees (own tier) | `GET /v1/user/fees` (**JWT required**) | — | [S16] |

## Instrument rules — tick size, lot size, min size / min notional, max leverage, precision rules, where to fetch them

- **Fetch from `GET /v1/markets` → `config`** [S10]:
  - `step_price` = **tick** (price = `price_ticks × step_price`)
  - `step_size` = **lot** (size = `size_steps × step_size`)
  - `min_order_size` (base units)
  - `max_leverage`
  - `maintenance_margin_factor`
  - `open_interest_limit`
  - plus `max_position_size` and the `active`/`post_only`/`reduce_only` flags at market level and `unlocked` inside `config`
- **The on-chain config has more than the REST API:** `minOrderStep`, **`maxOrderStep`** (max order size), `oiLimitSteps`, `matchPriceBandBps`. It also defines `unlocked` = "whether the market is active for trading", which settles the REST doc's confusing "whether the market is locked" description [S10][S50]. **Max order size is not in REST**: read it from the contract (`getMarketConfig`) or treat it as **UNVERIFIED**.
- **Precision rules:**
  - Price must be an integer number of ticks and **fit in uint24 (≤ 16,777,215 ticks)**. Example: SOL tick 0.001 → max representable price $16,777.215.
  - Size must be an integer number of steps (uint32) [S2][S4].
  - Validate both before signing (Safety rule 8).
- **Min notional: Not documented.** Only a minimum *size* exists. Compute `min_order_size × price` ourselves, and always enforce `min_order_size` itself. At 2026-10-10 mainnet prices the minimums were about $9.6–17 of notional: TAO 0.035 ≈ $9.6, LIT 3 ≈ $10.8, SOL 0.1 ≈ $10.9, BTC 0.00015 ≈ $12.4, AAVE 0.1 ≈ $16.8 [S75]. So there is **no fixed $10 floor**. Treat any notional rule as **UNVERIFIED**.
- **`maintenance_margin_factor` units: Not documented.** Observed values (37.5 / 30 / 15 / 7.5 / 4.5 for 25×/20×/10×/5×/3×) equal `1 / MMR` from the markets page (e.g. 1/30 = 3.33%) [S52][S75]. **UNVERIFIED inference.** Maintenance margin is two-thirds of the initial margin at max leverage [S66].
- **The docs table drifts from the live API:** TAO/VVV max leverage is 3× in the docs but 5× live on mainnet (re-confirmed 2026-10-10); SOL tick is 0.001 on mainnet and 0.01 on testnet; testnet BTC/SOL allow 50×; LIT's minimum size is 3 on mainnet but 7.5 on testnet; BTC's is 0.00015 on mainnet but 0.0001 on testnet [S52][S75]. **Always trust the API, and re-fetch on connect plus every few minutes** (the server caches for 5 min [S10]).

## Fees — maker/taker, how to fetch

- **Schedule:** rolling 14-day volume tiers [S53]. Once reached, a tier stays for 30 days, then is recalculated [S66]. Same fees for API and Click traders [S58].

  | Tier | 14d volume | Taker (bps) | Maker (bps) |
  |---|---|---|---|
  | 1 | $0 | 3.00 | 1.00 |
  | 2 | $5M | 2.50 | 0.75 |
  | 3 | $25M | 2.10 | 0.50 |
  | 4 | $100M | 1.70 | 0.25 |
  | 5 | $500M | 1.55 | 0.00 |
  | 6 | $1B | 1.50 | 0.00 |

- **No maker rebates.** Market makers can apply for a fee-tier trial via Discord [S53][S66].
- **Fetch:** `GET /v1/user/fees` returns `tier`, `taker_bps`, `maker_bps`, the full `schedule` and any trial tier. It **needs a JWT** [S16]. Without JWT login, fall back to the static table above (tier 1). The actual fee per fill is in `fee` on fills / account trade history [S27][S41].
- **Unit trap:** the `fee_bps` field on order objects is **per million, not per 10,000** (`"300"` = 0.03% = 3 bps) [S8][S39].
- Liquidation fee: **1%** of the liquidated position value, on top of the trading fee [S66]. Withdrawal fee: **$1** plus LayerZero gas [S66].

## Funding — interval, where to read current/predicted rate

- **Interval: 1 hour.** The rate is quoted as an 8h rate and paid hourly, peer-to-peer. Per hour: `F = clamp((P + effectiveInterest) / 8, −4%, +4%)`. P = average premium index (sampled every 5 s over the hour). Interest is 0.01%/8h for crypto. RWAs use 0% plus a 5 bps dampener [S54]. Notional uses the **index** price [S54]. `funding_interval` in `/v1/markets` is `3600000000000` ns for every market on both networks (observed [S75]). Observed settlement records are exactly ~3,600 s apart [S75].
- **Current rate:** `current_funding_rate` (per hour) and `funding_rate_8h` in `GET /v1/markets`, plus `next_funding_time` (ns) [S10].
- **Predicted rate: Not documented.** `predicted_funding_rate` is deprecated in favour of `current_funding_rate` [S10]. The WS channel `expected_funding_rate` is named once on the connection page [S32] and **does work** (observed: public, sends `estimated_rate`, `next_funding_time`, `next_funding_in` per market [S78]). It has no reference page, so its meaning and units are **UNVERIFIED**.
- **History:** `GET /v1/markets/id/{id}/funding-rate-history` [S14].
- **Settlement to your balance is lazy:** it happens when a trade touches that market (yours or anyone else's). Until then it shows as `unsettled_funding` on the position [S23][S42]. `GET /v1/account/funding-payments` marks rows `is_settled=false` for accrued-but-unsettled hours [S28].
- **For funding arb:** normalise to a per-hour rate, which matches Hyperliquid's hourly cadence.

## Latency & infrastructure — documented server region / matching-engine location

- **Server region / matching-engine location: Not documented.** The API sits behind **Cloudflare** (`Server: cloudflare` header; edge rate limit [S47][S75]). The origin location is unknown.
- **Matching is on-chain** in the EVM on RISE Chain (OP-Stack L2, Ethereum settlement). Sequencers are currently **centralised** [S64][S67].
- **Speed claims vs evidence:**
  - Marketing pages claim about 1 ms book updates, about 3 ms end-to-end order latency, sub-1 ms cancels, sub-50 ms blocks and a 500 ms oracle push [S44][S64][S67].
  - The chain docs list a **900 ms block time** [S69], and `/v1/system/config` reports `block_time: "1"` [S75].
  - Observed hourly funding settlements were **3,599–3,601 blocks apart** (exactly 3,600 on 2026-10-10), i.e. about 1 s blocks [S75].
  - `place` returns only after the transaction is in a block [S4].
  - **Plan for order acknowledgements of about 1 s or more, not milliseconds** (UNVERIFIED until measured from the VPS).
- **Artificial latency bumps** (applied after processing) [S58]:

  | Tier | Taker | Maker (post-only only) | Cancel |
  |---|---|---|---|
  | API Trader | 100 ms (temporarily **200 ms** since 23/8/26 because of congestion) | 10 ms | 0 ms |
  | Click Trader (**default**) | 300 ms | 200 ms | 0 ms |

  API Trader access is screened periodically and can be revoked if the flow is judged toxic [S58].
- **Latency-arb verdict:** RISEx is **not a viable taker follower**. Bumps plus block time put it far behind CEX feeds. It can serve as a slow maker leg or a reference price only.
- Mark/index come from **Stork** (index = median of CEX spot prices) [S61]. The `oracle` WS updates once per block [S38].

## SDK / ccxt support — package names, versions, maintenance status, which features ccxt covers

| Package | Version / date | Status | Notes |
|---|---|---|---|
| **Official RISEx SDK** | — | **None** | The `risechain` GitHub org (45 repos) has no RISEx SDK repo. Its only SDK repo is `rise-wallet-sdk`, a wallet SDK, not a trading client (checked 2026-10-09 and 2026-10-10) [S74]. |
| `risex-client` (npm, TS) | 0.1.11, published 2026-06-22 (first release 2026-03-18), MIT | Community, **self-described "[UNOFFICIAL - NOT PRODUCTION READY]"**, one maintainer (`smoothbot`), repo `SmoothBot/risex-ts` | The product docs call it "unofficial… not maintained or endorsed by the RISEx team" [S45]. The developer reference recommends it as the no-signing alternative and calls it "our own SDK" [S2]. Treat it as **unofficial** [S72]. |
| `risex` (PyPI) | 0.10.0 (only release), 2026-07-06, "Development Status :: 4 - Beta", MIT, Python ≥3.10 | Community (repo `github.com/Dmkls/risex`), single maintainer, not endorsed | aiohttp + eth-account + eth-abi + eth-utils + pydantic. Handles signing, session signers, TP/SL, WS [S71]. **Its full smoke test places real mainnet orders** and opens/closes a real position [S71]. |
| **ccxt** | latest 4.5.85 (PyPI and npm, released 2026-10-01) | **Not supported** | No RISEx entry in the ccxt README and no RISEx module in `python/ccxt/async_support/` (checked 2026-10-09). Re-checked 2026-10-10: zero "rise" matches in the README, and none among the 104 exchanges imported by `python/ccxt/__init__.py` [S73] |

- GitHub search also shows many unrelated or suspicious `risex` repos [S74]. **Do not install any of them.**

## Adapter plan for this terminal

**Recommendation: raw REST + WS client** in our engine (`httpx`/`aiohttp` + `websockets`). Do EIP-712 signing with **`eth-account`** + **`eth-abi`** (pinned, in `engine/.venv`), following the official Python example in [S2]. Do not depend on the community SDKs. They are unofficial, beta, and would sit next to a key that can move funds. Read `Dmkls/risex` only as a cross-check of the action-hash encoding. ccxt is not an option. Build it in **Phase 6**. Until then the `RisexAdapter` is a **stub**: every trading method raises `NotSupported`; optionally `metadata` and `get_candles` work read-only for the Market Overview page.

| VenueAdapter method | RISEx mapping | Notes |
|---|---|---|
| `connect()` | `GET /v1/system/config` + `GET /v1/auth/eip712-domain`. **Assert `chain_id` = 4153 (live) or 11155931 (testnet)** and that it matches our mode. Read `maintenance_phase`. Then `GET /v1/markets`, `GET /v1/nonce-state/{account}`, `GET /v1/auth/session-key-status`, `GET /v1/auth/allowance-status`, and an on-chain `eth_call` of `sessionKeys(account, signer)` on `addresses.auth` for the expiry (REST does not return it). Open WS (testnet: `wss://api.testnet.rise.trade/ws/`); `auth_v2` if private channels are used. | Refuse to arm if the signer is not Active, expires within N hours, or `maintenance_phase` is `active`. Alert if an OperatorHub allowance is `active` [S2][S15][S18][S34][S49][S84][S85] |
| `close()` | Unsubscribe and close the WS | [S32] |
| health / heartbeat | "Last heard" = local time of any WS message. Send `{"method":"ping"}` every ~20 s. The `oracle` channel ticks once per block (~1/s observed), so it is a good liveness signal. But a later `oracle` subscribe *replaces* the market filter, so always subscribe once with the full list. Poll `/v1/system/config` for maintenance. | [S15][S32][S38][S78] |
| `subscribe_book(symbol, depth)` | WS `orderbook` (full-book snapshot + deltas; no depth param, so trim locally). Verify the CRC32 `checksum` on every update and resubscribe on mismatch. Buffer from connect (the snapshot precedes the ack). REST fallback `GET /v1/orderbook?limit≤250`. | [S11][S36][S78] |
| `subscribe_trades(symbol)` | WS `trades` + REST backfill `GET /v1/markets/id/{id}/trade-history` | [S12][S37] |
| `get_candles(symbol, tf)` | `GET /v1/markets/id/{id}/trading-view-data` with ns `interval/from/to`. Native: 1m, 5m, 15m, 1h, 4h, 1d, 1w. **Aggregate 12h and 3d locally.** Assert the response `interval` label. | Observed [S13][S75] |
| `get_funding(symbol)` | Current from `/v1/markets` (`current_funding_rate` per hour, `next_funding_time`), history from `/funding-rate-history`. Optional estimate from WS `expected_funding_rate` (undocumented, UNVERIFIED). | [S10][S14][S78] |
| `place_order(side, price, size, post_only, reduce_only, client_id)` | Validate: market `active` + `unlocked`, venue/market post-only and reduce-only modes, tick/lot multiples, uint24/uint32 bounds, `min_order_size`. Then sign `VerifyWitness` over the place action hash and `POST /v1/orders/place` with `order_type=1`, `time_in_force=0` (GTC), `stp_mode` set explicitly, `client_order_id` = `str(client_id)` (our `ClientId` is an integer below 2^48, so it always fits the uint64, and never 0; DECISIONS D-041), `no_retry=true`, deadline ≈ 60 s. Market orders (stop-loss exits) need `time_in_force` IOC. | Our client IDs must map to **uint64**. **On timeout, do not resend**: first reconcile via `GET /v1/orders/open` and `GET /v1/orders`, matching `client_order_id` locally (plus `GET /v1/tx/{tx_hash}` if we got a hash). `no_retry` is labelled "Internal… (for bots)" in the schema. [S2][S4][S7][S8][S86] |
| `cancel(order)` | Look up `resting_order_id` (open orders), sign the cancel action, `POST /v1/orders/cancel` with the composite `order_id` exactly as open orders returned it | No cancel-by-client-id [S5] |
| `cancel_all()` | `GET /v1/orders/open?account=` → for each market with orders, `POST /v1/orders/cancel-all`. Then re-read open orders to confirm they are empty. Also check `GET /v1/orders/tpsl` is empty. If we ever use venue TP/SL, call `POST /v1/orders/tpsl/cancel-all` per market (it skips already-triggered ones). | Per-market only [S6][S81][S87] |
| `amend()` | **Unsupported** → order manager does cancel then place (not atomic; place costs 1 TX of quota) | [S3][S47] |
| balances | `GET /v1/portfolio/details` (+ `/v1/account/cross-margin-balance`) | [S24][S25] |
| positions | `GET /v1/positions` + WS `positions` (after `auth_v2`). Drop `size:"0"` rows (flat) | [S23][S40][S78] |
| open orders | `GET /v1/orders/open` + WS `orders` (after `auth_v2`) | [S7][S39] |
| fills | `GET /v1/trade-history?account=` + WS `fills` | [S27][S41] |
| funding payments | `GET /v1/account/funding-payments` + WS `funding` | [S28][S42] |
| private WS safety | If auth silently fails, `orders`/`positions`/`funding` still stream **everyone's** data (documented as "pinning" [S32], observed [S78]). Check the `auth_v2` reply's `status`. Drop any message whose `sender`/`account` is not ours, and treat that as an auth failure. Optionally also send `makers: [our account]` and check the echoed filter. The channel pages say to omit `makers` when authenticated, so whether the two combine is **UNVERIFIED**. | [S32][S39][S78] |
| sub-account selection | One wallet per sub-account: config maps `sub_account_id → (account address, signer key ref)`. No per-request field. | [S62] |
| metadata | `GET /v1/markets` → tick/lot/min size/max leverage/flags. Fees from `GET /v1/user/fees` (JWT) or the static tier table. Rate budget = 200 req/10 s per IP + `X-Address-Quota-Remaining` | [S10][S16][S47] |
| leverage (extra) | `POST /v1/account/leverage` before the first order in a market | [S29] |

**Unsupported / missing:** amend, batch orders, cancel-by-client-id, multi-market cancel-all, dead-man switch (GTT with 5-minute TTL units is the only auto-expiry), WS order entry, WS sequence numbers, API sub-accounts, spot, IP whitelist, guaranteed trade-only keys, documented predicted funding, documented min notional, documented max open orders, max order size in REST.

## Gotchas

1. **Signer = full permissions by default, including `MoveFund`** [S48][S49]. Treat the server-side signer as able to move money until a testnet test proves `disablePermission(MoveFund)` (or registering with `Perps` only) blocks it. Document this in the API-keys UI.
2. **Signer expiry** (about 7–30 days in the examples) silently ends trading [S2][S46][S49]. The REST status endpoint does not show the expiry, so read it on-chain with `sessionKeys(account, signer)` [S49][S84]. Alert days ahead; disarm on expiry. Re-registration needs the account wallet (human in the loop).
3. **Testnet WS URL:** the URL on most doc pages (`wss://ws.testnet.rise.trade/ws`) returned HTTP 525 on 2026-10-09 and 2026-10-10; `wss://api.testnet.rise.trade/ws/` (with the trailing slash) worked both days [S34][S78].
4. **Unit soup:**
   - REST/WS book, trades and positions use human decimals.
   - The `oracle` channel uses **wei (1e18)**.
   - Orders use integer **ticks/steps**.
   - IOC `filled_quantity` is WAD.
   - Funding rates are 18-decimal strings.
   - `fee_bps` on orders is **per million** [S8][S39].
   - Side is `0`/`1` on orders and WS trades, but REST trade history's `maker_side` is `"BUY"`/`"SELL"` [S4][S12][S37].
   - Most timestamps are **ns**, but permit `deadline`, signer `expiration`, oracle `data.timestamp`, `cached_at` and the maintenance times are **seconds** [S1][S2][S4][S10][S15][S38].
   - Use `Decimal` everywhere, never float.
5. **Envelope:** live REST responses are wrapped in `{"data": …, "request_id": …}` (observed [S75]).
6. **Market ids differ between mainnet and testnet**, names can repeat or carry a `[deprecated-…]` suffix, and a deprecated row can still say `active=true` [S75]. Resolve by name + both flags on every connect.
7. **Docs disagree with each other and with the live API:** rate limits (500 vs 200 / 10 s), nonce range (208 vs 256), signer-signature requirement, testnet WS URL, testnet contract addresses, max leverage, symbol format (`BTC-PERP` vs `BTC/USDC`), re-subscribe semantics, `resting_order_id` (`wide_order_id >> 1` [S5][S8][S39] vs "lower 40 bits" [S7]), composite `order_id` format (`scOrderId-block-logIndex` [S4][S7] vs 24-byte hex [S5][S9][S39]), session-key status enums (Revoked = 3 [S2] vs 2 [S17][S34][S84] vs None/Authorized/Expired/Revoked [S49]), WS auth requirement for `orders`/`positions`/`funding` ("Required" [S35][S39] vs "pins the stream" [S32]), and the EIP-712 type strings: the contract docs' comments omit `account` from `RegisterSigner`/`RevokeSigner` [S49], while the integration guide includes it and says it matched the mainnet typehashes [S2]. **Use the integration guide's type strings.** Always read values from the API, and treat `order_id` as an opaque string.
8. **Candles:** unsupported intervals silently return 1m data (observed [S75]).
9. **WS subscribe always replies `type:"subscribed"`**, even for errors and for unknown market ids. Unknown params are ignored silently. Check `status`, the echoed filter, and watch for data actually arriving [S33][S38].
10. **Snapshot arrives before the subscribe ack** [S36][S78]. Re-subscribe semantics differ per channel: `orderbook` merges, `oracle` replaces (observed [S35][S36][S78]).
11. **Private WS channels stream every account without auth:** an unauthenticated `orders`, `positions` or `funding` subscription is accepted and streams all accounts. The connection page half-documents this ("auth pins the stream") [S32]; we observed it on both days [S78]. A bug in our auth flow would not show up as an error.
12. **Orders are on-chain transactions.** Acks take about 1 block (~1 s); a timed-out request may still have landed. Always reconcile by `client_order_id` before retrying, and use `no_retry=true` [S4].
13. **Order-count quota:** 10k lifetime starter TX, then 1 TX per $5 volume. Exhaustion means 1 order per 10 s. Cancels are free [S47]. A chatty grid on low volume can hit this. There is also an undocumented **max open orders** limit (`E0210_OrderLimitExceeded`) [S75].
14. **Non-post-only limit orders get taker latency** (100–300 ms bump) [S58].
15. **Maintenance = venue-wide post-only mode.** Taker exits (stop-loss!) are rejected during maintenance [S59]. A stale Stork feed (1 h) also blocks new orders on that market [S61]. The risk engine must account for both.
16. **Venue TP/SL needs a standing delegation** (OperatorHub allowance) and is stored off-chain by RISEx [S20][S30][S56]. Keep stop-losses in our engine.
17. **Funding settles lazily** into balance [S42]. Equity shown before settlement may include `unsettled_funding`.
18. **Account endpoints are public** (no auth) [S23][S27]. Anyone can watch our positions and orders.
19. **First deposit required** before an account can trade (`not registered` error) [S2][S4]. The mainnet deposit path is USDC on Arbitrum, min $20, with withdrawals via a LayerZero bridge [S66].
20. **`stop_type` is always filled in** on `orders` messages (`"TAKE_PROFIT"` even for a plain limit order). Treat an order as a stop only when `stop_price` is non-empty [S39].
21. **Security history (UNVERIFIED, secondary sources only):** news reports say an unauthorised withdrawal of 673,011.56 USDC hit the XLP vault's RWA strategy, caused by a configuration error present since its deployment on 13 Jul 2026 [S76][S88]. Reported details:
    - Time: 07:21 UTC on 4 Aug, fixed by 08:09 UTC [S88]. One outlet dates it 3 Aug [S76], and the times in [S88] do not line up with its own publish timestamp.
    - Depositors were covered from July fees [S76][S88].
    - RISEx worked with SEAL 911 to trace the funds, and said the platform, bridge and XLP treasury have withdrawal limits that this amount stayed under [S76][S88].
    - On 19 Sep RISEx reportedly offered the attacker a 20% white-hat bounty [S77].

    The outlets cite a RISEx post on X, which we could not read. The official docs say nothing about it, and we found no post-incident report. Keep RISEx exposure small.
22. **RWA perps trade 24/7** against an oracle while the underlying market is closed. Expect thin books off-hours [S61].
23. **The WS `positions` snapshot is mostly flat rows:** 4,204 of 4,381 SOL rows had `size:"0"` (observed [S78]). Reconciliation must ignore zero-size rows and never read them as "position unknown".
24. **Stale maintenance timestamps:** `maintenance_time`/`maintenance_end_time` can hold a past window while `maintenance_phase` is `none` (observed [S75]). Drive the risk engine from `maintenance_phase` and `is_maintenance_mode` only.

## Open questions

1. Does `disablePermission(MoveFund)` (or a `Perps`-only signer) really stop a signer from moving funds? Does the web app's "API Wallet" create an `All` signer? How does `All` show up in `sessionKeys().permissionBitmap`, and does `hasPermission(…, MoveFund)` return `true` for an `All` signer? Test on testnet before any mainnet key exists.
2. What is the maximum signer `expiration`? Can expiry be extended without the account wallet?
3. Does the GTT TTL (`ttl_units` × 5 min) count from the placement block? Is a short-TTL GTT a usable crude dead-man switch for resting grid rungs (it costs 1 TX per refresh)?
4. What exactly does `E0504_APIQuotaExceeded` ("daily API quota") count, and what is the limit?
5. Which REST rate limit is enforced today: 500 or 200 per 10 s? Are there per-endpoint weights? What are the API Trader tier's "higher rate limits"?
6. What is the max number of open orders per account (`E0210_OrderLimitExceeded`)?
7. What happens to an order outside the market's price band (`matchPriceBandBps`)? Rejected, or capped?
8. What do the `expected_funding_rate` (`estimated_rate` units) and `account` WS channels send exactly? Will they get reference pages?
9. Which testnet WS host is canonical, and will `wss://ws.testnet.rise.trade/ws` come back? (Still HTTP 525 on 2026-10-10.)
10. Can a session key mint a JWT for a normal EOA account (so we can read `/v1/user/fees` without the account wallet)?
11. When will RIP-1 sub-accounts ship? Will their manager role give us a true trade-only key?
12. Does each extra wallet (our "sub-account" per grid) need its own access code on gated mainnet?
13. What order acknowledgement latency do we actually get from our VPS? Where is the origin hosted?
14. How do we get API Trader tier status, and does the "temporary" 200 ms taker bump still apply?
15. Is there any official changelog or deprecation feed for the API?
16. Do `trades`, `orders`, `positions` and `funding` merge or replace on a repeat subscribe? (Observed: `orderbook` merges, `oracle` replaces.) Can `makers` be combined with an authenticated subscription?
17. Does REST `GET /v1/positions` also return flat (`size:"0"`) rows like the WS snapshot does?
18. Do fills (the `fills` WS channel and `GET /v1/trade-history`) carry an **order ID** (the composite `order_id` or `resting_order_id`)? The documented fill fields above list only `client_order_id` (0 = none). Our shared `Fill` model needs `client_id` or `venue_order_id` (DECISIONS D-031), so if RISEx fills have no order ID, a fill of a foreign order (placed in the RISEx UI, `client_order_id` 0) cannot be built and is reported as a reconciliation mismatch. Check a raw fill on testnet before the Phase 6 adapter is written. (Added 2026-10-10 from the Phase 1 model review, not from a new source.)

## Sources — URL — what it supports — accessed 2026-10-09

All developer.rise.trade and docs.risechain.com sources were re-downloaded on 2026-10-10 and compared with the 2026-10-09 copies: no changes. S75 and S78 were re-observed on 2026-10-10, and S84–S88 were added that day.

| # | URL | What it supports |
|---|---|---|
| S1 | https://developer.rise.trade/reference/general-information | API is work in progress; timestamps in ns; REST 500/10 s and WS 10 req/s per IP |
| S2 | https://developer.rise.trade/reference/integration | Mainnet/testnet REST + WS URLs; EIP-712 domain; typed structs; signer registration (two signatures); nonce anchor+bitmap and "sign with anchor+1"; VerifyWitness permits; server pays gas; market orders need IOC/FOK; JWT alternative; Python example; calls `risex-client` "our own SDK" |
| S3 | https://developer.rise.trade/llms.txt | Full endpoint index (no amend/batch/withdraw/dead-man/permission endpoints) |
| S4 | https://developer.rise.trade/reference/orderservice_placeorder | Place-order fields, enums, packing, base64 signature, response, `not registered` error |
| S5 | https://developer.rise.trade/reference/orderservice_cancelorder | Cancel request, `resting_order_id` in action hash, 24-byte hex `order_id` |
| S6 | https://developer.rise.trade/reference/orderservice_cancelallorders | Cancel-all per market |
| S7 | https://developer.rise.trade/reference/orderservice_getopenorders | Open-order fields incl. `client_order_id`, `resting_order_id` ("lower 40 bits"), `order_ids` filter |
| S8 | https://developer.rise.trade/reference/getorderhistory | Order history, status enum, `order_ids` filter, `fee_bps` per million |
| S9 | https://developer.rise.trade/reference/getorder | Get one order by composite id (no client-id lookup) |
| S10 | https://developer.rise.trade/reference/marketservice_getmarkets | Market metadata, funding fields, 5-min cache, flags, reduce-only mode semantics |
| S11 | https://developer.rise.trade/reference/getorderbooklevels | REST order book, limit 50/250 |
| S12 | https://developer.rise.trade/reference/gettradehistoryv2 | Market trade history; `maker_side` is a `BUY`/`SELL` string enum |
| S13 | https://developer.rise.trade/reference/marketservice_gettradingviewdatav2 | Candles, ns params, example interval labels |
| S14 | https://developer.rise.trade/reference/getfundingratehistory | Funding history |
| S15 | https://developer.rise.trade/reference/apiservice_getsystemconfig | Chain info, contract addresses, maintenance fields |
| S16 | https://developer.rise.trade/reference/feetierservice_getuserfees | User fee tier (JWT) |
| S17 | https://developer.rise.trade/reference/authservice_registersigner | Register-signer fields incl. `signer_signature`, `expiration`; status 0/1/2 |
| S18 | https://developer.rise.trade/reference/authservice_getnoncestate | Nonce state; index 208 → next anchor |
| S19 | https://developer.rise.trade/reference/authservice_login | JWT login; session key may sign Login; JWT orders need OperatorHub allowance |
| S20 | https://developer.rise.trade/reference/authservice_approvesingle | OperatorHub budget/allowance semantics; required for TP/SL; `lockdownAllowance` revoke |
| S21 | https://developer.rise.trade/reference/geterrorcodes | Error-code catalogue endpoint and categories |
| S22 | https://developer.rise.trade/reference/accountservice_depositusdc | Testnet faucet (1000 USDC once; API pays gas) |
| S23 | https://developer.rise.trade/reference/getallpositions | Positions, `unsettled_funding`, no auth |
| S24 | https://developer.rise.trade/reference/accountservice_getportfoliodetails | Equity, free collateral, liq price, uPnL, risk level |
| S25 | https://developer.rise.trade/reference/accountservice_getcrossmarginbalance | Cross-margin balance |
| S26 | https://developer.rise.trade/reference/accountservice_getbalance | Token balance |
| S27 | https://developer.rise.trade/reference/getaccounttradehistory | Account fills with fee, liquidity, client id |
| S28 | https://developer.rise.trade/reference/accountservice_getfundingpaymenthistory | Funding payments incl. unsettled rows |
| S29 | https://developer.rise.trade/reference/accountservice_updateleverage | Leverage update 1–255; gas sponsored |
| S30 | https://developer.rise.trade/reference/orderservice_placetpslorder | TP/SL order fields; stored off-chain; own EIP-712 type; FOK rejected, market TP/SL must be IOC |
| S31 | https://developer.rise.trade/reference/ws-overview | WS URLs; WS is read-only for now |
| S32 | https://developer.rise.trade/reference/ws-connection | Lifecycle, public/private channel list incl. `expected_funding_rate`/`account`; `fills`/`account` require auth while auth only "pins" `orders`/`positions`/`funding`; root path accepted; subscribe/unsubscribe, 30 s ping / 60 s idle close, reconnect |
| S33 | https://developer.rise.trade/reference/ws-messages | Envelopes; error reply still `type:"subscribed"`; unknown params ignored; no sequence ids |
| S34 | https://developer.rise.trade/reference/authentication-3 | WS `auth_v2` / `auth` signing; testnet WS `wss://api.testnet.rise.trade/ws/` (trailing slash required) |
| S35 | https://developer.rise.trade/reference/endpoints | WS channel list, auth per channel ("Required" for orders/positions/funding/fills), `makers` filter, re-subscribe replaces filter, testnet URL `ws.testnet…` |
| S36 | https://developer.rise.trade/reference/orderbook-channel | Snapshot/delta, CRC32 checksum, ordering gotchas, re-subscribe merges |
| S37 | https://developer.rise.trade/reference/trades-channel | Public trades channel |
| S38 | https://developer.rise.trade/reference/oracle-channel | Mark/index in wei, once per block, unknown ids accepted |
| S39 | https://developer.rise.trade/reference/orders-channel | Private orders channel, statuses, `fee_bps` per million, `stop_type` trap |
| S40 | https://developer.rise.trade/reference/positions-channel | Private positions channel |
| S41 | https://developer.rise.trade/reference/fills-channel | Private fills channel |
| S42 | https://developer.rise.trade/reference/funding-channel | Funding settlement events, lazy settlement |
| S43 | https://developer.rise.trade/reference/contract-address | Points to `/v1/system/config` for testnet addresses |
| S44 | https://docs.risechain.com/docs/risex | Product intro, performance claims |
| S45 | https://docs.risechain.com/docs/risex/api | API Wallet creation in web app; community SDK "unofficial, not endorsed" note; channel list incl. `ticker` |
| S46 | https://docs.risechain.com/docs/risex/api/important-notes | Signer expiry ~7 days; permissions list; 256-nonce claim; 7-day deadline |
| S47 | https://docs.risechain.com/docs/risex/api/order-rate-limits | Cloudflare 200/10 s; per-address TX quota; quota headers |
| S48 | https://docs.risechain.com/docs/risex/api/register-signer | Signers default to `Permission.All`; "no signer signature required" (outdated) |
| S49 | https://docs.risechain.com/docs/risex/contracts/contract-interface/authorization | Permission enum incl. `MoveFund`; enable (account-signed) / disable (signer-signed) permission; session key status; `hasPermission` and `sessionKeys` (expiration, permissionBitmap, status) views; type-string comments without `account` |
| S50 | https://docs.risechain.com/docs/risex/contracts/contract-interface/perp | `ttlUnits` in 5-minute units; post-only reverts; on-chain market config (`maxOrderStep`, `matchPriceBandBps`, `unlocked`) |
| S51 | https://docs.risechain.com/docs/risex/contracts/deployments | Mainnet/testnet contract tables |
| S52 | https://docs.risechain.com/docs/risex/trading/markets | Market spec table (leverage, IMR/MMR, step size/price, price band); RWA priced in USDT |
| S53 | https://docs.risechain.com/docs/risex/trading/fees | Fee tiers; no maker rebate |
| S54 | https://docs.risechain.com/docs/risex/trading/funding | Hourly funding formula, interest, dampener, ±4% clamp |
| S55 | https://docs.risechain.com/docs/risex/trading/order-types | Post-only, reduce-only, TIF semantics |
| S56 | https://docs.risechain.com/docs/risex/trading/tpsl | TP/SL behaviour, delegation |
| S57 | https://docs.risechain.com/docs/risex/trading/self-trade-prevention | STP exists |
| S58 | https://docs.risechain.com/docs/risex/trading/account-types | API vs Click trader latency bumps; maker = post-only; API tier screening |
| S59 | https://docs.risechain.com/docs/risex/trading/maintenance | Maintenance = post-only mode; Telegram status channel |
| S60 | https://docs.risechain.com/docs/risex/trading/margining | Cross/isolated; switching needs no open position/orders |
| S61 | https://docs.risechain.com/docs/risex/trading/oracle-pricing | Stork index; mark-price method; 1 h staleness blocks orders; RWA 24/7 |
| S62 | https://docs.risechain.com/docs/risex/rips/rip-1 | Modular sub-accounts (Draft), owner/manager model |
| S63 | https://docs.risechain.com/docs/risex/features/roadmap | V1 vs V1.1 features (spot, sub-accounts) |
| S64 | https://docs.risechain.com/docs/risex/faq | Gated mainnet; on-chain matching; centralised sequencers; USDC collateral |
| S65 | https://docs.risechain.com/docs/risex/onboarding/access | Access code required |
| S66 | https://docs.risechain.com/docs/risex/troubleshoot | Deposit USDC on Arbitrum min $20; LayerZero withdrawals; $1 fee; MMR = 2/3 of IMR at max leverage; 1% liquidation fee; tier kept 30 days; API tier = lower latency + higher rate limits after review |
| S67 | https://docs.risechain.com/docs/risex/about/Architecture | On-chain orderbook; ~1 ms / ~3 ms claims; 500 ms oracle push |
| S68 | https://docs.risechain.com/docs/builders/mainnet-details | Mainnet chain id 4153, RPC, explorer |
| S69 | https://docs.risechain.com/docs/builders/mainnet-layerzero | RISE mainnet block time 900 ms |
| S70 | https://docs.risechain.com/llms-full.txt | Full text of the docs.risechain.com pages above |
| S71 | https://pypi.org/pypi/risex/json | Community Python SDK metadata (version, date, license, deps) and README smoke-test warning |
| S72 | https://registry.npmjs.org/risex-client | Community TS SDK metadata ("[UNOFFICIAL - NOT PRODUCTION READY]", versions, dates, maintainer) |
| S73 | https://github.com/ccxt/ccxt (README, `python/ccxt/async_support/` listing, `python/ccxt/__init__.py`) · https://pypi.org/pypi/ccxt/json · https://registry.npmjs.org/ccxt/latest | No RISEx support in ccxt; latest ccxt version 4.5.85 |
| S74 | https://api.github.com/orgs/risechain/repos · https://api.github.com/repos/risechain/risex-subaccounts · https://api.github.com/search/repositories?q=risex | No official RISEx SDK repo (only `rise-wallet-sdk`); `risex-subaccounts` 404; many unrelated `risex` repos |
| S75 | Observed live (anonymous GETs): `https://api.rise.trade/v1/system/config`, `/v1/auth/eip712-domain`, `/v1/markets`, `/v1/orderbook?market_id=4`, `/v1/markets/id/4/trading-view-data`, `/v1/markets/id/4/funding-rate-history`, `/v1/markets/id/4/trade-history`, `/v1/error-codes`; `https://api.testnet.rise.trade/v1/system/config`, `/v1/auth/eip712-domain`, `/v1/markets` | Chain ids, live addresses, maintenance fields, market names/ids/params/flags, response envelope, candle interval behaviour, error codes, Cloudflare header; 2026-10-10 re-check: same, plus mainnet deprecated-DOGE flags, stale `maintenance_time`, REST `maker_side` string, per-candle `interval` label, live vs docs addresses (all **UNVERIFIED** as contracts) |
| S76 | https://www.chaincatcher.com/en/article/2280260 | Secondary news: Aug 2026 XLP-vault RWA-strategy unauthorised withdrawal (**UNVERIFIED**) |
| S77 | https://www.kucoin.com/news/flash/risex-offers-20-of-stolen-funds-to-attacker-in-white-hat-deal | Secondary news: white-hat offer after the incident (**UNVERIFIED**) |
| S78 | Observed live WebSocket (anonymous, read-only, 2026-10-09): handshakes to `wss://ws.rise.trade/ws` (101), `wss://api.rise.trade/ws/` (101), `wss://api.testnet.rise.trade/ws/` (101), `wss://api.testnet.rise.trade/ws` (404), `wss://ws.testnet.rise.trade/ws` (525 ×4); subscriptions to `orderbook`, `oracle`, `orders`, `positions`, `fills`, `expected_funding_rate`, `account`, `ticker` on mainnet and testnet; CRC32 checksum recomputed for 74 mainnet updates | Testnet WS URL failure; snapshot-before-ack; checksum algorithm; unauthenticated private-channel behaviour; existence of `expected_funding_rate`/`account`; `ticker` invalid. 2026-10-10 re-check: same handshake results (testnet `ws.testnet…` 525 ×2, mainnet root path 101); checksum 121/121; unauthenticated `orders`/`positions`/`funding` accepted; positions snapshot mostly `size:"0"`; `orderbook` re-subscribe merges, `oracle` re-subscribe replaces; oracle ~1 msg/s (all **UNVERIFIED** as contracts) |
| S79 | https://developer.rise.trade/reference/javascripttypescript | Official WS auth example uses `wss://api.testnet.rise.trade/ws/` and subscribes to `account` |
| S80 | https://developer.rise.trade/reference/accountservice_gettransferhistory | Deposit/withdrawal history, public |
| S81 | https://developer.rise.trade/reference/orderservice_cancelalltpslorders | TP/SL cancel-all per market, own EIP-712 type; already-triggered orders left untouched |
| S82 | https://developer.rise.trade/reference/accountservice_updatemarginmode | Margin-mode endpoint and action hash |
| S83 | https://docs.risechain.com/docs/builders/testnet-details | Testnet chain id, RPC, explorer, faucet link |
| S84 | https://developer.rise.trade/reference/authservice_getsessionkeystatus | Session-key status 0/1/2 only; no expiry field |
| S85 | https://developer.rise.trade/reference/authservice_getallowancestatus | Public OperatorHub allowance status (`active`/`expired`/`not_approved`, expiry) |
| S86 | https://developer.rise.trade/reference/decodetx | `GET /v1/tx/{tx_hash}`: success flag and decoded revert reason |
| S87 | https://developer.rise.trade/reference/orderservice_gettpslorders · https://developer.rise.trade/reference/orderservice_canceltpslorder | List TP/SL orders; cancel one TP/SL order |
| S88 | https://www.techflowpost.com/en-US/newsletter/130598 | Secondary news (published 2026-08-04, modified 2026-09-08): incident time 07:21 UTC, fix 08:09 UTC, SEAL 911, cites a RISEx X post (**UNVERIFIED**) |

## Verification log

### Pass 1 — 2026-10-09

Independent fact-check on 2026-10-09. Method: downloaded every relevant developer.rise.trade reference page as raw Markdown (`<page>.md`, 49 pages incl. full OpenAPI JSON), the docs.risechain.com `llms-full.txt` dump, npm/PyPI/GitHub metadata, plus anonymous read-only REST `GET`s and WebSocket subscriptions. No keys, signatures or orders were used.

**Confirmed as written (spot list):** verdict basis; EIP-712 domain and VerifyWitness permit with router `target` [S2][S4]; base64 permit vs hex setup signatures [S2]; nonce range 0–207 and the 208 rollover [S2][S18]; default `Permission.All` and the permission enum [S48][S49]; no IP whitelist; no amend/batch/dead-man/cancel-by-client-id/withdraw endpoints in the index [S3]; TIF and STP enums [S4]; uint24/uint32 bounds [S4]; cancel uses `resting_order_id` in the hash [S5]; per-market cancel-all [S6]; 500 vs 200 req/10 s conflict, WS 10 req/s, TX quota and headers [S1][S47]; rate-limit error codes (live) [S75]; 5-min `/v1/markets` cache and field list [S10]; orderbook 50/250 [S11]; candle intervals incl. silent 1m fallback (re-probed live) [S75]; WS heartbeat, reconnect, snapshot-before-ack, `type:"subscribed"` on errors, unknown market ids [S32][S33][S36][S38]; fee tiers [S53]; funding formula and hourly interval (live spacing re-checked: 3,599–3,601 s) [S54][S75]; latency bumps and the 23/8/26 note [S58]; maintenance post-only [S59]; gated mainnet [S64][S65]; chain ids, RPCs, 900 ms block time [S68][S69][S83]; market ids/ticks/leverage drift (live) [S75]; RIP-1 Draft and owner/manager model [S62]; no official SDK repo, `risex-subaccounts` 404 [S74]; ccxt has no RISEx [S73]; `risex` 0.10.0 / `risex-client` 0.1.11 metadata and warnings [S71][S72]; XLP incident reporting (still secondary-only) [S76][S77].

**Corrected:**
- **Testnet WS URL:** the doc gave only `wss://ws.testnet.rise.trade/ws`. It returned HTTP 525 on 4 attempts; the official WS-auth page and JS example use `wss://api.testnet.rise.trade/ws/` (trailing slash required), which worked [S34][S78][S79]. Updated Environments, Verdict, adapter plan, gotchas.
- **`ttl_units` unit:** was "Not documented". The Perp contract interface documents it as **5-minute units** [S50]. Updated Trading, adapter plan and open question 3.
- **Gas:** was "Who pays the gas for orders is UNVERIFIED". The integration guide says the server builds the transaction and pays the gas [S2][S29].
- **WS channels:** `ticker` does not exist (live "invalid channel"); `expected_funding_rate` exists, is public and sends an `estimated_rate` (observed); `account` exists and needs auth (observed). Marked the undocumented parts **UNVERIFIED** [S78].
- **Private channel auth:** the docs say `orders`/`positions` require auth, but unauthenticated subscriptions were accepted and streamed every account's orders/positions. Added to Verdict, the WS table, the adapter plan (sender check) and gotchas [S78].
- **Testnet duplicates:** "three `AAVE/USDC` rows" → **four** (ids 10, 32, 33, 34). Added that testnet's deprecated DOGE row is `active=true, unlocked=false`, so mapping must check both flags [S75].
- **`base_asset_symbol`** is `"SOL/USDC"` live, not `"SOL"` as the schema example says [S75].
- **SDK status:** added that the developer reference calls `risex-client` "our own SDK" while the product docs call it unofficial and not endorsed; added release dates and maintainer [S2][S45][S72].
- **Candle docs:** the docs do give example labels (`1m, 5m, 15m, 1h, 1d, 1w`) in the response schema; the earlier "no enum" wording was tightened [S13].
- **Session-key status conflict:** added that the REST pages also say Revoked = 2 [S17].
- **API Trader tier:** comes from a "review of your trading" and also brings unspecified higher rate limits [S66].

**Added (important gaps):** machine-readable maintenance status in `/v1/system/config` [S15]; market orders must use IOC/FOK and `price_ticks` is their slippage bound [S2]; reduce-only market mode leaves FOK/IOC unaffected [S10]; 1 h stale-oracle order block [S61]; undocumented max-open-orders error `E0210` [S75]; maintenance error `E0705` [S75]; `fee_bps` is per million [S8][S39]; composite `order_id` and `resting_order_id` described two ways [S4][S5][S7]; no server-side `client_order_id` filter [S7][S8]; venue TP/SL needs the OperatorHub delegation and is stored off-chain, plus its own cancel-all [S20][S30][S56][S81]; allowance revoke via `lockdownAllowance` [S20]; session key can sign JWT Login (EOA case UNVERIFIED) [S19]; transfer-history endpoint [S80]; "sign with anchor+1" nonce advice [S2]; RWA priced in USDT [S52]; `stop_type` trap [S39]; liquidation fee and 30-day tier hold [S66].

**Removed:** the claim that a `ticker` WS channel might exist (observed invalid). Nothing else was found to be invented.

**Still UNVERIFIED:** whether removing `MoveFund` makes a signer trade-only; maximum signer expiry; GTT TTL start point; price-band behaviour; daily API quota and max open orders values; meaning of `expected_funding_rate`/`account` payloads; whether `wss://ws.testnet.rise.trade/ws` outage is temporary; API origin location and real ack latency; security incident details (secondary sources only).

### Pass 2 — 2026-10-10 (independent re-check)

**Method:**
- Re-downloaded all **123** developer.rise.trade reference pages as raw Markdown (Pass 1 read 49 of them), plus `llms.txt` and docs.risechain.com `llms-full.txt`. All Pass 1 pages and both dumps were **byte-identical** to the 2026-10-09 copies, so the docs did not change overnight.
- Re-read every safety-relevant claim against the page it cites.
- Repeated the anonymous live checks: REST `GET`s on mainnet and testnet, WS handshakes and read-only subscriptions. We printed only counts and shapes, never account addresses.
- Re-fetched PyPI, npm, ccxt and GitHub metadata, and re-searched the security incident.
- No keys, signatures or orders were used.

**Confirmed against the cited source:**
- Verdict basis.
- Auth: EIP-712 domain and `VerifyWitness` with router `target`; base64 permits vs hex setup signatures; two-signature signer registration; 0–207 nonce range and the 208 rollover; "sign with anchor+1"; default `Permission.All`; enable/disable permission signers; no IP whitelist [S2][S4][S17][S18][S48][S49].
- Trading: TIF, STP and order-type enums; uint24/uint32 bounds; `client_order_id` as a uint64 string; post-only and reduce-only semantics; GTT `ttlUnits` in 5-minute units; cancel signs `resting_order_id`; per-market cancel-all [S4][S5][S6][S50][S55].
- Endpoint gaps: no amend, batch, dead-man, withdraw or permission endpoint in the full 123-page index [S3].
- Rate limits: 500 vs 200 req/10 s; WS 10 req/s; TX quota, penalty and headers. All rate-limit error codes match live [S1][S47][S75].
- `/v1/markets`: field list, 5-min cache, flags [S10].
- WS: heartbeat, reconnect, envelopes, checksum algorithm, oracle in wei, unknown ids accepted [S32][S33][S36][S38].
- Fees, funding formula, latency bumps (incl. the 23/8/26 note), maintenance, margining, TP/SL delegation [S53][S54][S56][S58][S59][S60].
- Venue facts: gated mainnet; RIP-1 Draft and V1.1 roadmap; chain ids, RPCs, 900 ms block time; deposit/withdrawal facts [S62]–[S69][S83].
- Live data: market ids/ticks/leverage drift; candle fallback (re-probed); hourly funding = 3,600 blocks [S75].
- Packages: `risex` 0.10.0 (MIT, Beta, its full smoke run places real orders), `risex-client` 0.1.11 ("[UNOFFICIAL - NOT PRODUCTION READY]", maintainer `smoothbot`), ccxt 4.5.85 without RISEx, no official SDK repo, `risex-subaccounts` 404 [S71]–[S74].

**Corrected:**
- **Contract addresses:** "the live mainnet `stork` differs from the docs' `RISExStork`" was a misreading. The config's `stork` is documented as the *third-party* Stork contract (same address on both networks), not RISEx's adapter. More mainnet addresses match the docs than listed. On testnet, *every* RISEx address in the docs table differs from live, not just Auth/USDC/Oracle [S15][S51][S75].
- **WS private-channel auth:** the doc said auth was simply "required" for `orders`/`positions`. The connection page itself says auth only "pins the stream to your own account" on `orders`, `positions` and `funding`. This is a documentation conflict, not just an observed leak. `funding` was "not tested"; it also accepts unauthenticated subscriptions (observed) [S32][S35][S78].
- **Re-subscribe "conflict":** tested live. `orderbook` merges and `oracle` replaces, so both pages are right for their own channel [S35][S36][S78].
- **Market orders:** GTT is rejected as well as GTC (common-errors table) [S2].
- **Order ack timing:** "comes back after the transaction is mined" is not stated on the place page. It is now marked as an inference from `block_number`/`sc_order_id` in the response. Cancels *are* documented to wait for the receipt [S4][S5].
- **Min notional:** "roughly $10" was too tidy. Today's minimums range from about $9.6 (TAO) to $16.8 (AAVE) [S75].
- **Deprecated rows:** the mainnet deprecated DOGE row has the opposite flags to testnet's (`active=false, unlocked=true`) [S75].
- **Candle label:** the `interval` label is per candle, not a single response field [S13][S75].

**Added (important gaps):**
- `GET /v1/auth/session-key-status` has no expiry. The expiry and permissions are readable on-chain via `sessionKeys()` / `hasPermission()` [S49][S84].
- Public `GET /v1/auth/allowance-status`, to detect a standing OperatorHub delegation [S85].
- `GET /v1/tx/{tx_hash}`, to reconcile timed-out actions [S86].
- `GET /v1/orders/tpsl`, `POST /v1/orders/tpsl/cancel`, and TP/SL cancel-all skipping triggered orders [S81][S87].
- TP/SL TIF rules (no FOK; market TP/SL must be IOC) [S30].
- `POST /v1/account/isolated-margin` [S2]; leverage capped by market max [S50].
- `no_retry` is labelled "Internal" [S4].
- EIP-712 type-string conflict between the contract docs and the integration guide [S2][S49].
- REST `maker_side` is a string, WS a number [S12][S37].
- Positions snapshot is mostly flat rows; stale `maintenance_time` [S75][S78].
- Testnet min-size drift (LIT 7.5 vs 3; BTC 0.0001 vs 0.00015) [S75].
- Incident details from a second secondary source [S88].

**Removed:** nothing invented was found in this pass.

**Still UNVERIFIED after Pass 2:**
- Whether removing `MoveFund` (or a `Perps`-only signer) makes a key trade-only, and how `All` is encoded in `permissionBitmap`.
- Maximum signer expiry.
- GTT TTL start point.
- Price-band behaviour.
- Daily API quota and max open orders.
- `expected_funding_rate` units.
- Merge/replace semantics of the other WS channels.
- Whether `makers` combines with auth.
- Whether the testnet `ws.testnet…` outage is permanent.
- API origin location and real ack latency.
- Security incident details (secondary sources only; the cited RISEx X post was not readable).
