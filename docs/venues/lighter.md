# Lighter — API research

> Researched 2026-10-09 for Phase 1. Every trading-safety claim cites a source; anything not confirmed in official docs is marked **UNVERIFIED**.

"Official docs" here means `apidocs.lighter.xyz` (the developer/API docs), `docs.lighter.xyz` (the product docs), and the official `elliottech/*` GitHub repos. Some values were also read from the **live public REST/WebSocket API** on 2026-10-09 (no keys, read-only). Those are labelled *(observed live)*. They are real, but they are a snapshot and can change. Behaviour seen only in SDK or ccxt **source code** is labelled *(SDK source)* / *(ccxt source)*: it is real code, but not a documented exchange guarantee.

This file was independently fact-checked on 2026-10-09 and again on 2026-10-10 (second pass: every official page re-downloaded and diffed, safety claims re-read at source, live public API re-probed). See the **Verification log** at the end for what was checked and what changed.

---

## Verdict — usable public trading API? **full**

Lighter has a complete, documented public API for trading. Market data comes over REST and WebSocket and needs no keys. Trading works through **signed transactions** sent over REST (`POST /api/v1/sendTx`, `sendTxBatch`) or over WebSocket (`jsonapi/sendtx`). The supported actions are: create, modify, cancel, cancel-all (including a **scheduled** cancel-all that works as a dead-man switch), batch, leverage and margin, sub-accounts and transfers. Spot markets such as `LIT/USDC` are traded through the same API. There is a testnet with its own chain ID. Signing is done by an official native signer library that ships inside the official Python SDK (`lighter-sdk`), so we never write cryptography ourselves.

