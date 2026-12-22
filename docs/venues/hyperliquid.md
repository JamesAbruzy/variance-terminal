# Hyperliquid — API research

> Researched 2026-10-09 for Phase 1. Every trading-safety claim cites a source; anything not confirmed in official docs is marked **UNVERIFIED**.

Reference links such as [S9] point to the numbered list in **Sources** at the bottom. The official sources are:
- the Hyperliquid GitBook docs ([S1]–[S34], [S50], [S51], [S53]–[S55], [S61], [S63], [S65], [S67]);
- the official `hyperliquid-dex` GitHub repos ([S35]–[S41], [S52], [S57], [S62], [S64], [S66]).

ccxt's own source and docs ([S42]–[S44], [S58], [S59]) are authoritative for **ccxt's** behaviour only, not for the venue's.

Everything else is third-party. Any claim that rests only on a third-party source is marked **UNVERIFIED**.

We made **no exchange API calls** for this research. Phase 1 has no exchange connections, so every value below comes from documentation, SDK source code and PyPI metadata, not from live responses. The doc was fact-checked line by line on 2026-10-09, then checked again independently against the live docs and SDK source on 2026-10-10 (see **Verification log**).

---

## Verdict — usable public trading API? **full**

Hyperliquid has a complete, documented public API for perps and spot. It has two REST endpoints: `POST /info` for reads and `POST /exchange` for signed actions. There is also a WebSocket that carries market and user streams, and it can also carry info requests and signed actions [S1][S6][S9][S10][S12].

What the API covers [S9]:
- limit orders with GTC, ALO (post-only) and IOC
- reduce-only
- 128-bit client order IDs
- modify and batch modify
- cancel by oid or by cloid
- batch orders
- a dead-man switch (`scheduleCancel`)

There is a public testnet with a faucet [S1][S33]. The official Python SDK is maintained, although its last release (0.24.0) and last commit were on 2026-06-04 [S35][S36][S66]. ccxt supports the venue as `hyperliquid` [S42][S58].

Delegated **API ("agent") wallets** can sign for the master account and its sub-accounts [S5]. The official SDK says they cannot transfer or withdraw funds [S41]. **Caveat:** some fund-moving actions are signed as L1 actions, the same way orders are. In the docs these are `vaultTransfer` and `hip3LiquidatorTransfer` [S9]. In the SDK they are also `createSubAccount`, `subAccountTransfer` and `subAccountSpotTransfer` [S37]. Whether an agent key may sign them is **not documented**, so "agent = trade-only" is only partly verified (see Authentication).

The main constraints for this terminal:
- There is **no IP whitelist** for keys (not documented).
- Each address has an **address-based action budget** that grows only with traded volume [S16].
- You need **$100k of volume before you can create sub-accounts** [S23].
- A WebSocket allows **at most 10 unique users per IP** for user streams [S16].
- The API is officially **"v0"**, and a **breaking v1** is announced with no date [S2].

None of these block us, but they shape the adapter design (see Adapter plan and Gotchas).

## Official sources — docs, API reference, SDKs, status page, changelog URLs

