# Deploying LinKid

This is the end-to-end guide for standing up the LinKid server. The happy path
is a small Linux VPS with a public IP and a domain name; the bundled Caddy
service gets a TLS certificate automatically. A self-hosted box on your home LAN
is possible too — see [LAN / self-hosted](#lan--self-hosted-advanced) at the end.

For the child-device (kiosk) side, see [`KIOSK_SETUP.md`](KIOSK_SETUP.md). For
the Telegram bot, see [`TELEGRAM_SETUP.md`](TELEGRAM_SETUP.md).

## Prerequisites

- A **Linux host** with a **public IP** (a 1–2 GB VPS is plenty).
- **Docker** with the **Compose v2 plugin** (`docker compose version` works).
- A **domain or subdomain** you can point at the host (e.g. `linkid.example.com`).
- A **Telegram account** (to create the bot via @BotFather).
- Open **firewall ports** (see below).

### Ports

| Port | Proto | Service | Purpose |
|------|-------|---------|---------|
| 80 | TCP | Caddy | HTTP → HTTPS redirect + ACME (Let's Encrypt) challenge |
| 443 | TCP | Caddy | HTTPS |
| 443 | UDP | Caddy | HTTP/3 (QUIC) |
| 3478 | TCP + UDP | coturn | TURN/STUN signaling |
| 49160–49200 | UDP | coturn | TURN media relay range |

coturn runs with host networking, so it binds these directly on the host. Before
deploying, check nothing else already holds them:

```bash
ss -tulnp | grep -E ':(80|443|3478)\b' || echo "ports free"
```

## 1. Get the code and run setup

```bash
git clone https://github.com/<your-fork>/linkid.git
cd linkid
./scripts/setup.sh
```

`setup.sh` creates `server/.env`, prompts for the few values you must choose
(public hostname, child's name, TURN host), **generates all secrets** (the
coturn auth secret and the VAPID Web Push keypair), and offers to run the
Telegram setup. Everything else keeps a safe default.

Prefer to configure by hand? Copy `server/.env.example` to `server/.env` and fill
the variables flagged "required" in its header; generate secrets with
`openssl rand -hex 32` (coturn) and `python -m app.genkeys` (VAPID).

> **Order matters.** Run `setup.sh` (and the Telegram step) **before** starting
> the stack. Telegram allows only one bot poll-connection at a time, so the
> Telegram helper must run while the server is down. `setup.sh` handles this.

## 2. Point DNS — before starting the stack

Create an **A record** for your hostname pointing at the host's public IP, then
verify it resolves:

```bash
dig +short linkid.example.com   # should print your server's IP
```

Caddy completes an ACME HTTP-01 challenge on first start; **if DNS isn't
resolving yet, certificate issuance fails** (and retries with backoff). Always
confirm DNS before bringing the stack up.

## 3. Bring up the stack

```bash
cd server
docker compose up -d
```

First start builds the app image and pulls Caddy + coturn. Watch it settle:

```bash
docker compose ps          # app should become healthy; caddy + coturn up
docker compose logs -f app # Ctrl-C to stop following
```

## 4. Verify

```bash
curl https://linkid.example.com/healthz   # -> 200 / "ok"
```

Then continue with [`KIOSK_SETUP.md`](KIOSK_SETUP.md) to provision the child's
device, and confirm the Telegram bot responds to `/start`.

## Reverse proxy: Caddy (default) vs Apache

The bundled **Caddy** service handles TLS automatically and is enabled by the
`COMPOSE_PROFILES=caddy` line in `.env`. If you already run **Apache or nginx**
on the host, disable Caddy by setting `COMPOSE_PROFILES=` (empty) in `.env` and
follow [`proxy/apache/README.md`](../proxy/apache/README.md), which includes an
`docker-compose.override.yml.example` that binds the app to `127.0.0.1:8080` for
your proxy. Don't run both — pick one TLS terminator.

## Running a prebuilt image (optional)

If a release has been published to GHCR (via `.github/workflows/publish.yml`),
you can run the prebuilt image instead of building locally:

```bash
cd server
docker compose -f docker-compose.yml -f docker-compose.ghcr.yml.example up -d
```

Edit `docker-compose.ghcr.yml.example` to set the `<owner>` and the tag you want.

## Upgrading

The SQLite schema is created and migrated in-app on boot, and data lives in the
`linkid_data` Docker volume (TLS certs live in `caddy_data` / `caddy_config`), so
upgrades preserve everything:

```bash
# back up first (see below), then:
git pull
cd server
docker compose up -d --build        # rebuilds the app, recreates changed containers
curl https://linkid.example.com/healthz
```

## Backup & restore

`bin/linkid-admin` runs admin commands inside the running container.

**Backup** is two parts — the database **and** the media blobs:

```bash
# 1. snapshot the SQLite DB (VACUUM INTO, WAL-safe) -> /data/backups inside the volume
bin/linkid-admin backup

# 2. copy both the DB snapshot and the media blobs out to the host
docker cp linkid-app:/data/backups ./linkid-backup-db
docker cp linkid-app:/data/media   ./linkid-backup-media
```

> `linkid-admin backup` copies the **DB only** — it prints a reminder that
> `/data/media` must be copied separately, which step 2 does.

**Restore** is manual (there is no `restore` subcommand):

```bash
cd server
docker compose down
# replace the DB and media inside the volume via a throwaway container:
docker run --rm -v linkid_data:/data -v "$PWD/../linkid-backup-db":/in alpine \
  sh -c 'cp /in/<snapshot>.sqlite /data/linkid.sqlite'
docker run --rm -v linkid_data:/data -v "$PWD/../linkid-backup-media":/in alpine \
  sh -c 'rm -rf /data/media && cp -a /in /data/media'
docker compose up -d
```

(The volume name is `linkid_data` unless you renamed the Compose project.)

## Troubleshooting

**Caddy never gets a certificate / HTTPS fails.**
Almost always DNS or port 80. Confirm `dig +short <hostname>` returns the host's
IP, that port 80/TCP is open end-to-end (cloud firewall *and* host firewall), and
read `docker compose logs caddy` for the ACME error.

**coturn container exits immediately.**
It refuses to start if `COTURN_STATIC_AUTH_SECRET` or `COTURN_HOST` is empty
(check `.env`), or if port 3478 / the relay range is already bound on the host
(`ss -tulnp | grep 3478`). See `docker compose logs coturn`.

**App health check is red.**
`docker compose logs app`. A common cause is a malformed `.env` value (e.g. a
placeholder `replace-me` left in a required field) failing config validation at
boot — the traceback names the offending variable.

**Calls connect but no audio/video.**
Usually TURN. Verify `COTURN_HOST` is an address every device can actually reach
and that the relay UDP range (49160–49200) is open.

## LAN / self-hosted (advanced)

Running on a home box without a public IP is possible but you lose Let's
Encrypt's automatic HTTP-01 issuance:

- Set `COTURN_HOST` to a single LAN address that resolves uniformly for all
  devices (typically via split-horizon DNS).
- For TLS you'll need either a public DNS name with DNS-01 challenge, a reverse
  proxy with your own certificate, or a private CA trusted by the devices —
  iOS PWAs require a valid HTTPS origin for service workers and Web Push.
- Everything else (the stack, secrets, Telegram) is identical.
