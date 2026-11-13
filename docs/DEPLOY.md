# Deployment

Every remote deployment needs:

- a public **https** URL (`SHOPEE_MCP_PUBLIC_URL` / `--public-url`), without a path, for example `https://mcp.example.com`;
- persistent storage for `/data` (auth database, shops file, shop credential files);
- an operator passphrase (12+ characters) for `/admin/shops` and OAuth consent;
- Shopee partner credentials in the environment if you want to add shops from the browser.

Run **one instance** per data directory. Admin sessions and pending shop authorizations are kept in memory; credential refreshes are coordinated with file locks on the shared disk.

## Container layout

The image (`Dockerfile`) installs the package, creates an unprivileged user `app` (uid 10001) and uses `docker/entrypoint.sh`:

1. Started as root, it creates `/data`, gives it to `app` with mode `0700` and re-executes itself as `app` (volumes are often mounted root-owned). Started with `--user 10001`, it skips this step; `/data` must then already be writable by that user.
2. Creates `/data/shops` (`0700`) and an empty `/data/shops.json` (`0600`) if missing.
3. Sets the operator passphrase from `SHOPEE_MCP_ADMIN_PASSPHRASE` if none is stored yet. To replace a stored passphrase, set `SHOPEE_MCP_ADMIN_PASSPHRASE_RESET=true` for one boot.
4. Runs `shopee-mcp-http serve --host 0.0.0.0 --port $PORT ...`. The public URL falls back to a platform-provided URL (`RENDER_EXTERNAL_URL` or `https://$RAILWAY_PUBLIC_DOMAIN`) when `SHOPEE_MCP_PUBLIC_URL` is empty.