| What | URL | Notes |
|---|---|---|
| Docs home (GitBook) | https://hyperliquid.gitbook.io/hyperliquid-docs | Machine-readable index at `/llms.txt` [S34]. Every page header says it can be read as Markdown by adding `.md` to its URL. |
| API overview | https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api | Mainnet/testnet URLs and the SDK list [S1] |
| Info endpoint (reads) | …/for-developers/api/info-endpoint (+ `/perpetuals`, `/spot`) | [S6][S7][S8] |
| Exchange endpoint (signed actions) | …/for-developers/api/exchange-endpoint | [S9] |
| WebSocket | …/for-developers/api/websocket (+ `/subscriptions`, `/post-requests`, `/timeouts-and-heartbeats`) | [S10]–[S13] |
| Rate limits | …/for-developers/api/rate-limits-and-user-limits | [S16] |
| Tick & lot size | …/for-developers/api/tick-and-lot-size | [S4] |
| Nonces & API wallets | …/for-developers/api/nonces-and-api-wallets | [S5] |
| Signing | …/for-developers/api/signing | [S15] |
| Error responses | …/for-developers/api/error-responses | [S14] |
| Optimizing latency / priority fees | …/for-developers/api/optimizing-latency, …/priority-fees | [S17][S18] |
| Official Python SDK | https://github.com/hyperliquid-dex/hyperliquid-python-sdk · PyPI `hyperliquid-python-sdk` | Listed in the docs [S1][S35][S36] |
| Community SDKs (listed in docs) | TS: `nktkas/hyperliquid`, `nomeida/hyperliquid`; Rust: `infinitefield/hypersdk` | The docs mark these as community-written [S1] |
| ccxt | https://docs.ccxt.com/#/exchanges/hyperliquid | Listed in the docs [S1][S42] |
| Support channel | Discord `#api-traders` (https://discord.gg/hyperliquid) | Recommended in the docs for technical integration questions [S53] |
| Status page | https://hyperliquid.statuspage.io/ | Atlassian Statuspage titled "Hyperliquid Status" [S45]. **UNVERIFIED** as official, because the docs don't link to it. |
| API changelog | **Not documented** | There is no official API changelog. The API is "v0", with a breaking v1 planned [S2]. Watch the Python SDK releases [S36] and the docs as a proxy. |

## Products & symbols — perp/spot, native symbol format, mapping to our normalised format (`SOL-PERP`, `LIT/USDC`)

**Products.**
- **Validator-operated perps** are linear and have no expiry. They are USDC-margined and **USDT-denominated**: the oracle price is in USDT, but collateral and PnL are in USDC, with no FX conversion. So they are technically quanto contracts [S24]. Exceptions: `PURR-USD` and `HYPE-USD` use a USDC-denominated oracle [S24].
- **Spot** pairs trade on the same chain [S8].
- **HIP-3 builder-deployed perps** live on separate "perp dexs" [S3][S6].
- **Hyperps** are pre-launch perps with no external oracle. Their funding is computed against an EMA of their own mark price, so they are not comparable with CEX funding [S54].
- **Outcome assets** also exist [S3]. They are out of scope for us.

**Native identifiers.** Info and WS requests use a **coin string**. Signed exchange actions use an **integer asset id** [S3][S9].

| Market | Coin string (info / WS) | Asset id (exchange actions) | Source |
|---|---|---|---|
| Perp, first dex | Name from `meta.universe`, e.g. `"SOL"`, `"BTC"` | Index in `meta.universe` (BTC = 0 on mainnet) | [S3][S9] |
| Perp, HIP-3 dex | `"{dex}:{coin}"`, e.g. `xyz:XYZ100` | `100000 + perp_dex_index*10000 + index_in_meta` | [S3][S6] |
| Spot | `"PURR/USDC"` for PURR; `"@{index}"` for all other pairs | `10000 + spotMeta.universe[i].index` (PURR/USDC = 10000) | [S3][S6][S8] |

**Spot naming.**
- A `spotMeta.universe[i]` entry has `name`, `index`, `isCanonical` and `tokens: [baseTokenIndex, quoteTokenIndex]` (PURR/USDC is `[1, 0]`). Look these token indexes up in `spotMeta.tokens` to get the base and quote token names [S8]. Match on each token's `index` field, not on its position in the list. That is what the official SDK does [S64], and it stays correct if the list is ever not dense.
- The docs' own example: HYPE has token index 150, and the mainnet spot pair `@107` has `tokens: [150, 0]` [S6].
- **Spot asset ids differ between mainnet and testnet.** For example, HYPE has spot id 107 on mainnet and 1035 on testnet [S3]. Never hard-code them; load `spotMeta` per environment.
- **The UI can show a different name from the chain.** For example, `BTC/USDC` in the web app is `UBTC/USDC` on HyperCore [S6]. Map symbols from `spotMeta` token names, never from what the web UI shows.

**Mapping to our normalised format:**

| Normalised | Hyperliquid | How |
|---|---|---|
| `SOL-PERP` | coin `"SOL"`, asset = index of `"SOL"` in `meta.universe` (dex `""`) | Build the map from `meta` at connect time. |
| `LIT/USDC` | Spot pair whose base token name is `LIT` and quote token name is `USDC` | Search `spotMeta.universe` for `tokens == [idx(LIT), idx(USDC)]`. Store its `name` (`@N` or canonical) as the coin string, and `10000 + index` as the asset id. If no such pair exists, the symbol is unsupported. **Note:** in the reference UI (`grid-editor-lit-spot-out-of-range.jpg`), LIT/USDC is a **Lighter** spot market. For Hyperliquid it is only a format example. Whether `LIT` has a Hyperliquid **spot** pair is **UNVERIFIED** (press coverage mentions a pre-market perp listing only). |
| HIP-3 perps | `"{dex}:{coin}"` | **Not representable yet** (`docs/DECISIONS.md` D-027): `SOL-PERP` always means the first (default) dex, and the adapter leaves HIP-3 markets out of `get_markets()`. A form such as `DEX:COIN-PERP` is reserved and needs a `symbols.py` change and its own decision before use. Out of scope until Phase 6+. |
| ccxt symbols (cross-check only) | `SOL/USDC:USDC` (perp), `PURR/USDC` (spot) | [S43] |

**Prefixed perp names.** Some perps carry a `k` prefix (`kPEPE`, `kBONK`, `kSHIB` appear in the official margin-tier tables [S25]). That the prefix means "1000 units" is **UNVERIFIED** in official docs. Always take names and units from `meta`, never from a CEX symbol list. Per D-027 the canonical symbol keeps the prefix (`KPEPE-PERP`), and the symbol map is built from `meta`, so `KPEPE-PERP` maps back to `kPEPE` (rebuilding the name by changing case would give `KPEPE`, which does not exist).

## Environments — mainnet/testnet REST + WS URLs, how to get testnet funds

| Env | REST (`/info`, `/exchange`) | WebSocket | Web app |
|---|---|---|---|
| Mainnet | `https://api.hyperliquid.xyz` | `wss://api.hyperliquid.xyz/ws` | https://app.hyperliquid.xyz |
| Testnet | `https://api.hyperliquid-testnet.xyz` | `wss://api.hyperliquid-testnet.xyz/ws` | https://app.hyperliquid-testnet.xyz |

Sources: REST [S1][S40]; WS [S10]. ccxt also has the testnet URLs built in (`urls.test`) [S58].

- **Testnet funds.**
  - The faucet is at https://app.hyperliquid-testnet.xyz/drip and gives **1,000 mock USDC**.
  - It **requires a prior mainnet deposit from the same address** [S33].
  - Email-login (Privy) wallets have different addresses on mainnet and testnet. Export the key into a browser wallet first [S33].
  - How often you can claim is **Not documented**.
- **Signing is per network.**
  - L1 actions sign a "phantom agent" whose `source` is `"a"` on mainnet and `"b"` on testnet [S38].
  - User-signed actions carry `hyperliquidChain: "Mainnet" | "Testnet"` [S9][S38].
  - So a testnet signature cannot be replayed on mainnet.
- **Asset ids and token ids differ by network** [S3] (see above).
- **Margin tiers on testnet are lower than on mainnet**, to make testing easier [S25]. Leverage and size limits found on testnet do not carry over.

## Authentication — key type, signing scheme, API/agent keys, can keys be trade-only with withdrawals disabled? IP whitelist?

### Key type and signing

- **Key type.** There are no API key/secret pairs.
  - Every request to `/exchange` is signed with an **Ethereum secp256k1 private key** [S9][S15].
  - The request body is `{action, nonce, signature, vaultAddress?, expiresAfter?}` [S9].
  - `/info` needs no auth [S6].
- **Two signing schemes** [S15][S38]. Mixing them up is the #1 pitfall named in the docs.
  - **L1 actions** (orders, cancels, modify, leverage, `scheduleCancel`, `vaultTransfer`, …):
    1. Msgpack-encode the action.
    2. Append the nonce (8 bytes, big-endian).
    3. Append `0x00`, or `0x01` followed by the 20-byte `vaultAddress`.
    4. If `expiresAfter` is set, append `0x00` followed by its 8 bytes.
    5. Keccak-hash the result.
    6. Sign the hash as EIP-712 `Agent{source, connectionId}`, with domain `Exchange` / version `1` / chainId `1337` / zero verifying contract.

    This layout comes from the SDK source [S38]. The docs page tells you to copy the SDK [S15].
  - **User-signed actions** (`withdraw3`, `usdSend`, `spotSend`, `usdClassTransfer`, `sendAsset`, `approveAgent`, `approveBuilderFee`, `userSetAbstraction`, …) use human-readable EIP-712 with `hyperliquidChain` and `signatureChainId` [S9]. The SDK uses `signatureChainId = "0x66eee"` and the EIP-712 domain name `HyperliquidSignTransaction` [S38].
- **Pitfalls listed in the docs** [S15]:
  - msgpack **field order** matters;
  - **trailing zeros** in number strings break the hash;
  - **lowercase every address** before signing;
  - a local "recover signer" check that returns your address does **not** prove the signature is right.

  A wrong signature fails with a confusing error such as "User or API Wallet 0x… does not exist" or "Must deposit before performing actions".

### API ("agent") wallets

- The master account approves a separate key pair with `approveAgent`, which is a user-signed action. That key can then sign **for the master account and any of its sub-accounts** [S5][S9]. API wallets can be generated in the web app at https://app.hyperliquid.xyz/API [S57].
- **Limits.**
  - Each account gets 1 unnamed agent plus up to 3 named agents, and 2 more named agents per sub-account [S9].
  - The sub-account page words it differently: "starts at 3 … increases by 2 per sub-account" [S23].
- **Expiry.**
  - You can append `valid_until <ms timestamp>` to the agent name, up to 180 days ahead [S9].
  - A default of **90 days** when no expiry is set comes from a third-party SDK guide only [S47], so it is **UNVERIFIED**.
- **Trade-only, no withdrawals: partly verified.**
  - The official SDK example says the agent "does not have permission to transfer or withdraw funds" [S41].
  - Withdrawals (`withdraw3`) and external transfers (`usdSend`, `spotSend`, `sendAsset`) are **user-signed** actions [S9].
  - The docs describe `agentSendAsset` as "similar to send asset, but can be signed by an agent". That implies plain `sendAsset` cannot be agent-signed. For `agentSendAsset`, `destination` must equal the source address [S9], so it only moves funds between your own balances (perp dex ↔ spot).
  - **Not documented, so treat as a risk:** two fund-moving actions on the official exchange page are signed as **L1 actions**, because they carry no `hyperliquidChain` field [S9]:
    - `vaultTransfer`: deposit into or withdraw from a vault;
    - `hip3LiquidatorTransfer`: deposit into an HIP-3 DEX's backstop liquidator, from which only the principal can be withdrawn.

    The SDK also signs `createSubAccount`, `subAccountTransfer` and `subAccountSpotTransfer` as L1 actions [S37]. A third-party auth guide [S60] says agents "can only sign L1 actions, not transfers", but its own table lists `vaultTransfer` and `subAccountTransfer` as L1 actions. So it contradicts itself, and it is **UNVERIFIED** either way. If agents can sign these, a leaked agent key could move margin between your sub-accounts, or **deposit it into a vault controlled by someone else**.
  - Separately, a leaked agent key can always lose money by **trading**, e.g. by crossing into an attacker's orders on a thin book.
  - Bottom line: agent keys are not "withdrawals disabled" in the CEX sense.
  - An agent can also switch a sub-account's margin mode (`agentSetAbstraction`) [S9].
- **Queries must use the master or sub-account address.** The agent's own address returns empty results [S5][S6].
- **Checking a configured key at startup.** `userRole {user: <agent address>}` returns `{"role":"agent","data":{"user":"0x…master"}}`. For a sub-account it returns `{"role":"subAccount","data":{"master":"0x…"}}`, and an unknown address returns `"missing"` [S6]. The request costs weight 60 [S16]. The adapter should check that every agent belongs to the configured master, and that every configured sub-account belongs to that master, before it ever arms.
- **Never reuse an agent address.** After an agent is deregistered, expires, or the registering account runs out of funds, its nonce state can be pruned. Old signed actions could then be **replayed** [S5].

### IP whitelist

**Not documented.** We found nothing in the official docs. A third-party integration guide says Hyperliquid "does not support IP whitelisting for API keys" [S48] (**UNVERIFIED**).

**Impact on our Safety rule 5:** we cannot IP-lock Hyperliquid keys, and we cannot fully guarantee "withdrawals disabled" (see above). Compensating controls:
- Only **agent** keys ever go on the VPS. The master key stays offline.
- Use one agent per sub-account/process.
- Set a short `valid_until`.
- Revoke a leaked agent by approving a new agent under the same name, or a new unnamed agent. That deregisters the old one [S5]. This needs the master key.
- Keep only the capital each grid needs in each sub-account.

### Nonces and `expiresAfter`

- **Nonces** [S5][S9]:
  - Use the current time in ms.
  - The chain keeps the 100 highest nonces **per signer** (the agent address when an agent signs).
  - A new nonce must be greater than the smallest of those 100, must never have been used, and must fall inside (block time − 2 days, block time + 1 day).
  - Because nonces are per signer, one agent signing for several sub-accounts shares **one** nonce set. The docs recommend **one API wallet per sub-account / per trading process**, an atomic counter, and batching about every 0.1 s.
- **`expiresAfter`** (optional, ms). The action is rejected after this time. User-signed actions don't support it. An action cancelled because its `expiresAfter` is stale costs **5×** the normal address rate-limit weight [S9].
  - The web app uses the same idea. It rejects an action with "Action already expired" if the L1 has not accepted it within **15 s**. This protects against delayed orders on a bad connection or a congested chain [S65].
  - **Our recommendation (derived, not a venue rule):** set `expiresAfter ≈ now + 10–15 s` on order actions, so a delayed order never lands after the grid has moved on. Accept that each stale action then costs 5× weight. Don't set it on cancels, because a late cancel is still useful.

## Sub-accounts — support, how to select one per request

- **Supported** [S23].
  - "Up to 10 sub-accounts can be created after reaching $100,000 in volume".
  - After that, every extra $100M of volume allows 1 more, up to **50**.
  - Sub-account volume counts toward the master. All sub-accounts share the master's fee tier, but referral discounts don't apply to them [S20][S23].
- **Selecting one per request.**
  - Sub-accounts (and vaults) **have no private keys**. The master, or an agent of the master, signs. The top-level `vaultAddress` is set to the sub-account address [S9][S5].
  - `vaultAddress` is part of the signed hash [S38], so it cannot be changed after signing.
  - In the Python SDK this is `Exchange(..., vault_address=...)`, set per client instance [S37]. The SDK example `basic_vault.py` shows it [S9].
  - In ccxt it is `params.vaultAddress` / `subAccountAddress` [S42][S58].
- **Reads.** Pass the sub-account address as `user` in info and WS requests [S6].
  - `subAccounts {user: master}` lists the sub-accounts. Each entry has `name`, `subAccountUser`, `master`, plus the sub-account's full `clearinghouseState` (perps) and `spotState` (spot balances) [S6].
  - So one weight-20 call returns the balances of **every** sub-account, which is a cheap way to reconcile balances.
- **Creation and funding.**
  - **Documented path (master key only):** `sendAsset` is the general transfer action "between different perp DEXs, spot balance, users, and/or sub-accounts". It has a `fromSubAccount` field and is **user-signed** [S9]. `usdClassTransfer` (spot ↔ perp) also accepts a `subaccount:0x…` suffix on `amount` [S9].
  - **SDK-only path:** the SDK has `create_sub_account(name)`, `sub_account_transfer(...)` and `sub_account_spot_transfer(...)` [S37]. They sign `createSubAccount` / `subAccountTransfer` / `subAccountSpotTransfer` as **L1** actions. These three schemas are **not** on the official exchange-endpoint page [S9], so they are **UNVERIFIED** in the docs.
  - Plan: create and fund sub-accounts by hand in the web UI. The engine never calls fund-moving actions. Do **not** rely on the agent key being unable to (see Authentication).
- **Isolation.**
  - Each sub-account is its own address and counts as a separate user for address-based rate limits [S16].
  - Nonces are per signer, not per sub-account [S5].
  - `scheduleCancel` also takes `vaultAddress` [S9], so each sub-account needs its own dead-man switch.
- **Vaults.** Legacy HyperCore vaults use the same `vaultAddress` mechanism. They support validator-operated perps only, with no spot or HIP-3 [S31][S32]. We don't need them.
- **Agent count.** Each sub-account adds 2 named agents [S9]. With one agent per sub-account, as recommended in [S5], the budget is enough.

## Rate limits — exact budget model, weights, WS limits, what happens on breach

All figures are from [S16] (verified verbatim) unless another source is cited.

**1. Per-IP REST weight: 1200 per minute** (shared by all REST requests).

| Request | Weight |
|---|---|
| Exchange action | `1 + floor(batch_length / 40)` (1 order = 1; 79 orders = 2) |
| Info: `l2Book`, `allMids`, `clearinghouseState`, `orderStatus`, `spotClearinghouseState`, `exchangeStatus` | 2 |
| Info: `userRole` | 60 |
| Info: every other documented request (e.g. `openOrders`, `meta`, `candleSnapshot`, `userFills`) | 20 |
| Extra per 20 items returned | `recentTrades`, `historicalOrders`, `userFills`, `userFillsByTime`, `fundingHistory`, `userFunding`, `nonUserFundingUpdates`, `twapHistory`, `userTwapSliceFills(ByTime)`, `delegatorHistory`, `delegatorRewards`, `validatorStats` |
| Extra per 60 items returned | `candleSnapshot` |
| Explorer API | 40 per request (`blockList` +1 per block) |

**2. Per-IP WebSocket limits**
- Max 10 connections.
- Max 30 new connections per minute.
- Max 1000 subscriptions.
- **Max 10 unique users across user-specific subscriptions.**
- Max 2000 messages sent to Hyperliquid per minute (all connections).
- Max 100 simultaneous in-flight `post` messages.
- Whether info requests and actions sent over WS `post` [S12] also count against the 1200 REST weight is **Not documented**. Budget them as if they do, until we measure it.

**3. Per-address action limit.** This applies to actions only, not info requests. Sub-accounts count as separate users.
- **Budget.** Each address gets **1 request per 1 USDC traded** (cumulative since the address was created), plus an initial **10,000-request buffer**.
- **When exhausted.** The address gets **1 request every 10 seconds**.
- **Cancels** have a higher cap, `min(limit + 100000, limit * 2)`, so open orders can still be cancelled.
- **Batches.** A batch of n orders or cancels counts as **1** request for the IP limit but **n** for the address limit.
- **Buying more.** The `reserveRequestWeight` action buys extra capacity at **0.0005 USDC per request**, paid from the perps balance. A `destination` can pay for another user [S9].
- **Reading the budget.** `userRateLimit {user}` returns `cumVlm`, `nRequestsUsed`, `nRequestsCap` and `nRequestsSurplus` [S6]. Use it to show the rate budget in our UI.

**4. Open orders per user.**
- The default is **1000**, plus 1 per 5M USDC of volume, capped at 5000.
- When an order is placed while the user already has 1000 or more open orders, it is **rejected if it is reduce-only or a trigger order**.
- The section says sub-accounts are "treated as separate users", so the cap is probably per sub-account. The page does not say so explicitly for open orders: **UNVERIFIED**.

**5. Congestion.** During high congestion, each address may use up to 2× its previous day's maker share of block space, computed once per UTC date. The docs also suggest not resending cancels whose results were already returned.

**6. Daily cap.** Accounts in unified-account or portfolio-margin mode are capped at **50k user actions per day**. Standard mode has no such cap [S27].

**On breach.**
- The address limit is documented above (1 request every 10 s).
- **The response to an IP-limit breach is Not documented** in the official docs. Third-party guides mention HTTP 429 and `Retry-After`, which is **UNVERIFIED**.
- The EVM JSON-RPC limit (100 req/min) doesn't apply to us.

## Market data (REST) — instruments/metadata, order book, trades, candles + supported timeframes, funding (current + history)

Every read is `POST {base}/info` with a JSON `type` [S6].

| Need | Request | Notes | Source |
|---|---|---|---|
| Perp instruments | `meta {dex?}` / `metaAndAssetCtxs {dex?}` / `allPerpMetas` / `perpDexs` | `universe[]`: `name`, `szDecimals`, `maxLeverage`, `onlyIsolated?` (deprecated), `isDelisted?`, `marginMode?` (`strictIsolated` / `noCross`), plus top-level `marginTables` and `collateralToken`. The HIP-3 example also shows `marginTableId` and `growthMode` per asset. Asset ctxs add `funding`, `openInterest`, `prevDayPx`, `dayNtlVlm`, `premium`, `oraclePx`, `markPx`, `midPx`, `impactPxs`. | [S7] |
| Open-interest caps | `perpsAtOpenInterestCap {dex?}` | Returns a list of coins whose open interest is at its cap. Orders that would raise open interest on these coins are rejected (`PositionIncreaseAtOpenInterestCap` etc. [S14]). Weight 20. | [S7] |
| Spot instruments | `spotMeta` / `spotMetaAndAssetCtxs` | `tokens[]` (`name`, `szDecimals`, `weiDecimals`, `index`, `tokenId`, `isCanonical`, …) and `universe[]` (`name`, `tokens`, `index`, `isCanonical`) | [S8] |
| Mids | `allMids {dex?}` | Spot mids are included only for the first perp dex. If the book is empty, the last trade price is used. | [S6] |
| Order book | `l2Book {coin, nSigFigs?, mantissa?}` | **At most 20 levels per side.** Each level has `px`, `sz` and `n`; `n` is the order count per the WS type [S11], although the REST example comment says "number of levels". `nSigFigs` is 2–5 or null (full precision); `mantissa` (1, 2 or 5) is allowed only with `nSigFigs=5`. The docs never say in words which array is bids. In the docs example, `levels[0]` has descending prices below those of `levels[1]`, so `levels[0]` = bids and `levels[1]` = asks is inferred from the example only (**UNVERIFIED** in prose). | [S6] |
| Recent trades | `recentTrades` | Appears only in the rate-limit weight list. The request shape is **Not documented**, so **UNVERIFIED**. Use the WS `trades` stream instead. | [S16] |
| Candles | `candleSnapshot {req:{coin, interval, startTime, endTime}}` | Intervals: **1m 3m 5m 15m 30m 1h 2h 4h 8h 12h 1d 3d 1w 1M**. Only the **most recent 5000 candles** are available. Fields `t T s i o c h l v n`. The REST example has OHLCV as strings, while the WS TypeScript types say `number`, so parse both. HIP-3 coins need the `dex:` prefix. | [S6][S11] |
| Funding (current) | `metaAndAssetCtxs` → `funding` per asset | The docs example `0.0000125` equals the 0.01%/8 h interest divided by 8. That indicates a **per-hour** rate, but this is inferred from the example. | [S7][S21] |
| Funding (predicted) | `predictedFundings` | For each coin, returns venue entries (`HlPerp`, `BinPerp`, `BybitPerp`) with `fundingRate` and `nextFundingTime`. Other venues' rates are in their own interval (the example's `BinPerp` next time is 8 h-aligned). First perp dex only. | [S7] |
| Funding (history) | `fundingHistory {coin, startTime, endTime?}` | Returns `coin`, `fundingRate`, `premium`, `time` | [S7] |
| Exchange health | `exchangeStatus` | Weight 2 [S16]. The request and response shapes are **Not documented** on the info pages, so **UNVERIFIED**. | [S16] |

