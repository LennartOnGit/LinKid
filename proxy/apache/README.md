# Apache reverse proxy (alternative to Caddy)

LinKid ships with Caddy as the default reverse proxy (see `server/Caddyfile`
and the `caddy` service in `server/docker-compose.yml`). If you already run
Apache on the deployment host — for instance, because it serves other vhosts —
use the templates in this directory instead.

## Files

| File | Purpose |
|---|---|
| `linkid.conf.example`     | HTTP vhost on `:80`. Serves Let's Encrypt `/.well-known/acme-challenge/` and 301-redirects everything else to HTTPS. |
| `linkid-ssl.conf.example` | HTTPS vhost on `:443`. Reverse-proxies to the FastAPI container on `127.0.0.1:8080`, including WebSocket upgrade for `/ws`. Optional source-IP allowlist. |

## Required Apache modules

```bash
sudo a2enmod ssl proxy proxy_http proxy_wstunnel rewrite headers
```

## Setup

1. **Disable the bundled Caddy service.** In `server/.env`, comment out
   `COMPOSE_PROFILES=caddy` (or set it to an empty value).

2. **Bind the app container to loopback** so Apache can reach it:
   ```bash
   cp server/docker-compose.override.yml.example server/docker-compose.override.yml
   ```
   The override adds `127.0.0.1:8080:8080` to the `app` service.

3. **Install the vhost templates** on the host:
   ```bash
   sudo cp proxy/apache/linkid.conf.example      /etc/apache2/sites-available/linkid.conf
   sudo cp proxy/apache/linkid-ssl.conf.example  /etc/apache2/sites-available/linkid-ssl.conf
   ```

4. **Fill in the placeholders** in both files:
   - `__PUBLIC_HOSTNAME__` → your hostname (e.g. `linkid.example.com`)
   - `__CERT_DIR__` → your Let's Encrypt cert directory (e.g. `/etc/letsencrypt/live/linkid.example.com`)
   - Optional: uncomment + adjust the `<Location "/"> Require ip ... </Location>` block in `linkid-ssl.conf` to restrict access by source IP.

5. **Enable the HTTP vhost first** so the ACME challenge can complete:
   ```bash
   sudo a2ensite linkid.conf
   sudo apache2ctl configtest && sudo systemctl reload apache2
   ```

6. **Obtain the TLS certificate** (the HTTP-01 challenge uses the webroot
   the vhost just exposed):
   ```bash
   sudo certbot certonly --webroot -w /var/www/letsencrypt -d linkid.example.com
   ```

7. **Enable the HTTPS vhost:**
   ```bash
   sudo a2ensite linkid-ssl.conf
   sudo apache2ctl configtest && sudo systemctl reload apache2
   ```

8. **Bring up the stack:**
   ```bash
   cd server && docker compose up -d --build
   ```

9. **Verify:**
   ```bash
   curl https://linkid.example.com/healthz
   ```

## Renewals

Certbot's system timer renews the cert automatically. Apache picks up the
renewed cert on its next graceful reload (Debian/Ubuntu certbot packages
ship a deploy hook for this; verify with `systemctl list-timers certbot`).
