# Security & secret handling

LinKid runs against several shared secrets (a Telegram bot token, a VAPID push keypair, a TURN secret, Wi-Fi credentials for the kiosk). Device access is per-device — each paired device holds its own revocable token and there is no shared bearer token. None of these should ever land in git. This document explains where they belong and what to do if one leaks.

## Where secrets live (and don't)

| Secret | Where it lives | Where it must NOT live |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | `<deploy-host>:<deploy-path>/server/.env` only | Anywhere in this repo |
| `COTURN_STATIC_AUTH_SECRET` | `<deploy-host>:<deploy-path>/server/.env` only | Anywhere in this repo |
| `VAPID_PUBLIC_KEY` / `VAPID_PRIVATE_KEY` | `<deploy-host>:<deploy-path>/server/.env` only | Anywhere in this repo |
| Wi-Fi password + SSID | Your locally-edited `profiles/*.local.mobileconfig` (gitignored) | Anywhere committed |
| iPhone install URL (contains a per-device token in the `?dt=` query string) | Your locally-edited `profiles/*.local.mobileconfig` (gitignored) | Anywhere committed |

`.env` is the single source of truth on the deployment host. `server/.env.example` is the in-repo template; it ships with `replace-me` placeholders for every key.

## Workflow for the iOS profiles

The committed templates in `profiles/` contain ASCII placeholders only:

- `<YOUR_LINKID_HOST>` — your deployment hostname
- `<YOUR_KIOSK_DEVICE_TOKEN>` — a per-device kiosk token (mint with `bin/linkid-admin mkdevice kiosk`)
- `<YOUR_WIFI_SSID>` and `<YOUR_WIFI_PASSWORD>` — your kiosk's Wi-Fi credentials

To produce a working profile, the easiest path is to run the helper script:

```bash
scripts/gen-profile.sh
```

It reads `server/.env` for the token + hostname, prompts for the Wi-Fi credentials, and writes `profiles/path-{a,b}.local.mobileconfig`. The `*.local.mobileconfig` and `profiles/local/` paths are gitignored so populated profiles can't accidentally land on GitHub.

Manual alternative:

```bash
cp profiles/path-b-applock.mobileconfig profiles/path-b-applock.local.mobileconfig
$EDITOR profiles/path-b-applock.local.mobileconfig    # replace the four placeholders
plutil -lint profiles/path-b-applock.local.mobileconfig  # validate
# Drag the .local file onto the iPhone in Apple Configurator. Never commit it.
```

The templates are XML plists, so the placeholders appear entity-encoded on disk — search for `&lt;YOUR_LINKID_HOST&gt;` rather than `<YOUR_LINKID_HOST>` when editing manually. The helper script handles this automatically.

The `.gitignore` blocks both `*.local.mobileconfig` and a `profiles/local/` subdirectory by default. If you ever edit one of the committed templates in-place by mistake, run `git diff` before committing and verify no real values slipped through.

## If a secret leaks

GitGuardian (and similar scanners) crawl public GitHub history. Once a secret is pushed publicly, it's compromised — rewriting history removes it from the active repo, but cached crawls, mirrors, and clones may still have it. **Rotate immediately.**

### Revoking a device token

Access is per-device — there is no shared token to rotate. If a device is lost or its token leaks, revoke just that device; every other device keeps working untouched.

1. List devices: `bin/linkid-admin devices`.
2. Revoke the one in question: `bin/linkid-admin revoke <id>`. Its live WebSocket is dropped within `DEVICE_MAINTENANCE_INTERVAL_SECONDS` and all its requests start returning 401 immediately.
3. Pair a replacement when ready: `bin/linkid-admin pair <kiosk|parent>` (or Telegram `/pair`), open the single-use link on that device, then Add to Home Screen.

### Rotating `TELEGRAM_BOT_TOKEN`

1. In Telegram → BotFather → `/revoke` → confirm. BotFather issues a new token.
2. Same `.env` update + container restart as above.

### Rotating `COTURN_STATIC_AUTH_SECRET`

1. Generate: `openssl rand -base64 32`.
2. Update `.env`.
3. `docker compose up -d` to restart both `linkid-app` AND `linkid-coturn` (the secret is in both).
4. In-progress calls drop. New calls work.

### Rotating `VAPID_PUBLIC_KEY` / `VAPID_PRIVATE_KEY`

Avoid if you can — rotating invalidates every registered push subscription. If you must:

1. Generate a new keypair (`py_vapid genkey` or web-push-libs).
2. Update both keys in `.env`.
3. Wipe all push subscriptions: `docker exec linkid-app sqlite3 /data/linkid.sqlite "DELETE FROM push_subscription"`.
4. Every device must re-tap the 🔔 bell to re-subscribe against the new public key.

### Rotating Wi-Fi credentials

Out of scope of the codebase. Update your router; then update your local `profiles/*.local.mobileconfig` and reinstall on the kiosk.

## Defensive practice

- **Never edit a committed template in-place** with real values. Copy to a `*.local.mobileconfig` first (or use `scripts/gen-profile.sh`).
- **Run `git diff --cached` before every commit** that touches `profiles/`, `.env*`, or `server/app/config.py`. If anything looks token-shaped, abort.
- **If you use a CI**, plug in a secret-scanning step (TruffleHog, GitGuardian's CLI, `git-secrets`).
- **Reviewers**: treat any high-entropy string in a diff as suspicious until proven otherwise.