- **Pagination.** "Responses that take a time range will only return 500 elements or distinct blocks of data". To page further, use the last returned timestamp as the next `startTime` [S6].
- **Fills.** `userFillsByTime` is documented separately: up to 2000 per response, and only the 10000 most recent fills are reachable [S6].
- **Time format.** Times are in ms and inclusive [S7].
- **Historical bulk data.** L2 book snapshots (partitioned by date and hour) and asset ctxs are in the requester-pays S3 bucket `hyperliquid-archive`. There are no candles. The bucket is uploaded "approximately once a month", and the docs say there is "no guarantee of timely updates and data may be missing" [S61].

## Market data (WebSocket) — channels, subscribe message shape, ping/heartbeat, snapshot vs delta, sequence numbers + resync

**Messages:**
- **URL**: `wss://api.hyperliquid.xyz/ws` (testnet `wss://api.hyperliquid-testnet.xyz/ws`) [S10].
- **Subscribe**: `{"method":"subscribe","subscription":{"type":"l2Book","coin":"SOL"}}`.
- **Unsubscribe**: same object with `"method":"unsubscribe"`. The `subscription` must match the original [S11].
- **Ack**: `{"channel":"subscriptionResponse","data":{<original request>}}`.
- **Data**: `{"channel":"<type>","data":...}` [S10][S11].
- **Exceptions to the channel name:**
  - `userEvents` data arrives on `"channel":"user"` [S11].
  - The server may first send the plain-text, **non-JSON** string `Websocket connection established.`. The official SDK skips it explicitly [S39]. Our parser must not crash on it.

**Channels we care about** [S11]:

| Subscription | Fields | Payload |
|---|---|---|
| `l2Book` | `coin`, `nSigFigs?`, `mantissa?`, `fast?` | `WsBook {coin, levels:[[…],[…]], time}`. **Full snapshot on every push**, no deltas. Pushed "on each block that is at least 0.5 since last push". The unit is not stated, probably seconds (**UNVERIFIED**). 20 levels, or 5 with `fast:true`. |
| `bbo` | `coin` | `WsBbo {coin, time, bbo:[bid\|null, ask\|null]}`. Sent only when the BBO changes on a block. |
| `trades` | `coin` | `WsTrade[] {coin, side, px, sz, hash, time, tid, users:[buyer,seller]}`. `side` is the **aggressing** side, with `B` = buy and `A` = sell [S2]. `tid` is a 50-bit hash of `(buyer_oid, seller_oid)`; the globally unique id is `(block_time, coin, tid)`. That `time` equals block time is an assumption (**UNVERIFIED**). |
| `candle` | `coin`, `interval` | `Candle[]`, same intervals as REST |
| `activeAssetCtx` | `coin` | Perps: `funding`, `openInterest`, `oraclePx`, `markPx`, `midPx?`, `dayNtlVlm`, `prevDayPx`. Spot: `circulatingSupply` + shared fields. |
| `allMids` | `dex?` | All mids |
| `orderUpdates` | `user` | `WsOrder[] {order:{coin, side, limitPx, sz, oid, timestamp, origSz, cloid?}, status, statusTimestamp}`. The status values are the `orderStatus` list [S6]. **The payload has no `user` field**, and neither does `userEvents`. So two sub-accounts' `orderUpdates` on one connection cannot be told apart by the message itself. The official SDK refuses a second `orderUpdates` or `userEvents` subscription per connection for exactly this reason [S39]. |
| `userFills` | `user`, `aggregateByTime?` | `WsUserFills`. Fill fields: `coin px sz side time startPosition dir closedPnl hash oid crossed fee tid feeToken liquidation? builderFee?`. **No `cloid` in the documented fill schema.** |
| `userEvents` (channel `user`) | `user` | `fills` / `funding` / `liquidation` / `nonUserCancel` (orders cancelled by the system) |
| `userFundings`, `userNonFundingLedgerUpdates`, `clearinghouseState`, `openOrders`, `spotState`, `activeAssetData`, `notification`, `webData3`, `allDexsClearinghouseState` | `user` (+ `dex`/`coin` where needed) | Account streams. Unlike `orderUpdates`, the `openOrders` and `clearinghouseState` payloads carry `user` and `dex`, and `userFills` and `spotState` carry `user`, so these can share one connection safely [S11]. |
| `fastAssetCtxs` | — | base64 + raw-DEFLATE compressed asset ctxs. The first message is a snapshot; later messages contain only changed coins. Not needed in Phase 2. |

**Ping / heartbeat** [S13]:
- The docs say the server closes any connection "if it hasn't sent a message to it in the last 60 seconds". The wording is ambiguous about who must send, so assume **60 s of silence in either direction** can close the socket.
- Send `{"method":"ping"}`; the reply is `{"channel":"pong"}`. A ping-pong exchange covers both readings of that sentence.
- The official SDK pings every 50 s [S39].
- We should ping every ~20–30 s and treat 2 missed pongs as a dead connection.

**Snapshot vs delta** [S11]:
- The book is always a full snapshot.
- For time-series streams, the subscription ack carries a snapshot of previous data, with `isSnapshot: true`. The docs say it "can be ignored if the previous messages were already processed".
- For streaming user feeds (`userFills`, `userFundings`, …), the first message has `isSnapshot: true` and later ones have `false`.

**Sequence numbers: Not documented.** There is no gap detection.

**Resync** [S10]:
- "Missed data during the reconnect will be present in the snapshot ack on reconnect". You can also query the matching info request.
- Disconnects "may happen periodically and without announcement".
- So after every reconnect we must re-subscribe, take the snapshot, and run order/position reconciliation over REST.

**WS `post`** [S12]:
- You can send any info request or signed action over the socket: `{"method":"post","id":n,"request":{"type":"info"|"action","payload":{…}}}`.
- The reply is `{"channel":"post","data":{"id":n,"response":{"type":"info"|"action"|"error","payload":…}}}`.
- On error, the payload mirrors the HTTP status and description.
- Explorer requests are not supported.

## Trading — order types, TIF incl. post-only, reduce-only, client order ids, amend, cancel, cancel-all, batch, dead-man switch / cancel-on-disconnect

All actions are `POST /exchange` (or WS `post`) [S9].

### Orders

- **Order action**: `{"type":"order","orders":[{a, b, p, s, r, t, c?}], "grouping":"na"|"normalTpsl"|"positionTpsl", "builder"?}`. The fields are:
  - `a`: asset id
  - `b`: isBuy
  - `p`: price as a string
  - `s`: size as a string
  - `r`: reduceOnly
  - `t`: `{"limit":{"tif":"Alo"|"Ioc"|"Gtc"}}` or `{"trigger":{"isMarket", "triggerPx", "tpsl":"tp"|"sl"}}`
  - `c`: cloid [S9]
- **Priority grouping.** `grouping` can also be `{"p": N}`, a priority-fee rate equal to `N / 1e8`. It is allowed only when every order is on a non-outcome asset, **and** every order is IOC or every order is a non-reduce-only ALO [S18]. An ALO priority fee is charged when the order is placed, whether or not it fills [S18]. We won't use it in Phase 5.
- **Builder fee field.** `builder: {b: address, f: N}` charges the user an extra fee of N tenths of a basis point, paid to the builder [S9]. Our engine must **never** set it. ccxt sets it by default (see SDK / ccxt support).
- **TIF** [S2][S9]:
  - `Gtc`: rests until cancelled.
  - `Alo`: add-liquidity-only, i.e. **post-only**. It is "canceled instead of immediately matching" and returns `BadAloPx` "Post only order would have immediately matched, bbo was {bbo}." [S14].
  - `Ioc`: the unfilled remainder is cancelled. If nothing fills: `IocCancel` [S14].
- **Market orders** have no native type. The UI and SDK send an **IOC limit at mid ± slippage**. The SDK default is 5% [S37], and ccxt's `defaultSlippage` is also 0.05 [S58].
- **Other types**: trigger TP/SL (stop/take, market or limit), TWAP and `trailingStop` (perps) [S9][S22].
  - TWAP uses `twapOrder` and `twapCancel`. Its suborders go out at most every 30 s, each with 3% max slippage. Running time is 5 min to 7 days, with a $100 minimum total size [S22].
  - Chase orders "run in the browser tab where they are created", so they are UI-only. Scale is a UI convenience with no API order type [S22].
- **Reduce-only**: `r: true` [S9].
- **Client order ID (`c`, cloid)**:
  - An optional **128-bit hex string**, e.g. `0x1234567890abcdef1234567890abcdef` (`0x` + 32 hex chars) [S9].
  - It is returned on `orderUpdates` [S11], and you can query and cancel by it [S6][S9].
  - Fills do **not** carry the cloid in the documented schema [S6][S11], so map fills by `oid`.
- **Response**: one status per order, `{"resting":{"oid"}}`, `{"filled":{"totalSz","avgPx","oid"}}` or `{"error":"…"}` [S9].
  - Errors that depend only on the payload (empty batch, non-reduce-only TP/SL, price too far from the reference price, some tick checks) are caught in pre-validation and return **one error for the whole batch** [S14].
  - The full list of rejection codes is in [S14]. The order-status list (`tickRejected`, `minTradeNtlRejected`, `badAloPxRejected`, `scheduledCancel`, `selfTradeCanceled`, `oracleRejected`, `perpMaxPositionRejected`, …) is in [S6].

### Amend and cancel

- **Amend**:
  - `modify {oid: number|cloid, order:{…}, a?}` and `batchModify {modifies:[…], a?}` [S9].
  - `a` is `always_place`:
    - `true`: the new order is placed **even if the cancel of the old one failed**.
    - `false` or omitted (the default): the new order must be a non-trigger **ALO**, or a **non-executable GTC**, which is then converted to ALO.
    - **`a` must be omitted when false** ("actions hashed with `a: false` will be rejected").
  - Modifies are sequenced in a block according to the new order they place [S29].
  - Whether a modify returns a **new oid**, and whether it keeps queue priority, is **Not documented**. A third-party doc says a size-only change keeps priority and a price change loses it [S49] (**UNVERIFIED**). Track orders by cloid.
- **Cancel**: `cancel {cancels:[{a, o}]}` by oid, or `cancelByCloid {cancels:[{asset, cloid}]}`. Note `a` vs `asset`.
  - Both accept the optional fast flag `f: true`. It is rejected if it refers to a trigger order.
  - The exchange page says `fast` "currently has no other effect", and future upgrades will prioritise fast cancels. The optimizing-latency page recommends always using it for non-trigger cancels [S17].
  - **`f` must be omitted when false** ("actions hashed with `f: false` will be rejected") [S9].
  - A failed cancel returns `MissingOrder` "Order was never placed, already canceled, or filled." [S14].
- **Cancel-all: Not documented.** There is no native cancel-all action.
  - Implement it as `openOrders {user}` (plus `dex` for HIP-3) followed by batched `cancel`.
  - ccxt has `cancelOrdersForSymbols` and `cancelAllOrdersAfter`, and `cancelAllOrders: False` [S42][S58].
- **Batch**: the `orders`, `cancels` and `modifies` arrays.
  - IP weight is `1 + floor(n/40)`; address weight is `n` [S16].
  - The docs recommend batching every ~0.1 s, and **keeping ALO batches separate from IOC/GTC batches**, because validators prioritise ALO-only batches [S5].

### Dead-man switch

- **Dead-man switch**: `scheduleCancel {time?}` (+ `vaultAddress`) [S9].
  - `time` must be **≥ 5 s in the future**.
  - When it fires, **all open orders** are cancelled (status `scheduledCancel` [S6]) and a trigger count goes up.
  - Omitting `time` removes the schedule.
  - At most **10 triggers per day**, reset at 00:00 UTC.
  - Whether the trigger count is per sub-account is **UNVERIFIED**.
- **Cancel-on-disconnect: Not documented.** There isn't one. Use a `scheduleCancel` heartbeat instead (see Adapter plan for the budget maths).

### Leverage, ordering and other actions

- **Leverage**: `updateLeverage {asset, isCross, leverage}` sets leverage per asset per account, not per order. `updateIsolatedMargin {asset, isBuy, ntli}` and `topUpIsolatedOnlyMargin` adjust isolated margin [S9].
- **Ordering inside a block** [S29]. There are usually 1–2 consensus batches per block. Within each, actions run in this order:
  1. Actions that send no GTC/IOC orders (this includes ALO)
  2. Cancels
  3. Actions with GTC/IOC orders

  The docs say cancels and ALO sent at time *t* "will almost always execute before IOC and GTC orders sent at time *t*", across several blocks [S17].