| Variable | Required | Purpose |
| --- | --- | --- |
| `SHOPEE_MCP_PUBLIC_URL` | yes (or platform fallback) | Public https base URL |
| `SHOPEE_MCP_ADMIN_PASSPHRASE` | recommended | Operator passphrase, applied on first boot |
| `SHOPEE_MCP_ADMIN_PASSPHRASE_RESET` | no | `true` replaces the stored passphrase |
| `SHOPEE_PARTNER_ID`, `SHOPEE_PARTNER_KEY` | for onboarding | Live partner app |
| `SHOPEE_SANDBOX_PARTNER_ID`, `SHOPEE_SANDBOX_PARTNER_KEY` | no | Sandbox partner app (defaults to the live pair) |
| `SHOPEE_MCP_CLIENT_IP_HEADER`, `SHOPEE_MCP_TRUSTED_PROXIES` | no | Per-client throttling behind a known proxy, see [SECURITY.md](SECURITY.md#client-ip-and-throttling) |
| `PORT` | no | Listen port inside the container (default 8080) |
| `SHOPEE_MCP_DATA_DIR` | no | Data directory (default `/data`) |
| `SHOPEE_MCP_LOG_LEVEL` | no | `debug`, `info`, `warning`, `error` |

The container's health check calls `GET /healthz`.

## Hosted container platforms

Any platform that runs the Dockerfile and mounts a **persistent volume at `/data`** works. Set the variables above and expose `PORT`. Platforms whose free tier has no persistent disk (the filesystem is wiped on restart or sleep) are not supported: shop tokens, OAuth clients and sessions would be lost. A database storage backend for such platforms may be added later.

## Docker

```bash
git clone https://github.com/OWNER/shopee-seller-mcp && cd shopee-seller-mcp
docker build -t shopee-seller-mcp .
cp .env.example .env    # edit values; never commit .env
docker run -d --name shopee-mcp --restart unless-stopped \
  -p 127.0.0.1:8080:8080 -v shopee-mcp-data:/data --env-file .env shopee-seller-mcp
docker exec -it shopee-mcp shopee-mcp-http token create --auth-file /data/auth.db --label laptop
```

Terminate TLS in front of the container (nginx, Caddy, Traefik or a managed load balancer) for the public URL. Binding the published port to `127.0.0.1` keeps plain HTTP off the network.

## VPS with systemd and nginx

Install as a dedicated user, with state in an owner-only directory:

```bash
sudo useradd --system --home /var/lib/shopee-mcp --create-home --shell /usr/sbin/nologin shopee-mcp
sudo -u shopee-mcp python3.12 -m venv /var/lib/shopee-mcp/venv
sudo -u shopee-mcp /var/lib/shopee-mcp/venv/bin/pip install /path/to/shopee-seller-mcp
sudo -u shopee-mcp install -d -m 700 /var/lib/shopee-mcp/data /var/lib/shopee-mcp/data/shops
sudo -u shopee-mcp sh -c 'umask 077; [ -e /var/lib/shopee-mcp/data/shops.json ] || echo "{\"shops\": {}}" > /var/lib/shopee-mcp/data/shops.json'
sudo -u shopee-mcp /var/lib/shopee-mcp/venv/bin/shopee-mcp-http admin set-passphrase --auth-file /var/lib/shopee-mcp/data/auth.db
```

`/etc/systemd/system/shopee-mcp.service`:

```ini
[Unit]
Description=Shopee seller MCP (remote HTTP)
After=network-online.target
Wants=network-online.target

[Service]
User=shopee-mcp
Group=shopee-mcp
UMask=0077
# SHOPEE_PARTNER_ID=... and SHOPEE_PARTNER_KEY=... (root-owned, mode 0600)
EnvironmentFile=/etc/shopee-mcp/partner.env
ExecStart=/var/lib/shopee-mcp/venv/bin/shopee-mcp-http serve \
  --shops-file /var/lib/shopee-mcp/data/shops.json \
  --auth-file /var/lib/shopee-mcp/data/auth.db \
  --data-dir /var/lib/shopee-mcp/data \
  --public-url https://mcp.example.com \
  --port 8091 --client-ip-header X-Real-IP
Restart=on-failure
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=/var/lib/shopee-mcp

[Install]
WantedBy=multi-user.target
```

The server listens on `127.0.0.1:8091` (the default `--host`). nginx terminates TLS:

```nginx
# http {} context, only if Cloudflare proxies the site: restore the real client
# address from CF-Connecting-IP, trusting it ONLY from Cloudflare's published ranges.
# One line per range from https://www.cloudflare.com/ips/ (placeholder below).
set_real_ip_from 203.0.113.0/24;
real_ip_header CF-Connecting-IP;
real_ip_recursive off;

server {
    listen 443 ssl;
    server_name mcp.example.com;
    # ssl_certificate ...; ssl_certificate_key ...;  (Cloudflare origin certificate or Let's Encrypt)

    location / {
        proxy_pass http://127.0.0.1:8091;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_read_timeout 120s;   # get_ads_summary stops itself after about 80 s
        proxy_buffering off;
        access_log off;            # or a log format without $request_uri / $args
    }
    location = /callback {
        proxy_pass http://127.0.0.1:8091;
        proxy_set_header X-Real-IP $remote_addr;
        access_log off;            # the query string carries the Shopee authorization code
    }
    location ^~ /invite/ {
        proxy_pass http://127.0.0.1:8091;
        proxy_set_header X-Real-IP $remote_addr;
        access_log off;            # the path carries the invite token
    }
}
```

- With Cloudflare in front, use **Full (strict)** TLS with a Cloudflare origin certificate, and restrict the origin firewall to Cloudflare's ranges.
- Without Cloudflare, drop the `set_real_ip_from` and `real_ip_header` lines.
- Never derive the throttle key from `X-Forwarded-For` set by untrusted hops; nginx's `$remote_addr` (after `real_ip`) is what the server receives in `X-Real-IP`.

## Local stdio

For a single machine, the stdio server needs no network exposure:

```bash
pip install .
shopee-mcp --shops-file /secure/shops.json --check   # validate offline
```

Client config (Claude Desktop, Cursor and others):

```json
{"mcpServers": {"shopee": {"command": "shopee-mcp", "args": ["--shops-file", "/secure/shops.json"]}}}
```

The legacy single-shop mode (`shopee-mcp --env-file /secure/store-a.env`) remains available; it is the only mode where write tools can be enabled, with an explicit `--allow-write` allowlist.

## Shops file and CLI authorization

The shops file maps aliases to owner-only credential files:

```json
{"shops": {"store-a": "/secure/shops/store-a.env", "store-b": "/secure/shops/store-b.env"}}
```

The shops file and every env file must be regular files owned by the server user with mode `0600`, not symlinks, in directories that other users cannot write. Paths must be absolute and normalized. Duplicate paths or two aliases for the same shop are rejected. `/admin/shops` edits this file atomically and only deletes env files that it created in `<data-dir>/shops/`.

To authorize a shop from a terminal instead of the browser:

```bash
shopee-auth --env-file /secure/shops/store-a.env init-production --partner-id 123456 \
  --redirect-url https://mcp.example.com/callback          # prompts for the partner key
shopee-auth --env-file /secure/shops/store-a.env authorization-url
# open the URL, approve, then paste the full callback URL:
shopee-auth --env-file /secure/shops/store-a.env exchange-code --callback-url-stdin
```

Add the alias to the shops file and restart `serve` (or use `/admin/shops`, which reloads automatically). `/callback` shows a static page for this flow and does not process the code.

### Main account authorization

A seller's *main account* can authorize several shops in one approval. Shopee then redirects with `code` and `main_account_id` (no `shop_id`), and `token/get` with `main_account_id` returns `shop_id_list` plus one access/refresh token pair that is identical for every shop in that authorization. Shopee refreshes tokens per `shop_id`, so the server immediately calls `access_token/get` once for each selected shop, one shop at a time, and stores the resulting independent token pair in that shop's own env file. Later refreshes of one shop never touch another shop's file. A shop whose first refresh fails is skipped and reported, and the other shops are still added.

- Browser: start *Add shop* as usual. After the main-account approval, `/admin/shops` shows a picker (shop ID, name when available, alias). Nothing is written until you submit it. The picker is bound to your admin session, works once and expires after 15 minutes.
- Terminal: after `authorization-url`, paste the callback into

  ```bash
  shopee-auth --env-file /secure/partner.env exchange-main-account --callback-url-stdin \
    --output-dir /secure/shops
  ```

  This writes `shop-<shop_id>.env` for each authorized shop and prints the shop IDs (never tokens). Add the aliases you want to the shops file.

Merchant-only authorizations (`merchant_id_list` without shops) are not supported.

### Invite links

Use an invite when the person who can approve access (a main account or shop account holder) is not the operator. In `/admin/shops` > *Invite links*, choose the environment (live by default), the lifetime (`1h`, `24h`, `72h` or `7d`) and an optional label, then send the URL that is shown once.

- The invitee opens `/invite/<token>`, clicks *Continue to Shopee*, signs in (main account via *Switch to Sub Account*, or a shop account) and approves. Each click creates a fresh, signed Shopee link, so the 5-minute signature limit does not matter.
- The approval must be completed in the same browser within 15 minutes. Shops are added with automatic aliases (shop-name slug, else `shop-<shop_id>`); already connected shops are skipped. Rename aliases afterwards in the shop list.
- The invite becomes used once at least one shop is saved. If every shop fails, the link stays usable until it expires. Active links can be revoked; at most 20 can be active.
- Invites are stored in `<data-dir>/invites.json` (`0600`) as SHA-256 hashes plus label, environment and timestamps, so they survive restarts.

### Dashboard API (optional)

A small server-to-server JSON API lets your own operator dashboard list shops and create or revoke invite links, so the passphrase-protected admin page is not needed for day-to-day onboarding. It is off unless a token is configured.

| Variable | Purpose |
| --- | --- |
| `SHOPEE_MCP_DASHBOARD_TOKEN` | Bearer token for `/api/dashboard/*` (32-512 printable ASCII characters, no spaces). Generate one with `openssl rand -hex 32`. |
| `SHOPEE_MCP_DASHBOARD_TOKEN_FILE` | Alternative: path to a file that holds the token (set only one of the two). |
| `SHOPEE_MCP_DASHBOARD_URL` | Optional https page invitees are sent back to, e.g. `https://dashboard.example.com/settings/shopee`. |

Put them in the same root-owned `0600` environment file as the partner credentials. Call the API only from your dashboard's backend; never expose the token to a browser.

| Request | Response |
| --- | --- |
| `GET /api/dashboard/shops` | `{"shops": [{alias, env, shop_id, shop_name, status, auth_expires_at, refresh_expires_at, source}], "invites": [{id, label, env, status, created_at, expires_at, aliases}], "environments": ["live", "sandbox"]}` |
| `POST /api/dashboard/invites` with `{"label"?, "ttl"?: "1h"\|"24h"\|"3d"\|"7d", "env"?: "live"\|"sandbox", "return_to_dashboard"?: bool}` | `201 {id, url, expires_at, env, label}`; `url` is the invite link (shown once) |
| `DELETE /api/dashboard/invites/<id>` | `{"ok": true}` or `404` |
| `GET /api/dashboard/orders-daily?from=YYYY-MM-DD&to=YYYY-MM-DD` | `{"rows": [{shop_id, shop_name, date, channel, orders_created, gmv_created, orders_paid, gmv_paid, orders_cancelled, gmv_cancelled, orders_completed, gmv_completed, items_sold}]}`; one row per shop per day that has orders, `channel` is always `""` |
| `GET /api/dashboard/returns-daily?from=&to=` | `{"rows": [{shop_id, shop_name, date, returns, refund_amount}]}` |
| `GET /api/dashboard/reasons?from=&to=` | `{"rows": [{shop_id, shop_name, kind: "cancel"\|"return", reason, count}]}`; totals of the range |
| `GET /api/dashboard/sku-sales?from=&to=` | `{"rows": [{shop_id, shop_name, sku, product, qty, gmv, returned}]}`; totals of the range per seller SKU |
| `GET /api/dashboard/products?shop_id=<id>` | `{"rows": [{item_id, model_id, sku, name, variant, price, stock, status}], "synced_at"}`; one row per variant of one live shop |
| `GET /api/dashboard/sync-status` | `{"shops": [{shop_id, shop_name, synced_at, error, oldest_date}]}`; one row per live shop |

- Header `Authorization: Bearer <token>`. MCP OAuth and static tokens are not accepted here. Missing or wrong token: `401 {"error": "unauthorized"}`; repeated failures are throttled (`429`). Without a configured token every route answers `404`.
- `env` defaults to `live` when live partner credentials are configured; `ttl` defaults to `24h`. Validation errors return `400 {"error": "..."}`. Times are Unix epoch seconds.
- With `return_to_dashboard: true` (requires `SHOPEE_MCP_DASHBOARD_URL`), the invitee's final page shows a *Back to dashboard* link to `<SHOPEE_MCP_DASHBOARD_URL>?shopee=connected&added=<n>&failed=<m>`, or `?shopee=failed` when nothing could be connected. Use it when the person approving is at your dashboard; leave it off for invites sent to outside sellers.
- Example: `curl -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{"label":"store-a owner","return_to_dashboard":true}' https://mcp.example.com/api/dashboard/invites`
- The six reports are answered from the store file (`--store-file`) that `shopee-mcp-http sync` fills, see [Store sync](#store-sync-for-the-dashboard-reports); no report calls Shopee. Without `--store-file` they answer `503`. Only connected live shops are reported; sandbox shops are left out. `from` and `to` are inclusive days in WIB (UTC+7).
- `date` is the day the order or return request was created. `orders_created` counts every order, `orders_paid` the paid ones (including those cancelled later, and cash-on-delivery orders once confirmed), `orders_cancelled` and `orders_completed` the orders in that status now. `gmv` is price after seller discount times quantity, in whole rupiah; Shopee does not break a bundle-deal discount down per item, so those lines are not exact. `sku` is the variant SKU, or the parent SKU when the variant has none; `qty` and `gmv` cover paid orders, `returned` the units in return requests created in the range. Return requests the buyer cancelled are not counted anywhere.
- `sync-status`: `synced_at` is the end of the last run that finished without error (`null` before the first), `error` the error of the last run (`null` when it succeeded), `oldest_date` the earliest order day held.

### Store sync (for the dashboard reports)

`shopee-mcp-http sync --shops-file ... --store-file ...` copies orders, returns and listings of every live shop into one SQLite file and exits. Run it every 15 minutes; the server (`serve --store-file` with the same path) only reads the file.

- First run per shop: the last 90 days of orders and returns by creation time, in 15-day windows. The position is saved after every window, so a run that stops half-way continues there. Later runs fetch what changed since the last run (`update_time`, with a ten-minute overlap), which also brings in late status changes. Listings are replaced as a whole at most every six hours.
- A shop that fails keeps its error in `sync-status` and the run goes on with the next shop; the command then exits with status 1.
- It is safe next to the running server: both processes read the shop credential file for every call and refresh tokens under the same file lock, so only one of them refreshes and the other picks up the new token.
- Shopee has no bulk order export: 1,000 orders cost about 30 requests (10 list pages and 20 detail batches), made in sequence. A first run for a shop with 1,000 orders a day is about 2,700 requests.
- The file must be owner-only (`0600`; created that way) and holds no credentials or buyer data: order numbers, days, statuses, amounts, SKUs and product names. Budget roughly 40 MB per shop for 90 days at 1,000 orders a day; nothing is deleted, so it keeps growing by about 0.4 MB per 1,000 orders.

systemd units are in [`deploy/`](../deploy): `shopee-mcp-sync.service` (oneshot, so two runs never overlap) and `shopee-mcp-sync.timer`. Adjust the paths to your installation, then:

```bash
sudo -u shopee-mcp install -d -m 700 /var/lib/shopee-mcp/store
sudo cp deploy/shopee-mcp-sync.service deploy/shopee-mcp-sync.timer /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now shopee-mcp-sync.timer
```

In a container the server already uses `/data/store.db`; run the sync from the host's scheduler as the server user: `docker exec --user app shopee-mcp shopee-mcp-http sync --shops-file /data/shops.json --store-file /data/store.db`.

## Operator commands

```bash
shopee-mcp-http admin set-passphrase --auth-file /data/auth.db [--if-unset]
shopee-mcp-http token create --auth-file /data/auth.db --label laptop   # printed once
shopee-mcp-http token list   --auth-file /data/auth.db
shopee-mcp-http token revoke --auth-file /data/auth.db <id>
shopee-mcp-http oauth list   --auth-file /data/auth.db
shopee-mcp-http oauth revoke --auth-file /data/auth.db <client_id>
```

In a container, prefix with `docker exec -it shopee-mcp` (or use the platform shell). Run them as the server user so file ownership stays correct; the container entrypoint already does this for the server itself.

## Endpoints

| Path | Purpose |
| --- | --- |
| `POST /mcp` | MCP Streamable HTTP (stateless JSON; `GET` returns 405) |
| `GET /.well-known/oauth-protected-resource[/mcp]` | RFC 9728 resource metadata |
| `GET /.well-known/oauth-authorization-server` | RFC 8414 metadata |
| `POST /register` | RFC 7591 dynamic registration (public clients, global rate cap) |
| `GET/POST /authorize` | Consent page; PKCE S256 required |
| `POST /token` | `authorization_code` and `refresh_token` grants |
| `POST /revoke` | RFC 7009 revocation |
| `GET/POST /admin/shops` | Operator shop onboarding (passphrase, CSRF, throttling) |
| `GET/POST /invite/<token>` | Invite landing page for a remote seller (throttled; single use) |
| `GET /callback` | Completes an invite or "Add shop" flow; otherwise a static page for the CLI flow |
| `GET /api/dashboard/shops`, `POST /api/dashboard/invites`, `DELETE /api/dashboard/invites/<id>`, `GET /api/dashboard/orders-daily`, `/returns-daily`, `/reasons`, `/sku-sales`, `/products`, `/sync-status` | Optional dashboard API (own bearer token; see [Dashboard API](#dashboard-api-optional)) |
| `GET /healthz` | Liveness check |
