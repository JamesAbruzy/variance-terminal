# Security

How this terminal protects your money, your venue keys and the UI, what it does **not** protect against yet, and what to do when something goes wrong.

This covers Phase 1 (Foundation). Phase 1 places no orders and makes no venue connections, but the rules below apply from day one, so nothing has to be retrofitted when trading arrives.

---

## 1. Threat model

**Who uses it:** exactly one operator (you). There are no user accounts, roles or sharing.

**Where it runs:** Docker Compose on an Ubuntu 24.04 VPS. The engine holds the venue keys and will place orders from Phase 4/5. The web UI is a remote control that you open on your laptop through an SSH tunnel.

**What we protect, most valuable first:**
1. Funds on the venues, reachable through the API keys in `.env`.
2. The ability to trade: the arm switch, strategies and orders (from Phase 4).
3. The operator password and live sessions, which give access to (2).
4. The event log and trading history (privacy, audit trail).

**Attackers we design against:**

| Attacker | What they can try | Main defences |
|---|---|---|
| Anyone on the internet | Port-scan the VPS, brute-force SSH, hit the UI or API | Nothing but SSH is reachable: ufw denies inbound, the UI is published on `127.0.0.1` only, SSH accepts keys only. |
| A malicious website you visit while signed in | Make your browser send requests to the terminal (CSRF), or open its WebSocket | `SameSite=Strict` cookie, `Origin` check on every state-changing request and on the WebSocket, no CORS, strict CSP. (These cover other websites; apps on your own laptop are the next row.) |
| Other web pages, dev servers or programs on your own laptop | Browsers keep cookies per host name, **not per port**, and `SameSite` ignores the port too. So a server on any `127.0.0.1` port receives a `127.0.0.1` session cookie on a plain visit, and a page served on an address listed in `ALLOWED_ORIGINS` is fully trusted (it could read the live feed, or send a POST without a body, such as sign-out). | The VPS UI is opened on its own host name, `http://terminal.localhost:8080`, so its cookie is never sent to other `127.0.0.1` or `localhost` apps (section 3). The SSH tunnel holds the laptop's `:8080` on **both** loopback addresses, `127.0.0.1` and `[::1]`, with `ExitOnForwardFailure=yes`, so while it is open no other app can be served at the terminal's addresses, and ssh refuses to start if one already is (section 3; with only the `127.0.0.1` forward this protection is gone, because browsers try `[::1]` first). Docker Compose trusts only the three `:8080` tunnel addresses, never a dev-server port such as Vite's `:5173`; `scripts/check_compose.py` fails the checks if that changes. The `Origin` check refuses every other address. While signed in, do not open untrusted local web apps in the same browser: use a separate browser profile for the terminal if you can, and sign out (or close the tunnel) when you are done. |
| Someone who steals or borrows your laptop | Reuse an open tunnel or browser session; read SSH keys | An open terminal tab, even in the background, polls every 10 s and so stays signed in until the 12 h absolute limit (DECISIONS D-019); the 60 min idle timeout only ends sessions whose tab was closed. So sign out (sidebar) or close the tab, and lock the screen, whenever you step away; the password is not stored in the browser by us; protect your SSH key with a passphrase and your laptop with disk encryption and a screen lock. See the incident checklist (section 7). |
| A leaked venue key (from the VPS, a backup or a mistake) | Trade your money badly on purpose, or move funds | Keys are trade-only with withdrawals disabled and IP-whitelisted wherever the venue allows it; where it does not, keep only minimal funds on that account (section 2.2). |
| A compromised dependency (supply chain) | Run code inside the engine | Exact version pins for every direct dependency and base image, upgraded deliberately (docs/DECISIONS.md D-007, D-017). Every engine Python package, transitive ones included, is locked with sha256 hashes in `engine/requirements.lock`, which the image build installs with `pip install --require-hashes` (wheels only); local dev installs the same versions through `engine/constraints.txt`. Web dependencies, transitive ones included, are locked with integrity hashes in `web/package-lock.json` (`npm ci`). The engine container runs as a non-root user that can write only to `/app/data` (the engine's code and migrations stay root-owned, so code running inside it cannot rewrite them to survive a restart), and `engine` and `web` both run with `no-new-privileges`. |

**Out of scope:** an attacker with root on the VPS (they can read `.env` and everything else), a compromised venue, physical access to the VPS host, and malware running under your own account on the laptop (it can read the browser's cookies directly, so no port or host-name rule stops it). The "programs on your own laptop" row above is about ordinary apps that happen to use the same addresses.

---

## 2. API keys

### 2.1 How the terminal handles keys

- **Server-side environment only.** Keys live in `.env` on the VPS (`chmod 600`), which Compose passes to the engine container. They are never committed: `.gitignore` excludes `.env` and `.env.*` (except `.env.example`), and `scripts/check.sh` / `scripts/check.ps1` fail if git tracks a `.env` file.
- **Typed as secrets.** Every key setting is a `pydantic.SecretStr`, so printing or logging the settings object shows `**********` instead of the value. `DATABASE_URL` (which contains the Postgres password) is never logged; only the driver name is.
- **Never in the API, logs, WebSocket or error messages.** The only key-related thing the browser ever learns is `keys_configured: true/false` per venue (from `GET /api/venues`). No value, partial value or variable name is exposed. An engine test sets every secret to a unique sentinel string and checks that no sentinel appears in any response body, header or WebSocket message.
- **Not in the browser at all.** The web app reads no environment variables and has no key input field. The "API keys" dialog only explains where keys live.

Things that **do** show secrets, so never paste their output anywhere (chat, issues, screenshots):
- `docker compose config` (prints the resolved environment, including every key),
- `docker inspect` on the engine container,
- `cat .env`.

Anyone who can run `docker` on the VPS can read the keys this way. Membership in the `docker` group is root-equivalent (see [DEPLOY.md](DEPLOY.md)).

### 2.2 The key rule, and where a venue cannot meet it

**The rule:** every key must be **trade-only, with withdrawals DISABLED, and IP-whitelisted to the VPS**.

Some venues cannot enforce all three. The table summarises each venue's **Authentication** section in `docs/venues/<venue>.md` (researched 2026-10-09). Where a venue **cannot** fully meet the rule, keep **only the minimum funds** that the strategy on that account needs, and sweep profits out regularly by hand.

| Venue | Trade-only / no withdrawals? | IP whitelist? | What to do |
|---|---|---|---|
| **Hyperliquid** | **Partly.** Use an API ("agent") wallet. Agents cannot sign withdrawals or external transfers (those are user-signed). Undocumented and unverified: an agent *may* be able to sign `vaultTransfer` / `subAccountTransfer`, which could move margin between your sub-accounts or into someone else's vault. | **No** (not documented). | Put only the **agent** key on the VPS (`HYPERLIQUID_API_WALLET_PRIVATE_KEY`); the main wallet key never leaves your own device. Set a short `valid_until` on the agent, use one agent per sub-account, never reuse an agent address, and keep minimal funds per sub-account. |
| **Lighter** | **No.** An API key can trade **and** withdraw (only to the L1 address that owns the account) and move funds between your own sub-accounts. No per-key "withdrawals disabled" switch is documented. | **No** (not documented). | Put only the Lighter **API private key** (slot 4-254) on the VPS, never the Ethereum (L1) wallet key. A stolen key cannot send funds to a third party, but can trade badly on purpose: keep minimal funds per sub-account. Premium accounts can make keys **maker-only** (post-only orders and cancels only). |
| **Variational** | **No trading API exists** (as of 2026-10-09). | n/a | There are no Variational keys. Never paste a Variational wallet secret anywhere in this project. |
| **RISEx** | **No, assume not.** Signer (session) keys get `Permission.All` by default, which includes moving funds; how to restrict it is undocumented and untested. | **No** (not documented). | Put only the **signer** key on the VPS (`RISEX_SIGNER_PRIVATE_KEY`), **never** the account wallet's own key. Use a short signer expiry, do not grant the JWT/"OperatorHub" trading allowance, and keep minimal funds on the account. |
| **Binance** | **Yes.** Withdrawals are a separate permission; leave "Enable Withdrawals" (and transfer permissions) off. | **Yes** (IPv4). Binance requires an IP restriction for trading with system-generated (HMAC) keys anyway. | Create the key after enabling futures, enable reading + trading only, restrict it to the VPS IP. Prefer Ed25519 keys (Binance's recommendation). The planned trading adapter (Phase 6, see `docs/venues/binance.md`) will refuse to arm if the key allows withdrawals or has no IP restriction. |
| **OKX** | **Yes.** Create the key with **Read + Trade** only. Note: "Trade" also covers funding transfers between your own accounts. | **Yes**, up to 20 IPs per key. Unbound trading keys expire after 14 days of inactivity. | Bind the VPS IP. The passphrase is a secret too (`OKX_API_PASSPHRASE`); OKX cannot recover it. |
| **Bybit** | **Yes.** Use a **sub-account** key with trade permissions only (`ContractTrade`, plus `Spot` if needed) and an **empty Wallet group**. "No Withdraw" is not enough: the Wallet group also includes transfers. | **Yes.** Unbound keys expire after 90 days. | Bind the VPS IP. A password change on the account may invalidate the key after 7 days. |

### 2.3 Rotation

Rotate a key every 90 days, whenever someone else might have seen it, and immediately in an incident:

1. Create the new key on the venue with the restrictions above.
2. Put it in `.env` on the VPS (`nano .env`).
3. Apply it: `docker compose up -d --force-recreate engine` (a plain `restart` does not reload `.env`).
4. Check `docker compose logs engine` and the UI (the venue should show keys configured).
5. **Delete the old key on the venue.** Rotation is not finished until the old key is revoked there.

For Hyperliquid, revoking an agent means approving a new agent under the same name (needs the main wallet). For Lighter, registering a new key in the same slot replaces the old one. For RISEx, the account wallet revokes the signer.

---

## 3. UI exposure

- **Published on 127.0.0.1 only.** In `docker-compose.yml` the `web` service publishes `127.0.0.1:8080:80`; `engine` and `db` publish nothing. The UI is reachable only from the VPS itself.
- **You reach it through an SSH tunnel:** `ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8080:127.0.0.1:8080 -L "[::1]:8080:127.0.0.1:8080" user@vps`, then open `http://terminal.localhost:8080` on your laptop. SSH encrypts and authenticates the connection.
  - **Both loopback addresses.** Browsers (and curl) try `[::1]` first for `terminal.localhost` and `localhost`, and use it whenever something answers there. With only the `127.0.0.1` forward, `[::1]:8080` stays free, and any other app that listens there (another project's dev server, any tool on its default port 8080) receives every request the browser sends to the terminal, including the session cookie, at an address the engine trusts. It could then replay the cookie through the real tunnel: a full session takeover, which from Phase 4 means arming and trading. ssh prints no warning in that case, so the second forward is required.
  - **`ExitOnForwardFailure=yes`** makes ssh exit with an error when it cannot hold one of the two addresses, instead of running half-bound. If ssh stops with `bind [::1]:8080: Address already in use`, find and stop the other app (README, "If the tunnel does not start"); never drop the `[::1]` forward to get past it.
  - **The written-out addresses** bind the laptop end of the tunnel to loopback even if your SSH client config says `GatewayPorts yes`; without them, anyone on your Wi-Fi or LAN could reach the sign-in page (and lock you out through the global sign-in throttle).
- **Its own host name on the laptop.** Cookies are kept per host name, not per port, so a UI opened at `127.0.0.1:8080` would hand its session cookie to every other app you open on `127.0.0.1` (local dev on `:5173`, another project's dev server, and so on). Chrome, Edge and Firefox send any `*.localhost` name to your own machine, and `terminal.localhost` is a host of its own, so its cookie stays with the terminal. If a browser cannot open it, `http://localhost:8080` also works (it shares its cookie with other `localhost` apps, but not with dev on `127.0.0.1`).
- **Tunnel-only origins.** `docker-compose.yml` gives the engine `ALLOWED_ORIGINS=http://terminal.localhost:8080,http://127.0.0.1:8080,http://localhost:8080` unless `.env` sets a value (`.env.example` leaves it blank). A page on another port, including another project's Vite server on `:5173`, is refused. With both forwards in place (previous points), the tunnel holds the laptop's `:8080` on `127.0.0.1` and `[::1]` while it is open, so no other page can be served at those addresses, and ssh refuses to start if another app already holds either one. This holds **only** with both forwards: a tunnel on `127.0.0.1` alone leaves `[::1]:8080`, which browsers try first, to any other app.
- **No public ports except SSH.** ufw denies all inbound traffic except OpenSSH.
- **Why the 127.0.0.1 binding matters so much:** Docker writes its own iptables rules for published ports, and those rules **bypass ufw**. A mapping like `"8080:80"` would expose the UI to the whole internet even with `ufw default deny incoming`. Never remove `127.0.0.1:` from the port mapping, and never add a `ports:` section to `engine` or `db`.
- **Single origin, no CORS.** The browser only talks to nginx (or Vite in dev), which forwards `/api` and `/ws` to the engine. The engine has no CORS middleware at all, and the Vite dev and preview servers have their built-in CORS switched off (`cors: false` in `web/vite.config.ts`). Otherwise Vite would answer any `localhost` / `127.0.0.1` page with CORS headers, before its proxy runs, and a page on another local port could read the proxied `/api` answers (DECISIONS D-005).
- **Proxy headers.** nginx overwrites `X-Forwarded-For` with the real client address (it never appends), and the engine trusts proxy headers only because nothing but nginx can reach it. Local dev runs uvicorn with `--no-proxy-headers`: by default uvicorn trusts `X-Forwarded-For` on requests from 127.0.0.1, and the Vite proxy passes that header through, so any request could otherwise pick its own client IP for the login throttle and the logs.

---

## 4. Sign-in and session model

| Piece | How it works |
|---|---|
| Password | One operator password, stored only as an **argon2id** hash (`OPERATOR_PASSWORD_HASH`, argon2-cffi defaults: 64 MiB memory, 3 iterations, 4 lanes). Created with the hash-password command (minimum 12 characters): `docker compose run --rm --no-deps engine python -m app.cli hash-password` on the VPS, or `.\.venv\Scripts\python -m app.cli hash-password` from `engine/` in local dev (DECISIONS D-035: never a bare `python`). Verification is constant-time. If the hash is missing or invalid, sign-in returns 503 and nothing else changes. |
| Session token | 32 random bytes (`secrets.token_urlsafe(32)`), sent to the browser only in the session cookie (`tt_session`; `tt_session_dev` in local dev, so a dev sign-in and a VPS sign-in never overwrite each other). The database stores **only the token's SHA-256**, so a database leak does not hand out live sessions. A new token is issued on every sign-in (the old one is deleted). |
| Cookie flags | `HttpOnly` (JavaScript cannot read it), `SameSite=Strict` (never sent on cross-site requests; a "site" ignores the port, so every page on the same host name counts as the same site, see section 3), `Path=/`, `Max-Age` = the session lifetime, and `Secure` when `COOKIE_SECURE=true` (only behind HTTPS; the SSH tunnel is plain HTTP on localhost). |
| Expiry | **Idle:** 60 minutes without an authenticated HTTP request (`SESSION_IDLE_MINUTES`). **Absolute:** 12 hours after sign-in (`SESSION_TTL_HOURS`). An open tab polls the status endpoint every 10 s, so it stays signed in until the absolute limit; a closed tab's session idles out. The WebSocket does not extend a session and is closed (code 4401) when the session ends: within a second at the absolute limit, and within about 10 s after a sign-out, an idle timeout or a revoke, because an open live feed re-reads its session from the database every 10 s. New WebSocket connections and API requests are refused at once. **Password change:** each session stores a short fingerprint of the password hash it was created under, so changing `OPERATOR_PASSWORD_HASH` (and recreating the engine) ends every older session. A plain restart does not. |
| Login throttle | After 5 failed sign-ins within 15 minutes (`LOGIN_MAX_FAILURES`, `LOGIN_WINDOW_MINUTES`) further attempts get 429 with `Retry-After` and the password is **not even checked** until the window clears. The count is **global**, not per IP: a client can fake its IP with an `X-Forwarded-For` header, so the IP must not decide who is throttled (it is only recorded in the log). Password checks also run one at a time, so a burst of parallel guesses cannot slip past the limit and argon2 never uses more than one 64 MiB check's worth of memory (DECISIONS D-003). The downside: while someone else is guessing, you are locked out too, for up to 15 minutes. |
| CSRF / origin check | Every `POST`, `PUT`, `PATCH` and `DELETE` with an `Origin` header not in `ALLOWED_ORIGINS` gets 403. The WebSocket requires an allowed `Origin` (close code 4403) and a valid session (4401). Together with `SameSite=Strict`, this blocks cross-site requests without CSRF tokens. Every listed address is fully trusted, so keep the list to addresses the terminal itself serves: under Docker Compose that is only the three `:8080` tunnel addresses (section 3). |
| Security headers (nginx) | `Content-Security-Policy` (`default-src 'self'`, no inline scripts, `frame-ancestors 'none'`, `connect-src 'self'`), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Permissions-Policy` (camera, microphone, geolocation, payment off), `Cross-Origin-Opener-Policy: same-origin`, and `server_tokens off`. Every API response has `Cache-Control: no-store`. |
| Error handling | Errors return a short code and message. Stack traces are logged on the server, never sent to the browser. There is no interactive API docs page in any mode (FastAPI's default one loads an unpinned script from a CDN into the engine's own address); dev serves only the raw OpenAPI JSON at `/api/openapi.json`, and production serves neither. |
| Never logged | The password, the session token, its hash, the password hash and any key value. Sign-in events record only the client IP. uvicorn always runs at `info`, whatever `LOG_LEVEL` says, because its debug output would print request headers, including the session cookie (DECISIONS D-028). |

---

## 5. Known gaps (accepted for now)

- **No TLS of its own.** The UI speaks plain HTTP on the VPS's loopback; the SSH tunnel provides encryption. If you ever put it behind a real domain, add HTTPS in front and set `COOKIE_SECURE=true`.
- **No two-factor authentication.** One password is the only factor on the UI. Your SSH key is effectively the second factor, because the UI is unreachable without the tunnel.
- **`.env` is not encrypted at rest.** Anyone with root (or `docker` group) access on the VPS can read every key. Mitigations: `chmod 600 .env`, a dedicated VPS for this terminal, SSH keys only, and trade-only keys with minimal funds.
- **Restarting the engine does not end existing sessions.** Only a password change does (section 6). Otherwise a session stays valid until its idle or absolute limit; revoke all of them by hand with `DELETE FROM sessions;` (section 7, step 5).
- **The login throttle is in memory and single-process.** It resets when the engine restarts. This is fine because the engine always runs as exactly one process.
- **Backups contain sensitive data.** `pg_dump` output includes session rows (hashes only) and the event log. Store backups with the same care as `.env`; they are git-ignored (`backups/`, `*.dump`).
- **The Discord webhook is stored in plain text** (Phase 4). A webhook pasted on the Grid Trading page lives in the `engine_settings` table, so database backups contain it; a webhook in `DISCORD_WEBHOOK_URL` lives in `.env`. Anyone holding it can post messages into that channel (not read it, and nothing about your accounts). The engine never sends it to the browser, a log line or the event log: the page shows only its last 4 characters. If it leaks, delete the webhook in Discord's channel settings and paste a new one. Encrypting it at rest is deferred (Phase 4 contract §16).
- **The `Origin` check stops browsers, not programs.** A program on your laptop that gets hold of the session cookie (for example a local server you opened on the same host name, which receives it with every request) can call the API through an open tunnel, because requests without an `Origin` header are allowed. Mitigations: the VPS UI's own host name (section 3), the session limits, and closing the tunnel when you are done.
- **Local dev shares `127.0.0.1`.** The dev UI's session cookie (`127.0.0.1:5173`) is also sent to every other app you open on `127.0.0.1`. Accepted, because the dev engine runs on your own laptop in paper mode.
- **Venue-side limits** listed in section 2.2: Hyperliquid, Lighter and RISEx keys cannot be fully restricted; minimal funds is the only control.

---

## 6. Day-to-day hygiene

- Keep `TRADING_MODE=paper` until a phase explicitly enables live trading and you have tested on testnet.
- Use a long, unique operator password (a password manager helps). To change it: run `docker compose run --rm --no-deps engine python -m app.cli hash-password`, replace the `OPERATOR_PASSWORD_HASH=` line in `.env` with the printed line (keep the single quotes, and keep only one such line: if there are two, the last one wins), then run `docker compose up -d --force-recreate engine`. **This signs everyone out**, including anyone who signed in with the old password: each session remembers which password hash it was created under, and the engine refuses sessions from any other hash. Until you recreate the engine, the old password and its sessions still work. If you are changing it because it may have leaked, follow the incident checklist (section 7) instead.
- Keep the VPS patched (`unattended-upgrades`) and its clock synced (exchange signatures fail with a skewed clock, and the paper venue's print rule assumes a synced clock: a local clock behind the venues by more than about 0.1 s lets paper count prints from just before an order went live, which flatters paper results).
- Review `docker compose logs engine` and the `event_log` table now and then for unexpected sign-ins.
- Never paste `.env`, `docker compose config` output or keys into chat, issues or screenshots.

---

## 7. Incident checklist

Use this if you suspect a key leak, a stolen laptop, an unknown sign-in or anything else that feels wrong. Work top to bottom; speed matters more than tidiness.

1. **Stop trading.** Press the **Kill switch** in the header: it disarms the engine at once, cancels every open order on every venue and account, and keeps checking until nothing can still rest (it never closes positions). Then, if in doubt, stop the engine entirely: `docker compose stop engine`. In Phase 4 every order is a paper order inside the engine, so nothing real is at risk yet; from Phase 5 this step matters.
2. **Rotate every venue key** that was on the VPS: delete the old key **on the venue's website first** (that is what actually stops an attacker), then create a new restricted key and put it in `.env` (section 2.3). For Hyperliquid, replace the agent; for Lighter, overwrite the key slot; for RISEx, revoke the signer.
3. **Check balances, positions, open orders and withdrawal history** on every venue's website for activity you did not make.
4. **Regenerate the operator password hash** with a new password:
   `docker compose run --rm --no-deps engine python -m app.cli hash-password`, **replace** the `OPERATOR_PASSWORD_HASH=` line in `.env` with the new line (keep only one such line; the last one wins), then `docker compose up -d --force-recreate engine`. This already ends every session created under the old password; step 5 makes sure.
5. **Revoke all sessions** (everyone, including you, must sign in again):
   ```bash
   docker compose exec db psql -U terminal -d terminal -c "DELETE FROM sessions;"
   ```
   (If you changed `POSTGRES_USER` or `POSTGRES_DB`, use your values instead of `terminal`.) API requests are refused at once; a live feed that is already open closes within about 10 s (section 4, Expiry).
6. **Check the event log** for sign-ins and actions you did not make:
   ```bash
   docker compose exec db psql -U terminal -d terminal -c "SELECT ts, level, source, message, data FROM event_log ORDER BY id DESC LIMIT 100;"
   ```
   Also check `docker compose logs engine` and `sudo journalctl -u ssh` (SSH logins).
7. **If the laptop was stolen:** remove its SSH public key from `~/.ssh/authorized_keys` on the VPS, and create a new key pair on your new device.
8. **If the VPS itself may be compromised** (unknown processes, users or SSH keys): assume every secret on it is leaked. Rotate everything above, build a fresh VPS from [DEPLOY.md](DEPLOY.md), and restore the database from a backup taken before the incident.
9. Write down what happened and what you changed. Add anything you learned to this document.