- **ALO queue priority** [S18]. Within a 400 ms window, resting ALO orders at a level are re-sorted by priority fee. So a zero-fee ALO can be overtaken by later ALOs that pay a fee. This matters for grid fill expectations.
- **Margin is re-checked at match time** [S29]. Margin is checked when an order is placed, and "again for the resting side at the matching of each order". A resting grid bid can therefore be cancelled at fill time (status `marginCanceled` [S6]) if the account's margin has dropped since placement.
- **Self-trade prevention** [S26]. Between orders from the same address, the **resting order is cancelled** ("expire maker"), with no fee. The cancel does not appear in the trade feed. Behaviour **across sub-accounts is Not documented**, so treat cross-sub-account fills as possible wash trades.
- **`noop`** marks a nonce as used. The docs say it can be "a more effective way to cancel in-flight orders" [S9].
- **Delisting** settles positions and **cancels open orders** [S55]. The reconciler must handle orders that disappear.

## Account — balances, positions, open orders, fills, funding payments

Use the master or sub-account address as `user`, never the agent's [S5][S6].

| Need | Info request | WS stream | Source |
|---|---|---|---|
| Perp positions, margin, withdrawable | `clearinghouseState {user, dex?}` → `assetPositions`, `marginSummary`, `crossMarginSummary`, `crossMaintenanceMarginUsed`, `withdrawable` | `clearinghouseState`, `webData3` | [S7][S11] |
| Spot balances | `spotClearinghouseState {user}` → `balances[] {coin, token, hold, total, entryNtl}` | `spotState` | [S8][S11] |
| Open orders | `openOrders {user, dex?}` / `frontendOpenOrders` (adds `isTrigger`, `triggerPx`, `reduceOnly`, `origSz`, `orderType`, `isPositionTpsl`). Spot open orders are included only with the first perp dex. **Neither documented response example shows a `cloid` field**, so whether open-order snapshots carry the cloid is **UNVERIFIED**. Reconcile by `oid`, and use `orderStatus` with a cloid when needed. | `openOrders`, `orderUpdates` | [S6][S11] |
| Order status | `orderStatus {user, oid \| cloid}` (`unknownOid` if missing) | — | [S6] |
| Fills | `userFills {user}` (2000 most recent) / `userFillsByTime {user, startTime, endTime?}` (2000 per call, only the latest 10000 reachable) | `userFills` | [S6][S11] |
| Funding payments | `userFunding {user, startTime, endTime?}` | `userFundings` | [S7][S11] |
| Deposits / transfers | `userNonFundingLedgerUpdates` | same name | [S7] |
| Leverage, max trade size | `activeAssetData {user, coin}` | `activeAssetData` | [S7][S11] |
| Fees | `userFees {user}` | — | [S6][S20] |
| Rate budget | `userRateLimit {user}` | — | [S6] |
| Sub-accounts | `subAccounts {user}`. Includes each sub-account's `clearinghouseState` and `spotState`. | — | [S6] |
| Address role | `userRole {user}` → `missing` / `user` / `agent` (+ master) / `vault` / `subAccount` (+ master). Weight 60. | — | [S6][S16] |
| Account mode | `userAbstraction {user}` → `"unifiedAccount" \| "portfolioMargin" \| "disabled" \| "default" \| "dexAbstraction"` | — | [S6] |

**Account mode matters** [S27]:
- In **unified account** or **portfolio margin** mode, "all balances and holds" appear in **`spotClearinghouseState`**. Per-dex perp state is "not meaningful" in those modes.
- In **standard** mode, perp and spot balances are separate, and each dex has its own balance.
- The docs recommend standard mode for "market makers, high volume automated users". Standard mode also avoids the 50k actions/day cap.
- The adapter must read `userAbstraction` and choose the balance source from it.
- The docs don't say what `"default"` means, or which mode a new account starts in (**Not documented**). We should explicitly set bot sub-accounts to standard, either with `userSetAbstraction` (master-signed) or with `agentSetAbstraction` `"i"` [S9].

## Instrument rules — tick size, lot size, min size / min notional, max leverage, precision rules, where to fetch them

- **Price** [S4]:
  - Up to **5 significant figures**.
  - At most **`MAX_DECIMALS − szDecimals`** decimal places, where MAX_DECIMALS is **6 for perps and 8 for spot**.
  - **Integer prices are always allowed**, whatever their significant-figure count (`123456` is valid, `12345.6` is not).
  - So the effective tick **depends on the price level**. There is no fixed tick per instrument.
  - Doc examples: `1234.5` is valid but `1234.56` is not; `0.001234` is valid but `0.0012345` is not.
  - A wrong price is rejected with `Tick` "Price must be divisible by tick size." [S14].
- **Size** [S4]: the lot is `10^-szDecimals`. For example, with `szDecimals = 3`, `1.001` is valid and `1.0001` is not.
  - Perps: `szDecimals` comes from `meta.universe[]`.
  - Spot: the pair entry in `spotMeta.universe[]` has no `szDecimals`. Use the **base token's** `spotMeta.tokens[].szDecimals`. The docs page only says "found in the meta response" [S4]. The base-token rule comes from the official SDK's `info.py` [S64] and from the support FAQ ("Each spot deployer sets the minimum lot size") [S67].
- **Wire format** [S4][S15][S38]:
  - Send prices and sizes as decimal strings with **no trailing zeros**.
  - The SDK's `float_to_wire` takes a **float**, formats to 8 dp, strips trailing zeros, and raises `ValueError` if that would round.
  - We use `Decimal` end-to-end, so we need our own `Decimal → str` formatter. Unit-test it against `float_to_wire` output.
- **Min notional** [S9][S14]:
  - Perps: **$10** ("Order must have minimum value of $10.").
  - Spot: **10 units of the quote token** ("Order must have minimum value of 10 {quote_token}.").
  - Whether reduce-only closing orders are exempt is **Not documented** (open question).
- **Max leverage** [S7][S25]:
  - Read it from `meta.universe[].maxLeverage`.
  - It is also tiered by position size through `marginTables`. Table ids below 50 are a single tier whose max leverage equals the id.
  - Examples on mainnet: BTC 40× up to 150M then 20×; SOL 20× up to 70M then 10×.
  - The link from an asset to its margin table is `marginTableId`. It appears in the docs' HIP-3 `metaAndAssetCtxs` example (e.g. `"maxLeverage":20, "marginTableId":20`), but not in the first-dex `meta` example [S7]. So it is documented by example only. The parser must tolerate it being absent, and should then fall back to `maxLeverage`.
  - `marginMode` can be `strictIsolated` (margin cannot be removed) or `noCross` [S7].
- **Max order value** [S24]:
  - Market orders: $30M at max leverage ≥ 25; $5M for leverage in [20, 25); $2M for [10, 20); $500k otherwise.
  - Limit orders: 10× the market-order cap.
- **Other rejections** [S14]:
  - `Oracle` ("Order price too far from oracle"; the threshold is **Not documented**)
  - open-interest-cap rules
  - `PerpMaxPosition`
  - `ReduceOnly`
  - `InsufficientSpotBalance`
- **Open-interest caps**: `perpsAtOpenInterestCap` lists coins at their cap. Orders that raise open interest there are rejected [S7][S14]. Check it before arming a grid on a coin.
- **Spot dust** [S63]. Every day at 00:00 UTC, spot balances below 1 lot with notional ≤ $1 are swept: they are sold, or burned if the total is below one lot. Tiny leftover spot inventory from a grid can disappear overnight. The reconciler must expect this.
- **Where to fetch them**: `meta` / `metaAndAssetCtxs` / `spotMeta` at connect time, then refresh periodically [S7][S8]. Tick and lot size are *derived* from these values; there is no explicit field for them.

## Fees — maker/taker, how to fetch

Base tier (tier 0) for 14-day weighted volume [S20]:

| Market | Taker | Maker |
|---|---|---|
| Perps | 0.045% | 0.015% |
| Spot | 0.070% | 0.040% |

- **Volume tiers**: tiers 0–6 (7 rows). The top tier is above $7B, at perps 0.024% taker / 0% maker and spot 0.025% / 0%.
- **Maker rebates**: −0.001% to −0.003%, based on 14-day maker volume share (>0.5%, >1.5%, >3%).
- **Weighted volume** = perps volume + 2 × spot volume, over a rolling 14 days.
- **When tiers update**: tiers are assessed at the end of each UTC day. One tier applies across perps, HIP-3 and spot.
- **Sub-accounts**: their volume counts toward the master, and they share its tier.
- **HYPE staking discounts**: 5–40%.
- **Referral discounts** apply only to the first $25M of volume, and not to sub-accounts.
- **Spot pairs between two quote assets** have 80% lower taker fees and rebates.
- **HIP-3 deployers** can add a fee share of 0–300%. Growth-mode HIP-3 markets cut fees by about 90%.
- **Aligned quote assets** get 20% lower taker fees, 50% better maker rebates, and 20% more volume contribution [S20].
- **How to fetch** (corrected in the second check): `userFees {user}` returns the user's actual rates [S6]:
  - perps: `userAddRate` (maker) and `userCrossRate` (taker);
  - spot: `userSpotAddRate` and `userSpotCrossRate`;
  - also `activeReferralDiscount`, `activeStakingDiscount`, `feeSchedule` and `dailyUserVlm`.

  There are **no** `makerRate` / `takerRate` fields in the documented response. The fee page's `feeRates()` formula uses those names for its inputs and says they come "from userFees" [S20]. Map them as add = maker and cross = taker. The `feeSchedule` base values (`add 0.00015`, `cross 0.00045`) match the maker/taker table, which confirms the mapping. The formula applies HIP-3, stable-pair and aligned-quote adjustments. Use it instead of hard-coding the table.
- **Fills** carry `fee` (negative means a rebate; it includes `builderFee`) and `feeToken` [S6][S11].
- **Withdrawal fee**: $1, and withdrawals take about 5 minutes [S9]. This is not relevant to the engine.

## Funding — interval, where to read current/predicted rate

All from [S21] unless another source is cited.

- **Interval: every hour.** The formula gives an 8-hour rate, and 1/8 of it is paid each hour. The interval and cap are the same for every asset.
- **Formula**: `F = average premium + clamp(interest − premium, −0.0005, 0.0005)`.
  - Interest is 0.01% per 8 h (0.00125% per hour).
  - The premium is sampled every 5 s and averaged over the hour.
  - Impact notional is 20k USDC for BTC/ETH and 6k for other assets [S24].
- **Cap: 4% per hour.**
- **Payment** = `position_size × oracle_price × funding_rate`. It uses the oracle price, not the mark price.
- **Current rate**: `funding` in `metaAndAssetCtxs` and in the `activeAssetCtx` WS stream [S7][S11]. It looks like a per-hour value (see Market data (REST)).
- **Predicted rate**: `predictedFundings`, which also returns Binance and Bybit predicted rates, each in its own interval [S7]. That is handy for funding arb.
- **History**: `fundingHistory`. **Our payments**: `userFunding` / `userFundings` WS [S7][S11].
- **For cross-venue arbitrage**:
  - Normalise every venue to a rate per hour, because CEXes usually pay every 8 h.
  - Hyperliquid perps are USDT-denominated but USDC-settled, as quanto contracts [S24], so their prices are directly comparable to Binance and Bybit USDT perps. Their PnL, however, is in USDC.
  - **Exclude hyperps**: their funding is computed against their own mark EMA, not a spot oracle [S54].
  - **HIP-3 perps differ too.** They use a "more responsive" premium formula [S21] and a per-asset funding multiplier (`perpDexs` → `assetToFundingMultiplier`) [S7]. Don't compare them with CEX funding without adjusting. They are out of scope until Phase 6+.

## Latency & infrastructure — documented server region / matching-engine location (matters for latency arb)

- **Documented performance** [S30]:
  - "For an order placed from a geographically co-located client, end-to-end latency has a median 0.2 seconds and 99th percentile 0.9 seconds".
  - Mainnet handles about 200k orders/s.
  - Consensus is HyperBFT.
- **How API responses work** [S50]. The API server forwards a transaction to its node and replies **only after the transaction is in a committed block**. End-to-end time includes mempool inclusion and commit, which is "usually 2 blocks" [S17].
- **Documented latency figures** [S17]:
  - A cancel or ALO order can see "~380ms end-to-end latency".
  - Sequencing is still predictable to under 10 ms of send-time variation.
- **Priority fees** cut latency further [S18]:
  - Write priority: about 45 ms less per 1 bp of priority fee on IOC orders, effective from 0 to 8 bp. It is paid in HYPE from the undelegated staking balance and burned.
  - Gossip (read) priority auctions save about 25 ms per slot.
- **Faster reads**: run a non-validating node [S17].
- **No special treatment**: "There is no DMM program, special rebates / fees, or latency advantages" [S53].
- **Server region (corrected): officially documented as Tokyo for the node network.**
  - The official node repo says "For lowest latency, run the node in Tokyo, Japan". Most of its listed mainnet root peers are in Japan [S52].
  - The Foundation non-validating node "runs in apne1-az1 on AWS" (Tokyo) [S51].
  - The location of the **public API servers** behind `api.hyperliquid.xyz` is still **not documented**. A third-party monitor says the API sits behind AWS CloudFront and that "validators are concentrated in Tokyo" [S46] (**UNVERIFIED** for the API).
- **Implication for latency arb**:
  - Hyperliquid is a "slow follower" venue: about 0.2–1 s order round-trips, plus block cadence.
  - A Tokyo VPS (AWS `ap-northeast-1`) is the documented best place for Hyperliquid. That may conflict with the best location for the CEX legs (open question).
  - Measure from the VPS before trusting any latency-arb settings.

