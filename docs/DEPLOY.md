# Deploying to a VPS

Step-by-step setup of an Ubuntu 24.04 VPS for the terminal: a hardened base system, Docker, the first deploy, backups and logs. Commands are run on the VPS unless a step says "on your laptop".

Read [SECURITY.md](SECURITY.md) alongside this guide. The short version: only SSH is reachable from the internet, the UI is reached through an SSH tunnel, and venue keys stay in `.env` on the VPS.

---

## 1. Choose a VPS

- **OS:** Ubuntu 24.04 LTS, 64-bit (x86-64 or ARM64).
- **Size:** at least 2 GB RAM (building the web image needs it); 2 vCPU / 4 GB RAM / 40 GB disk is comfortable.
- **Region:** see section 9. Grid trading and funding-rate arbitrage work from any region. **Latency arbitrage only works if the VPS is close to the venues' servers**, and for most of our venues that means Tokyo.
- Use the VPS for this terminal only. Everything on the box can read `.env`.

---

## 2. Ubuntu 24.04 basics

### 2.1 A non-root user with sudo

Log in once with the user your provider gave you (`root` on most providers, `ubuntu` on AWS EC2, which this guide recommends in section 9), and create your own user. This guide calls it `deploy`.

```bash
sudo adduser deploy              # asks for a password: deploy needs it to use sudo
sudo usermod -aG sudo deploy
```

`sudo` is needed when you are logged in as `ubuntu` (without it: `Only root may add a user or group to the system`) and does no harm as `root`.

### 2.2 SSH keys only

**On your laptop**, create a key pair if you do not have one. Give it a passphrase: it protects the key if the laptop is stolen.

```bash
ssh-keygen -t ed25519
```

Copy the public key to the VPS. Both commands log in as `deploy` with the password you set in section 2.1.

- Linux/macOS: `ssh-copy-id deploy@your-vps-ip`
- Windows PowerShell (no `ssh-copy-id` there):

  ```powershell
  type $env:USERPROFILE\.ssh\id_ed25519.pub | ssh deploy@your-vps-ip "mkdir -p ~/.ssh && chmod 700 ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"
  ```