Four things limit how we can use it:
1. **Standard (free, 0-fee) accounts are capped at 60 requests/minute, including `sendTx`**, and taker orders **and cancels/modifies** there have a 300 ms speed bump.
2. **API keys have no per-key "withdrawals disabled" switch and no documented IP whitelist.** An API key alone can request a secure withdrawal (only to the owner's own L1 address). Only "Premium" accounts can create maker-only keys.
3. **Market IDs differ between mainnet and testnet, and the ranges overlap** (e.g. `4097` is SOL perp on testnet but a different perp on mainnet).
4. **ccxt is not safe to use for Lighter** with our key rule (it wants the L1 key and adds a builder fee by default on Plus/Premium; see SDK / ccxt support).

None of these block the project. They shape the adapter design (see the Adapter plan below).
Sources: [get-started](https://apidocs.lighter.xyz/docs/get-started), [trading](https://apidocs.lighter.xyz/docs/trading), [rate-limits](https://apidocs.lighter.xyz/docs/rate-limits), [account-types](https://apidocs.lighter.xyz/docs/account-types), [api-keys](https://apidocs.lighter.xyz/docs/api-keys), [wasm-signer](https://apidocs.lighter.xyz/docs/wasm-signer).

---

## Official sources

| What | URL |
|---|---|
| API / developer docs (start page) | https://apidocs.lighter.xyz/docs/get-started |
| Full API docs page index (machine-readable) | https://apidocs.lighter.xyz/llms.txt. Any page can be read as Markdown by appending `.md` |
| REST API reference | https://apidocs.lighter.xyz/reference |
| OpenAPI spec (main API) | https://apidocs.lighter.xyz/openapi/page.json |
| OpenAPI spec (explorer API) | https://apidocs.lighter.xyz/openapi/explorer%20endpoints.json |
| WebSocket reference | https://apidocs.lighter.xyz/docs/websocket-reference |
| Official "AGENTS.md" integration rules | https://apidocs.lighter.xyz/docs/agent-instructions |
| Product docs (fees, funding, order types, contract specs) | https://docs.lighter.xyz/ (index: https://docs.lighter.xyz/llms.txt; `.md` suffix also works) |
| Python SDK (official) | https://github.com/elliottech/lighter-python (PyPI: `lighter-sdk`) |
| Go SDK + signer source (official) | https://github.com/elliottech/lighter-go |
| TypeScript reference client (official, **not a signer**) | https://github.com/elliottech/lighter-ts |
| Status | **No status page documented.** There is a status **endpoint**: `GET /` on the REST base returns `{"status":200,"network_id":1,"timestamp":…}` ([status ref](https://apidocs.lighter.xyz/reference/status); *observed live* on mainnet and testnet). Testnet also answers `network_id: 1`, so this field **cannot** be used to tell mainnet from testnet *(observed live 2026-10-10)* |
| Changelog | **Not documented** as a page. API updates are announced on Telegram (https://t.me/+4OylVDvI0z9lZDFk; the product docs also link https://t.me/lighter_api_updates) and in Discord `#api-updates` (https://discord.gg/lighterxyz) ([repos](https://apidocs.lighter.xyz/docs/repos), [product api page](https://docs.lighter.xyz/trading/api)). An `announcement` REST operation also exists ([llms index](https://apidocs.lighter.xyz/llms.txt)) |
| Support | Discord `#support` ([repos](https://apidocs.lighter.xyz/docs/repos)) |

Separate exchange, **out of scope**: "Lighter on Robinhood Chain" has its own endpoint (`api.rh.lighter.xyz`), chain ID `466324` and docs (https://apidocs.rh.lighter.xyz) ([environments](https://apidocs.lighter.xyz/docs/environments), [lighter-rh](https://apidocs.lighter.xyz/docs/lighter-rh)). Its **testnet** (`api.rh-testnet.lighter.xyz`) also signs with chain ID **`300`**, the same as Lighter testnet ([lighter-rh](https://apidocs.lighter.xyz/docs/lighter-rh); the SDK maps both to 300 in [signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py)), so the chain ID alone does not identify the environment. Always pair it with the exact base URL.

---

## Products & symbols

- **Perpetuals** (USDC-settled). Besides crypto, these include RWA, stock, commodity, FX and pre-IPO/pre-market markets. **Spot** markets are quoted in USDC ([orderBookDetails ref](https://apidocs.lighter.xyz/reference/orderbookdetails), [contract-specifications](https://docs.lighter.xyz/trading/contract-specifications), [funding](https://docs.lighter.xyz/trading/funding)).
- **Markets are identified by an integer `market_id`** (int16 in the OpenAPI spec), not by symbol. Every order, cancel and channel uses `market_id`. `GET /api/v1/orderBookDetails` returns two arrays: `order_book_details` (perps) and `spot_order_book_details` (spot). Each entry has `symbol`, `market_id`, `market_type` (`perp`/`spot`) and `status` (`active`/`inactive`). The endpoint takes `filter=all|spot|perp` and an optional `market_id` (default 255 = all) ([orderBookDetails ref](https://apidocs.lighter.xyz/reference/orderbookdetails)).
- The docs say to load market IDs from `orderBookDetails` at startup, refresh them periodically ("new markets are listed regularly"), and **never hard-code them** other than in tests ([market-data](https://apidocs.lighter.xyz/docs/market-data), [production-checklist](https://apidocs.lighter.xyz/docs/production-checklist)).
- **Native symbol format** *(observed live)*:
  - Perp: bare base asset, e.g. `ETH`, `BTC`, `SOL`, `1000PEPE`, `XAU`, `NVDA`.
  - Spot: `BASE/QUOTE`, e.g. `ETH/USDC`, `LIT/USDC`, and also names like `rhQQQ/USDC`.
- **Mainnet IDs** *(observed live 2026-10-09)*: ETH perp `0` (also the docs example), BTC `1`, SOL `2`, 1000PEPE `4`. Spot: ETH/USDC `2048`, LIT/USDC `2049`, … up to `2058`. **Mainnet also has perps at `4095`–`4099`** (STONK, OURA, PRL, VARIATIONAL, DRV).
- **Testnet IDs** *(observed live)*: ETH perp `4095`, BTC `4096`, SOL `4097`, ETH/USDC spot `4098`, LIT/USDC spot `4099`.
- **Do not infer perp vs spot from the ID range.** On mainnet `4098` is a perp; on testnet `4098` is spot. Always use `market_type` *(observed live)*.

**Mapping to our normalised format**

| Lighter `market_type` | Lighter `symbol` | Ours | Rule |
|---|---|---|---|
| `perp` | `SOL` | `SOL-PERP` | `f"{symbol}-PERP"` |
| `perp` | `1000PEPE` | `1000PEPE-PERP` | Keep the `1000` prefix. Price and size are per 1000 tokens (price ≈ 0.0039 *observed live*). Cross-venue arb must normalise contract size (see Gotchas) |
| `spot` | `LIT/USDC` | `LIT/USDC` | Identical |

Build the map `(env, normalised_symbol) -> (market_id, market_type)` at `connect()` from `orderBookDetails` for **that** environment. Never share it between mainnet and testnet.

---

## Environments

| | Mainnet | Testnet |
|---|---|---|
| REST base | `https://mainnet.zklighter.elliot.ai` (prefix `/api/v1/`) | `https://testnet.zklighter.elliot.ai` (prefix `/api/v1/`) |
| WebSocket | `wss://mainnet.zklighter.elliot.ai/stream` | `wss://testnet.zklighter.elliot.ai/stream` |
| Read-only WS (for "restricted regions", market data only) | `wss://mainnet.zklighter.elliot.ai/stream?readonly=true` | — |
| Signing chain ID | `304` | `300` |
| Web app | app.lighter.xyz | testnet.app.lighter.xyz |
| Explorer API | `https://explorer.elliot.ai/api/` (mainnet only) | — |
| Deposit bridge API | `https://bridge.lighter.xyz` | — |
| Ethereum contract | `0x3B4D794a66304F130a4Db8F2551B0070dfCf5ca7` | — |
| Rate limits | See Rate limits | **Not documented** (the rate-limit page names only the mainnet base URL) |

Source: [environments](https://apidocs.lighter.xyz/docs/environments). "A transaction signed for `304` will be rejected by testnet, and vice versa" ([environments](https://apidocs.lighter.xyz/docs/environments), [troubleshooting](https://apidocs.lighter.xyz/docs/troubleshooting)). The official agent rules say to default to testnet in examples and tests ([agent-instructions](https://apidocs.lighter.xyz/docs/agent-instructions)).

**Testnet markets** *(observed live 2026-10-09)*: only 3 perps (ETH, BTC, SOL) and 2 spot markets (ETH/USDC, LIT/USDC). Testnet minimums differ from mainnet (e.g. SOL `min_base_amount` 0.050 vs 0.055).

**Testnet funds:** the API docs do **not** describe a faucet ("Not documented"). The official Python SDK examples README says: "Go to https://testnet.app.lighter.xyz/ and connect a wallet to receive $500" ([lighter-python examples README](https://github.com/elliottech/lighter-python/blob/main/examples/README.md)). **UNVERIFIED** whether this still works today; no other official source was found.

---

## Authentication

**Identity model**
- **L1 address:** an Ethereum wallet. It owns everything. The master account is created by the first credited deposit; there is no sign-up call ([core-concepts](https://apidocs.lighter.xyz/docs/core-concepts), [deposits-transfers-and-withdrawals](https://apidocs.lighter.xyz/docs/deposits-transfers-and-withdrawals)).
- **`account_index`:** an integer. Master accounts count up from 0, and indexes 0–2 are system accounts. Sub-accounts and pools count **down** from 2^48−2 = `281474976710654` (that top index is the LLP pool itself; each new sub-account or pool gets the next lower index, and a sub-account's index is not near its master's). To discover them, call `accountsByL1Address`, where `sub_accounts[0]` is the master ([core-concepts](https://apidocs.lighter.xyz/docs/core-concepts)).
- **`api_key_index`:** each account index has its own key slots `0–254`. **Indexes `0–3` are reserved for Lighter's web and mobile apps, so we use `4–254`.** `255` is a special "all keys" value, used only when querying `apikeys` ([api-keys](https://apidocs.lighter.xyz/docs/api-keys), [core-concepts](https://apidocs.lighter.xyz/docs/core-concepts), [get-started](https://apidocs.lighter.xyz/docs/get-started)). The SDK's own `system_setup.py` example uses index 3 ([system_setup.py](https://github.com/elliottech/lighter-python/blob/main/examples/system_setup.py)), which conflicts with the docs. Follow the docs.
- **Each API key is bound to exactly one account index** and has its **own nonce stream** ([core-concepts](https://apidocs.lighter.xyz/docs/core-concepts), [api-keys](https://apidocs.lighter.xyz/docs/api-keys)).

**Key type and signing**
- The API key is a Lighter-specific key pair, separate from the Ethereum key, generated locally (`GenerateAPIKey`). Generating one does **not** need the L1 key. **Registering** it (the `ChangePubKey` transaction) **always** needs an L1 signature via `personal_sign` over `messageToSign`, or an on-chain `changePubKey` call for multisig/smart wallets. Registering at an index **replaces** whatever key was there ([api-keys](https://apidocs.lighter.xyz/docs/api-keys), [wasm-signer](https://apidocs.lighter.xyz/docs/wasm-signer), [troubleshooting](https://apidocs.lighter.xyz/docs/troubleshooting)).
- Transactions are signed locally by the **official signer**, compiled from `lighter-go`. In `lighter-python` it is loaded via `ctypes` from `lighter/signers/` for darwin-amd64/arm64, linux-amd64/arm64 and windows-amd64; any other platform raises "Unsupported platform" ([signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py), [signers dir](https://github.com/elliottech/lighter-python/tree/main/lighter/signers)). It also exists as a WASM build. The docs treat the signer as a black box: the cryptographic scheme is **Not documented**.
- **Every signed tx needs a nonce.** The default rule is previous+1 per API key, read from `GET /api/v1/nextNonce?account_index=&api_key_index=`. A `SkipNonce` flag allows gaps (any `old < new < 2^47−1`). Nonces are capped at 2^48−1 ([core-concepts](https://apidocs.lighter.xyz/docs/core-concepts), [nextNonce ref](https://apidocs.lighter.xyz/reference/nextnonce)).

**Auth tokens (for private reads)**
- Needed for private REST endpoints (header `Authorization: <token>`, or the `auth` query parameter where documented) and private WS channels (an `"auth"` field in the subscribe message) ([api-keys](https://apidocs.lighter.xyz/docs/api-keys)).
- Format: `{expiry_unix}:{account_index}:{api_key_index}:{random_hex}`. Maximum lifetime is **8 h**. The Python `create_auth_token_with_expiry()` defaults to 10 min; the WASM `CreateAuthToken` with deadline 0 gives ~7 h. Refresh before expiry ([api-keys](https://apidocs.lighter.xyz/docs/api-keys), [get-started](https://apidocs.lighter.xyz/docs/get-started), [wasm-signer](https://apidocs.lighter.xyz/docs/wasm-signer), [signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py)).
- Authenticating a request makes it count against the L1 address instead of the IP ([api-keys](https://apidocs.lighter.xyz/docs/api-keys)).
- **Read-only tokens** `ro:{account_index}:{single|all}:{expiry_unix}:{random_hex}` can read but cannot trade or withdraw. `all` covers the master and its sub-accounts. They last from 1 day to 10 years. Creating one (`tokens/create`) costs **23,000 request weight**, so create once and store it ([api-keys](https://apidocs.lighter.xyz/docs/api-keys), [rate-limits](https://apidocs.lighter.xyz/docs/rate-limits)).

**Can keys be trade-only with withdrawals disabled? No.** This matters for Safety rule 5.
- An API key **alone** can: trade, cancel, modify, change leverage and margin, act on sub-accounts, make **secure withdrawals (only to the L1 address that created the account)**, and make **same-owner transfers** (master ↔ sub-accounts) ([api-keys](https://apidocs.lighter.xyz/docs/api-keys)). The WASM signer table confirms `Withdraw` "never" needs an L1 signature ([wasm-signer](https://apidocs.lighter.xyz/docs/wasm-signer)).
- An L1 signature is **required** for: `ChangePubKey`, transfers to a different owner (this includes **fast withdrawals**, which are a transfer to the LP account), and approving an integrator with non-zero fees ([api-keys](https://apidocs.lighter.xyz/docs/api-keys), [wasm-signer](https://apidocs.lighter.xyz/docs/wasm-signer), [deposits-transfers-and-withdrawals](https://apidocs.lighter.xyz/docs/deposits-transfers-and-withdrawals)).
- **No per-key "withdrawals disabled" permission is documented** ([api-keys](https://apidocs.lighter.xyz/docs/api-keys)).
- The closest restriction is **maker-only API keys**. Premium only, up to 251 per account index, set with `setMakerOnlyApiKeys` (the call **replaces** the whole list; `[]` clears it). They can **only** send post-only (ALO) orders, modify post-only orders, and cancel / cancel-all. Indexes 0–3 can't be maker-only, and changes have a 1 h cooldown ([api-keys](https://apidocs.lighter.xyz/docs/api-keys), [llms index](https://apidocs.lighter.xyz/llms.txt)). The docs say these keys are "restricted to 0ms speed bump transactions only" and then list only post-only orders, modifies of post-only orders, cancel and cancel-all. That wording implies a maker-only key **cannot** withdraw or transfer, but the docs never say so explicitly: **UNVERIFIED** (test on testnet before relying on it).
- Withdrawals are rate-capped: `L2Withdraw` is limited to 2/min and 3 per 2 h, shared across the L1 address's sub-accounts, and fast withdrawals to 10/h ([rate-limits](https://apidocs.lighter.xyz/docs/rate-limits)).

**IP whitelist: Not documented.** No IP allow-list for keys is documented ([api-keys](https://apidocs.lighter.xyz/docs/api-keys), [rate-limits](https://apidocs.lighter.xyz/docs/rate-limits)).

> **Our rule:** the VPS holds **only Lighter API private keys** (key index ≥ 4, one per workload per sub-account). It **never** holds the Ethereum L1 private key. Keys are registered once by the owner from their own wallet (`ChangePubKey`), outside the engine. Under that rule, a stolen API key can trade and can withdraw only to the owner's own L1 address. It cannot send funds to a third party. The residual risk is malicious trading, so keep per-sub-account balances small. Monitoring uses read-only tokens. This does **not** satisfy the spec's "withdrawals disabled, IP-whitelisted" requirement; the owner must accept that gap explicitly (see Open questions).

---

## Sub-accounts

- **Supported.** One L1 wallet can have several accounts. Each sub-account has its own `account_index`, balances, API key slots and nonces ([core-concepts](https://apidocs.lighter.xyz/docs/core-concepts), [api-keys](https://apidocs.lighter.xyz/docs/api-keys)).
- **How many:** **Standard 4, Plus 16, Premium 64** ([account-types](https://apidocs.lighter.xyz/docs/account-types)). On Standard they "cannot be deleted" ([trading-fees](https://docs.lighter.xyz/trading/trading-fees)). Sub-accounts share the master L1 address's tier ([account-types](https://apidocs.lighter.xyz/docs/account-types)).
- **Create:** the master signs `SignCreateSubAccount(skipNonce, nonce, apiKeyIndex, accountIndex)`, which is `client.create_sub_account()` in Python. Each sub-account then **needs its own registered API key**, which requires an L1 signature ([wasm-signer](https://apidocs.lighter.xyz/docs/wasm-signer), [priority-transactions](https://apidocs.lighter.xyz/docs/priority-transactions), [sub_account_create.py](https://github.com/elliottech/lighter-python/blob/main/examples/accounts/sub_account_create.py)). The `L2CreateSubAccount` tx type is limited to 2/min ([rate-limits](https://apidocs.lighter.xyz/docs/rate-limits)).
- **Selecting one per request:** there is no "sub-account header". Each signed tx carries `account_index` and `api_key_index`, and the key must be registered for that account index. Private reads take `account_index` plus an auth token. **In practice, use one `SignerClient` per sub-account** (`SignerClient(url, account_index, {api_key_index: private_key}, chain_id=…)`) ([signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py), [trading](https://apidocs.lighter.xyz/docs/trading)).
- **Funding a sub-account:** same-owner transfers need no L1 signature ([wasm-signer](https://apidocs.lighter.xyz/docs/wasm-signer)). A transfer can route perp↔spot (`fromRouteType`/`toRouteType`: 0 = perps, 1 = spot). Minimum transfer is **1 USDC equivalent**. The fee comes from `GET /api/v1/transferFeeInfo?account_index=&to_account_index=` (authenticated, weight 500); it is charged **on top** of the amount and **must match exactly**, so fetch it right before signing ([deposits-transfers-and-withdrawals](https://apidocs.lighter.xyz/docs/deposits-transfers-and-withdrawals), [production-checklist](https://apidocs.lighter.xyz/docs/production-checklist)). The SDK examples say "Transfers between subaccounts are free for all assets" ([examples README](https://github.com/elliottech/lighter-python/blob/main/examples/README.md)); that probably means `transferFeeInfo` returns 0 for same-owner transfers, but **UNVERIFIED**, so always pass the fetched value.

---

## Rate limits

**REST** (mainnet; budget per rolling minute). "These limits apply to both IP address and L1 address." "To bypass IP-based rate limits, clients can authenticate each request so that only L1-based rate limits apply" ([rate-limits](https://apidocs.lighter.xyz/docs/rate-limits)).

| Tier | REST budget (excl. sendTx) | `sendTx`/`sendTxBatch` |
|---|---|---|
| Standard (default, free) | **60 requests/min** (unweighted) | "Standard accounts are still bound to the 60 requests per minute limit" |
| Plus | 24,000 weighted/min | 4,000/min |
| Premium | 24,000 weighted/min | 4,000 to 57,600/min, depending on staked LIT (0 → 4,000; 1k → 5,000; 3k → 6,000; 10k → 7,000; 30k → 8,000; 100k → 12,000; 300k → 24,000; 500k → 57,600). Fee credits count as staked LIT |
| "Builder" accounts (free, apply in Discord) | 240,000 weighted/min for read-only endpoints | Standard limits apply |

- **Endpoint weights** ([rate-limits](https://apidocs.lighter.xyz/docs/rate-limits)):
  - 6: `sendTx`, `sendTxBatch`, `nextNonce`
  - 50: `publicPools`, `txFromL1TxHash`
  - 100: `accountActiveOrders`, `accountInactiveOrders`, `accountOrders`, `deposit/latest`
  - 120: `exchangeMetrics`
  - 150: `apikeys`
  - 200: `trades`
  - 300: **every other endpoint** (incl. `orderBookDetails`, `account`, `candles`, `fundings`)
  - 500: `transferFeeInfo`
  - 600: `recentTrades`
  - 3,000: `changeAccountTier`, `tokens/*`, `setAccountMetadata`, `notification/ack`, `createIntentAddress`, `fastwithdraw`, `referral/*`
  - 23,000: `tokens/create`
- On Standard, "whenever `{premium_weighted_requests}/{endpoint_weight} < {standard_requests}`, the former limit is going to be applied" (e.g. 8/min for `changeAccountTier`).
- For Plus and Premium, `sendTx` limits are checked **per L1 address only** (REST and WS combined), in a bucket **separate** from other endpoints: "getting rate-limited in one of the two buckets will not affect activity on the other."
- **Standard, inferred:** the separate-bucket rule is stated only for Plus/Premium, so on Standard REST reads and `sendTx` most likely share the single 60/min budget. **UNVERIFIED** (not stated explicitly), and whether sub-accounts share it is also not stated (see Open questions).
- **Volume quota** (enforced **only for Plus and Premium**): +1 unit per $2 of volume, new accounts start with 1,000, capped at 15,000,000, never expires. One free `sendTx` every 15 s. Consumed by `L2CreateOrder` (14), `L2CancelAllOrders` (16), `L2ModifyOrder` (17) and `L2CreateGroupedOrders` (28): one unit each (a grouped order = 1; a batch of n = n). **Single cancels (`L2CancelOrder`) do not consume quota; cancel-all does.** Pooled across sub-accounts. Remaining quota is reported in the response (`volume_quota_remaining`) ([volume-quota-program](https://apidocs.lighter.xyz/docs/volume-quota-program), [sendTx ref](https://apidocs.lighter.xyz/reference/sendtx)).
- **Per-tx-type limits** ("apply to all account types, otherwise `sendTx` limits apply") ([rate-limits](https://apidocs.lighter.xyz/docs/rate-limits)):
  - Default: 40/min
  - `L2Withdraw`: 2/min and 3 per 2 h (per L1 address)
  - `L2CreateSubAccount`, `L2CreatePublicPool`: 2/min
  - `L2UpdateLeverage`: 40/min
  - `L2ChangePubKey`: 300/min
  - `L2Transfer`: 120/min
  - `L2MintShares`, `L2UnstakeAssets`: 1 per 15 s
  - Fast withdrawals: 10/h
  - **Which tx types fall under "Default 40/min"** is not listed explicitly. The volume-quota page says only `L2CreateOrder` (14), `L2CancelAllOrders` (16), `L2ModifyOrder` (17) and `L2CreateGroupedOrders` (28) consume quota, and that "Other types of transactions has separate rate limits, see Transaction Type Limits". It also says "Cancels do not consume quota" ([volume-quota-program](https://apidocs.lighter.xyz/docs/volume-quota-program)). Read together, **single cancels (`L2CancelOrder`, 15) most likely fall under "Default: 40/min" on every tier**, while create, modify, cancel-all and grouped orders follow the `sendTx` limits. **UNVERIFIED** (an inference from two pages, not stated directly). Until it is tested on testnet: budget single cancels at ≤ 40/min per account, and use cancel-all (one tx per sub-account) for bulk cancels and the kill switch.
- **Open-order caps** ([rate-limits](https://apidocs.lighter.xyz/docs/rate-limits); errors 21717–21720 in [data-structures](https://apidocs.lighter.xyz/docs/data-structures-constants-and-errors)):

  | Tier | Active per account | Active per market | Pending\* per account | Pending\* per market |
  |---|---|---|---|---|
  | Standard | 250 | **30** | 50 | 10 |
  | Plus | 750 | 250 | 500 | 100 |
  | Premium | 1,500 | 1,000 | 1,000 | 100 |

  \*"Pending" means acknowledged but not yet in the book: TP/SL/TWAP orders (a TWAP counts as one).
- **Explorer API:** 90 weighted/min for all tiers ([rate-limits](https://apidocs.lighter.xyz/docs/rate-limits)).

**WebSocket** (per IP) ([rate-limits](https://apidocs.lighter.xyz/docs/rate-limits))
- Connections: 255, and 255 new connections per minute.
- Subscriptions: 500 per connection and 5,000 per IP.
- Unique accounts: 500 per connection and 5,000 per IP.
- **Client messages: 200/min**, and 50 in flight. `sendTx`/`sendTxBatch` over WS are excluded from these and follow the REST/sendTx limits.
- Maximum message size is 64 KB after decompression ([trading](https://apidocs.lighter.xyz/docs/trading)).

**On breach** ([rate-limits](https://apidocs.lighter.xyz/docs/rate-limits), [troubleshooting](https://apidocs.lighter.xyz/docs/troubleshooting)):
- HTTP **429 or 405**.
- WS may be **disconnected** for excessive messages.
- "When you're rate-limited on REST, WebSocket connections also get rate-limited, and vice versa."
- **Cooldown:** 60 s fixed if the firewall triggered it. If the API server triggered it, `weightOfEndpoint / (totalWeight/60)` (e.g. 750 ms for a weight-300 call on a 24,000 budget).
- Error codes: 23000 "Too Many Requests!", 23001 subscriptions, 23002 different accounts, 23003 connections, 23004 L2 withdrawals, 23005 fast withdrawals, 30009 WS messages, 30010 inflight, 21506 "too many pending txs" ([data-structures](https://apidocs.lighter.xyz/docs/data-structures-constants-and-errors)).
- **Testnet limits: Not documented.** Assume they are the same as mainnet.
- **No rate-limit headers are documented**, and none were present on a public REST response *(observed live)*. Track the remaining budget client-side.

---

## Market data (REST)

All are public and need no auth ([market-data](https://apidocs.lighter.xyz/docs/market-data)). Base URL: `https://{mainnet|testnet}.zklighter.elliot.ai`. Parameters below are from the per-endpoint OpenAPI snippets.

| Need | Endpoint | Key params / limits | Source |
|---|---|---|---|
| Instruments / metadata | `GET /api/v1/orderBookDetails` | `market_id` (default 255 = all), `filter=all\|spot\|perp`. Returns decimals, minimums, fees, margin fractions, funding params, mark/index, 24 h stats, `status`, `market_config` (incl. `trading_hours`, `hidden`, `force_reduce_only`) | [ref](https://apidocs.lighter.xyz/reference/orderbookdetails) |
| Instruments (lighter variant) | `GET /api/v1/orderBooks` | Same params. Description says **maker/taker fees are in percent** | [ref](https://apidocs.lighter.xyz/reference/orderbooks) |
| Order book | `GET /api/v1/orderBookOrders` | `market_id`, `limit` 1–250 (both required). Returns individual resting orders (`SimpleOrder`), **not** aggregated levels. `transaction_time` there is currently always 0 | [ref](https://apidocs.lighter.xyz/reference/orderbookorders), [timestamps](https://apidocs.lighter.xyz/docs/timestamps) |
| Recent public trades | `GET /api/v1/recentTrades` | `market_id`, `limit` 1–100. **Weight 600** (expensive) | [ref](https://apidocs.lighter.xyz/reference/recenttrades), [rate-limits](https://apidocs.lighter.xyz/docs/rate-limits) |
| Candles | `GET /api/v1/candles` | `market_id`, `resolution` ∈ **`1m 5m 15m 30m 1h 4h 12h 1d`**, `start_timestamp`, `end_timestamp` (ms), `count_back` (all required), optional `set_timestamp_to_end`, `merge_mark_price`. **Max 500 per call.** Fields `t o h l c v V i` (`v` = base vol, `V` = quote vol, `i` = last trade id); zero values are omitted | [ref](https://apidocs.lighter.xyz/reference/candles) |
| Mark-price candles | `GET /api/v1/markPriceCandles` | Same params as `candles` (no optional flags) | [ref](https://apidocs.lighter.xyz/reference/markpricecandles) |
| Funding history | `GET /api/v1/fundings` | `market_id`, `resolution` ∈ `1h 1d`, `start_timestamp`, `end_timestamp`, `count_back` (all required). **Max 750 per call.** Items: `timestamp`, `value`, `rate`, `direction`. *Observed live:* `timestamp` is in **seconds**, `rate` is unsigned (e.g. `"0.0039"`) and the sign is carried by `direction` (`"short"` when `market_stats.funding_rate` was `-0.0039`) | [ref](https://apidocs.lighter.xyz/reference/fundings) |
| Funding snapshot across venues | `GET /api/v1/funding-rates` | No params. Items: `market_id`, `exchange` ∈ `binance, bybit, hyperliquid, lighter`, `symbol`, `rate`. "For real-time funding rates, use the market_stats WebSocket channel." Whether these are current or predicted is **Not documented** | [ref](https://apidocs.lighter.xyz/reference/funding-rates) |
| Current funding / mark / index | WS `market_stats` (below), or `mark_price`/`index_price` in `orderBookDetails` | — | [websocket-reference](https://apidocs.lighter.xyz/docs/websocket-reference) |
| Exchange 24 h stats | `GET /api/v1/exchangeStats` | No params | [ref](https://apidocs.lighter.xyz/reference/exchangestats) |
| Health | `GET /` | Returns `status`, `network_id`, `timestamp` (s) | [status ref](https://apidocs.lighter.xyz/reference/status) |
| Bulk history | `export` (CSV per account index: up to 12 months of trades, or up to 3 months of funding payments), `export_historicalTrades` (global Parquet via presigned S3; needs a one-time in-exchange 100 LIT `L2Transfer`) | — | [historical-data](https://apidocs.lighter.xyz/docs/historical-data), [llms index](https://apidocs.lighter.xyz/llms.txt) |

**Our UI timeframes vs Lighter:** `1m 15m 1h 4h 12h 1d` are native. **`3d` and `1w` are not**, so resample them from `1d`.

---

## Market data (WebSocket)

Endpoint: `wss://{mainnet|testnet}.zklighter.elliot.ai/stream` ([websocket-reference](https://apidocs.lighter.xyz/docs/websocket-reference)). On connect the server sends `{"type":"connected"}` *(observed live; also handled in the SDK `WsClient`)*.

**Subscribe / unsubscribe**
```json
{ "type": "subscribe",   "channel": "order_book/2" }
{ "type": "subscribe",   "channel": "account_all_orders/{ACCOUNT_ID}", "auth": "{AUTH_TOKEN}" }
{ "type": "unsubscribe", "channel": "order_book/2" }
```
The subscribe channel uses `/`. Responses report it with `:` (e.g. `order_book:2`). A failed subscribe returns an error object, e.g. `{"error":{"code":30004,"message":"Failed to fetch "}}` *(observed live for `market_stats/2049`, a spot ID)*.

**Public channels** ([websocket-reference](https://apidocs.lighter.xyz/docs/websocket-reference), [market-data](https://apidocs.lighter.xyz/docs/market-data))

| Subscribe channel | Message `type` | Notes |
|---|---|---|
| `order_book/{MARKET_INDEX}` | `subscribed/order_book` (snapshot), then `update/order_book` | **Full snapshot on subscribe, then only changed levels, batched every 50 ms.** Levels are `{price, size}` strings; `size` is the new total and `"0"` removes the level. No depth parameter is documented. *Observed live:* the snapshot carried the whole book (SOL perp: 404 asks / 430 bids; LIT/USDC spot: 2,255 asks / 773 bids), and works for spot IDs |
| `ticker/{MARKET_INDEX}` | `subscribed/ticker`, `update/ticker` | **Best bid/offer** (`a`, `b` with price+size), "triggered on every nonce update"; carries `nonce`. Works for spot *(observed live)* |
| `trade/{MARKET_INDEX}` | `subscribed/trade`, `update/trade` | `trades[]` and `liquidation_trades[]`, plus `nonce`. *Observed live:* the subscribe message carries the last 50 trades, so dedupe by `trade_id` after a reconnect |
| `market_stats/{MARKET_INDEX}` or `market_stats/all` | `subscribed/market_stats`, `update/market_stats` | `index_price`, `mark_price`, `mid_price`, `best_bid_price`, `best_ask_price`, `open_interest`, `last_trade_price`, **`current_funding_rate`** ("an estimation of the upcoming funding payment"), **`funding_rate`** ("the last funding payment that occurred (at `funding_timestamp`)"), `funding_timestamp` (ms), `funding_clamp_*`, `base_interest_rate`, `premium` (percent), daily stats. **Perps only**: "To fetch stats for spot markets, use spot_market_stats" |
| `spot_market_stats/{MARKET_INDEX}` or `spot_market_stats/all` | `update/spot_market_stats` | Spot equivalent (index, mid, last, daily stats) |
| `candle/{market_id}/{resolution}` | `subscribed/candle`, `update/candle` | Same 8 resolutions as REST. Subscribe returns the live candle; updates batched every 500 ms; on rollover `candles[]` can hold 2 (oldest = just closed). Works for spot *(observed live)* |
| `mark_price_candle/{market_id}/{resolution}` | `subscribed/…`, `update/mark_price_candle` | Mark-price OHLC plus `sc` (sample count) |
| `height` | `update/height` | Chain height. Useful as a liveness tick |

**Heartbeat:** send at least one frame every **2 minutes** (a WS ping frame or any app message), or the server closes the connection. `{"type":"ping"}` returns `{"type":"pong"}`. `permessage-deflate` is supported. Slow readers "may be disconnected more aggressively". Zero-downtime deployments can drop connections, so auto-reconnect and resubscribe ([websocket-reference](https://apidocs.lighter.xyz/docs/websocket-reference), [rate-limits](https://apidocs.lighter.xyz/docs/rate-limits), [troubleshooting](https://apidocs.lighter.xyz/docs/troubleshooting): "Send pings every ~60 s"). *(SDK source)* The official `WsClient` also answers server messages of type `ping` with `pong`, and handles a `shutdown` message carrying `close_in_ms` ([ws_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/ws_client.py)); neither is in the WS reference, so treat them as **UNVERIFIED** but handle them.

**Sequence numbers and resync (order book)**
- The payload carries `nonce`, `begin_nonce`, `offset` and `last_updated_at` (µs).
- **Continuity rule:** each update's `begin_nonce` must equal the previous message's `nonce`. On mismatch, **unsubscribe and resubscribe** to get a fresh snapshot. *Observed live:* the snapshot has `begin_nonce: 0`, and the first update's `begin_nonce` equals the snapshot's `nonce`.
- **Do not use `offset`.** It is tied to the API server and can jump on reconnect.
- Continuity is not freshness: also watch the age of the last message.

Sources: [market-data](https://apidocs.lighter.xyz/docs/market-data), [websocket-reference](https://apidocs.lighter.xyz/docs/websocket-reference), [timestamps](https://apidocs.lighter.xyz/docs/timestamps).

`ticker`, `trade` and `account_orders` also carry `nonce`, but **gap rules for them are Not documented**.

**Sending transactions over WS:**
- Single tx: `{"type":"jsonapi/sendtx","data":{"id":"…","tx_type":14,"tx_info":{…}}}`.
- Batch: `jsonapi/sendtxbatch` with `tx_types`/`tx_infos`. The WS reference says "up to 15 transactions"; the trading page says max 50 (64 KB message limit).
- The response may include `tx_hash` and `predicted_execution_time_ms`. This is **not** an execution confirmation.

Sources: [websocket-reference](https://apidocs.lighter.xyz/docs/websocket-reference), [trading](https://apidocs.lighter.xyz/docs/trading), [timestamps](https://apidocs.lighter.xyz/docs/timestamps).

---

## Trading

Everything is a **signed transaction** sent as form-urlencoded `tx_type` + `tx_info`. A `code: 200` from `sendTx` means **accepted, not executed**: the sequencer can still reject the tx or cancel the order. Confirm via WS `account_orders/{market}/{account}`, `account_all_orders`, `account_tx`, or `GET /api/v1/tx?by=hash&value=<tx_hash>` ([core-concepts](https://apidocs.lighter.xyz/docs/core-concepts), [troubleshooting](https://apidocs.lighter.xyz/docs/troubleshooting), [trading](https://apidocs.lighter.xyz/docs/trading)).

`sendTx` also has an optional `price_protection` boolean whose OpenAPI **default is `true`**; its semantics are **Not documented**. The Python SDK's `send_tx` does not pass it, so the server default applies ([sendTx ref](https://apidocs.lighter.xyz/reference/sendtx), [signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py)).

**Order fields** ([trading](https://apidocs.lighter.xyz/docs/trading), [wasm-signer](https://apidocs.lighter.xyz/docs/wasm-signer), [signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py))
- `market_index`: the integer ID.
- `client_order_index`: **uint48 (max 2^48−1), unique across all markets.**
- `base_amount`: integer = size × 10^`size_decimals`.
- `price`: integer = price × 10^`price_decimals`. For takers, this is the **worst acceptable price**.
- `is_ask`: 0 = buy, 1 = sell.
- `order_type`, `time_in_force`, `reduce_only`, `trigger_price`.
- `order_expiry`: Unix **ms**, **5 min to 30 days ahead**, or `0` for IOC. The SDK default `-1` means "28-day expiry". An `ExpiredAt` less than ~5 s away is rejected by the API server ([core-concepts](https://apidocs.lighter.xyz/docs/core-concepts)).
- Self-trade modes; integrator (partner) fee fields (we leave them 0).

| Feature | Lighter | Source |
|---|---|---|
| **Order types** | `0` limit, `1` market, `2` stop-loss, `3` stop-loss-limit, `4` take-profit, `5` take-profit-limit, `6` TWAP (7 TWAP sub-order and 8 liquidation are internal) | [trading](https://apidocs.lighter.xyz/docs/trading), [signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py) |
| **TIF** | `0` IOC, `1` good-till-time (GTT), **`2` post-only** | same |
| **Post-only behaviour** | A post-only order that would cross is **cancelled** (order status `5 CanceledOrder_PostOnly`, REST/WS string `canceled-post-only`). It is a *successful* tx and consumes the nonce; `sendTx` still returns 200 | [order-types](https://docs.lighter.xyz/trading/order-types-and-matching), [core-concepts](https://apidocs.lighter.xyz/docs/core-concepts), [data-structures](https://apidocs.lighter.xyz/docs/data-structures-constants-and-errors) |
| **Reduce-only** | `reduce_only=1`. If larger than the position, the order fills partially and the remainder is cancelled. Errors: 21732 "reduce only increases position", 21738 "invalid reduce only direction", 21740 "invalid reduce only mode"; status 6 | [order-types](https://docs.lighter.xyz/trading/order-types-and-matching), [data-structures](https://apidocs.lighter.xyz/docs/data-structures-constants-and-errors) |
| **Client order IDs** | `client_order_index` uint48, unique across all markets. A duplicate of a still-open order is rejected while the sequencer applies it (21728 "client order index already exists"; nonce consumed). Not protected once the first order is filled/cancelled | [trading](https://apidocs.lighter.xyz/docs/trading), [core-concepts](https://apidocs.lighter.xyz/docs/core-concepts) |
| **Amend** | **Supported**: `modify_order(market_index, order_index, base_amount, price, trigger_price, …, order_version=…)`. Optional `order_version` must be strictly greater than the stored one, otherwise 21751 `AppErrInvalidOrderOrderVersion` | [trading](https://apidocs.lighter.xyz/docs/trading), [signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py) |
| **Cancel** | `cancel_order(market_index, order_index)`. Docs: "When cancelling, you may see `order_index` instead of `client_order_index` as an argument – you can use the same value." For orders placed from the front-end (`client_order_index` 0) the docs say to use "`trade_id` (assigned by the exchange)". The SDK and WASM signatures name this argument `order_index`/`orderIndex`, so the docs most likely mean the exchange's `order_index`; **UNVERIFIED**. Our engine always sets its own `client_order_index`, so this only matters for orders the owner places by hand. Single cancels may be capped at **40/min** (see Rate limits) | [trading](https://apidocs.lighter.xyz/docs/trading), [signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py) |
| **Cancel-all** | `cancel_all_orders(time_in_force, timestamp_ms, cancel_all_market_index=255)`. TIF `0` immediate, `1` **scheduled** (at `timestamp_ms`), `2` **abort** a scheduled one. `255` = all markets. "Per-market cancel must be immediate." Errors: 21712 "account has a queued cancel all orders request", 21713 invalid TIF, 21714 "invalid cancel all time" | [wasm-signer](https://apidocs.lighter.xyz/docs/wasm-signer), [trading](https://apidocs.lighter.xyz/docs/trading), [data-structures](https://apidocs.lighter.xyz/docs/data-structures-constants-and-errors) |
| **Dead-man switch** | **Scheduled cancel-all + Abort** is the mechanism (the error list even contains 21122 "dead man's switch should be triggered"; `/account` exposes a `cancel_all_time` field we can read back to confirm it is armed). Min/max horizon and re-scheduling semantics are **Not documented**; *(ccxt source)* ccxt's `cancelAllOrdersAfter` only allows 5 min to 15 days (**UNVERIFIED** as an exchange rule). On-chain fallback: the Ethereum contract `0x3B4D794a66304F130a4Db8F2551B0070dfCf5ca7` exposes `cancelAllOrders` as a priority transaction, plus `createOrder` for **reduce-only IOC** orders (an emergency flatten). The docs say "Everything here works even if Lighter's API is unavailable". These need the L1 wallet and gas, so they are manual, owner-only steps | [wasm-signer](https://apidocs.lighter.xyz/docs/wasm-signer), [data-structures](https://apidocs.lighter.xyz/docs/data-structures-constants-and-errors), [account ref](https://apidocs.lighter.xyz/reference/account-1), [priority-transactions](https://apidocs.lighter.xyz/docs/priority-transactions), [ccxt lighter.py](https://github.com/ccxt/ccxt/blob/master/python/ccxt/lighter.py) |
| **Cancel-on-disconnect** | **Not documented** | — |
| **Batch** | `sendTxBatch` (REST) / `jsonapi/sendtxbatch` (WS). Trading page: up to 50 txs; REST bodies above ~15 orders may be rejected at the CDN, so use WS for more. The WS reference says up to 15. All txs must share the same account and API key with consecutive nonces (21105 otherwise). The batch waits for its slowest speed bump. **Use ≤15** until tested | [trading](https://apidocs.lighter.xyz/docs/trading), [websocket-reference](https://apidocs.lighter.xyz/docs/websocket-reference), [troubleshooting](https://apidocs.lighter.xyz/docs/troubleshooting) |
| **Grouped orders** | OTO (1), OCO (2), OTOCO (3) via `SignCreateGroupedOrders`. Counts as one tx for quota | [trading](https://apidocs.lighter.xyz/docs/trading) |
| **Market orders** | Type 1 + IOC, `order_expiry=0`, `price` = worst acceptable (e.g. best ask × 1.01). The unfilled rest is cancelled. Taker/IOC/TWAP orders are not margin-checked up front | [trading](https://apidocs.lighter.xyz/docs/trading), [core-concepts](https://apidocs.lighter.xyz/docs/core-concepts) |
| **Price bands (fat-finger)** | Ask ≥ max(mark, bestBid) × 0.95. Bid ≤ min(mark, bestAsk) × 1.05 (mark only if that side of the book is empty; SL/TP limits use the trigger price). This is a **one-sided** check: it limits how far an order may **cross** the market, not how far away from it an order may rest. Error 21733 "order price flagged as an accidental price". Separate errors: 21734 "limit order price is too far from the mark price" (threshold **Not documented**; this is the one that could hit far grid rungs) and 21735 "SL/TP order price is too far from the trigger price" | [order-types](https://docs.lighter.xyz/trading/order-types-and-matching), [data-structures](https://apidocs.lighter.xyz/docs/data-structures-constants-and-errors) |
| **Order margin** | Every resting limit order reserves "order margin" (order value ÷ leverage, netted against an opposite position for cross). Orders that would exceed available order margin are rejected (21739 "not enough margin to create the order") | [order-types](https://docs.lighter.xyz/trading/order-types-and-matching), [data-structures](https://apidocs.lighter.xyz/docs/data-structures-constants-and-errors) |
| **Self-trade prevention** | `self_trade_behavior_mode` 0 expire maker (default), 1 expire taker, 2 both, 3 reduce. `self_trade_equality_mode` **0 = same account index (default)**, 1 = same master account. A non-default mode **cannot** be combined with non-zero integrator fees (error 21159) | [trading](https://apidocs.lighter.xyz/docs/trading), [partner-integration](https://apidocs.lighter.xyz/docs/partner-integration) |
| **Leverage / margin** | `update_leverage(market_index, margin_mode, leverage)`; the SDK converts with `int(10_000/leverage)` ("10x leverage -> 1000"). Margin mode 0 = cross, 1 = isolated. `L2UpdateLeverage` is limited to 40/min | [signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py), [trading](https://apidocs.lighter.xyz/docs/trading), [rate-limits](https://apidocs.lighter.xyz/docs/rate-limits) |
| **Speed bumps** | A delay before execution, per tier and tx type. **Standard: taker 300 ms, maker (post-only) 0 ms, cancel/modify 300 ms.** **Premium: taker 140 ms, maker & cancel 0 ms.** Plus: taker 300 ms; for maker and cancel/modify the docs disagree ([account-types](https://apidocs.lighter.xyz/docs/account-types): maker 0 ms, cancel/modify 300 ms; [trading-fees](https://docs.lighter.xyz/trading/trading-fees): one "Maker/Cancel Latency" column of 200 ms). Queues are **per API key**, so a slow tx delays later ones on the same key | [core-concepts](https://apidocs.lighter.xyz/docs/core-concepts), [account-types](https://apidocs.lighter.xyz/docs/account-types) |

**Nonce management and safe retries** ([core-concepts](https://apidocs.lighter.xyz/docs/core-concepts), [troubleshooting](https://apidocs.lighter.xyz/docs/troubleshooting), [nonce_manager.py](https://github.com/elliottech/lighter-python/blob/main/lighter/nonce_manager.py))
- **Rejected by the API server:** bad signature, malformed tx, wrong nonce, rate limit, `ExpiredAt` < ~5 s away, not enough margin for a resting order. The nonce is **not consumed**. Fix the cause and resend with the **same** nonce.
- **Rejected by the sequencer before execution:** `ExpiredAt` passed, margin changed, market inactive, invalid integrator fee, or wrong nonce. The nonce is **not consumed**, so **every higher nonce already sent on that key will also fail** ("invalid nonce" 21104). Re-sign them from `nextNonce`.
- **Rejected while the sequencer applies it:** invalid size or price, duplicate `client_order_index`, wrong reduce-only direction, `orderExpiry` already passed, or unknown order on cancel/modify. The nonce **is consumed** (the tx is included as a no-op).
- **Uncertain outcome** (timeout): **do not re-sign blindly**, because that risks double placement. Look up the tx by hash and compare `nextNonce` first.
- **SDK nonce managers** *(SDK source)*:
  - `OPTIMISTIC` (default): fetches once per key, then increments locally, and rolls back on failure.
  - `API`: fetches on every call. The SDK advises waiting ≥350 ms between uses of the same key.
  - `NONE`: the caller supplies nonces.
  - On an "invalid nonce" error the SDK hard-refreshes from the API.
  - The SDK uses its nonce manager **only when the caller passes neither** `api_key_index` **nor** `nonce` (both left at the defaults 255 / −1). In that case, if the `SignerClient` holds **several** keys, it **round-robins** across them (`rotate_key()`) and holds a per-key lock through the send.
  - **Passing `api_key_index` on its own does not just pin the key.** Any explicit value makes the SDK skip its nonce manager **and** the per-key lock ("The caller manages nonces explicitly; the nonce manager is not involved"), and `nonce=-1` goes straight to the signer. The WASM docs say `nonce = -1` asks the signer to fetch the nonce itself (an HTTP call, which counts against the rate limit); that the native library does the same is **UNVERIFIED**.
  - So, to keep "one key per workload": give each workload its **own `SignerClient` holding exactly one key** and let the SDK manage nonces. Only pass `api_key_index` **together with** a `nonce` that we manage ourselves. ([signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py) `process_api_key_and_nonce`, [wasm-signer](https://apidocs.lighter.xyz/docs/wasm-signer))
- **Use a separate API key per workload** (e.g. quoting/cancelling, taking, transfers), and **never share a key between two processes** ([core-concepts](https://apidocs.lighter.xyz/docs/core-concepts), [troubleshooting](https://apidocs.lighter.xyz/docs/troubleshooting)).

**Order statuses** (for our state machine) ([data-structures](https://apidocs.lighter.xyz/docs/data-structures-constants-and-errors), [websocket-reference](https://apidocs.lighter.xyz/docs/websocket-reference)):
- `0 InProgress`, `1 Pending` (waiting for trigger), `2 ActiveLimit`, `3 Filled`, `4 Canceled`.
- `5–16` are cancel reasons: PostOnly, ReduceOnly, PositionNotAllowed, MarginNotAllowed, TooMuchSlippage, NotEnoughLiquidity, SelfTrade, **Expired (12)**, OCO, Child, Liquidation, InvalidBalance.
- REST/WS `Order` objects use strings: `in-progress`, `pending`, `open`, `filled`, `canceled`, `canceled-post-only`, `canceled-reduce-only`, …, `canceled-expired`, …

---

## Account

| Need | REST | WS | Auth |
|---|---|---|---|
| Balances / collateral | `GET /api/v1/account?by=index&value=<idx>` (or `by=l1_address`; optional `active_only`) → `collateral`, `available_balance`, `total_asset_value`, cross margin reqs, `assets[]` (spot: `balance`, `locked_balance`), `cancel_all_time` | `user_stats/{ACCOUNT_ID}` (collateral, portfolio_value, available_balance, margin_usage, leverage, buying_power), `account_all_assets/{ACCOUNT_ID}` (spot, auth) | `/account` is **public**: no auth parameter in the spec, and the docs call it a "Public account snapshot" |
| Positions | Same `/account` → `positions[]` (`market_id`, `sign`, `position`, `avg_entry_price`, `unrealized_pnl`, `realized_pnl`, `liquidation_price`, `margin_mode`, `allocated_margin`, `total_funding_paid_out`, `open_order_count`, `pending_order_count`, …) | `account_all/{ACCOUNT_ID}` (positions, trades, funding; "On every new subscription message sent, you will … receive a new snapshot"), `account_all_positions/{ACCOUNT_ID}` | WS reference examples show no `auth` for these |
| Open orders | `GET /api/v1/accountActiveOrders?account_index=` (+ optional `market_id`, default 255 = all; `market_type`). Weight 100 | `account_all_orders/{ACCOUNT_ID}` (auth), `account_orders/{MARKET}/{ACCOUNT_ID}` (auth) | `authorization` header **required** |
| Orders by **our** client id | `GET /api/v1/accountOrders?client_order_indexes=1,2,…` (max 20 per call; last 10K active orders, or last 1K inactive orders from the last 24 h). Weight 100 | — | auth required |
| Order history | `accountInactiveOrders` | — | auth |
| Fills | `GET /api/v1/trades?account_index=&sort_by=<block_height\|timestamp\|trade_id>&limit<=100` (+ `market_id`, `order_index`, `role`, `type`, `cursor`). Weight 200 | `account_all_trades/{ACCOUNT_ID}` | REST: "`auth` is required for master accounts and sub accounts". WS: the reference example shows no `auth`; send one anyway |
| Funding payments | `GET /api/v1/positionFunding?account_index=&limit<=100` (+ `market_ids`, `side`, time range, `cursor`) | funding in `account_all` | auth required for master/sub accounts |
| Tx status | `GET /api/v1/tx?by=hash&value=<hash>` (or `by=sequence_index`) | `account_tx/{ACCOUNT_ID}` (auth) | public / auth |
| Tier / fee tick / stake | `GET /api/v1/accountLimits?account_index=` → `user_tier`, `current_maker_fee_tick`, `current_taker_fee_tick`, `effective_lit_stakes` | — | auth required |
| Liquidations, ADL, announcements | — | `notification/{ACCOUNT_ID}` (auth) | auth |
| One market's account view | — | `account_market/{MARKET_ID}/{ACCOUNT_ID}` (auth) | auth |

Sources: [account ref](https://apidocs.lighter.xyz/reference/account-1), [accountActiveOrders ref](https://apidocs.lighter.xyz/reference/accountactiveorders), [accountOrders ref](https://apidocs.lighter.xyz/reference/accountorders), [trades ref](https://apidocs.lighter.xyz/reference/trades), [positionFunding ref](https://apidocs.lighter.xyz/reference/positionfunding), [accountLimits ref](https://apidocs.lighter.xyz/reference/accountlimits), [tx ref](https://apidocs.lighter.xyz/reference/tx), [account-data](https://apidocs.lighter.xyz/docs/account-data), [websocket-reference](https://apidocs.lighter.xyz/docs/websocket-reference).

**Recommended pattern** ([account-data](https://apidocs.lighter.xyz/docs/account-data)):
1. On load, take a REST snapshot (`account`) and subscribe to `account_all` and `account_all_orders`.
2. Mark each sent tx as pending until it appears in `account_all_orders` or a failure arrives on `account_tx`.
3. On reconnect, resubscribe and **replace** local state with the fresh snapshot.

This matches our reconciliation rule.

---

## Instrument rules

All of these come from `GET /api/v1/orderBookDetails`, per market ([orderBookDetails ref](https://apidocs.lighter.xyz/reference/orderbookdetails), [orderBooks ref](https://apidocs.lighter.xyz/reference/orderbooks), [core-concepts](https://apidocs.lighter.xyz/docs/core-concepts)):

| Rule | Field / derivation |
|---|---|
| Tick size | `10^-price_decimals` (prices are integers scaled by `price_decimals`). `supported_price_decimals` also exists ("decimal places that can be used for the price"); it equalled `price_decimals` on every market checked *(observed live)* — assert they match |
| Lot size | `10^-size_decimals` (same note for `supported_size_decimals`) |
| Min size | `min_base_amount` (base units) |
| Min notional | `min_quote_amount` (USDC). "Minimum order: the larger of `min_base_amount` … and `min_quote_amount`", so check **both**. "Minimums apply to maker orders" |
| Max order notional | `order_quote_limit` (281474976.710655 on the markets checked, i.e. effectively unlimited *(observed live)*) |
| Max leverage | `10000 / min_initial_margin_fraction` (fractions are in 1/10,000). Derived by us, but consistent with the docs ("10x leverage -> 1000") and the contract table (SOL: IMR 4% ↔ `400` ↔ 25x) |
| Default leverage | `10000 / default_initial_margin_fraction` (same derivation) |
| Tradable? | `status == "active"`. Also check `market_config.force_reduce_only` (e.g. the mainnet `VARIATIONAL` perp is force-reduce-only *(observed live)*), `market_config.trading_hours` (RWA/stocks), `market_config.hidden`, and `is_frozen` |

Example *(observed live 2026-10-09)*:
- **Mainnet SOL** (`market_id 2`): `size_decimals 3`, `price_decimals 3`, `min_base_amount 0.055`, `min_quote_amount 10`, `min_initial_margin_fraction 400` (→ 25x), `default_initial_margin_fraction 666` (→ ~15x). This matches the product docs' "SOL … 0.001 / 0.001 / 25x / IMR 4%" ([contract-specifications](https://docs.lighter.xyz/trading/contract-specifications)).
- **Mainnet LIT/USDC** (`2049`): `size_decimals 2`, `price_decimals 4`, `min_base_amount 1.00`, `min_quote_amount 0.001`.
- **Testnet SOL** (`4097`): `min_base_amount 0.050`. Minimums **differ** between environments.

Docs: load these at startup, refresh periodically, and never hard-code them ([production-checklist](https://apidocs.lighter.xyz/docs/production-checklist)). The product docs' contract table still says "Lighter Test Network" and lists `KPEPE` where the live API shows `1000PEPE`, so **the API is the source of truth**.

---

## Fees

| Tier | Maker | Taker | Notes |
|---|---|---|---|
| **Standard** (default) | **0** | **0** | Perps and spot. "For standard accounts only, TWAP orders charge a 1bps fee" ([account-types](https://apidocs.lighter.xyz/docs/account-types), [trading-fees](https://docs.lighter.xyz/trading/trading-fees)) |
| Plus | 0.005% (0.5 bp) | 0.005% | Opt-in via `changeAccountTier` |
| Premium | 0.0040% → 0.0028% | 0.0280% → 0.0196% | Discount 0–30% by staked LIT (0 / 1k / 3k / 10k / 30k / 100k / 300k / 500k), aggregated across the L1 address's sub-accounts ([account-types](https://apidocs.lighter.xyz/docs/account-types), [trading-fees](https://docs.lighter.xyz/trading/trading-fees)) |

- **Changing tier:** the tier is tied to the L1 address, and all sub-accounts share it. Changes go through `changeAccountTier` (weight 3,000). Upgrades have no cooldown; otherwise 24 h must pass since the last call ([account-types](https://apidocs.lighter.xyz/docs/account-types)).
- **How to fetch fees:**
  - Per market: `maker_fee` / `taker_fee` (plus `is_*_fee_enabled`) in `orderBookDetails`/`orderBooks`, **in percent** ([orderBooks ref](https://apidocs.lighter.xyz/reference/orderbooks)). They read `"0.0000"` on mainnet *(observed live)*, so they do not reflect tier fees.
  - Per account: `accountLimits` → `current_maker_fee_tick`, `current_taker_fee_tick`. Units **Not documented**.
  - Per fill: `taker_fee` / `maker_fee` integers on each Trade (omitted when zero). Units **Not documented**; the WS example values (196 / 28) match the Premium top tier (0.0196% / 0.0028%) if the unit is 1e-6 of notional (**UNVERIFIED** inference).
- **Recommendation:** for net-edge math use the tier table for the account's `user_tier`, and reconcile against per-fill fees once their unit is verified on testnet.

---

## Funding

- **Interval:** "Funding payments occur at each hour mark." Peer-to-peer, no exchange fee ([funding](https://docs.lighter.xyz/trading/funding)). The contract-spec page notes the 1 h period is a per-market setting that could differ for new markets ([contract-specifications](https://docs.lighter.xyz/trading/contract-specifications)).
- **Formula** ([funding](https://docs.lighter.xyz/trading/funding)):
  - Each minute, at a random time, a premium is sampled: `(max(0, ImpactBid − index) − max(0, index − ImpactAsk)) / index`. At the end of the hour the 60 samples are time-weighted into `P`, multiplied by `FundingPremiumMultiplier` (1 crypto, ½ RWA, 1/100 pre-IPO/pre-market).
  - `rate = clamp(P + clamp(I − P, −SmallClamp, +SmallClamp), −BigClamp, +BigClamp) / 8`, with `I = 0.01%`, `SmallClamp = 0.05%` (× multiplier), `BigClamp = 4%`. (Worked example on the page: `P = 0.1%` → `0.1% + (−0.05%) = 0.05%` → `/8 = 0.00625%`.)
  - If `P` is within ±SmallClamp of `I`, the rate is `I/8` = **0.00125%/h** (1 bp per 8 h). The cap is 4% per 8 h = 0.5%/h.
  - A positive rate means longs pay.
  - **Payment = −position × index_price × rate** (positive = credited).
- **Per-market parameters:** `funding_clamp_small`, `funding_clamp_big`, `base_interest_rate` and `funding_premium_multiplier` in `orderBookDetails` ([orderBookDetails ref](https://apidocs.lighter.xyz/reference/orderbookdetails)).
- **Current / predicted rate:**
  - WS `market_stats`: **`current_funding_rate` = estimate of the upcoming payment; `funding_rate` = the last payment, made at `funding_timestamp`** ([websocket-reference](https://apidocs.lighter.xyz/docs/websocket-reference)).
  - Units: *observed live* `base_interest_rate` = `"0.0100"` (the docs' 0.01% interest rate) and `funding_rate` = `"-0.0039"` alongside a `fundings` entry `rate "0.0039", direction "short"`. So the rates appear to be **percent per hour** (−0.0039% /h). Supporting evidence: the WS reference example shows `funding_clamp_small "0.0500"`, `funding_clamp_big "4.0000"` and `base_interest_rate "0.0100"`, which are exactly the product docs' 0.05% / 4% / 0.01% written in percent ([websocket-reference](https://apidocs.lighter.xyz/docs/websocket-reference), [funding](https://docs.lighter.xyz/trading/funding)). Still **UNVERIFIED** for the rate fields themselves (their units are not stated); confirm before funding-arb math. Until then Lighter funding is display-only and never feeds a strategy (DECISIONS D-040).
  - REST: `GET /api/v1/fundings` (history), `GET /api/v1/funding-rates` (cross-venue snapshot; the docs point to `market_stats` for real time) ([fundings ref](https://apidocs.lighter.xyz/reference/fundings), [funding-rates ref](https://apidocs.lighter.xyz/reference/funding-rates)).

---

## Latency & infrastructure

- **Documented colocation:** "For the lowest latency, run in **AWS Tokyo `ap-northeast-1`, AZ `apne1-az4`**." The API sits behind AWS CloudFront (CloudFront headers *observed live*). Premium accounts on the top staking tier can request direct access that skips CloudFront via Discord `#support` ([environments](https://apidocs.lighter.xyz/docs/environments)).
- **Architecture:** a zk-rollup on Ethereum with a sequencer and SNARK-proven, price-time-priority matching. Priority transactions on L1 act as an escape hatch ([technical-architecture](https://docs.lighter.xyz/about-lighter/technical-architecture-lighter-core), [order-types](https://docs.lighter.xyz/trading/order-types-and-matching), [priority-transactions](https://apidocs.lighter.xyz/docs/priority-transactions)).
- **Speed bumps dominate latency-arb feasibility:** Standard takers wait **300 ms** and Premium takers **140 ms** before execution; Standard cancels also wait 300 ms ([account-types](https://apidocs.lighter.xyz/docs/account-types), [core-concepts](https://apidocs.lighter.xyz/docs/core-concepts)). Lighter is a poor **taker/follower** venue for latency arb, but workable as a maker venue (post-only 0 ms).
- **Order book feed** is batched every **50 ms**, candles every 500 ms ([websocket-reference](https://apidocs.lighter.xyz/docs/websocket-reference)).
- **Timestamps:** `last_updated_at` / `transaction_time` are µs, Trade `timestamp` and `Tx.executed_at` are ms (block time), envelope `timestamp` is ms (API server clock), and `Order.timestamp` is in **seconds**. `fundings[].timestamp` is in seconds while `market_stats.funding_timestamp` is ms *(observed live)*. Measure feed latency with our own monotonic clock, not envelope timestamps ([timestamps](https://apidocs.lighter.xyz/docs/timestamps)).

---

## SDK / ccxt support

| Package | Version / status | Notes |
|---|---|---|
| **`lighter-sdk`** (PyPI), import `lighter`, repo `elliottech/lighter-python` | **1.1.6, uploaded 2026-09-30.** Frequent releases (1.1.3 Sep 14, 1.1.4 Sep 15, 1.1.5 Sep 29, 1.1.6 Sep 30). Wheel is `py3-none-any`, ~32 MB (the five signer binaries in the repo total ~58 MB uncompressed, so a 32 MB compressed wheel can hold them all; still check). Repo `pyproject.toml`: Python `^3.8` (OK on 3.11 and 3.12; the PyPI metadata itself declares **no** `requires_python`), deps aiohttp, aiohttp-retry, pydantic≥2, websockets≥12, eth-account≥0.13.4, requests, urllib3, python-dateutil. **The published wheel pins `urllib3<2.1.0`** (PyPI metadata), unlike the repo. **License:** the repo `LICENSE` file is Apache-2.0, but `pyproject.toml` says `license = "NoLicense"` and PyPI shows none | Generated OpenAPI REST client (`AccountApi`, `OrderApi`, `TransactionApi`, …), **`SignerClient`** (native signer via ctypes: linux amd64/arm64, darwin amd64/arm64, windows amd64), nonce managers, and a basic `WsClient`. Sources: [PyPI JSON](https://pypi.org/pypi/lighter-sdk/json), [pyproject.toml](https://github.com/elliottech/lighter-python/blob/main/pyproject.toml), [LICENSE](https://github.com/elliottech/lighter-python/blob/main/LICENSE), [signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py), [repos](https://apidocs.lighter.xyz/docs/repos) |
| `lighter-go` | Official | Reference signer + HTTP client; source of the shared libraries (`.so`/`.dylib`/`.dll`) and WASM ([repos](https://apidocs.lighter.xyz/docs/repos), [wasm-signer](https://apidocs.lighter.xyz/docs/wasm-signer)). Per ccxt it has **no WebSocket** support (not stated in Lighter docs) ([ccxt comparison](https://docs.ccxt.com/docs/comparisons/ccxt-vs-lighter-api)) |
| `lighter-ts` | Official | Client-side state store, WS pipeline and trading math, "**not a signer**". Note its display/real `multiplier` conversion ([repos](https://apidocs.lighter.xyz/docs/repos), [market-data](https://apidocs.lighter.xyz/docs/market-data)) |
| **ccxt** `lighter` | ccxt **4.5.85** (latest on PyPI, uploaded 2026-10-01; ccxt's comparison page says it was verified against 4.5.85) | **`has: True`** *(ccxt source)*: `fetchMarkets`, `fetchCurrencies`, `fetchOrderBook`, `fetchTicker(s)`, `fetchOHLCV`, `fetchFundingRates`, `fetchBalance`, `fetchPosition(s)`, `fetchOpenOrders`, `fetchClosedOrders`, `fetchMyTrades`, `createOrder` (supports `postOnly` / `timeInForce: 'PO'`, `reduceOnly`, `clientOrderId`), `editOrder`, `cancelOrder`, `cancelAllOrders`, `cancelAllOrdersAfter`, `setLeverage`, `setMarginMode`, `add/reduceMargin`, `transfer`, `withdraw`, `fetchStatus`, `fetchTime`, `sandbox`. **`False`**: `fetchTrades` (public), `fetchFundingRate`, `fetchFundingRateHistory`, `fetchFundingHistory`, `fetchOrder`, `createOrders`, `cancelOrders`, `createPostOnlyOrder`. WS methods (`ccxt.pro.lighter` `has`): `watchOrderBook`, `watchTrades`, `watchTicker(s)`, `watchMarkPrice(s)`, `watchLiquidations`, `watchOrders`, `watchMyTrades`, `watchBalance`, `createOrderWs`, `cancelOrderWs`. ccxt's default throttle is `rateLimit: 1000` ms (60/min, i.e. Standard). Sources: [ccxt lighter.py](https://github.com/ccxt/ccxt/blob/master/python/ccxt/lighter.py), [ccxt pro lighter.py](https://github.com/ccxt/ccxt/blob/master/python/ccxt/pro/lighter.py), [ccxt lighter docs](https://docs.ccxt.com/docs/exchanges/lighter), [ccxt comparison](https://docs.ccxt.com/docs/comparisons/ccxt-vs-lighter-api) |

**ccxt caveats:**
- **"CCXT needs your L1 private key as a credential"** (`privateKey`; since v4.5.50 a longer, API-key-style secret raises `NotSupported`). In Python you must also point `options['libraryPath']` at a signer binary ([ccxt comparison](https://docs.ccxt.com/docs/comparisons/ccxt-vs-lighter-api), [ccxt lighter.py](https://github.com/ccxt/ccxt/blob/master/python/ccxt/lighter.py)).
- *(ccxt source)* With the L1 key, ccxt **generates and registers its own API key** (`change_api_key()`) at `apiKeyIndex`, default **254**, overwriting whatever key is in that slot. There is an `options.auths[...].lighterPrivateKey` path that loads an existing API key, but it is undocumented and `requiredCredentials` still marks `privateKey` as required.
- *(ccxt source)* **Builder fee by default:** on Plus/Premium accounts ccxt auto-approves an integrator (ccxt's account `718718`) and attaches `integratorMakerFee`/`integratorTakerFee = 1000` to orders, i.e. **10 bps** per the docs' units (`fee / 1e6`) ([partner-integration](https://apidocs.lighter.xyz/docs/partner-integration)). On Standard it is skipped. Disable with `options['builderFee'] = False` if ccxt is ever used. Non-zero integrator fees also block non-default self-trade modes (21159).
- `set_sandbox_mode(True)` switches to the testnet hosts ([ccxt comparison](https://docs.ccxt.com/docs/comparisons/ccxt-vs-lighter-api)).

**The official SDK's `WsClient` is minimal** *(SDK source)*: no reconnect, no auth, **no `begin_nonce` gap check**, only `order_book` and `account_all` subscriptions, a list-scan book merge, and `on_error`/`on_close` raise ([ws_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/ws_client.py)). The get-started page itself calls it "a simple version" and says to connect directly for other streams ([get-started](https://apidocs.lighter.xyz/docs/get-started)).

---

## Adapter plan for this terminal

**Recommendation: official `lighter-sdk` (pin `==1.1.6`) for signing, nonces and REST models. Write our own asyncio WebSocket client. Do *not* use ccxt for Lighter.**

Reasons:
- ccxt wants the **Ethereum L1 private key** on the server. That key can register keys, authorise fast withdrawals and third-party transfers, which breaks our key rule. It also adds a 10 bp builder fee by default on Plus/Premium.
- The official `SignerClient` needs **only API keys**.
- The SDK `WsClient` is too thin for our reconciliation and health requirements.
- Check in Phase 2 that the SDK's `urllib3<2.1.0` pin doesn't conflict with our other engine dependencies.

Phase 2 (read-only) needs **no keys at all**.

| VenueAdapter method | Lighter implementation | Phase |
|---|---|---|
| `connect()` | Pick env (mainnet/testnet: REST base, WS URL, chain ID 304/300). `GET /` health check. `GET /api/v1/orderBookDetails?filter=all` → build `symbol ↔ (market_id, market_type)` map + `InstrumentRules` cache for **that env** (refresh every few minutes). Open WS `/stream`, wait for `connected`. Assert the configured env matches the base URL host (`GET /` can't tell them apart: both return `network_id 1`). If trading: one `SignerClient(url, account_index, {key_idx: priv}, chain_id=<explicit>)` holding **exactly one key**, **per sub-account per workload**, and never pass `api_key_index` without `nonce`. `check_client()`, create auth token (≤ 8 h, refresh at ~80% of lifetime) | 2 / 5 |
| `close()` | Unsubscribe and close the WS; `await SignerClient.close()` / close `ApiClient` sessions | 2 |
| health / heartbeat | Send `{"type":"ping"}` every ~60 s (server closes after 2 min of silence). "Last heard" = time of the last frame of any kind. Optionally subscribe to `height` as a steady tick. On `shutdown` (SDK-observed) or close: reconnect with backoff, then **resubscribe and resnapshot** | 2 |
| `subscribe_book(symbol, depth)` | `order_book/{market_id}`: `subscribed/order_book` snapshot (full depth), then 50 ms deltas. Maintain price-keyed maps. Check `begin_nonce == prev nonce`, else unsubscribe/resubscribe. Truncate to `depth` client-side. Works for spot IDs *(observed live)* | 2 |
| `subscribe_trades(symbol)` | `trade/{market_id}` → `trades[]` (+ `liquidation_trades[]`); the subscribe message replays ~50 recent trades, so dedupe by `trade_id` | 2 |
| `get_candles(symbol, tf)` | `GET /api/v1/candles` (≤500 per call, paginate by time). Native `1m 15m 1h 4h 12h 1d`; **resample `3d`, `1w` from `1d`**. Live updates: `candle/{id}/{res}` | 2 |
| `get_funding(symbol)` | Predicted: `market_stats/{id}.current_funding_rate`; last settled: `funding_rate` at `funding_timestamp`. History: `GET /api/v1/fundings` (1h/1d, ≤750; unsigned `rate` + `direction`, so apply the sign from `direction`). The units look like percent per hour (**UNVERIFIED**, Open question 1): divide by 100 to build `FundingRate.rate` (a signed fraction per interval, `interval_hours=1`), and keep Lighter funding display-only, labelled unverified, until the unit is confirmed on testnet (DECISIONS D-040). Spot → N/A | 2 |
| `place_order(side, price, size, post_only, reduce_only, client_id)` | **Validate first** (Safety rule 8): status active, not `force_reduce_only` (unless reducing), price on tick, size on lot, `size ≥ min_base_amount`, `size×price ≥ min_quote_amount`, passes the one-sided fat-finger check (bid ≤ min(mark, bestAsk) × 1.05; ask ≥ max(mark, bestBid) × 0.95), enough order margin (perps) or spot balance (spot). Treat 21734 ("too far from the mark price") as a soft reject for far rungs until its threshold is known. Then `SignerClient.create_order(market_index, client_order_index, base_int, price_int, is_ask, ORDER_TYPE_LIMIT, POST_ONLY if post_only else GOOD_TILL_TIME, reduce_only, order_expiry=-1, self_trade_equality_mode=1)` (mode 1 is valid only because we send zero integrator fees). `client_order_index = int(client_id)`: our `ClientId` is already a uint48 issued from a counter persisted per account and unique across all markets (DECISIONS D-041). State stays `pending` until the WS orders feed shows it; a post-only cross shows as `canceled-post-only` | 5 (paper in 4) |
| `cancel(order)` | `cancel_order(market_index, order_index)`; the docs say our `client_order_index` can be passed there (verify on testnet). Remember the 300 ms cancel speed bump on Standard, and budget single cancels at ≤ 40/min (likely "Default" tx-type limit, **UNVERIFIED**); for more than a few, use `cancel_all` | 5 |
| `cancel_all()` | `cancel_all_orders(CANCEL_ALL_TIF_IMMEDIATE, 0, 255)` **per sub-account**. Kill switch = loop over all sub-accounts. On-chain `cancelAllOrders` priority tx is a manual, documented last resort | 5 |
| dead-man switch (extra) | Scheduled cancel-all (`CANCEL_ALL_TIF_SCHEDULED`, `timestamp_ms = now + N`), refreshed periodically (`ABORT` then re-schedule if 21712 appears). Read `/account` → `cancel_all_time` to confirm it is armed. Costs sendTx budget (60/min on Standard) and volume quota on Plus/Premium, so use a long N (ccxt only allows ≥ 5 min). **Test on testnet first** | 5 |
| `amend(order, price, size)` | `modify_order(...)` with an increasing `order_version`. Gate the amended order like `place_order` first (account, tick, lot, minimums, new size above the filled size; DECISIONS D-042) | 5 |
| balances | `GET /api/v1/account?by=index&value=` (+ WS `user_stats`, `account_all_assets`) | 2 (read) |
| positions | Same `/account` → `positions[]`; WS `account_all` / `account_all_positions` | 2 (read) |
| open orders | `GET /api/v1/accountActiveOrders` (auth); WS `account_all_orders` (auth). **This is the reconciliation truth.** Look up specific orders by our ids with `accountOrders?client_order_indexes=` (≤20/call) | 5 |
| fills | WS `account_all_trades`; backfill with `GET /api/v1/trades` (auth, ≤100 per page) | 5 |
| funding payments | `GET /api/v1/positionFunding` (auth, ≤100 per page) | 5 |
| sub-account selection | One `SignerClient` + API key per sub-account `account_index`; discover via `accountsByL1Address`. Creation and key registration are manual setup steps by the owner (Standard max **4**) | 5 |
| metadata | From `orderBookDetails` (see Instrument rules). Fee tier from `accountLimits`. Rate budget = our own client-side token bucket using the documented weights (no headers) | 2 |
| testnet / paper | Testnet with chain ID 300 exists (only ETH/BTC/SOL perps and ETH/LIT spot). Paper simulator against mainnet books for everything else | 4 / 5 |

**Unsupported / missing pieces:**
- Cancel-on-disconnect (none; use the scheduled cancel-all instead).
- Per-key withdrawal disable and IP whitelist (none documented).
- Native `3d`/`1w` candles (resample instead).
- Rate-limit response headers (none).
- A per-request depth parameter on the order book.
- WS gap rules for non-book channels.

---

## Gotchas

1. **Market IDs differ by environment and the ranges overlap.** SOL is `2` on mainnet but `4097` on testnet; on mainnet `4097` is a different perp (PRL), and `4098`/`4099` are perps on mainnet but spot on testnet *(observed live)*. A testnet config sent to mainnet would trade the wrong market. Always resolve per environment from `orderBookDetails`, key the cache by env, and never infer perp/spot from the ID.
2. **The SDK guesses the chain ID from the URL and falls back to mainnet (304)** for any URL it doesn't recognise (e.g. a proxy) *(SDK source, [signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py))*. Always pass `chain_id` explicitly.
3. **`sendTx` 200 ≠ executed.** The sequencer can reject the tx or cancel the order afterwards ([troubleshooting](https://apidocs.lighter.xyz/docs/troubleshooting)).
4. **Post-only that would cross is silently cancelled** (status 5) and still burns the nonce. The grid must watch the orders feed and re-place or skip the rung ([core-concepts](https://apidocs.lighter.xyz/docs/core-concepts)).
5. **Integers everywhere.** A wrong `size_decimals`/`price_decimals` gives 10× errors ([troubleshooting](https://apidocs.lighter.xyz/docs/troubleshooting)). Put scaling in one tested helper.
6. **`client_order_index` is uint48 and must be unique across all markets.** UUIDs won't fit. Keep a persisted counter per account ([trading](https://apidocs.lighter.xyz/docs/trading)).
7. **Nonces are per API key.** One key per process and workload. The SDK round-robins if a `SignerClient` holds several keys, and passing only `api_key_index` (without `nonce`) silently bypasses the SDK's nonce manager and lock, so use one single-key `SignerClient` per workload (see Trading → nonce management). Registering a key at an index **overwrites** the key there, which can log out the web UI or another bot (indexes 0–3 belong to the Lighter apps; ccxt defaults to 254). A sequencer-side failure that doesn't consume its nonce makes the following in-flight txs fail too ([core-concepts](https://apidocs.lighter.xyz/docs/core-concepts), [troubleshooting](https://apidocs.lighter.xyz/docs/troubleshooting)).
8. **Standard tier = 60 requests/min, including sendTx.** A grid that re-arms rungs, plus reconciliation polling, plus cancels can exceed this. Use WS for state and REST only for snapshots on reconnect ([rate-limits](https://apidocs.lighter.xyz/docs/rate-limits), [production-checklist](https://apidocs.lighter.xyz/docs/production-checklist)).
9. **Standard: max 30 active orders per market and 250 per account.** This caps rungs plus take-profits per grid ([rate-limits](https://apidocs.lighter.xyz/docs/rate-limits)). The UI's "x OF N ORDERS" and the "park far exits" setting matter here.
10. **Resting orders consume margin / balance.** Perp limit orders reserve order margin; spot orders need enough assets in the spot account "to cover all open orders" ([order-types](https://docs.lighter.xyz/trading/order-types-and-matching), [examples README](https://github.com/elliottech/lighter-python/blob/main/examples/README.md)). A wide grid can be rejected (21739) before price ever reaches it.
11. **Speed bump on the same key, and on cancels.** A taker order delays the post-only orders queued behind it, and Standard cancels wait 300 ms (matters for the kill switch). Use separate keys for maker and taker flows, and don't mix them in one batch ([core-concepts](https://apidocs.lighter.xyz/docs/core-concepts), [trading](https://apidocs.lighter.xyz/docs/trading), [account-types](https://apidocs.lighter.xyz/docs/account-types)).
12. **Only 4 sub-accounts on Standard, and they can't be deleted.** With "one grid per sub-account", that means at most ~3 grids plus 1 arb account on Standard ([account-types](https://apidocs.lighter.xyz/docs/account-types), [trading-fees](https://docs.lighter.xyz/trading/trading-fees)).
13. **Self-trade prevention defaults to "same account index" only.** Our grid sub-accounts could trade against each other. Set `self_trade_equality_mode=1` (same master); this only works with zero integrator fees (21159) ([trading](https://apidocs.lighter.xyz/docs/trading), [partner-integration](https://apidocs.lighter.xyz/docs/partner-integration)).
14. **Account data is public.** `/api/v1/account` and WS `account_all` need no auth, so anyone can watch our positions by account index ([account ref](https://apidocs.lighter.xyz/reference/account-1), [account-data](https://apidocs.lighter.xyz/docs/account-data)).
15. **GTT orders expire** (5 min to 30 days; SDK default 28 days). Long-lived grid rungs need refresh or re-arm logic, and status `12 Expired` must not be treated as an error ([trading](https://apidocs.lighter.xyz/docs/trading), [signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py)).
16. **Timestamp units vary** (s, ms, µs) by field, even between `fundings` (s) and `market_stats` (ms) ([timestamps](https://apidocs.lighter.xyz/docs/timestamps); *observed live*).
17. **Use `nonce`, not `offset`, for ordering.** `offset` jumps on reconnect ([websocket-reference](https://apidocs.lighter.xyz/docs/websocket-reference)).
18. **Spot and perp balances are separate** unless a Unified Trading Account is enabled ("Available to be enabled only on web for now"). Moving USDC between them is a transfer with route types ([unified-trading-accounts](https://docs.lighter.xyz/trading/unified-trading-accounts), [wasm-signer](https://apidocs.lighter.xyz/docs/wasm-signer)). The SDK nevertheless exposes `update_account_config(account_trading_mode)`; its semantics are **UNVERIFIED**.
19. **Unusual markets.** `1000`-prefixed tokens (contract-size normalisation needed for cross-venue arb), RWA and stock markets with `trading_hours`, `hidden`, `force_reduce_only` and `inactive` markets *(observed live)* ([orderBookDetails ref](https://apidocs.lighter.xyz/reference/orderbookdetails)).
20. **"Restricted regions" exist** (a read-only WS is offered for them) ([environments](https://apidocs.lighter.xyz/docs/environments)). Check the ToS for the VPS jurisdiction before going live.
21. **Docs disagree in places:**
    - Reserved key indexes: 0–3 (current docs) vs index 3 used in the SDK `system_setup.py` example.
    - Batch size: 15 (WS reference) vs 50 (trading page).
    - Plus latency: maker 0 ms / cancel 300 ms ([account-types](https://apidocs.lighter.xyz/docs/account-types)) vs "Maker/Cancel" 200 ms ([trading-fees](https://docs.lighter.xyz/trading/trading-fees)).
    - Front-end order reference: the trading page says use `trade_id`; the signer argument is `order_index`.
    - Sub-account transfers: "free" (SDK README) vs a `transferFeeInfo` fee that must match exactly (API docs).
    - Auth-token default: 10 min in Python vs ~7 h in WASM.
    - The account-types page's Python snippet uses old `SignerClient(private_key=…, api_key_index=…)` kwargs; the current constructor takes `api_private_keys={index: key}` ([signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py)).
    
    Prefer the stricter value and test on testnet.
22. **ccxt requires the L1 private key, re-registers an API key, and adds a 10 bp builder fee on Plus/Premium.** Do not use it for Lighter ([ccxt comparison](https://docs.ccxt.com/docs/comparisons/ccxt-vs-lighter-api), [ccxt lighter.py](https://github.com/ccxt/ccxt/blob/master/python/ccxt/lighter.py)).
23. **Rate-limit breaches can return HTTP 405, not only 429.** Treat both as back-off signals ([rate-limits](https://apidocs.lighter.xyz/docs/rate-limits)).
24. **Native signer binary.** The engine loads a `.so`/`.dll` via ctypes from the SDK package. Supply chain: pin the SDK version. Docker on linux amd64/arm64 is supported, and so is windows-amd64 for local dev; Alpine/musl images are **UNVERIFIED** (use a glibc-based Python image) ([signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py)).
25. **Fee and funding units are mostly undocumented** (per-market fee in percent; per-fill fee ints, fee ticks and funding rates inferred). Verify on testnet before any net-edge math goes live.
26. **Single cancels are probably limited to 40/min on every tier** (they don't consume volume quota, so they likely fall under the "Default" tx-type limit; **UNVERIFIED**). A grid that cancels and re-places rungs one by one can hit this long before the `sendTx` budget. Use modify (`L2ModifyOrder`) to move a rung and cancel-all for bulk cancels ([volume-quota-program](https://apidocs.lighter.xyz/docs/volume-quota-program), [rate-limits](https://apidocs.lighter.xyz/docs/rate-limits)).
27. **Neither chain ID nor `GET /` identifies the environment.** Chain ID `300` is shared by Lighter testnet and Lighter-RH testnet, and `GET /` returns `network_id: 1` on both mainnet and testnet *(observed live)*. Bind each environment to its exact base URL **and** chain ID in config, and refuse to start if they don't match ([lighter-rh](https://apidocs.lighter.xyz/docs/lighter-rh), [environments](https://apidocs.lighter.xyz/docs/environments)).
28. **`api_key_index` without `nonce` bypasses the SDK nonce manager** (no per-key lock, nonce left to the signer). Easy to do by accident when "pinning" a key ([signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py)).

---

## Open questions

1. Funding units: are `market_stats.current_funding_rate`/`funding_rate` and `fundings[].rate` in **percent per hour** (as observed), and does `fundings[].direction` name the paying side? Verify on testnet against `positionFunding`. Phase 2 re-check (2026-10-10): still not stated anywhere. The WebSocket reference's example shows `funding_clamp_small "0.0500"`, `funding_clamp_big "4.0000"` and `base_interest_rate "0.0100"`, which are the product docs' 0.05% / 4% / 0.01% written in percent. That supports the ÷100 reading, but the unit stays unconfirmed and Lighter funding stays display-only (D-059).
2. Is Standard's 60 req/min one bucket shared by REST and `sendTx` (implied, not stated)? Is it per IP, per L1 address, or both when requests are authenticated? Do sub-accounts share it? Do single cancels (`L2CancelOrder`) fall under the 40/min "Default" tx-type limit, and is that limit per account index or per L1 address?
3. Are the "per account" open-order caps per **account index** (each sub-account) or per L1 address?
4. Scheduled cancel-all: what are the real minimum/maximum horizons (ccxt enforces 5 min–15 days)? Can a new schedule replace a queued one, or must we `ABORT` first (error 21712)? (Answered: on Plus/Premium it consumes 1 unit of volume quota, as `L2CancelAllOrders` does.)
5. Cancel/modify identifier: confirm on testnet that `client_order_index` can be passed where the SDK names `order_index`.
6. `sendTx` `price_protection` flag (default `true`): what does it protect against, and does it ever reject our limit orders?
7. What is the threshold behind error 21734 ("limit order price is too far from the mark price")? This matters for wide (±20%) grids, where far rungs might be rejected.
8. Units of per-fill `maker_fee`/`taker_fee` integers and of `accountLimits.current_*_fee_tick`.
9. Is any IP allow-list for API keys available on request? Ask in Discord `#support`.
10. Is the testnet funding flow ("connect a wallet to receive $500") still current?
11. Does the `lighter-sdk` 1.1.6 **PyPI wheel** contain all five signer binaries (its 32 MB size suggests yes)? Check inside `engine/.venv` in Phase 2, and check the `urllib3<2.1.0` pin against our other dependencies.
12. Can a maker-only (Premium) key still sign a `Withdraw` or `Transfer` tx? The docs' "restricted to … only" wording implies not. If confirmed on testnet, maker-only keys would be the closest thing to "trade-only" keys (but they can't take, so a taker/hedge workload would still need a normal key).
13. Is there an official status page or changelog beyond `GET /`, the `announcement` endpoint and the Telegram/Discord channels?
14. What does the native signer do with `nonce = -1` (fetch from `nextNonce` itself, like WASM)? Only matters if we ever pass `api_key_index` without `nonce`, which the adapter plan forbids.
15. Does `transferFeeInfo` return 0 for same-owner (master ↔ sub-account) transfers, as the SDK README's "free" suggests?
16. Rate limits on testnet: same as mainnet? (Not documented.)
17. **Owner decisions:** (a) accept that Lighter keys cannot be withdrawal-disabled or IP-whitelisted (spec Safety rule 5), mitigated by "API key only, no L1 key on the VPS, small balances"; (b) Standard (free, 60 req/min, 4 sub-accounts, 30 orders per market, 300 ms cancels) vs Premium (maker-only keys, 0 ms cancels, larger limits, 0.4 bp maker fee).

---

## Sources

All accessed 2026-10-09. Every official page below was re-downloaded on 2026-10-10 and was byte-identical to the 2026-10-09 copy; the live API, PyPI and GitHub sources were re-read on 2026-10-10.

| URL | What it supports |
|---|---|
| https://apidocs.lighter.xyz/docs/get-started | Base URL, SDK install, SignerClient init, key index 4–254, auth token default/max, WsClient described as "simple" |
| https://apidocs.lighter.xyz/llms.txt | Full API doc page index; existence and one-line descriptions of reference operations (incl. `status`, `announcement`, `setMakerOnlyApiKeys`, `export_historicalTrades`) |
| https://apidocs.lighter.xyz/docs/core-concepts | Account index ranges, key index 4–254, per-key queues and speed bumps, nonce rules, which rejections consume a nonce, safe retries, integer scaling, minimums |
| https://apidocs.lighter.xyz/docs/environments | Mainnet/testnet REST + WS URLs, chain IDs 304/300, read-only WS, AWS Tokyo colocation, contract address, explorer |
| https://apidocs.lighter.xyz/docs/api-keys | Key index permissions table (can/cannot do alone), registration, auth + read-only tokens, maker-only keys |
| https://apidocs.lighter.xyz/docs/trading | Order params, order types, TIF, enums, modify/order_version, cancel, cancel-all, STP, batch limits, leverage ("10x -> 1000"), WS sending |
| https://apidocs.lighter.xyz/docs/market-data | orderBookDetails usage, `subscribed/order_book` snapshot, book sync (begin_nonce), REST fallbacks |
| https://apidocs.lighter.xyz/docs/account-data | Public account snapshot, private endpoints, channel choice, recommended state pattern |
| https://apidocs.lighter.xyz/docs/websocket-reference | WS endpoints, keepalive, channels, payloads, `current_funding_rate` vs `funding_rate`, BBO ticker, spot stats, sendtx over WS (15) |
| https://apidocs.lighter.xyz/docs/data-structures-constants-and-errors | Tx types, order statuses, error codes (21104–21751, 23000–23006, 30000–30012, 21122) |
| https://apidocs.lighter.xyz/docs/rate-limits | Tier budgets, IP+L1 scope, weights, WS limits, tx-type limits, order caps, breach behaviour, cooldown |
| https://apidocs.lighter.xyz/docs/account-types | Standard/Plus/Premium fees, latencies, sub-account counts, tier switching, sub-accounts share tier |
| https://apidocs.lighter.xyz/docs/volume-quota-program | Volume quota: Plus/Premium only, consuming tx types (incl. cancel-all), cancels free, "other types" follow tx-type limits |
| https://apidocs.lighter.xyz/docs/lighter-rh | Robinhood-chain exchange: separate, chain 466324, RH testnet also chain 300, link to apidocs.rh.lighter.xyz |
| https://apidocs.lighter.xyz/docs/wasm-signer | Sign* arguments, when an L1 signature is required, cancel-all Scheduled/Abort, route types, auth token deadline |
| https://apidocs.lighter.xyz/docs/deposits-transfers-and-withdrawals | Secure vs fast withdrawals (who/where/what key), deposits create accounts, transfer minimum and `transferFeeInfo` fee rule |
| https://apidocs.lighter.xyz/docs/partner-integration | Integrator fee units (`/1e6`, 1000 = 10 bps), 21159 STP restriction |
| https://apidocs.lighter.xyz/docs/priority-transactions | On-chain cancelAllOrders / escape hatch, changePubKey on-chain |
| https://apidocs.lighter.xyz/docs/timestamps | Field units, block vs execution time, orderBookOrders `transaction_time` = 0 |
| https://apidocs.lighter.xyz/docs/production-checklist | Testnet first, key handling, nonce, reconnect, backoff, no hard-coded market IDs, transferFeeInfo |
| https://apidocs.lighter.xyz/docs/troubleshooting | 200≠executed, nonce errors 21104/21105/21108, chain ID, 429/405, WS disconnects, ping ~60 s |
| https://apidocs.lighter.xyz/docs/agent-instructions | Official integration rules (testnet default, batch ≤50 via WS, ask a human before mainnet orders) |
| https://apidocs.lighter.xyz/docs/historical-data | Historical/export endpoints |
| https://apidocs.lighter.xyz/docs/repos | Official SDK list, docs, support and update channels |
| https://apidocs.lighter.xyz/docs/third-party | Third-party data providers (no ccxt mention) |
| https://apidocs.lighter.xyz/reference/orderbookdetails | Metadata params and fields (decimals, minimums, fees, margin, funding params, market_config) |
| https://apidocs.lighter.xyz/reference/orderbooks | Fees in percent; supported_*_decimals meaning |
| https://apidocs.lighter.xyz/reference/orderbookorders | Order book REST params (limit 1–250), SimpleOrder |
| https://apidocs.lighter.xyz/reference/recenttrades | Recent trades params (limit 1–100) |
| https://apidocs.lighter.xyz/reference/candles | Candle params, resolutions, 500 cap, fields |
| https://apidocs.lighter.xyz/reference/markpricecandles | Mark-price candle path and params |
| https://apidocs.lighter.xyz/reference/fundings | Funding history params, 750 cap |
| https://apidocs.lighter.xyz/reference/funding-rates | Cross-venue funding snapshot; points to market_stats |
| https://apidocs.lighter.xyz/reference/exchangestats | exchangeStats path |
| https://apidocs.lighter.xyz/reference/status | `GET /` status endpoint |
| https://apidocs.lighter.xyz/reference/account-1 | Account/positions/assets fields, `cancel_all_time`; no auth parameter |
| https://apidocs.lighter.xyz/reference/accountactiveorders | Open orders endpoint, auth required |
| https://apidocs.lighter.xyz/reference/accountorders | Orders by client order indexes (≤20; 10K active / 1K inactive 24 h) |
| https://apidocs.lighter.xyz/reference/trades | Account fills endpoint params, auth for master/sub accounts |
| https://apidocs.lighter.xyz/reference/positionfunding | Funding payments endpoint |
| https://apidocs.lighter.xyz/reference/sendtx | sendTx body, `price_protection` default true, response incl. volume_quota_remaining |
| https://apidocs.lighter.xyz/reference/sendtxbatch | sendTxBatch body |
| https://apidocs.lighter.xyz/reference/tx | Tx lookup by hash or sequence_index |
| https://apidocs.lighter.xyz/reference/nextnonce | nextNonce params |
| https://apidocs.lighter.xyz/reference/accountlimits | Tier / fee tick fields, auth required |
| https://docs.lighter.xyz/llms.txt | Product docs index (UTA "web only") |
| https://docs.lighter.xyz/trading/funding | Hourly funding, formula (+ worked example), clamps, payment sign |
| https://docs.lighter.xyz/trading/order-types-and-matching | Post-only/reduce-only semantics, fat-finger bands, order margin, price-time matching |
| https://docs.lighter.xyz/trading/trading-fees | Fee tiers, Standard sub-accounts cannot be deleted, Plus 200 ms maker/cancel |
| https://docs.lighter.xyz/trading/api | Key index reservation, sub-accounts, API update channel |
| https://docs.lighter.xyz/trading/contract-specifications | Per-market max leverage/steps (dated "Test Network" wording), 1 h funding period |
| https://docs.lighter.xyz/trading/unified-trading-accounts | Spot/perp balance separation; UTA web-only |
| https://docs.lighter.xyz/about-lighter/technical-architecture-lighter-core | zk-rollup architecture (no region info) |
| https://github.com/elliottech/lighter-python | Official Python SDK |
| https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py | Constants, constructor (chain-id map incl. RH; fallback 304), method signatures, signer loading per platform, nonce decorator (`process_api_key_and_nonce`: rotation and lock only when neither key index nor nonce is passed), `update_account_config` |
| https://github.com/elliottech/lighter-python/blob/main/lighter/nonce_manager.py | Nonce manager types and behaviour (350 ms advice) |
| https://github.com/elliottech/lighter-python/blob/main/lighter/ws_client.py | WsClient limitations; `connected`, `ping`, `shutdown` handling |
| https://github.com/elliottech/lighter-python/tree/main/lighter/signers | Bundled signer binaries per platform |
| https://github.com/elliottech/lighter-python/blob/main/examples/README.md | Testnet $500 note, spot needs assets for open orders, free sub-account transfers |
| https://github.com/elliottech/lighter-python/blob/main/examples/system_setup.py | Key registration example (uses index 3), testnet URL |
| https://github.com/elliottech/lighter-python/blob/main/examples/accounts/sub_account_create.py | `create_sub_account()` |
| https://github.com/elliottech/lighter-python/blob/main/pyproject.toml | Version 1.1.6, Python ^3.8, deps, `license = "NoLicense"` |
| https://github.com/elliottech/lighter-python/blob/main/LICENSE | Apache-2.0 licence text |
| https://pypi.org/pypi/lighter-sdk/json | Latest 1.1.6 (uploaded 2026-09-30), release dates, wheel size, `urllib3<2.1.0` pin, no licence metadata |
| https://github.com/elliottech/lighter-go | Signer source |
| https://pypi.org/pypi/ccxt/json | ccxt 4.5.85 is latest (uploaded 2026-10-01) |
| https://github.com/ccxt/ccxt/blob/master/python/ccxt/lighter.py | ccxt `has` map, required credentials, `change_api_key`, apiKeyIndex 254, builder fee 718718/1000, postOnly mapping, cancelAllOrdersAfter 5 min–15 days, `rateLimit` 1000 ms |
| https://github.com/ccxt/ccxt/blob/master/python/ccxt/pro/lighter.py | ccxt pro WS `has` map |
| https://docs.ccxt.com/docs/exchanges/lighter | ccxt Lighter method list |
| https://docs.ccxt.com/docs/comparisons/ccxt-vs-lighter-api | ccxt needs L1 private key + `libraryPath`, apiKeyIndex 254, sandbox mode, lighter-go has no WS, version 4.5.85 |
| https://mainnet.zklighter.elliot.ai/ and https://testnet.zklighter.elliot.ai/ | *(observed live)* status endpoint responses; both return `network_id: 1` (re-checked 2026-10-10) |
| https://mainnet.zklighter.elliot.ai/api/v1/orderBookDetails | *(observed live)* 239 perps / 11 spot; IDs, decimals, minimums, fees, `market_config`, mainnet perps at 4095–4099 |
| https://testnet.zklighter.elliot.ai/api/v1/orderBookDetails | *(observed live)* testnet ETH 4095 / BTC 4096 / SOL 4097 perps, ETH/USDC 4098, LIT/USDC 4099 spot |
| https://mainnet.zklighter.elliot.ai/api/v1/fundings?market_id=2&resolution=1h | *(observed live)* funding history shape (seconds, unsigned rate + direction) |
| wss://mainnet.zklighter.elliot.ai/stream | *(observed live)* `connected` message, `subscribed/order_book` full-depth snapshots for perp and spot, `subscribed/trade` replay, spot ticker/candle, `market_stats` error 30004 on a spot ID, market_stats funding fields |

---

## Verification log

Independent fact-check on 2026-10-09. Method: downloaded the official pages as Markdown (`<page>.md`) and the per-endpoint OpenAPI snippets, read the SDK and ccxt source from GitHub, read PyPI JSON metadata, and made read-only, unauthenticated calls to the public REST and WebSocket API. No keys, no orders, nothing installed.

| Claim checked | Checked against | Result | Change made |
|---|---|---|---|
| Funding formula `P − clamp(I − P, …)` | [funding](https://docs.lighter.xyz/trading/funding) (formula + worked example) | **Wrong sign** | Fixed to `P + clamp(I − P, ±SmallClamp)`; added the worked example |
| `current_funding_rate` vs `funding_rate` "Not documented" | [websocket-reference](https://apidocs.lighter.xyz/docs/websocket-reference) | **Wrong**: documented (estimate of upcoming vs last payment) | Fixed in WS, Funding, Adapter plan; removed that open question; added a units question |
| `market_stats` perps-only "per ccxt" | WS reference + live probe (error 30004 on `market_stats/2049`) | Confirmed by the official docs | Re-sourced to official docs |
| Volume quota: "Cancels are free" | [volume-quota-program](https://apidocs.lighter.xyz/docs/volume-quota-program) | Partly wrong: single cancels are free, **cancel-all consumes quota** | Clarified; answered part of the cancel-all open question |
| `price_protection` semantics "Not documented" | [sendTx ref](https://apidocs.lighter.xyz/reference/sendtx), SDK `send_tx` | Semantics still undocumented; **default is `true`** | Added the default and that the SDK doesn't pass it |
| ccxt: fetchBalance / post-only "did not appear" (UNVERIFIED) | [ccxt lighter.py](https://github.com/ccxt/ccxt/blob/master/python/ccxt/lighter.py) | `fetchBalance` True; `postOnly` supported via `createOrder`; `fetchTrades`, `fetchFundingRateHistory`, `fetchOrder`, `createOrders` False | Replaced with the source-verified list |
| ccxt "needs L1 private key" | ccxt comparison page + source | Confirmed. Source also shows `change_api_key()` at index 254 and a default **10 bp builder fee** to account 718718 on Plus/Premium | Added both as new caveats and gotchas |
| lighter-sdk 1.1.6, 2026-09-30, Apache-2.0, Python ^3.8 | [PyPI JSON](https://pypi.org/pypi/lighter-sdk/json), pyproject, LICENSE | Version/date confirmed. Licence is inconsistent (LICENSE Apache-2.0, pyproject "NoLicense", PyPI none). Wheel pins `urllib3<2.1.0` | Corrected the licence and dependency notes |
| `SignerClient(url, account_index, {idx: key})` | [signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py) | Confirmed; **chain ID falls back to 304 (mainnet)** for unknown URLs; multi-key clients round-robin keys | Added as gotchas; adapter passes `chain_id` explicitly |
| SDK `WsClient` limitations | [ws_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/ws_client.py) | Confirmed; also handles `connected`, `ping`, `shutdown` | Added `connected`/`shutdown` handling (marked SDK-only) |
| Spot IDs on `order_book`/`candle` (UNVERIFIED), snapshot depth | Live WS probe on mainnet | Spot works for `order_book`, `ticker`, `trade`, `candle`; snapshot was full depth; snapshot `begin_nonce` 0 | Marked observed live; removed that open question |
| Market ID ranges | Live `orderBookDetails` mainnet + testnet | Mainnet has **perps at 4095–4099**; testnet uses 4095–4099 for its markets | New top gotcha: never share maps across envs or infer type from ID |
| Rate-limit scope (UNVERIFIED per IP or L1) | [rate-limits](https://apidocs.lighter.xyz/docs/rate-limits) | Docs: limits apply to both IP and L1; authenticated → L1 only; separate sendTx bucket stated only for Plus/Premium | Rewrote; Standard shared bucket marked as inference |
| Rate-limit weights, WS limits, tx-type limits, order caps, cooldown, error codes | [rate-limits](https://apidocs.lighter.xyz/docs/rate-limits), [data-structures](https://apidocs.lighter.xyz/docs/data-structures-constants-and-errors) | Confirmed | Added missing weight-3000 endpoints, 23002/23004, cap errors 21717–21720; flagged "Default 40/min" scope as UNVERIFIED |
| No rate-limit headers | Live response headers | Confirmed (CloudFront headers only) | Marked observed live |
| Key permissions: secure withdrawal with API key alone | [api-keys](https://apidocs.lighter.xyz/docs/api-keys), [wasm-signer](https://apidocs.lighter.xyz/docs/wasm-signer), [deposits-transfers-and-withdrawals](https://apidocs.lighter.xyz/docs/deposits-transfers-and-withdrawals) | Confirmed | Verdict wording now says "No" explicitly; added owner decision |
| Key index 0–3 reserved, 255 = all, auth token 8 h, read-only tokens | api-keys, get-started | Confirmed | None |
| Maker-only keys (Premium, 251, 1 h cooldown) | api-keys, llms index | Confirmed; `setMakerOnlyApiKeys` replaces the whole list | Added; withdraw ability of maker-only keys added as open question |
| Order types, TIF, post-only cancel, reduce-only, STP enums, cancel-all TIF/255 | trading, wasm-signer, order-types, SDK constants | Confirmed | Added 21733, 21728, 21751 codes and the 21159 STP/integrator-fee restriction |
| Dead-man switch semantics | data-structures, account ref, ccxt source | Still undocumented; `/account.cancel_all_time` field and error 21122 exist; ccxt limits 5 min–15 d | Added (ccxt part marked UNVERIFIED) |
| Fat-finger band ±5% | [order-types](https://docs.lighter.xyz/trading/order-types-and-matching) | Confirmed; mark-only fallback; SL/TP use trigger | Added; added order-margin rule (new) |
| Speed bumps per tier | account-types, trading-fees, core-concepts | Confirmed, incl. Plus 300 vs 200 ms conflict; Standard cancels are 300 ms | Emphasised the cancel bump (kill switch) |
| Instrument rules, SOL/LIT examples, testnet minimums | Live `orderBookDetails`, contract-specifications, trading page | Confirmed. Max-leverage derivation is backed by docs ("10x -> 1000", SOL IMR 4%) | Removed UNVERIFIED on leverage derivation; added `supported_*_decimals`, `is_frozen`, force-reduce-only example |
| Fees per tier | account-types, trading-fees | Confirmed; per-market fee fields are in percent per [orderBooks ref](https://apidocs.lighter.xyz/reference/orderbooks) | Added units; per-fill fee unit marked as inference |
| REST endpoints "path not checked" (`orderBooks`, `markPriceCandles`, `exchangeStats`) | Reference OpenAPI snippets | Paths confirmed | Filled in; added `GET /` status and `accountOrders` |
| Candles resolutions, 500 cap; fundings 750 cap; orderBookOrders 1–250; recentTrades 1–100 | Reference OpenAPI snippets | Confirmed | Added observed `fundings` shape (seconds, unsigned rate + direction) |
| Environments, chain IDs, colocation, contract address | [environments](https://apidocs.lighter.xyz/docs/environments) | Confirmed | None |
| Testnet $500 faucet | examples README; web search | Only the SDK README says it; no other official source | Kept **UNVERIFIED** |
| UTA web-only | [unified-trading-accounts](https://docs.lighter.xyz/trading/unified-trading-accounts), SDK | Product docs say web-only, but SDK exposes `update_account_config` | Added note, marked UNVERIFIED |
| account-types Python snippet | account-types vs signer_client.py | Snippet uses outdated constructor kwargs | Added to "docs disagree" |

### Second pass — 2026-10-10

Method: re-downloaded all 48 official API and product pages used above (`<page>.md`) into a fresh folder and byte-compared them with the 2026-10-09 copies: **all unchanged** (latest `updatedAt` 2026-10-08, rate-limits page). Then re-read every safety-relevant claim at source, re-read the SDK and ccxt source on GitHub (`main`/`master`, SDK head commit `04bee9ba` "v1.1.6"), re-read PyPI JSON, and repeated read-only, unauthenticated GETs on mainnet and testnet. No keys, no orders, nothing installed.

| Claim checked | Checked against | Result | Change made |
|---|---|---|---|
| Verdict **full**; signed-tx trading, cancel-all incl. scheduled, batch, sub-accounts | [trading](https://apidocs.lighter.xyz/docs/trading), [wasm-signer](https://apidocs.lighter.xyz/docs/wasm-signer) | Confirmed | None |
| Key permissions (API key alone can trade + secure-withdraw + same-owner transfer; L1 sig for ChangePubKey, other-owner transfer, fast withdrawal) | [api-keys](https://apidocs.lighter.xyz/docs/api-keys), [wasm-signer](https://apidocs.lighter.xyz/docs/wasm-signer), [deposits-transfers-and-withdrawals](https://apidocs.lighter.xyz/docs/deposits-transfers-and-withdrawals) | Confirmed; no withdraw-disable flag, no IP whitelist documented | None |
| Maker-only keys: withdraw ability "Not documented" | [api-keys](https://apidocs.lighter.xyz/docs/api-keys) | Docs say "restricted to 0ms speed bump transactions only" plus a list that excludes withdraw/transfer | Reworded: implied no, still **UNVERIFIED**; open question 12 widened to transfers |
| "Default 40/min" scope: "order txs (create/cancel/modify) follow sendTx limits" | [volume-quota-program](https://apidocs.lighter.xyz/docs/volume-quota-program), [rate-limits](https://apidocs.lighter.xyz/docs/rate-limits) | **Partly wrong for cancels**: only 14/16/17/28 consume quota; "Other types … has separate rate limits"; "Cancels do not consume quota" → single cancels likely capped at 40/min | Rewrote the bullet (UNVERIFIED inference); added to cancel rows, Gotcha 26, open question 2 |
| Rate-limit tiers, weights, WS limits, order caps, breach behaviour, cooldown | [rate-limits](https://apidocs.lighter.xyz/docs/rate-limits) | Confirmed; page names only the mainnet base URL | Added "testnet limits Not documented"; added 23005 |
| Speed bumps per tier | [account-types](https://apidocs.lighter.xyz/docs/account-types), [trading-fees](https://docs.lighter.xyz/trading/trading-fees) | Confirmed; the Plus conflict covers **maker** latency too (0 ms vs 200 ms) | Clarified in Speed bumps row and Gotcha 21 |
| Order types, TIF (2 = post-only), reduce-only, `client_order_index` uint48 unique across markets, expiry 5 min–30 d, `order_version` | [trading](https://apidocs.lighter.xyz/docs/trading), SDK constants | Confirmed | None |
| Cancel of front-end orders "by the exchange-assigned id" | [trading](https://apidocs.lighter.xyz/docs/trading) | Docs literally say `trade_id`; signer argument is `order_index` | Quoted exactly, marked **UNVERIFIED**, added to "docs disagree" |
| Fat-finger "±5% band" in the adapter plan | [order-types](https://docs.lighter.xyz/trading/order-types-and-matching) | **Misleading**: the check is one-sided (limits crossing, not resting distance) | Fixed the Trading row and the `place_order` row; added 21735 |
| Order statuses 0–16, tx types, all cited error codes | [data-structures](https://apidocs.lighter.xyz/docs/data-structures-constants-and-errors) | All 31 cited codes exist with the stated meaning | None |
| On-chain fallback: only `cancelAllOrders` | [priority-transactions](https://apidocs.lighter.xyz/docs/priority-transactions) | Contract also offers reduce-only IOC `createOrder` | Added as a manual emergency-flatten option |
| WS channels, subscribe shape, 2-min keepalive, `begin_nonce` resync, 50 ms book / 500 ms candle batching, batch 15 vs 50 | [websocket-reference](https://apidocs.lighter.xyz/docs/websocket-reference), [market-data](https://apidocs.lighter.xyz/docs/market-data) | Confirmed; also `account_market/{M}/{A}` (auth) exists | Added `account_market` and the WS auth note for `account_all_trades` |
| Environments, chain IDs 304/300, colocation `apne1-az4` | [environments](https://apidocs.lighter.xyz/docs/environments), [lighter-rh](https://apidocs.lighter.xyz/docs/lighter-rh) | Confirmed; RH **testnet also uses chain 300**; bridge API URL missing | Added both; new Gotcha 27 |
| `GET /` status endpoint | Live mainnet + testnet | Both return `network_id: 1` | Noted it can't identify the env; adapter `connect()` asserts URL ↔ env |
| Testnet $500 faucet | [examples README](https://github.com/elliottech/lighter-python/blob/main/examples/README.md); all API pages grepped; web search | Still only the SDK README | Kept **UNVERIFIED** |
| Sub-account transfers "free" | [deposits-transfers-and-withdrawals](https://apidocs.lighter.xyz/docs/deposits-transfers-and-withdrawals) vs examples README | API docs: 1 USDC-equiv minimum, `transferFeeInfo` fee charged on top and must match exactly | Added; "free" marked UNVERIFIED; open question 15 |
| Funding formula, hourly interval, clamps, payment sign | [funding](https://docs.lighter.xyz/trading/funding) | Confirmed (`*` in the Markdown formula is a rendering artefact for `+`; the worked example proves `+`) | Added WS clamp/interest values as supporting evidence for percent units |
| Fees per tier, Standard 4 sub-accounts (not deletable), Plus 16, Premium 64 | [account-types](https://apidocs.lighter.xyz/docs/account-types), [trading-fees](https://docs.lighter.xyz/trading/trading-fees) | Confirmed | None |
| Instrument rules + live examples (SOL `2`, LIT/USDC `2049`, testnet `4095`–`4099`, mainnet perps at `4095`–`4099`, `supported_*_decimals` = `*_decimals`) | Live `orderBookDetails` mainnet (239 perps / 11 spot) and testnet (3 / 2) | All values identical to 2026-10-09 | None |
| SDK: "always pass `api_key_index` explicitly" keeps one key per workload | [signer_client.py](https://github.com/elliottech/lighter-python/blob/main/lighter/signer_client.py) `process_api_key_and_nonce` | **Wrong/unsafe**: any explicit `api_key_index` (without `nonce`) bypasses the nonce manager and per-key lock | Rewrote the nonce bullets, adapter `connect()` row, Gotchas 7 and 28; open question 14 |
| SDK chain-ID fallback 304, auth-token default 10 min, signer platforms, WsClient limits, `system_setup.py` index 3 | SDK source | Confirmed (chain map also covers RH URLs) | None |
| `lighter-sdk` 1.1.6 (2026-09-30), wheel 32 MB, `urllib3<2.1.0`, licence mismatch | [PyPI JSON](https://pypi.org/pypi/lighter-sdk/json), pyproject, LICENSE | Confirmed; PyPI declares no `requires_python`; repo signer binaries total ~58 MB | Added both notes |
| ccxt 4.5.85, needs L1 key, apiKeyIndex 254, builder fee 718718/1000 on Plus/Premium, 5 min–15 d dead-man, `has` map | [PyPI JSON](https://pypi.org/pypi/ccxt/json), [ccxt lighter.py](https://github.com/ccxt/ccxt/blob/master/python/ccxt/lighter.py), [ccxt comparison](https://docs.ccxt.com/docs/comparisons/ccxt-vs-lighter-api) | Confirmed | Added pro `has` extras (`watchMarkPrice(s)`, `watchLiquidations`) and `rateLimit` 1000 ms |

### Phase 2 build findings (2026-10-10)

From building and testing the read-only market data adapter against the public mainnet endpoints (the Lighter builder's report, with the docs re-downloaded on 2026-10-10, and the integration run). No key was used and no order was placed.

**Re-check items**

- **Fee units:** confirmed. The `orderBooks` reference says "Taker and maker fees are in percentage". Every market read `"0.0000"`.
- **Funding units:** see open question 1 (still not stated; the ÷100 reading is supported, not confirmed).
- **Server ping and shutdown:** not in the WebSocket reference. They are only in the official SDK's `ws_client.py` (answer `ping` with `pong`; `shutdown` carries `close_in_ms`). Neither was seen in about 150 s of live socket time.
- **`count_back`:** undocumented ("required int64"). Observed: the server returns the newest max(`count_back`, bars in [start, end]) bars with `t <= end_timestamp`, capped at 500, including the forming bar.
- **Candle and `market_stats` fields:**
  - REST candles omit zero values, so a missing `v` means 0.
  - Every `market_stats` field the adapter uses is documented.
  - `spot_market_stats` rows also carry `best_bid_price` / `best_ask_price`, which the docs don't list.

**Error frames**

- They look like `{"error":{"code":30004,"message":"Failed to fetch "}}` (a spot id on `market_stats`) and `{"error":{"code":30005,"message":"Invalid Channel:  (marketId)"}}` (`order_book/9999`).
- They name no channel, and subscribe answers arrive out of order, so an error cannot be tied to the subscribe that caused it. The adapter detects a refused book subscribe by a 10 s snapshot timeout instead.
- `unsubscribe` is answered with `{"type":"unsubscribed","channel":"order_book:1"}`. The greeting is `{"session_id":"…","type":"connected"}`.

**`market_stats/all`**

- The first frame is `subscribed/market_stats`: a map of 235 markets keyed by market-id string, about 146 KB.
- After that, `update/market_stats` arrives about once a second with 40-55 changed markets (25-35 KB), each a full row.
- Markets without a book send `""` for best bid, best ask and mid; a market with no trade yet has last price `"0.000"`.
- `funding_timestamp` is the last payment time plus 1 ms (`1791640800001`).
- Observed `current_funding_rate` values: ETH 0.0008-0.0010, BTC 0.0000-0.0002, SOL -0.0010/-0.0011, PRL 0.0012, LIT 0.0003, HYPE 0.0006.

**Order books**

- The `nonce` is a global sequencer counter: the same value appears on the BTC, ETH and LIT books at the same instant. `begin_nonce == previous nonce` still holds per market channel: 416 recorded diffs and 30 s live on 6 books, with no gap.
- Snapshot depth: BTC 1535 bids / 1404 asks (108 KB); PRL 147 / 45.
- PRL is genuinely thin: about 65-140 bps wide during the integration run, and its book can stay unchanged for more than 5 s (the Market Overview then takes its bid and ask from `market_stats`).
- **Lighter's PRL (market 4097) is a different coin from Binance's `PRLUSDT`.** On 2026-10-10 Lighter's PRL traded near 1.40 USDC and Binance's near 0.112 USDT, about 12.5 times apart; Lighter's BB (market 211, 8.8176) and Binance's `BBUSDT` (0.009465) were about 930 times apart. Both get their own asset id (`PRL@lighter`, `BB@lighter`) and never pair across venues (DECISIONS D-069).

**Trades**

- The subscribe answer lists the last 50 trades newest first, plus up to 38 `liquidation_trades` going back about 18 h.
- Trades in one block share a timestamp.
- Trade rows also carry `market_symbol`, `market_kind`, `ask_order_version` and `bid_order_version`, which the docs don't list.

**Candles**

- At a minute boundary one `update/candle` message carried 2 bars: the old bar's final state, then the new bar.
- 1d bars open at 00:00 UTC.
- REST numbers carry float noise (`v` 0.6491799999999989), and prices are sometimes JSON integers (82739).

**`orderBookDetails` (mainnet)**

- 239 perps and 11 spot markets; about 43 are left out (inactive, or force-reduce-only stocks and other real-world assets). The engine listed 197 perps and 10 spot markets.
- Spot entries have no `market_config`.
- MKR (inactive) has `min_initial_margin_fraction` 0.
- `supported_*_decimals` equal `*_decimals` on every market.
- Two spot names are lower case (`rhQQQ`, `rhSPY`).

**Other**

- The WebSocket's compressed connection and Windows TLS through truststore both work.
- **Integration run (Windows dev machine, 2026-10-10):**
  - Ping round trip 78-219 ms; WebSocket close 0.1 s.
  - About 4 BTC book updates a second after the hub's 250 ms coalescing (about 90 raw updates a second across the 6 watchlist books).
  - A simulated 35 s network cut was detected as dead after 10 s, and the link reconnected and re-subscribed by itself 9.5 s after the network returned.
  - The REST budget (30 a minute) dipped to 24 left during a full candle sweep including 3d and 1w.