## SDK / ccxt support — package names, versions, maintenance status, which features ccxt covers

### Official Python SDK

Sources: [S35][S36][S37][S39][S57][S62].

- **Package**: `hyperliquid-python-sdk`, latest **0.24.0 (2026-06-04)**.
  - Earlier releases: 0.23.0 (2026-04-14), 0.22.0 (2026-02-04), 0.21.0 (2025-11-18), 0.20.1 (2025-11-04), 0.20.0 (2025-10-17).
  - **Maintenance (corrected in the second check):** releases came every 2 weeks to 2.5 months up to June 2026. Since then there have been **no commits for about 4 months**: the last commit on `master` is 2026-06-04. The repo has about 107 open issues and PRs, and the package classifier says "Development Status :: 3 - Alpha" [S62][S66]. So call it **maintained but not fast-moving**. New venue features may reach the docs before the SDK.
- **Python versions**:
  - Python `>=3.9,<4`, MIT licence.
  - The classifiers list 3.9–3.13, so it fits our 3.11 / 3.12 targets.
  - The README says SDK *development* needs Python 3.10 exactly, because "some dependencies have issues on 3.11". That is about its dev tooling, but in Phase 2 we must check that installing it and running the signing tests works on 3.11 **and** 3.12.
- **Dependencies**: `eth-account>=0.10,<0.14`, `eth-utils>=2.1,<6`, `msgpack>=1.0.5,<2`, `requests>=2.31,<3`, `websocket-client>=1.5.1,<2`.
- **Design**: it is **synchronous**. REST uses `requests`. The WS runs in a `threading.Thread` and pings every 50 s.
- **The WS does not auto-reconnect.** There is no `on_close` / `on_error` handler, and it uses plain `run_forever()` [S39].
- Only one `userEvents` and one `orderUpdates` subscription are allowed per manager. The SDK's own comment explains why: those messages don't include the user, so they can't be multiplexed [S39].
- **Coverage**: all trading actions — `order`, `bulk_orders`, `modify_order`, `bulk_modify_orders_new`, `cancel`, `cancel_by_cloid`, `bulk_cancel(_by_cloid)`, `schedule_cancel`, `update_leverage`, `approve_agent`, `create_sub_account`, `sub_account_transfer`, `agent_set_abstraction`, `set_expires_after`, `noop`, … [S37].
- **Signing helpers**: `hyperliquid.utils.signing` provides `sign_l1_action`, `sign_user_signed_action`, `action_hash`, `order_request_to_order_wire`, `order_wires_to_order_action`, `float_to_wire`, … [S38].
- **Package-name trap.** `pip install hyperliquid` is **not** the official SDK. It installs a ccxt-generated single-venue package [S56]:
  - Its latest release is 0.4.66, from 2025-03-11, so it is stale.
  - It *also* installs a top-level `hyperliquid` Python module, which clashes with the official SDK's `hyperliquid` module.
  - Never install both in `engine/.venv`.

### ccxt

Sources: [S42][S43][S44][S58][S59].

- **Package**: id `hyperliquid`, `ccxt` **4.5.85 (2026-10-01)**, requires Python ≥3.10. Async and WS through `ccxt.pro` ship inside the `ccxt` package. Testnet works via sandbox mode (`urls.test`) [S58].
- **Coverage** (from the source `has` flags [S58][S59]):
  - Market data: `fetchMarkets` (swap / spot / HIP-3), `fetchOrderBook`, `fetchTrades`, `fetchOHLCV`, `fetchFundingRate(s)`, `fetchFundingRateHistory`.
  - Trading: `createOrder(s)`, `editOrder(s)`, `cancelOrder(s)`, `cancelOrdersForSymbols`, `cancelAllOrdersAfter` (dead-man switch); `cancelAllOrders` is **False**.
  - Account: `fetchBalance` (unified-account aware), `fetchPositions`, `fetchOpenOrders`, `fetchMyTrades`, `fetchFundingHistory`, `fetchTradingFee`, `setLeverage`, `setMarginMode`.
  - WS: `watchOrderBook`, `watchTrades`, `watchOHLCV`, `watchOrders`, `watchMyTrades`, `watchPositions`, `watchBalance`, `watchTicker(s)`, and `create/edit/cancelOrderWs`.
- **Params** [S42][S58]: `postOnly`, `reduceOnly`, `timeInForce` (`Gtc` / `Ioc` / `Alo`), `clientOrderId` (128-bit hex), `vaultAddress` / `subAccountAddress`, and `slippage` (default 0.05).
- **Credentials**: `walletAddress` is the **main** account and `privateKey` is the **API wallet key** [S43].
- **Hidden side effects when credentials are set** (found in the second check, from ccxt source [S58]):
  - `initialize_client()` runs on the first private call, and even inside `fetch_currencies` / `load_markets` once credentials are configured. It does two things:
    1. It sends **`approveBuilderFee`** for ccxt's builder address `0x6530…27a6`, with `maxFeeRate` `0.01%` by default.
    2. It sends **`setReferrer`** with code `CCXT1`.
  - After that, every order carries `builder: {b: <ccxt builder>, f: 10}`. That is an **extra 1 bp per order**, paid to ccxt.
  - `options.builderFee = False` lowers this to `f: 0`, but ccxt still approves and attaches the builder.
  - `approveBuilderFee` is user-signed, so it fails with an agent key. ccxt then catches the error and disables the builder fee.
  - **Rule for us:** ccxt is only ever used **without credentials**, for public cross-checks.