**If either command says `Permission denied (publickey)`**, password login is already off. That is the normal case on Ubuntu 24.04 cloud images (AWS, and most providers when you picked an SSH key while creating the VPS). Then give `deploy` the key you already log in with instead. In the session that is still logged in as `root` or `ubuntu` (your login shell, **not** after `sudo -i` or `sudo su`: on AWS, a login with root's own key file only shows a message telling you to log in as `ubuntu`, then disconnects), run:

```bash
sudo install -d -m 700 -o deploy -g deploy /home/deploy/.ssh && sudo install -m 600 -o deploy -g deploy ~/.ssh/authorized_keys /home/deploy/.ssh/authorized_keys
```

`deploy` then logs in with the same key as that user. If you pass that key with `-i` (for example the `.pem` file AWS gave you), pass it for `deploy` too: `ssh -i <key file> deploy@your-vps-ip`, and add the same `-i <key file>` to the SSH tunnel command later.

Check that `ssh deploy@your-vps-ip` logs you in **without** asking for the account password (it may ask for your key's passphrase). Only then turn off password and root logins. Run this on the VPS as `deploy`:

```bash
# sshd uses the FIRST value it reads for each setting, and reads sshd_config.d/ files in name order.
# Ubuntu cloud images often ship 50-cloud-init.conf with "PasswordAuthentication yes",
# so our file starts with 00- to be read first and win.
sudo tee /etc/ssh/sshd_config.d/00-hardening.conf > /dev/null <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
EOF

sudo sshd -t                     # syntax check: prints nothing when the config is valid
sudo sshd -T | grep -Ei '^(passwordauthentication|kbdinteractiveauthentication|permitrootlogin) '
sudo systemctl restart ssh
```

The `sshd -T` line should print `passwordauthentication no`, `kbdinteractiveauthentication no` and `permitrootlogin no`.

**Keep your current SSH session open** and test a new login from a second terminal on your laptop. If the new login fails, fix it from the session that is still open.

### 2.3 Firewall (ufw)

Deny everything inbound except SSH:

```bash
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow OpenSSH
sudo ufw enable
sudo ufw status verbose
```

Do **not** open ports 8080, 80, 443, 5432 or 8000. You reach the UI through the SSH tunnel.

> **Docker bypasses ufw for published ports.** Docker inserts its own iptables rules, so a container port published as `"8080:80"` would be reachable from the internet even though ufw says "deny". That is why `docker-compose.yml` publishes the UI only as `127.0.0.1:8080:80` and publishes nothing else. Keep it that way.

### 2.4 Automatic security updates

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y unattended-upgrades
sudo dpkg-reconfigure -plow unattended-upgrades     # answer "Yes"
```

Some updates need a reboot. `cat /var/run/reboot-required` prints a message when one is pending; reboot with `sudo reboot` at a quiet time. The containers start again by themselves after a reboot (`restart: unless-stopped`), and **the engine always comes back DISARMED**. Orders that were resting before the reboot keep resting and can still fill while it is DISARMED (README, "Running grids on paper"): press the Kill switch first if you want nothing resting.

### 2.5 Time sync

Exchange APIs reject signed requests when the clock is off (Bybit by about 1 s, Binance after its 5 s receive window, OKX after 30 s). The paper engine (Phase 4) needs it too: it counts a venue's trade toward a paper order only if the trade's venue time is at least 0.1 s after the order went live, so a clock running behind the venues flatters paper results. Check that the clock is synchronised:

```bash
timedatectl status
```

Look for `System clock synchronized: yes` and `NTP service: active`. If NTP is inactive:

```bash
sudo timedatectl set-ntp true
```

Optional, for the latency strategies later: `sudo apt install -y chrony` replaces the default time client with a more precise one; `chronyc tracking` shows the current offset.

---

## 3. Install Docker Engine and the Compose plugin

Install from **Docker's official apt repository** (Ubuntu's own `docker.io` package is older and has no Compose v2 plugin). These commands follow Docker's guide at <https://docs.docker.com/engine/install/ubuntu/> (checked 2026-10-09).

Remove conflicting packages (apt may say none are installed, which is fine):

```bash
sudo apt remove $(dpkg --get-selections docker.io docker-compose docker-compose-v2 docker-doc docker-buildx podman-docker containerd runc | cut -f1)
```

Add Docker's repository:

```bash
sudo apt update
sudo apt install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc

sudo tee /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}")
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF

sudo apt update
```

Install Docker Engine and the Compose plugin, then check them:

```bash
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo docker run --rm hello-world
docker compose version
```

### Running docker without sudo (optional)

The README runs `docker compose ...` without `sudo`. For that, add your user to the `docker` group and log out and back in:

```bash
sudo usermod -aG docker $USER
```

> **The `docker` group is root-equivalent.** Anyone in it can start a container that mounts the whole disk, and can read every secret via `docker inspect`. On a single-purpose VPS where `deploy` already has sudo, this adds convenience, not much risk. If you prefer, skip this step and type `sudo docker compose ...` instead.

---

## 4. First deploy

> Run the quick health check below (db, engine and web must all show healthy, and `/api/health` must answer) before going further, and keep the venue key lines in `.env` blank.

Follow **README.md, section "(a) Run with Docker Compose on an Ubuntu 24.04 VPS"**: push the repo to a private Git host and clone it on the VPS with a read-only deploy key (or copy it as a `git bundle`), create `.env`, set `POSTGRES_PASSWORD`, build, create the password hash, `docker compose up -d`, then open the UI through the SSH tunnel at `http://terminal.localhost:8080`. Never store a password or a write-capable Git token on the VPS.

Set `POSTGRES_PASSWORD` once, before the first `docker compose up`, and never change it afterwards: Postgres keeps the password it was created with, so a new value in `.env` locks the engine out of its own database. The README's setup commands never overwrite an existing `.env` or an existing password, so re-running them is safe.

Leave `ALLOWED_ORIGINS` blank in the VPS `.env`: `docker-compose.yml` then trusts only the SSH-tunnel addresses on `:8080`. If your `.env` was copied from an older `.env.example` that listed four addresses (including the Vite dev ports `:5173`), blank that line and run `docker compose up -d --force-recreate engine`.

Quick health check after any deploy:

```bash
docker compose ps                    # db, engine and web should all show "healthy"
docker compose logs --tail 50 engine # look for "Engine started (DISARMED, mode=paper, ...)"
curl -s http://127.0.0.1:8080/api/health    # {"status":"ok","version":"0.1.0"}
```

---

## 5. Updating

```bash
cd ~/terminal
git pull && docker compose build --pull && docker compose up -d
```

Database migrations run automatically when the engine starts. After `.env` changes, run `docker compose up -d --force-recreate engine` (a plain `restart` does not reload `.env`).

**The update to Phase 4** adds migration `0004` (the paper engine's tables). It only creates tables and changes no existing one, and it needs no manual step, but take a backup first (section 6) so you can go back. After `docker compose up -d`:

```bash
docker compose ps                                  # db, engine, web: all healthy
docker compose exec db psql -U terminal -d terminal -c "select version_num from alembic_version;"   # 0004
docker compose logs engine | grep -E "Engine started|trading lease"
```

The log must show `Engine started (DISARMED, mode=paper, ...)` and **no** `Could not take the trading lease` line: only one engine may trade a database, and the Postgres lease is taken on a connection the engine holds for its whole life. Every start is DISARMED. Paper orders left resting by the previous run can still fill after the start (README, "Updating"); press the kill switch before updating if you want nothing resting. `docker compose stop` gives the engine 20 s (`stop_grace_period`) to record a clean end of its run.

---

## 6. Postgres backups

The database holds sessions and the event log today, and grids, orders and fills from Phase 4. Back it up daily and keep copies **off the VPS**.

### 6.1 One-off backup

```bash
cd ~/terminal
mkdir -p backups && chmod 700 backups
docker compose exec -T db pg_dump -U terminal -Fc terminal > backups/terminal-$(date +%F).dump
ls -lh backups/
```

- `-T` turns off the pseudo-terminal so the binary dump is not corrupted.
- `-Fc` is Postgres's compressed "custom" format, which `pg_restore` reads.
- If you changed `POSTGRES_USER` or `POSTGRES_DB` in `.env`, use your values instead of `terminal`.
- `backups/` and `*.dump` are git-ignored. Dumps contain sensitive data, so treat them like `.env`.

### 6.2 Daily backup with cron

Open your crontab with `crontab -e` (as `deploy`, who must be in the `docker` group) and add:

```cron
# Daily Postgres backup at 03:30 server time. In crontab, % must be written as \%.
30 3 * * * cd /home/deploy/terminal && /usr/bin/docker compose exec -T db pg_dump -U terminal -Fc terminal > backups/terminal-$(date +\%F).dump 2>> backups/backup.log
```

Optional: keep only the last 30 days on the VPS (your off-box copies are the long-term archive):

```cron
45 3 * * * find /home/deploy/terminal/backups -name 'terminal-*.dump' -mtime +30 -delete
```

Check the next morning that a new, non-empty file appeared: `ls -lh ~/terminal/backups/`.

### 6.3 Copy backups off the VPS

A backup that lives only on the VPS is lost together with the VPS. **On your laptop:**

```bash
scp "deploy@your-vps-ip:terminal/backups/*.dump" .
```

Or, on Linux/macOS, sync the whole folder: `rsync -av deploy@your-vps-ip:terminal/backups/ ./terminal-backups/`. Store the copies encrypted (for example on an encrypted disk).

### 6.4 Restore

Stop the engine so nothing writes during the restore, restore, then start everything again:

```bash
cd ~/terminal
docker compose stop engine
docker compose exec -T db pg_restore -U terminal -d terminal --clean --if-exists --no-owner < backups/terminal-2026-10-09.dump
docker compose up -d
```

`--clean --if-exists` drops the current tables before recreating them from the dump. On a **fresh VPS**, start only the database first (`docker compose up -d db`, wait until `docker compose ps` shows it healthy), restore, then run `docker compose up -d`. The engine applies any newer migrations on start.

Test a restore now and then (for example on a spare VPS). A backup you have never restored is a guess, not a backup.

**Restoring an older backup (Phase 4).** The engine starts DISARMED and reads every account's orders back first. The paper accounts live in the same database, so they go back in time together with the grids and orders. If an account shows orders that carry this engine's client IDs but have no record (possible from Phase 5, when the orders live on a real venue), arming is refused until you press the kill switch to cancel them. Grids whose position no longer matches show `reconcile_mismatch`; the Adopt button on that row resolves a position mismatch.

---

## 7. Logs

```bash
docker compose ps                         # state and health of each service
docker compose logs -f engine             # follow the engine log (Ctrl+C to stop following)
docker compose logs --since 1h engine     # the last hour
docker compose logs --tail 200 web        # nginx access and error log
docker compose logs db                    # Postgres
```

- Each container's log is capped at 3 files of 10 MB (`logging:` in `docker-compose.yml`), so logs cannot fill the disk.
- The engine never logs passwords, session tokens or key values. It logs the database driver name, not the URL.
- Set `LOG_LEVEL=debug` in `.env` (then `docker compose up -d --force-recreate engine`) for more detail from the engine's own log lines (those tagged `[app.*]`); set it back to `info` afterwards. `LOG_LEVEL=debug` raises **only** the engine's own logs: uvicorn's server and request logs stay at `info` whatever `LOG_LEVEL` says.
- **Never pass `--log-level debug` or `--log-level trace` to uvicorn** (for example by editing the engine's start command or running uvicorn by hand inside the container). At those levels uvicorn logs every request and WebSocket handshake header, including the `tt_session` cookie, so live session tokens would end up in `docker compose logs` (DECISIONS D-028). If that ever happens, revoke all sessions (SECURITY.md, section 7, step 5).

The **event log** in the database records what an operator would want to audit (engine start and stop, sign-ins, failed sign-ins, throttling, arm, disarm, the kill switch, re-arm decisions, grid switches, order cancels, stop losses, range moves, and every alert, Discord or not):

```bash
docker compose exec db psql -U terminal -d terminal -c "SELECT ts, level, source, message FROM event_log ORDER BY id DESC LIMIT 50;"
```

Useful system logs: `sudo journalctl -u ssh --since today` (SSH logins), `sudo journalctl -u docker --since today` (Docker daemon), `docker system df` (disk used by images, containers and volumes).

---

## 8. Stopping and removing

```bash
docker compose stop      # stop, keep everything
docker compose down      # remove the containers; the database volume (pgdata) is kept
```

`docker compose down -v` **deletes the database volume**. Take and copy a backup first (section 6).

---

## 9. VPS region and latency

This matters only for **latency arbitrage** (Phase 8): it works only if the VPS is close to the venues' servers. Grid trading and funding-rate arbitrage are not latency-sensitive.

What the venue research (`docs/venues/*.md`, 2026-10-09) found:

| Venue | Server location |
|---|---|
| Hyperliquid | Node network documented in **Tokyo** ("run the node in Tokyo"); the public API server location is not documented. |
| Lighter | **AWS Tokyo `ap-northeast-1`, AZ ID `apne1-az4`** (documented colocation advice). |
| Binance | Not documented. WebSocket hosts were observed on AWS Tokyo IPs (unverified); REST goes through CloudFront. |
| OKX | Announced moving latency-sensitive services from Hong Kong to **Tokyo** (mid-2026); completion not confirmed. |
| Bybit | **AWS Singapore `ap-southeast-1`, AZ IDs `apse1-az2` / `apse1-az3`** (documented). |
| RISEx | Not documented (behind Cloudflare). Block time is about 1 s, so it is a slow venue regardless. |
| Variational | Not documented (behind Cloudflare). No trading API. |

**Recommendation:** a VPS in **Tokyo** (for example AWS `ap-northeast-1`, or any provider with a Tokyo data centre) is the best single location for most of these venues. A Bybit-centred latency strategy would prefer Singapore instead; one VPS cannot be close to both. AWS AZ **IDs** (like `apne1-az4`) map to different AZ **names** in each AWS account, so pick the subnet by ID.

**Measure from the VPS before trusting any latency setting.** The header and the System Monitoring page show per-venue latency once market data arrives (Phase 2).

Also check that each venue serves the VPS's country. Some venues block whole regions (a third-party test saw Binance return HTTP 451 from New York), and their terms apply to where your server runs as well as where you are.
