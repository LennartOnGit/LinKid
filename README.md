<p align="center">
  <img src="docs/icons/banners/github/linkid-github-readme-1280x320.png" alt="LinKid" width="100%">
</p>

# LinKid

A self-hosted parent ↔ child communication kiosk. The child runs a locked-down iPhone (typically a spare SE) as a single-purpose device; the parent operates entirely through Telegram on any phone. Calls go over WebRTC; media is exchanged both in-app and via a Telegram bot. No app store install and no native iOS app: the child runs as a Safari PWA, and the parent joins calls via a one-tap Telegram link that opens the call page in a browser tab.

## What's in the box

- **Real-time calling** — WebRTC video / audio over a custom signaling WebSocket. Front + back camera flip for the parent, slide-to-answer for the kid.
- **Media exchange** — Photos, videos, and voice notes flow in both directions. Parent-side media lands in the kiosk gallery and the parent's Telegram chat; kid-side captures upload to the gallery and forward to the parent's Telegram.
- **Per-role glow** — Unread media glows on the recipient's device until they open it; server tracks seen state per media item per role.
- **Push notifications** — Time-sensitive Web Push pierces Focus Mode and the silent switch. (Limited under iOS Single App Mode — see [`docs/KIOSK_SETUP.md`](docs/KIOSK_SETUP.md).)
- **Child-lock dialing** — The kid completes a 1→5 sequenced tap challenge to place a call (prevents accidental dials).
- **Cold-boot resilience** — Service worker serves a "Connecting…" splash with auto-retry when the kiosk wakes before Wi-Fi is up.
- **Disk-cap eviction** — Background task evicts oldest media until total stays under cap; CLI for manual management.

## Repository layout

```
linkid/
├── README.md              ← you are here
├── SECURITY.md            ← secret handling + rotation
├── docs/
│   ├── DEPLOYMENT.md      ← full install guide: prereqs, DNS, upgrade, backup, troubleshooting
│   ├── TELEGRAM_SETUP.md  ← BotFather + bot setup
│   ├── KIOSK_SETUP.md     ← supervised iOS + Configurator + Path A/B lockdown
│   ├── ICONS.md           ← brand mark + icon design guide
│   ├── icons/             ← SVG sources, 1024 master, marketing variants
│   └── icons-preview.html ← visual catalogue (open locally)
├── server/
│   ├── app/               ← FastAPI: api, signaling, storage, push, telegram_bot, admin, config, genkeys, models, version, main
│   ├── static/            ← React kiosk PWA (esbuild bundle): app, kiosk, callapp, media, slider; sw.js + splash.html
│   ├── coturn/            ← TURN server config
│   ├── Caddyfile          ← bundled Caddy reverse proxy (auto-TLS)
│   ├── Dockerfile + docker-compose.yml + entrypoint.sh + requirements.txt + .env.example
│   ├── docker-compose.override.yml.example  ← opt-out from Caddy
│   ├── docker-compose.ghcr.yml.example      ← run a prebuilt GHCR image
│   └── .env (host only, gitignored)
├── proxy/
│   └── apache/            ← Apache vhost templates (alternative to Caddy)
├── profiles/
│   ├── path-a-restrictions.mobileconfig  ← Restrictions-only kiosk (notifications work)
│   └── path-b-applock.mobileconfig       ← Single App Mode kiosk (auto-launch)
├── scripts/
│   ├── setup.sh          ← one-command bootstrap: .env + secrets + Telegram
│   ├── telegram-setup.sh ← verify bot token, capture parent chat id
│   └── gen-profile.sh    ← templates a .local.mobileconfig from .env + prompts
├── .github/workflows/    ← CI (tests + image build) and GHCR publish
└── bin/linkid-admin      ← storage CLI (local docker exec; LINKID_HOST for remote)
```

## Quick start

You need a Linux host with a public IP, Docker + the Compose v2 plugin, and a
domain pointing at the host. Then:

```bash
# 1. Clone and run the interactive setup. It creates server/.env, generates all
#    secrets (coturn + VAPID), and walks you through the Telegram bot.
git clone https://github.com/<your-fork>/linkid.git
cd linkid
./scripts/setup.sh

# 2. Point DNS for your hostname at the host's public IP and confirm it resolves
#    (dig +short <hostname>) — Caddy needs this before it can mint a TLS cert.

# 3. Bring up the stack (Caddy auto-mints a Let's Encrypt cert on first start).
cd server && docker compose up -d

# 4. Verify.
curl https://<your-host>/healthz
```

Full walkthrough — prerequisites, ports, DNS, upgrades, backup/restore, and
troubleshooting — is in [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md). The Telegram
bot is covered in [`docs/TELEGRAM_SETUP.md`](docs/TELEGRAM_SETUP.md), and every
setting is documented in [`server/.env.example`](server/.env.example).

For Apache or nginx instead of the bundled Caddy, set `COMPOSE_PROFILES=` (empty)
in `.env` and see [`proxy/apache/README.md`](proxy/apache/README.md) — don't run
both TLS terminators.

## Setting up a kiosk

Once the server is up, follow [`docs/KIOSK_SETUP.md`](docs/KIOSK_SETUP.md) to:

1. Supervise the iPhone via Apple Configurator (one-time erase + supervise).
2. Install the LinKid PWA from Safari → Add to Home Screen.
3. Pick Path A (restrictions-only, notifications work) or Path B (Single App Mode, auto-launch) and install the corresponding profile from `profiles/`. The helper script `scripts/gen-profile.sh` templates the profile from your `.env` and prompts for Wi-Fi credentials.

## Stack

- **Backend**: Python 3.12, FastAPI, aiosqlite, pywebpush, python-telegram-bot.
- **Frontend**: React 18, bundled with esbuild (`npm run build`, also run in the Docker web stage). Mobile-first kiosk PWA with service worker, Web Push, WebRTC.
- **Infrastructure**: Docker Compose (FastAPI + Caddy + coturn). Caddy handles TLS termination with automatic Let's Encrypt. Apache vhosts are provided as an alternative for hosts that already run Apache.
- **iOS kiosk**: Supervised mode via Apple Configurator, configuration profiles for lockdown.

## License

Released under the [MIT License](LICENSE).