- **Gaps**:
  - No native cancel-all (it isn't in the venue API either).
  - Actions ccxt doesn't model need hand-built `privatePostExchange` payloads [S43].
  - New venue actions reach the official SDK first [S43].

### Community SDKs

The docs list TypeScript `nktkas/hyperliquid` and `nomeida/hyperliquid`, and Rust `infinitefield/hypersdk` [S1]. They are not relevant for our Python engine.

## Adapter plan for this terminal — map each VenueAdapter method to the venue's API; list unsupported pieces; recommend SDK vs ccxt vs raw

**Recommendation: a raw asyncio client plus the official SDK's signing module.**
- **Transport.** Write our own small asyncio transport: `httpx.AsyncClient` for `/info` and `/exchange`, and `websockets` for the WS.
  - Reason: the official SDK is sync and its WS doesn't reconnect [S39], which doesn't fit our asyncio engine.
  - The API is simple JSON, so a thin client is less code than wrapping threads.
- **Signing.** Use **`hyperliquid-python-sdk`, pinned to an exact version, only for signing and wire helpers** (`hyperliquid.utils.signing`) [S38].
  - Reason: hand-rolled signing is the main failure mode named in the docs [S15].
  - Pin with `==`. Never install the PyPI package `hyperliquid` (see SDK section).
- **ccxt.** Keep **`ccxt` (`ccxt.pro.hyperliquid`)** as a test oracle, to cross-check parsed public metadata in tests. Don't use it in the hot path, and **never give it credentials**: it would auto-send `approveBuilderFee` + `setReferrer` and add a 1 bp builder fee to orders [S58].
- **Phase 2 needs no keys at all**, because every market-data call is unauthenticated.

| VenueAdapter method | Hyperliquid mapping | Notes |
|---|---|---|
| `connect()` | Load `meta`, `spotMeta` (+ `perpDexs` later). Open the WS. Start the ping task. When keys are configured, call `userRole` once per agent and sub-account address. | Build the symbol ↔ coin ↔ asset-id maps per environment (testnet ids differ [S3]). Ignore the non-JSON greeting [S39]. Refuse to arm if any agent's master, or any sub-account's master, is not the configured master [S6]. |
| `close()` | Unsubscribe, close the WS, close the HTTP client. **Do not** cancel orders here; the kill switch does that explicitly. | |
| health / heartbeat | `last_heard` = time of the last WS message, including `pong`. Ping every ~25 s; the server's idle limit is 60 s [S13]. Optional REST `exchangeStatus` (weight 2, **UNVERIFIED** response shape). | Reconnect with backoff, staying under 30 new connections/min [S16]. Re-subscribe, then trigger reconciliation. |
| `subscribe_book(symbol, depth)` | WS `l2Book {coin, nSigFigs?}`. Each message **replaces** the book (snapshot feed) [S11]. | Max depth is 20 per side [S6][S11]. **The spec's "top-50 depth" stat cannot be met.** Use 20 levels, or a coarser `nSigFigs` view for deeper liquidity (open question). |
| `subscribe_trades(symbol)` | WS `trades {coin}` | Dedupe on `(time, coin, tid)` [S11]. |
| `get_candles(symbol, tf)` | `candleSnapshot` (max 5000 most recent) + WS `candle` for live | All UI timeframes (1m 15m 1h 4h 12h 1d 3d 1w) are native [S6]. |
| `get_funding(symbol)` | Current: `metaAndAssetCtxs` / WS `activeAssetCtx`. Predicted: `predictedFundings`. History: `fundingHistory`. | Normalise to a rate per hour [S21]. Flag hyperps [S54]. |
| `place_order(side, price, size, post_only, reduce_only, client_id)` | `order` with `t.limit.tif = "Alo"` if post_only, else `"Gtc"`; `r = reduce_only`; `c = "0x" + format(int(client_id), "032x")` (our decimal `ClientId` as a 128-bit hex cloid, reversible; DECISIONS D-041). Never set `builder`. | **Before sending**, validate the price (5 significant figures and the max-decimals rule), the size (`szDecimals`; for spot, the base token's) and min notional ($10 / 10 quote) [S4][S14]. Treat `BadAloPx` as a normal "would cross" result. Consider `expiresAfter` (see Authentication) [S9][S65]. |
| `cancel(client_id / venue_id)` | `cancelByCloid` (preferred) or `cancel {a, o}` | Send `f: true` for non-trigger orders [S17]; never send `f: false` [S9]. |
| `cancel_all(symbol?)` | `frontendOpenOrders {user}` (+ each `dex`) → batched `cancel` (≤ 40 per weight unit) | No native action. Use `frontendOpenOrders` to see `isTrigger`, so `f` is set only on non-trigger cancels. The kill switch loops per sub-account until the open orders are empty. |
| `amend` | `modify` / `batchModify` (by cloid) | Supported. With the default `a` omitted, the new order must be ALO or a non-crossing GTC [S9]. After a modify, re-read the oid from `orderUpdates` (oid behaviour is **UNVERIFIED**). |
| dead-man switch | While armed, send `scheduleCancel {time: now + 120–180 s}` **per sub-account** (`vaultAddress`) about every 60 s. On disarm, send it without `time`. | **Budget maths (derived, not documented):** each refresh is an action that spends the address budget [S16]. Every 20 s = 4,320 actions/day per sub-account, which burns through the 10k starting buffer within days on a low-volume grid. Every 60 s = 1,440/day (≈ $0.72/day if bought via `reserveRequestWeight` [S9]). **Only 10 triggers per day** [S9]: a flapping link can use them up, so alert on each trigger. |
| balances / positions | `clearinghouseState` (perps) + `spotClearinghouseState`. The mode comes from `userAbstraction` [S27]. One `subAccounts {user: master}` call (weight 20) returns both states for every sub-account [S6]. | WS `clearinghouseState` / `spotState` for live updates. |
| open orders | `openOrders` (weight 20) + WS `openOrders` (carries `user`) / `orderUpdates` (no `user`) | Reconcile on reconnect and every N s. Budget: about 24 weight per sub-account per cycle (`openOrders` 20 + 2 + 2), so poll every ≥ 30 s for 10 sub-accounts (≈ 480/min out of 1200). `orderUpdates` messages don't name the user [S11][S39]. Either give each sub-account its own WS connection for `orderUpdates` (max 10 connections per IP [S16]), or route updates by the `oid` / `cloid` our order manager already knows. Treat an update for an unknown oid as a reconciliation alert. |
| fills | WS `userFills` (handle `isSnapshot`) + `userFillsByTime` for backfill | Map fills to orders by **oid**; fills have no documented cloid [S11]. |
| sub-account selection | One agent key **per sub-account**. Each signed request gets `vaultAddress = sub-account address`. Reads use `user = sub-account address`. | Nonces are per signer [S5]. The WS allows max 10 unique users per IP [S16], so more than 10 sub-accounts means REST polling for the rest. Sub-account funding stays manual: it is `sendAsset` (user-signed, master key) [S9], which the engine never holds. |
| metadata | Tick derived from price + `szDecimals`; lot `10^-szDecimals`; min notional constant; `maxLeverage` + `marginTables`; fees from `userFees`; rate budget from `userRateLimit` plus a local IP-weight bucket | Show two budgets in the UI: IP weight per minute and per-address requests. |
| testnet / paper | Testnet base URLs [S1][S10]. The paper simulator runs against the mainnet book. | The faucet needs a mainnet deposit [S33]. |

**Unsupported or missing pieces:**
- native cancel-all
- cancel-on-disconnect
- IP-whitelisted keys
- strictly trade-only keys (`vaultTransfer` / `subAccountTransfer` agent permission is unverified)
- WS sequence numbers
- book depth beyond 20 levels
- cloid on fills (and, per the docs' examples, on open-order snapshots)
- a `user` field on `orderUpdates` / `userEvents` messages
- documented IP-breach behaviour

**Phase 1 artefacts for this venue:** `HYPERLIQUID_ACCOUNT_ADDRESS` and `HYPERLIQUID_API_WALLET_PRIVATE_KEY` (`SecretStr`, the `main` account only; DECISIONS D-020), and no connection code. The testnet/mainnet switch (ARCHITECTURE §15, "venue testnet flags") and the per-sub-account agent keys (DECISIONS D-025) arrive in Phase 5. Agent keys are secrets: they stay server-side only and are never sent to the browser. (An earlier draft of this plan named `HL_ENV`, `HL_ACCOUNT_ADDRESS` and a sub-account key map; those names were not used.)

## Gotchas

1. **Agent address returns empty data.** Always query with the master or sub-account address [S5][S6].
2. **Nonces are per signer.** One agent shared by parallel sub-accounts or processes causes nonce collisions. Use one agent per sub-account and process, with an atomic ms counter [S5].
3. **Never reuse an agent address.** Pruned nonce state allows replay [S5].
4. **There is no fixed tick.** The 5-significant-figure rule means the allowed price step changes with the price level. Grid rung prices must be rounded with this rule, and so must the TP price (entry + bps) [S4]. Write a unit test for every boundary (integer prices, `MAX_DECIMALS − szDecimals`).
5. **Trailing zeros and float formatting change the signed hash.** Field order matters (msgpack). Lowercase all addresses [S15]. The SDK's `float_to_wire` takes floats, so our `Decimal` formatter must match its output exactly [S38].
6. **`f: false` and `a: false` must be omitted**, not sent, or the action is rejected [S9].
7. **Spot asset ids and `@N` names differ by network**, and UI names can differ from chain names (`BTC/USDC` is `UBTC/USDC` on chain). Never hard-code them [S3][S6].
8. **Min order value is $10 (perps) / 10 quote (spot)** [S14]. The grid editor must block rungs below that. For example, $500 over 12 rungs is fine, but $100 over 20 rungs is not, and neither is the $8 low end of the "per rung $8–$40" range in the reference screenshot. Partial fills can also leave sub-$10 inventory (see Open questions).
9. **Post-only (ALO) crossing is rejected, not repriced** (`BadAloPx`) [S14]. Keep our "post-only cushion" in bps. Batch ALO separately from GTC/IOC [S5]. Fee-paying ALOs can overtake ours in the queue within 400 ms [S18].
10. **Pre-validation can reject a whole batch with one error** [S14]. Map it to every order in the batch.
11. **The address-based rate limit grows only with traded volume** (1 request per 1 USDC traded, after a 10k buffer) [S16].
    - Grids that requote a lot with few fills can drain it, and so can a frequent `scheduleCancel` heartbeat. After that you get 1 request per 10 s.
    - Cancels have extra headroom. Stale `expiresAfter` actions cost 5× [S9].
    - `reserveRequestWeight` buys more at 0.0005 USDC per request [S9].
12. **Unified-account and portfolio-margin modes** cap you at 50k actions per day and move balances into `spotClearinghouseState` [S27]. Prefer **standard mode** for bot sub-accounts, and set it explicitly [S9]. The mode a new account starts in is not documented.
13. **Sub-accounts need $100k of lifetime volume** before you can create any [S23]. A fresh account cannot follow "one grid per sub-account" (open question).
14. **WebSocket limits.**
    - Max 10 unique users per IP for user streams [S16].
    - The SDK WS never reconnects [S39].
    - There are no sequence numbers, so always reconcile after a reconnect [S10].
    - `userEvents` data arrives on channel `user` [S11].
    - The first frame may be non-JSON text [S39].
15. **The l2Book is a 20-level snapshot**, pushed at most about every 0.5 (unit unstated) per block [S11]. Not every book change is visible.
16. **No native market order or cancel-all.** A market order is an IOC with a slippage cap (SDK default 5%) [S37]. Cancel-all is a loop [S9].
17. **`scheduleCancel` triggers at most 10 times per day** [S9]. Each sub-account needs its own switch (`vaultAddress`).
18. **Fills have no cloid** in the documented schema. Keep an oid ↔ cloid map from `orderUpdates` and order responses [S11].
19. **Once there are ≥ 1000 open orders, new reduce-only and trigger orders are rejected** [S16].
20. **Self-trade prevention covers only the same address** [S26]. Grid and arb sub-accounts could trade against each other, so the engine must guard against that itself.
21. **Time-range responses are capped at 500 items.** Paginate by `startTime` [S6].
22. **Funding.**
    - It is hourly with a 4%/h cap, and is paid on the oracle price [S21].
    - Perps are USDT-denominated but settled in USDC [S24]. Adjust for this when comparing with Binance or Bybit.
    - Hyperps use a different funding basis [S54].
23. **HIP-3 coins carry a `dex:` prefix.** Many requests default to the first dex (`""`), and spot open orders appear only with the first dex [S6][S7]. Without the right `dex` parameter, HIP-3 data is silently missing.
24. **A new HyperCore account pays a one-time 1-quote-token activation fee** on its first incoming transfer [S19]. Expect this when funding new sub-accounts.
25. **Agent keys are not fully "trade-only".** Whether they can sign `vaultTransfer` / `subAccountTransfer` is undocumented [S9][S37][S60]. Keep sub-account balances small, and treat an agent-key leak as a funds-at-risk incident.
26. **The API is "v0", and a breaking v1 is announced** [S2]. Pin the SDK version and keep golden-file tests of request payloads.
27. **Delisting cancels open orders and settles positions** [S55]. The reconciler must not treat this as a local bug.
28. **`pip install hyperliquid` is the wrong package.** It is a stale ccxt build that clashes with the official SDK's `hyperliquid` module [S56].
29. **ccxt with credentials changes your account.** It auto-sends `approveBuilderFee` (ccxt builder, 0.01% max) and `setReferrer` (`CCXT1`), and attaches a 1 bp builder fee to every order [S58]. Use ccxt only without keys.
30. **`orderUpdates` and `userEvents` messages don't say which user they belong to** [S11][S39]. With several sub-accounts on one connection, route by oid/cloid or use one connection per sub-account. `openOrders`, `clearinghouseState`, `userFills` and `spotState` do carry `user`.
31. **`userFees` field names**: `userAddRate` / `userCrossRate` (perps) and `userSpotAddRate` / `userSpotCrossRate` (spot), not `makerRate` / `takerRate` [S6][S20].
32. **Resting orders are margin-checked again when they match** [S29]. A grid bid can be cancelled at fill time (`marginCanceled`) if margin has dropped since placement. Treat it like a rejection, not a fill.
33. **Spot lot size is the base token's `szDecimals`**, from `spotMeta.tokens`, not from the pair [S64][S67]. Daily spot dusting at 00:00 UTC sweeps balances below 1 lot with notional ≤ $1 [S63].
34. **Coins at their open-interest cap reject orders that increase open interest** [S14]. Check `perpsAtOpenInterestCap` before arming, and surface it in the grid status column [S7].
35. **Some fund-moving actions are L1-signed**, including `vaultTransfer` and `hip3LiquidatorTransfer` in the docs [S9]. Whether an agent can sign them is undocumented (see 25).

## Open questions

1. What happens when the **IP weight limit is breached**: HTTP 429? A temporary ban? For how long? **Not documented** [S16].
2. Is the **1000 open-order limit** counted per sub-account or per master? Probably per sub-account, but **UNVERIFIED** [S16].
3. Does **self-trade prevention** apply across sub-accounts of the same master? **Not documented** [S26].
4. What is the default **agent expiry** when `valid_until` is omitted? A third-party source says 90 days [S47], which is **UNVERIFIED**.
5. Does **`modify`** return a new oid, and does it keep queue priority? **Not documented** (third-party [S49]).
6. What is the **oracle price-band threshold** behind the `Oracle` rejection? **Not documented** [S14]. ccxt maps an error string "Order price cannot be more than 80% away from the reference price" [S58]. That hints at an 80% band for the "too far from reference price" pre-validation. It is third-party only, so **UNVERIFIED**, and it may be a different check from `Oracle`.
7. ~~What is the unit of the **l2Book push cadence** "0.5"? Is `levels[0]` bids?~~ Answered 2026-10-10 (Phase 2): `levels[0]` is the bid side (it matched the `bbo` bid in 4 of 4 snapshots). The docs now list a `fast` parameter ("5 levels if fast, 20 levels if slow"); the default 20-level feed pushed every 3.9-5.5 s (median 5.4 s), `fast` about every 0.5 s. See "Phase 2 build findings" and D-067.
8. What are the request and response shapes of `recentTrades` and `exchangeStatus`? Neither is on the info pages.
9. Does the owner's account meet the **$100k volume** needed for sub-accounts? If not, what is the fallback? For example, grids on the master account split by coin, which breaks "one grid per sub-account".
10. How should we show **top-50 depth** when the venue offers 20 levels per side? Options: a coarser `nSigFigs`, or relabel the stat.
11. Is the **official status page URL** really `hyperliquid.statuspage.io`? The docs don't link to it [S45].
12. Where are the **public API servers** located? The node network is documented as Tokyo [S51][S52], but `api.hyperliquid.xyz` sits behind CloudFront per a third party [S46]. Measure from the VPS.
13. Is there any **official IP allow-listing** for agents? Not documented. A third party says no [S48].
14. Can an **agent key sign `vaultTransfer` / `hip3LiquidatorTransfer` / `subAccountTransfer` / `subAccountSpotTransfer` / `createSubAccount`**? Not documented. Test on testnet in Phase 5 with a throwaway agent before any mainnet key exists.
15. Are **reduce-only closing orders exempt from the $10 minimum**? If not, how do we exit sub-$10 inventory left by partial fills? **Not documented**. Test on testnet.
16. Is the **`scheduleCancel` 10-per-day trigger count** per sub-account or per master? **UNVERIFIED**.
17. Which **account abstraction mode** does a new account or sub-account start in, and what does `"default"` mean? **Not documented** [S6][S27].
18. What **normalised symbol format** should HIP-3 perps use? Answered in `docs/DECISIONS.md` D-027: the owner does not need HIP-3 for now (2026-10-10), so it stays not representable, with a form such as `DEX:COIN-PERP` reserved if that changes.
19. ~~Does Hyperliquid have a **LIT spot pair**?~~ Answered 2026-10-10 (Phase 2): no LIT or PRL spot pair, and no PRL perp. The LIT perp exists (max leverage 5).
20. Should the latency-arb VPS be in **Tokyo** for Hyperliquid, given that may conflict with the best location for the CEX legs?
21. Do info requests and actions sent over **WS `post`** count against the 1200/min REST IP weight? **Not documented** [S12][S16].
22. Do **`openOrders` / `frontendOpenOrders` snapshots include `cloid`** when one was set? The documented examples show none [S6]. Check on testnet in Phase 5.

## Sources — URL — what it supports — accessed 2026-10-09

All accessed 2026-10-09. [S1]–[S62] were re-read on 2026-10-10 during the second independent check, and [S63]–[S67] were added then (accessed 2026-10-10). The GitBook pages were read through their `.md` variants and through the full-text dump `…/llms-full.txt` (+ `/1` for part 2). The base URL `https://hyperliquid.gitbook.io/hyperliquid-docs` is shortened to `…` below.

- [S1] …/for-developers/api — mainnet/testnet REST URLs, official Python SDK, community SDKs, ccxt listing.
- [S2] …/for-developers/api/notation — TIF meanings (GTC / ALO = post-only / IOC); "the current v0 API", with standardisation "batched into a breaking v1 API change".
- [S3] …/for-developers/api/asset-ids — perp, spot (10000 + index), HIP-3 and outcome asset-id formulas; testnet vs mainnet ids (HYPE 107 / 1035).
- [S4] …/for-developers/api/tick-and-lot-size — 5 significant figures, MAX_DECIMALS 6 (perp) / 8 (spot) minus szDecimals, integer prices allowed, szDecimals lot rule, trailing zeros.
- [S5] …/for-developers/api/nonces-and-api-wallets — agent wallets, pruning and replay risk, per-signer nonces (100 highest, −2d/+1d window), one agent per sub-account and process, 0.1 s batching, ALO batch separation.
- [S6] …/for-developers/api/info-endpoint — info request types, `l2Book` 20 levels, candle intervals and the 5000 limit, fills limits, 500-item pagination, order-status values, agent address returns empty, `@{index}` spot naming (HYPE token 150 → `@107`) and UI remapping, `dex` param, `userRateLimit`, `userFees` response fields (`userAddRate` / `userCrossRate` / spot variants), `userAbstraction`, `userRole`, `subAccounts` (with per-sub-account clearinghouse and spot state), `openOrders` / `frontendOpenOrders` examples without `cloid`.
- [S7] …/for-developers/api/info-endpoint/perpetuals — `meta` / `metaAndAssetCtxs` fields, `marginMode`, `marginTableId` and `growthMode` (HIP-3 example), `perpDexs` (`assetToFundingMultiplier`), `perpsAtOpenInterestCap`, `clearinghouseState`, `userFunding`, `fundingHistory`, `predictedFundings`, `activeAssetData`.
- [S8] …/for-developers/api/info-endpoint/spot — `spotMeta` tokens and universe, `spotClearinghouseState` (source of truth in unified/PM modes).
- [S9] …/for-developers/api/exchange-endpoint — schemas for order (incl. `builder {b, f}`) / cancel / cancelByCloid / modify / batchModify (`always_place`) / scheduleCancel / updateLeverage / approveAgent / sendAsset (`fromSubAccount`, user-signed) / agentSendAsset / usdClassTransfer (`subaccount:` suffix) / vaultTransfer / hip3LiquidatorTransfer / withdraw3 / twapOrder / trailingStop / reserveRequestWeight / noop / userSetAbstraction / agentSetAbstraction; cloid format; `vaultAddress` for sub-accounts; `expiresAfter` 5× cost; agent limits and `valid_until` up to 180 days; `f` / `a` omit-when-false.
- [S10] …/for-developers/api/websocket — WS URLs, reconnect advice, missed data in the snapshot ack.
- [S11] …/for-developers/api/websocket/subscriptions — subscription types and fields, ack and data envelope, `isSnapshot`, `user` channel for userEvents, WsBook / WsTrade / WsFill / WsOrder / Candle shapes, l2Book cadence, no cloid on fills, unsubscribe.
- [S12] …/for-developers/api/websocket/post-requests — WS `post` envelope for info and actions.
- [S13] …/for-developers/api/websocket/timeouts-and-heartbeats — 60 s idle close, `{"method":"ping"}` → `{"channel":"pong"}`.
- [S14] …/for-developers/api/error-responses — rejection codes (Tick, MinTradeNtl $10, MinTradeSpotNtl, BadAloPx, IocCancel, Oracle, …), batch pre-validation behaviour.
- [S15] …/for-developers/api/signing — two signing schemes, pitfalls (field order, trailing zeros, lowercase addresses, local recover is not proof), use the SDK.
- [S16] …/for-developers/api/rate-limits-and-user-limits — IP 1200 weight/min and weights; WS limits (10 conns, 30 new/min, 1000 subs, 10 unique users, 2000 msgs/min, 100 in-flight posts); address-based limit (10k buffer, 1 request per 1 USDC, 1 request / 10 s when limited, cancel headroom); open-order limit 1000→5000; congestion rule.
- [S17] …/for-developers/api/optimizing-latency — ~380 ms cancel/ALO end-to-end, use the fast flag, cancels/ALO before IOC/GTC, commit ≈ 2 blocks, node setup.
- [S18] …/for-developers/api/priority-fees — gossip (read) and order (write) priority, `{"p": N}` grouping, ~45 ms per bp IOC, ALO 400 ms priority re-sorting.
- [S19] …/for-developers/api/activation-gas-fee — 1-quote-token activation fee.
- [S20] …/trading/fees — maker/taker tiers 0–6, rebates, staking discounts, sub-account volume and tier sharing, `userFees`, fee formula.
- [S21] …/trading/funding — hourly funding, formula, 4%/h cap, oracle-price payment.
- [S22] …/trading/order-types — order types incl. TWAP (30 s sub-orders, 3% slippage), ALO, IOC, GTC, reduce-only, trailing stop, Chase/Scale (UI).
- [S23] …/trading/sub-accounts — $100k volume unlock, 10 → 50 sub-accounts, API wallet counts, fee-tier sharing.
- [S24] …/trading/contract-specifications — linear perps, USDT-denominated / USDC-margined (quanto), PURR/HYPE exceptions, impact notional, max market and limit order values.
- [S25] …/trading/margin-tiers — tiered max leverage (BTC 40×, SOL 20×, …), table ids < 50 are single-tier, `marginTables` in `meta`, lower testnet tiers.
- [S26] …/trading/self-trade-prevention — expire-maker on the same address.
- [S27] …/trading/account-abstraction-modes — unified / portfolio / standard modes, 50k actions/day cap, where balances live.
- [S28] …/trading/order-book — price-time priority; tick and lot multiples.
- [S29] …/hypercore/order-book — in-block ordering (non-GTC/IOC actions, then cancels, then GTC/IOC); modifies categorised by their new order.
- [S30] …/hypercore/overview — 0.2 s median / 0.9 s p99 co-located latency, ~200k orders/s.
- [S31] …/hypercore/vaults — current vs legacy vaults.
- [S32] …/hypercore/vaults/for-vault-leaders-legacy — "Vaults can trade validator-operated perps. They cannot trade spot or HIP-3 perps." (re-read 2026-10-10).
- [S33] …/onboarding/testnet-faucet — faucet URL, 1,000 mock USDC, needs a mainnet deposit.
- [S34] …/llms.txt — docs index.
- [S35] https://github.com/hyperliquid-dex/hyperliquid-python-sdk — official SDK repo, MIT.
- [S36] https://pypi.org/project/hyperliquid-python-sdk/ (+ `/pypi/hyperliquid-python-sdk/json`) — v0.24.0 2026-06-04, release history, requires-python `<4.0,>=3.9`, dependencies.
- [S37] https://github.com/hyperliquid-dex/hyperliquid-python-sdk/blob/master/hyperliquid/exchange.py — Exchange constructor (`vault_address`, `account_address`), method list, DEFAULT_SLIPPAGE 0.05, `createSubAccount` / `subAccountTransfer` signed as L1 actions.
- [S38] https://github.com/hyperliquid-dex/hyperliquid-python-sdk/blob/master/hyperliquid/utils/signing.py — `action_hash` layout, phantom agent source a/b, EIP-712 domain (chainId 1337), user-signed `signatureChainId` 0x66eee, `float_to_wire`.
- [S39] https://github.com/hyperliquid-dex/hyperliquid-python-sdk/blob/master/hyperliquid/websocket_manager.py — thread-based WS, 50 s ping, no auto-reconnect, skips the plain-text greeting, one userEvents/orderUpdates subscription, because "ideally the userEvent and orderUpdates messages would include the user so that we can multiplex".
- [S40] https://github.com/hyperliquid-dex/hyperliquid-python-sdk/blob/master/hyperliquid/utils/constants.py — mainnet and testnet base URLs.
- [S41] https://github.com/hyperliquid-dex/hyperliquid-python-sdk/blob/master/examples/basic_agent.py — "The agent does not have permission to transfer or withdraw funds."
- [S42] https://docs.ccxt.com/docs/exchanges/hyperliquid — ccxt method coverage and params (`vaultAddress`, `subAccountAddress`, `postOnly`, `clientOrderId`, `cancelAllOrdersAfter`, `slippage`).
- [S43] https://docs.ccxt.com/docs/comparisons/ccxt-vs-hyperliquid-api — ccxt credentials (`walletAddress` = main, `privateKey` = API wallet), symbol format, limitations vs the native SDK. This is a vendor page, though it is ccxt's own docs.
- [S44] https://pypi.org/project/ccxt/ (+ `/pypi/ccxt/json`) — ccxt 4.5.85, uploaded 2026-10-01, requires Python ≥3.10.
- [S45] https://hyperliquid.statuspage.io/ — status page titled "Hyperliquid Status". It is not linked from the docs, so **UNVERIFIED** as official.
- [S46] https://latency.glassnode.com/about — third-party: "validators are concentrated in Tokyo"; API measured via AWS CloudFront. **UNVERIFIED**.
- [S47] https://nktkas.gitbook.io/hyperliquid/guides/agent-wallets-and-vaults — third-party SDK guide: "Agents expire after 90 days by default". **UNVERIFIED**.
- [S48] https://help.altrady.com/en/article/how-to-connect-your-hyperliquid-exchange-account-dquav0 (moved from support.altrady.com) — third-party: Hyperliquid "does not support IP whitelisting for API keys". **UNVERIFIED**.
- [S49] https://docs.chainstack.com/reference/hyperliquid-exchange-modify-order — third-party: size-only modify keeps queue priority, a price change loses it. **UNVERIFIED**.
- [S50] …/hypercore/api-servers — the API server forwards transactions to a node and responds after inclusion in a committed block.
- [S51] …/for-developers/nodes/foundation-non-validating-node — "The Foundation non-validating node runs in apne1-az1 on AWS"; eligibility rules.
- [S52] https://github.com/hyperliquid-dex/node (README) — "For lowest latency, run the node in Tokyo, Japan"; mainnet root peers are mostly in Japan.
- [S53] …/trading/market-making — no DMM program, special rebates or latency advantages; Discord `#api-traders`.
- [S54] …/trading/hyperps — pre-launch perps; oracle = EMA of their own mark; funding differs.
- [S55] …/trading/delisting — delisted perps settle; open orders are cancelled.
- [S56] https://pypi.org/project/hyperliquid/ (+ `/pypi/hyperliquid/json`) — ccxt-generated single-venue package, latest 0.4.66 (2025-03-11), imports as `hyperliquid`.
- [S57] https://github.com/hyperliquid-dex/hyperliquid-python-sdk/blob/master/README.md — `account_address` = main wallet, `secret_key` = API wallet key; API wallets created at app.hyperliquid.xyz/API; dev env needs Python 3.10.
- [S58] https://github.com/ccxt/ccxt/blob/master/python/ccxt/hyperliquid.py — `has` flags (`cancelAllOrders: False`, `cancelAllOrdersAfter: True`, …), `defaultSlippage` 0.05, testnet URLs, `vaultAddress` / `subAccountAddress` params; `initialize_client()` → `handle_builder_fee_approval()` (builder `0x6530512A6c89C7cfCEbC3BA7fcD9aDa5f30827a6`, `feeRate` 0.01%, `feeInt` 10) and `set_ref()` (`CCXT1`); the error string "Order price cannot be more than 80% away from the reference price".
- [S59] https://github.com/ccxt/ccxt/blob/master/python/ccxt/pro/hyperliquid.py — WS `has` flags (`watchOrderBook`, `watchOrders`, `createOrderWs`, …).
- [S60] https://docs.chainstack.com/docs/hyperliquid-authentication-guide — third-party: lists `vaultTransfer` and `subAccountTransfer` as L1 actions, and says agents "can only sign L1 actions, not transfers", which contradicts itself. **UNVERIFIED**.
- [S61] …/historical-data — S3 archive (`hyperliquid-archive`, `hl-mainnet-node-data`), no candles, no timeliness guarantee.
- [S62] https://github.com/hyperliquid-dex/hyperliquid-python-sdk/blob/master/pyproject.toml — version 0.24.0, classifiers Python 3.9–3.13 and "Development Status :: 3 - Alpha", dependency ranges.
- [S63] …/hyperliquid-improvement-proposals-hips/hip-1-native-token-standard — "Spot dust conversion": daily at 00:00 UTC, balances < 1 lot with notional ≤ 1 USD are dusted.
- [S64] https://github.com/hyperliquid-dex/hyperliquid-python-sdk/blob/master/hyperliquid/info.py — spot asset = 10000 + universe index; spot `szDecimals` taken from the **base token**; tokens looked up by their `index` field; HIP-3 dex offsets 110000 + i·10000.
- [S65] …/support/faq/trade-outcome-looks-incorrect/what-does-action-already-expired-mean — the web app rejects actions not accepted by the L1 within 15 s.
- [S66] https://api.github.com/repos/hyperliquid-dex/hyperliquid-python-sdk/commits (+ repo metadata) — last commit 2026-06-04 ("Support multisig userSetAbstraction"), about 107 open issues and PRs.
- [S67] …/support/faq/trade-outcome-looks-incorrect/i-cant-sell-leftover-spot-assets — "Each spot deployer sets the minimum lot size" (examples JEFF 1, XAUT 0.01).

## Verification log

### First check (2026-10-09)

Independent fact-check, 2026-10-09.

**Method.** Every official docs page cited above was downloaded as raw Markdown (`<page>.md`) and read in full or grepped for each claim. The SDK files were read from `raw.githubusercontent.com/hyperliquid-dex/hyperliquid-python-sdk/master`. PyPI metadata was read from the JSON API. ccxt was checked from its GitHub source. No exchange API was called.

**Confirmed as written** (checked verbatim against the source):
- Rate limits: IP 1200/min, all weights and per-item extras, all six WS limits, address limit (10k buffer, 1 request per 1 USDC, 1 request / 10 s, cancel headroom), open-order limit 1000→5000 with the reduce-only/trigger rejection, batch counting [S16].
- Agent limits (1 unnamed + 3 named, +2 per sub-account) and `valid_until` ≤ 180 days [S9].
- Pruning and replay warning; per-signer nonces, 100 highest, (T − 2d, T + 1d) window [S5].
- Tick/lot rules and examples [S4]. Min notional strings [S14].
- `cloid` format; `f` / `a` omit-when-false; `scheduleCancel` (≥ 5 s, 10 per day, reset 00:00 UTC) [S9].
- `BadAloPx` [S14]. Order-status list [S6].
- Candle intervals and the 5000 cap; 500-item pagination; fills limits [S6].
- WS URLs, ping/pong and the 60 s idle close [S10][S13]; `isSnapshot`; l2Book "at least 0.5" (unit unstated); `fast` = 5 levels [S11].
- Testnet URLs [S1][S40]; faucet terms [S33]; phantom agent `a`/`b` and the action-hash layout [S38].
- Fees base tier [S20]; funding hourly, 4%/h cap, oracle price [S21].
- 0.2 s / 0.9 s latency [S30] and ~380 ms [S17].
- Sub-account $100k / 10 / 50 [S23].
- SDK 0.24.0 date, requires-python, licence, dependencies [S36]; SDK 50 s ping and no reconnect [S39]; DEFAULT_SLIPPAGE 0.05 [S37]; the basic_agent quote [S41].
- ccxt 4.5.85 date and Python ≥3.10 [S44]; `cancelAllOrders: False` and `cancelAllOrdersAfter: True` [S58].
- Third-party claims [S46]–[S49] say what this doc attributes to them.

**Corrected:**
- **Server region.** The doc said "Not documented … Tokyo UNVERIFIED". This is now officially documented for the node network: the node README says to run in Tokyo [S52], and the Foundation node runs in AWS apne1-az1 [S51]. The location of the public API server is still undocumented.
- **Agent keys.** The doc said agents can't move funds and "the engine couldn't anyway with an agent key". That is narrowed: `vaultTransfer` is an L1 action [S9], and `createSubAccount` / `subAccountTransfer` are L1-signed in the SDK [S37]. Agent permission for these is undocumented (a third party says allowed [S60]). Marked as a risk, plus a new gotcha and open question.
- **API versioning.** The doc said "The API is unversioned". The docs call it "v0" and announce a breaking v1 [S2].
- **Fee tiers.** The doc said "6 tiers"; there are tiers 0–6, i.e. 7 rows. Added that sub-account volume counts toward the master, the referral $25M cap, and the stable-pair discount [S20].
- **Modify `always_place`.** The `true` behaviour (place even if the cancel failed) was missing, and the default-false constraint is now spelled out [S9].
- **Cancel `fast` flag.** Added that the docs recommend `f: true` for non-trigger cancels [S17], and that it currently has no other effect [S9]. The adapter plan's cancel and cancel-all rows were updated.
- **Dead-man switch plan.** The ~15–30 s refresh would spend 2,880–5,760 actions/day of the address budget per sub-account (derived from [S16]). Changed to about 60 s refresh / 120–180 s horizon, per sub-account, with cost maths.
- **USDT denomination.** "Most perps are USDT-denominated" is now precise: quanto, USDC-margined, with PURR/HYPE exceptions [S24].
- **Spot pair tokens.** The array order is confirmed as `[base, quote]` from the docs example [S8]. The UI-vs-chain name remapping warning was added [S6].
- **l2Book `n`.** The WS type says order count, but the REST example comment says "number of levels". Noted, and the `levels[0]` = bids inference is now tied to the docs example.
- **Status page row.** Kept as UNVERIFIED. The changelog row now points to the v0/v1 note.
- **Third-party link.** [S48]'s URL now redirects to help.altrady.com; updated.
- **Markdown claim.** "Any page as Markdown [S1]" is now attributed to the page header text rather than [S1].
- **LIT/USDC.** The reference screenshot shows LIT/USDC on **Lighter**. The mapping row now says it is only a format example for Hyperliquid.

**Gaps filled:**
- WS `userEvents` arrives on channel `user`; the non-JSON greeting [S39]; `nonUserCancel` events; `fastAssetCtxs`.
- `{"p": N}` priority grouping and the 400 ms ALO queue re-sorting [S18]; "no DMM / latency advantages" [S53].
- The API answers only after block commit [S50].
- Hyperps [S54]; delisting cancels orders [S55]; lower testnet margin tiers [S25]; SOL margin tier.
- `userAbstraction` values, plus explicitly setting standard mode [S6][S9].
- `pip install hyperliquid` name collision and stale package [S56].
- SDK README Python 3.10 dev note and classifiers 3.9–3.13 [S57][S62]; `float_to_wire` takes floats [S38].
- ccxt WS flags [S59] and testnet support [S58]; historical S3 data [S61].

**Still unverified** (listed in Open questions):
- IP-breach response; open-order and `scheduleCancel` counts per sub-account; cross-sub-account STP.
- Default agent expiry; modify oid/priority; oracle band.
- `recentTrades` / `exchangeStatus` shapes; l2Book cadence unit.
- Agent permission for `vaultTransfer` / `subAccountTransfer`; reduce-only min-notional exemption; new-account abstraction mode.
- Status page officialness; public API server location; HL LIT spot listing.

### Second independent check (2026-10-10)

**Method.** We assumed the doc was wrong until proven right.
- The current GitBook pages were re-read as raw Markdown (`<page>.md`). The whole site was grepped through `llms-full.txt` and its part 2 (`llms-full.txt/1`), which catches claims that live on other pages.
- The SDK files (`signing.py`, `exchange.py`, `websocket_manager.py`, `info.py`, `constants.py`, `examples/basic_agent.py`, `README.md`, `pyproject.toml`) were read from `raw.githubusercontent.com/hyperliquid-dex/hyperliquid-python-sdk/master`. Commit activity came from the GitHub API.
- PyPI JSON was read for `hyperliquid-python-sdk`, `ccxt` and `hyperliquid`.
- ccxt was read from `ccxt/ccxt` master (`python/ccxt/hyperliquid.py`, `python/ccxt/pro/hyperliquid.py`) and from its comparison page.
- The third-party pages [S45]–[S49] and [S60] were spot-checked for the quoted wording.
- The reference screenshot `grid-editor-lit-spot-out-of-range.jpg` was opened. It does show LIT/USDC as a **Lighter** spot market, with "PER RUNG $8–$40".
- No exchange API was called.

**Confirmed again, verbatim:**
- Every rate-limit figure and weight [S16].
- Agent limits and `valid_until` ≤ 180 days [S9]. Pruning, replay, per-signer nonces and the (T − 2d, T + 1d) window [S5].
- Tick/lot rules and examples [S4]. All error strings, including `MinTradeNtl` $10 and `MinTradeSpotNtl` 10 quote [S14].
- Cloid format; `f` / `a` omit-when-false; `scheduleCancel` (≥ 5 s, 10 per day, 00:00 UTC reset) [S9].
- Candle intervals, the 5000 cap and 500-item pagination [S6].
- WS URLs, subscription list, `user` channel, `isSnapshot`, l2Book "at least 0.5", `fast` = 5 levels [S10][S11]. Ping/pong [S13]. WS `post` envelope [S12].
- Testnet URLs [S1][S40]; faucet terms [S33]. Action-hash layout and phantom agent `a`/`b` [S38].
- Fee base tier and 7 tiers [S20]; funding hourly, 4%/h cap, oracle price [S21].
- Latency figures [S17][S30]; Tokyo node guidance [S51][S52].
- Sub-account unlock $100k / 10 / 50 [S23]. Account modes and the 50k/day cap [S27]. Margin tiers [S25]. Max order values [S24].
- SDK 0.24.0, requires-python, licence and dependencies [S36]; 50 s ping and no reconnect [S39]; DEFAULT_SLIPPAGE 0.05 [S37]; the basic_agent quote [S41].
- ccxt 4.5.85 (2026-10-01, Python ≥ 3.10) [S44] and its `has` flags [S58][S59]. `hyperliquid` 0.4.66 (2025-03-11) [S56].

**Corrected:**
- **`userFees` field names.** The doc said the request returns `makerRate` / `takerRate`. The documented response has `userAddRate` / `userCrossRate` and `userSpotAddRate` / `userSpotCrossRate` [S6]. Fixed in Fees, and added as gotcha 31.
- **SDK maintenance.** "Actively maintained, about one release every 2 months" overstated it. There have been no commits since 2026-06-04, about 107 open issues and PRs, and an "Alpha" classifier [S62][S66]. Reworded in the Verdict and the SDK section.
- **`marginTableId`.** It was marked UNVERIFIED. It now appears in the docs' HIP-3 `metaAndAssetCtxs` example [S7], so it is documented by example only.
- **Fund-moving L1 actions.** `hip3LiquidatorTransfer` (L1, docs [S9]) and `subAccountSpotTransfer` (L1, SDK [S37]) were added to the agent-permission risk.
- **[S60] wording.** It is now described accurately: the page contradicts itself.
- **Sub-account funding.** The doc implied it existed only as SDK-only L1 actions. The official `sendAsset` (user-signed, with `fromSubAccount`) and the `usdClassTransfer` `subaccount:` suffix are documented [S9].
- **Priority grouping.** Added the non-outcome-asset condition, and that ALO priority fees are charged even without a fill [S18].
- **TWAP.** "30 s sub-orders" is now "at most every 30 s". Added the 5 min to 7 day running time and the $100 minimum [S22].
- **Historical data.** "Monthly L2 snapshots" is now "hourly-partitioned snapshots uploaded about monthly; data may be missing" [S61].
- **WS heartbeat.** The 60 s rule is now quoted with its ambiguity, instead of being paraphrased as one-directional [S13].
- **ccxt usage.** "Cross-check metadata and balances" is now "public metadata only, never with credentials" (see the ccxt gap below).

**Gaps filled:**
- **ccxt side effects (safety).** With credentials set, ccxt sends `approveBuilderFee` + `setReferrer` and adds a 1 bp builder fee to orders [S58]. Added to the ccxt section, the Adapter plan and gotcha 29. The `builder` order field was added to Trading.
- **`orderUpdates` / `userEvents` carry no `user`** [S11][S39]. This affects multiplexing several sub-accounts. Added to WS, the Adapter plan and gotcha 30.
- **Open-order snapshot examples show no `cloid`** [S6]. Added to Account and open question 22.
- **`userRole`** for startup key/sub-account ownership checks, and **`subAccounts`** returning every sub-account's state in one call [S6].
- **Margin re-checked at match time** (`marginCanceled`) [S29]. **Open-interest caps** (`perpsAtOpenInterestCap`) [S7].
- **Spot lot from the base token's `szDecimals`** [S64][S67]; look tokens up by their `index` field [S64]; **daily spot dusting** [S63].
- **"Action already expired" 15 s UI protection** [S65], with a derived `expiresAfter` recommendation.
- `WsTrade.side` is the aggressor [S2]; `tid` is a hash of the two oids [S11]. HIP-3 funding premium and multiplier [S7][S21]. Aligned-quote fee effects [S20]. User-signed EIP-712 domain name [S38].
- Open questions 21 (WS `post` weight) and 22 (cloid in snapshots). Question 6 got the ccxt 80%-band hint, and question 14 was widened.

**Still unverified after this check:**
- IP-breach response.
- Per-sub-account scope of the open-order cap and of `scheduleCancel` triggers.
- Cross-sub-account self-trade prevention.
- Default agent expiry (third-party: 90 days).
- `modify` oid and queue-priority behaviour.
- Oracle and reference price bands.
- `recentTrades` / `exchangeStatus` shapes; the l2Book cadence unit; `WsTrade.time` = block time.
- Agent permission for L1 fund-moving actions.
- Reduce-only min-notional exemption.
- New-account abstraction mode.
- WS `post` weight accounting; cloid in open-order snapshots.
- Status page officialness; public API server location; HL LIT spot listing.

### Phase 2 build findings (2026-10-10)

From building and testing the read-only market data adapter against the public mainnet endpoints (the Hyperliquid builder's report and the integration run). No key was used and no order was placed.

1. **Book cadence.** An `l2Book` subscription without `fast` pushed a 20-level snapshot only every 3.9-5.5 s (median 5.4 s) for BTC, ETH and SOL. With `fast:true` it is 5 levels about every 0.5 s; `bbo` comes about every 0.2 s. The docs' "at least 0.5" matches `fast` mode only. The engine keeps the 20-level feed and counts a Hyperliquid book as live for 12 s on the Market Overview (D-067).
2. **Bids first.** `levels[0]` is the bid side: 4 of 4 snapshots with a `bbo` frame of the same time matched it.
3. **WebSocket candles.** Values are strings, although the docs type them as numbers; `data` is one object, not a list.
4. **`candleSnapshot`.**
   - There is no 500 cap: 801 bars came back for 800 minutes, and up to 5039 in one response.
   - Nothing older than about 5000 bars exists.
   - The range is matched by overlap, `endTime` is inclusive, and the forming bar is included.
   - 1w bars open on Thursday 00:00 UTC; 3d bars sit on epoch multiples.
   - Long timeframes reach back before Hyperliquid existed: BTC 1w starts 2019-08-29 at exactly 10000.0, and those early bars have volume 0 (a backfill, not traded history; checked against the raw API on 2026-10-10). Phase 9 indicators and the Advisor must not treat zero-volume bars as real trading.
5. **`spotMetaAndAssetCtxs`.**
   - The contexts carry an undocumented `coin` field: 1043 contexts for 330 pairs, and only 71 line up by position, so the join must be on `coin`.
   - The token list is not dense: look tokens up by their `index`.
   - Quotes: USDC 313, USDH 11, USDT0 5, USDE 1. PURR/USDC is the only canonical pair.
   - HYPE/USDC is `@107`, UBTC `@142`, UETH `@151`, USOL `@156`.
6. **`metaAndAssetCtxs`.**
   - 234 perps, of which 56 are delisted (their `midPx` is null). `marginTableId` also appears on first-dex perps.
   - Max leverage: BTC 40, ETH 25, SOL 20, HYPE 10, LIT 5 (LIT `szDecimals` 0). No PRL perp.
   - Funding: SOL, ETH and others read exactly 0.0000125 (the baseline); BTC was negative at one point.
7. **Subscribing to an unknown coin closes the whole socket**, with no close frame and no error. So the adapter never re-subscribes a market that left the list.
8. **Error frames.**
   - A duplicate subscribe gives `{"channel":"error","data":"Already subscribed: ..."}`.
   - A duplicate unsubscribe gives `"Already unsubscribed: ..."`.
   - An unknown method gives `"Error parsing JSON into valid websocket request: ..."`.
   - The subscribe ack echoes the subscription with defaults filled in (`nSigFigs:null, mantissa:null, fast:false`).
9. **Other.**
   - No `Websocket connection established.` greeting arrived on any connection.
   - The first `trades` frame replays 30 trades, oldest first.
   - No rate-limit headers were seen on `/info`.
   - The documented weights and WebSocket limits were confirmed on the official pages.
10. **Integration run (Windows dev machine, 2026-10-10):**
    - 491 markets (178 perps, 313 USDC spot pairs).
    - Ping round trip 94-282 ms; WebSocket close 0.1 s.
    - 0 resyncs and 0 parse errors in about 15 minutes.
    - The REST budget (600 a minute) dipped to 392 left during a full candle sweep of all 8 timeframes.
