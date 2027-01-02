# Deployment and Operations

## Requirements

| | Minimum | Recommended |
| --- | --- | --- |
| vCPU | 2 | 4 |
| RAM | 2 GB | 4 GB |
| Disk | 10 GB free | 20 GB+ |
| OS | Linux with Docker Engine 24+ | same |
| Architecture | amd64 or arm64 | same |
| Network | Outbound HTTPS to Keystone/Cinder; inbound port `8080` or TLS proxy | Restrict inbound CIDRs and use HTTPS |

OpenStack clusters must be reachable and have Cinder Backup enabled. For
cross-cluster restore, both clusters must access compatible backup storage.
The configured OpenStack user or Application Credential needs volume and
backup permissions.

## Run with Docker Compose

ops-dras ships two Compose files:

- `docker-compose.quickstart.yml` runs the published GHCR image
  (`ghcr.io/sulaimantok/ops-dras`) on `127.0.0.1` with named Docker volumes.
- `docker-compose.yml` builds from the local checkout for development and
  source-based deployments.

### Quick start with GHCR

To run without cloning the repository, download the two files from the
[README quick start](../README.md#quick-start) and use `sh init_env.sh` in place
of `sh scripts/init_env.sh` below.

Generate `.env` without requiring Python on the host:

```bash
sh scripts/init_env.sh
```

`scripts/init_env.sh` uses `openssl` (or falls back to `/dev/urandom`), writes
`.env` with mode `0600`, refuses to overwrite an existing `.env` or symlink, and
prints no secret values. It populates `SECRET_KEY`, `POSTGRES_PASSWORD`,
`CLUSTER_CREDENTIALS_KEY`, `DEFAULT_ADMIN_PASSWORD`, and
`OPS_DRAS_IMAGE_TAG=0.5.1`.

Start the stack:

```bash
docker compose -f docker-compose.quickstart.yml up -d
```

The default image tag is pinned to `0.5.1` (a verified published tag on GHCR,
not `latest`). Override the tag via `OPS_DRAS_IMAGE_TAG` in `.env` and
optionally override the host port via `OPS_DRAS_PORT`. The published port binds
to `127.0.0.1` only, and PostgreSQL exposes no host port.

Sign in at `http://localhost:8080` using `DEFAULT_ADMIN_USERNAME` (`admin`) and
`DEFAULT_ADMIN_PASSWORD` from `.env`:

- Add OpenStack clusters from **Clusters**.
- Use **Protection** to create backups or restore recovery points.
- Use **Volumes** (or the React/TypeScript view at `/app/volumes`) for
  all-cluster inventory and native quick actions.
- Use **Tasks** to monitor operations.
- Inspect the REST API contract at `/api/v1/openapi.json`.

Check readiness and stop the stack:

```bash
curl -fsS http://127.0.0.1:8080/readyz
docker compose -f docker-compose.quickstart.yml down
```

Readiness returns HTTP 200 with `"status":"ready"` and `"database":"ok"`. Add
`-v` to `down` only if you also want to delete the local PostgreSQL and app data
volumes.

To upgrade to a newer published version, confirm the tag exists on GHCR and
[prepare the stack for upgrade](#prepare-for-upgrade). Once the old web and
workers have stopped, set `OPS_DRAS_IMAGE_TAG=<new-version>` in `.env` and run:

```bash
docker compose -f docker-compose.quickstart.yml pull
docker compose -f docker-compose.quickstart.yml up -d
```

If you use backup policies, add `--profile backup-policies` to both commands.

If you use a private CA bundle, include `-f docker-compose.ca.yml` on every
Compose command that recreates containers (otherwise `ops-dras`, `worker`, and
`policy-worker` lose the CA mount and `REQUESTS_CA_BUNDLE`):

```bash
docker compose -f docker-compose.quickstart.yml -f docker-compose.ca.yml pull
docker compose -f docker-compose.quickstart.yml -f docker-compose.ca.yml up -d
```

### Prepare for upgrade

1. Block operator and API access that could submit new tasks. Keep access to the
   Tasks page for the operator monitoring the upgrade.
2. Leave the old workers running until the Tasks page shows no queued or
   running tasks.
3. When upgrading from `v0.3.0` to `v0.4.0` or later, first wait for pending deletion markers to clear (see the
   `v0.4.0` upgrade notes below). Stop all old web and worker instances, including any
   replicas started outside Compose. For quick-start, run
   `docker compose -f docker-compose.quickstart.yml stop ops-dras worker` (add
   `--profile backup-policies` and `policy-worker` if that profile is enabled).
   For a source deployment, run
   `docker compose stop ops-dras worker policy-worker`.

Before upgrading across revision `20270101_06`, this order protects the queue
while the database migrates. Old web instances can release an unverified
restore's duplicate-protection key, and old workers can requeue every running
task when they start. Restore operator access after the upgraded web and
workers are healthy.

Starting in `v0.3.0`, `ops-dras`, `worker`, and `policy-worker` refuse to start
when `SECRET_KEY` is blank, shorter than 32 characters, or set to
`change-me-in-production` or `please-change-this-to-a-random-value`. On an
existing installation, replace only `SECRET_KEY` in `.env` with output from
`openssl rand -hex 32`, and keep `CLUSTER_CREDENTIALS_KEY`, `POSTGRES_PASSWORD`,
and all other values intact. Do not delete `.env` or rerun `scripts/init_env.sh`
on an existing installation: `scripts/init_env.sh` refuses to overwrite an
existing `.env`, and regenerating `.env` would overwrite
`CLUSTER_CREDENTIALS_KEY` and `POSTGRES_PASSWORD`, breaking decryption of stored
cluster credentials and database authentication. Reserve `scripts/init_env.sh`
for fresh installations without `.env`. Rotating `SECRET_KEY` signs out active
browser sessions.

On a fresh database with no admin account, startup also rejects
`DEFAULT_ADMIN_PASSWORD` when it is blank, shorter than 12 characters, `admin`,
or `change-me`. Existing deployments that already have an admin account in the
database keep starting even if `DEFAULT_ADMIN_PASSWORD` is empty or removed after
initial bootstrap.

#### v0.5.0 and v0.5.1 upgrade notes

- **No database migrations:** `v0.5.0` and `v0.5.1` introduce no new Alembic
  revisions beyond `20270102_5b_delete_intent`.
- **Static React UI and REST `/api/v1`:** compiled frontend assets are served
  from `/app/app/static/dist` inside the existing image. No Node.js runtime
  container or new Compose service is added. `v0.5.1` runs the Docker
  `frontend-builder` stage on `$BUILDPLATFORM` for multi-arch image builds.
- **Rolling back from `v0.5.x` to `v0.4.0`:** stop writers, set
  `OPS_DRAS_IMAGE_TAG=0.4.0` (or check out `v0.4.0` and rebuild), and run
  `up -d` with your normal `-f` and `--profile` options. No Alembic downgrade
  is needed between `v0.4.0` and `v0.5.1`.

#### v0.4.0 upgrade notes (mandatory when upgrading from v0.3.0)

- **Keystone and Cinder final URLs (no HTTP `3xx` redirects):** `v0.4.0`
  enforces `allow_redirects=False` on Keystone authentication and all Cinder
  requests so credentials and tokens are never forwarded to redirect targets.
  Verify that every **Keystone Auth URL** (in **Clusters**) and every **Cinder
  block storage endpoint** in the OpenStack service catalog uses its final URL
  (scheme, hostname, port, and path) without HTTP-to-HTTPS or trailing-slash
  redirects before upgrading.
- **Reverse-proxy `TRUSTED_PROXIES`:** deployments behind Nginx, Caddy, or
  another reverse proxy **must** set `TRUSTED_PROXIES` in `.env` before
  recreating the web container (`docker compose up -d`). Because
  `TRUSTED_PROXIES` defaults to empty (fail-closed), leaving it unset behind a
  proxy causes ops-dras to ignore `X-Forwarded-For` and bucket every user under
  the proxy peer IP, so 5 failed logins (`LOGIN_RATE_LIMIT_ATTEMPTS`) lock out
  all users for `LOGIN_RATE_LIMIT_WINDOW` seconds. See
  [HTTPS reverse proxy templates](#https-reverse-proxy-templates) for how to
  identify the exact proxy peer IP(s).
- **Alembic migrations and pending deletions:** upgrading from `v0.3.0`
  (`20270101_08`) applies `20270102_4b_user_account_center` followed by
  `20270102_5b_delete_intent`. While still on `v0.3.0`, set
  `RETENTION_DELETE_ENABLED=0` and recreate `policy-worker` with `up -d`. Keep
  it running until
  `SELECT COUNT(*) FROM retention_deletions WHERE deleted_at IS NULL;` returns
  `0`. Then stop all writers, back up the database, and upgrade. After the
  upgrade is healthy, restore your previous `RETENTION_DELETE_ENABLED` value
  and run `up -d` again. See
  [Upgrade and recovery for legacy `NULL`-scope retention markers](operations.md#upgrade-and-recovery-for-legacy-null-scope-retention-markers).

**Back up the database first.** After stopping the writers and before pulling
or building the new version, run the command below, confirm the file is not
empty and that `tail backups/ops-dras-before-v0.4.0.sql` shows
`PostgreSQL database dump complete`, and keep it together with a copy of `.env`.
Run only the command for your deployment.

```bash
mkdir -p backups && chmod 700 backups
# Quick start
docker compose -f docker-compose.quickstart.yml exec -T postgres pg_dump -U ops_dras ops_dras > backups/ops-dras-before-v0.4.0.sql
# Source
docker compose exec -T postgres pg_dump -U ops_dras ops_dras > backups/ops-dras-before-v0.4.0.sql
```

Do not gzip this file inside `backups/`. Older copies of
`scripts/backup_postgres.sh` (before `v0.4.0`) prune `ops-dras-*.sql.gz` after
14 days; the `v0.4.0` script prunes only timestamped
`ops-dras-YYYYMMDD-HHMMSS.sql.gz` archives.

To restore the dump, stop the writers and keep `postgres` running. Load the dump
into a new, empty database, never over an existing one. For quick-start, add
`-f docker-compose.quickstart.yml` after `docker compose`:

```bash
docker compose exec -T postgres createdb -U ops_dras ops_dras_restore
docker compose exec -T postgres psql -v ON_ERROR_STOP=1 --single-transaction -U ops_dras -d ops_dras_restore < backups/ops-dras-before-v0.4.0.sql
```

Then set
`DATABASE_URL=postgresql+psycopg://ops_dras:<POSTGRES_PASSWORD>@postgres:5432/ops_dras_restore`
in `.env` (percent-encode reserved characters in a custom password). For
quick-start, also set `OPS_DRAS_IMAGE_TAG=0.3.0` and run `up -d`. For source,
check out `v0.3.0` and run `up -d --build`. Use your normal `-f` and `--profile`
options. Do not start `v0.4.0` on the restored database, because it migrates the
schema on startup. Keep the old database until the restored one is verified.

`scripts/backup_postgres.sh` and the `pg_dump` commands above still target
`ops_dras`. While the app uses `ops_dras_restore`, run the script with
`POSTGRES_DB=ops_dras_restore` in its environment and use that name in the
`pg_dump` commands.

**Roll back to v0.3.0.** Changing the image tag alone is not enough: `v0.3.0`
cannot start on a `v0.4.0` database. Stop the writers, then run the downgrade
while still on `v0.4.0` (use the same `-f` and `--profile` options as your
normal deployment):

```bash
# Quick start
docker compose -f docker-compose.quickstart.yml run --rm --entrypoint alembic ops-dras downgrade 20270101_08
# Source
docker compose run --rm --entrypoint alembic ops-dras downgrade 20270101_08
```

Then set `OPS_DRAS_IMAGE_TAG=0.3.0` (or check out `v0.3.0` and rebuild) and run
`up -d` with the same `-f` and `--profile` options. The downgrade is refused
while a manual deletion is pending. It removes Account Center profiles, avatars,
preferences, and deletion attribution.

#### Replace a legacy admin password

On every startup, ops-dras checks all accounts with `role = 'admin'` against
documented example passwords (`admin`, `change-me`) and logs a `WARNING` naming
any affected username. Startup continues so existing deployments are not locked
out.

Changing `DEFAULT_ADMIN_PASSWORD` in `.env` does not update password hashes
already stored in the database. Demoting the old account is not enough either,
because the example password would still let someone sign in as a viewer. To
replace a legacy admin account:

1. Open `/admin` and create a new user with the `admin` role and a strong
   password (at least 12 characters).
2. Sign out, sign in with the new admin account, and confirm `/admin` works.
3. Delete the old admin row via SQL (replace `'admin'` with the username shown
   in the startup warning if different):

   ```sql
   DELETE FROM users WHERE username = 'admin';
   ```

4. Confirm login with the old credentials is rejected, then restart the stack
   and verify the warning log no longer appears.

### Cookies, localhost, and HTTPS

`SESSION_COOKIE_SECURE` defaults to `1`. Current browsers accept this cookie
over HTTP on `localhost`. If login returns `400 "Invalid or missing CSRF token"`
(for example, in older Safari versions), the browser did not send the session
cookie carrying the CSRF token.

- The quick-start Compose file binds to `127.0.0.1` for trying ops-dras on
  `localhost` only.
- `SESSION_COOKIE_SECURE=0` in `.env` (followed by recreating the stack) is
  only for local HTTP testing on `localhost`.
- For network or remote access, terminate TLS at an HTTPS reverse proxy and
  keep `SESSION_COOKIE_SECURE=1`.

### HTTPS reverse proxy templates

Reference templates are provided under `docs/templates/`:

- `docs/templates/Caddyfile.example` for Caddy v2 (automatic ACME or internal/custom TLS).
- `docs/templates/nginx.conf.example` for Nginx (TLS 1.2/1.3, modern headers, HTTP-to-HTTPS redirect).

To deploy behind either template:

1. Keep `ops-dras` bound to `127.0.0.1:8080` (the default in
   `docker-compose.quickstart.yml`). For `docker-compose.yml`, restrict port
   `8080` to localhost or your proxy host instead of exposing it publicly.
2. Keep `SESSION_COOKIE_SECURE=1` in `.env` (the default). Flask emits the
   `Secure` attribute on session cookies alongside `HttpOnly` and `SameSite=Lax`.
3. Copy the template to your proxy configuration, replace
   `ops-dras.example.internal` and certificate paths with your own, and enable
   the commented `Strict-Transport-Security` header only after HTTPS works
   end-to-end.
4. Set `TRUSTED_PROXIES` in `.env` to the exact comma-separated peer IP(s) seen
   by `ops-dras` (apply `.env` changes by recreating containers with
   `docker compose up -d`, not `docker compose restart`):
   - **Proxy on the host, `ops-dras` in Compose:** use the Compose network
     gateway IP from `docker network inspect <network>`
     (`ops-dras-quickstart_default` for quick-start, `<project>_default` for a
     source deployment).
   - **Proxy in a container:** use the proxy container's IP on the shared Docker
     network with `ops-dras`.
   - **`127.0.0.1`:** use **only** when `ops-dras` itself runs directly on the
     host without a container.
   - **Re-check after network recreation:** the gateway or container IP can
     change when the Docker network is recreated (for example, after
     `docker compose down`), so re-check it after recreating the network.
   - **Verify:** log in through the proxy and inspect `login.succeeded` audit
     rows and **Source IP** in `/admin`. With `TRUSTED_PROXIES` empty it shows
     the exact peer IP to list; once set correctly it shows the real client IP.

   Keep published port `8080` bound to `"127.0.0.1:8080:8080"` (or firewalled)
   when using a reverse proxy so direct callers cannot bypass the proxy and
   forge `X-Forwarded-For` through the gateway. Docker published ports bypass
   `ufw` by default unless bound to loopback (`127.0.0.1`). Docker Compose bridge subnets vary by
   host (including `192.168.0.0/16` pools), so **never** include broad RFC 1918,
   client, LAN, or VPN address ranges (and never `0.0.0.0/0` or `::/0`) in
   `TRUSTED_PROXIES`. By default `TRUSTED_PROXIES` is empty, so ops-dras ignores
   `X-Forwarded-For` and rate-limits on the direct peer address only (behind a
   proxy, all logins share one bucket and lock out everyone after 5 failures).
   When `TRUSTED_PROXIES` matches the peer address, ops-dras peels trusted hops
   from `X-Forwarded-For` right-to-left and uses the first untrusted valid IP
   (ignoring spoofed leftmost values). Hops formatted with ports, brackets, or
   quotes (for example `203.0.113.10:443`, `[2001:db8::1]`, or `"203.0.113.10"`)
   are rejected and fall back safely to the proxy peer address; the shipped
   Nginx and Caddy templates emit bare IP literals. For a single-hop proxy,
   overwrite `X-Forwarded-For` with the peer address (as shown in the
   templates); behind multiple trusted proxies, append `X-Forwarded-For` and
   list every proxy hop in `TRUSTED_PROXIES`.

Note: `app/__init__.py` does not currently wrap the WSGI app in Werkzeug
`ProxyFix`, so `request.scheme` inside Flask reflects `http` behind a plain
HTTP upstream unless Gunicorn's `--forwarded-allow-ips` matches the proxy.
`SESSION_COOKIE_SECURE=1` still emits `Secure` cookies and app redirects use
relative paths.

### Build from source

```bash
sh scripts/init_env.sh
# Or copy .env.example to .env and replace all placeholder secrets manually.
docker compose up --build
```

For private CA deployments, always include the override file:

```bash
docker compose -f docker-compose.yml -f docker-compose.ca.yml up --build
```

The application runs Alembic migrations before Gunicorn starts. Both Compose
stacks contain PostgreSQL, the web service, and a persistent queue worker; the
source stack also starts `policy-worker` by default, while quick-start enables
`policy-worker` under the `backup-policies` profile.

For an existing source deployment, [prepare the stack for upgrade](#prepare-for-upgrade)
before running `docker compose up -d --build` (or
`docker compose -f docker-compose.yml -f docker-compose.ca.yml up -d --build`
when private CA is enabled). Use the same preparation before downgrading below
`20270101_06`.

Each worker can process a backup and a restore concurrently. With PostgreSQL,
additional workers can share the queue. For example, on the source Compose
stack run `docker compose up -d --scale worker=2` (or
`docker compose -f docker-compose.yml -f docker-compose.ca.yml up -d --scale worker=2`
with private CA; for quick-start, use
`-f docker-compose.quickstart.yml` plus `-f docker-compose.ca.yml` if enabled).
Use a direct PostgreSQL connection or a session pool so each running task can
hold its advisory lock. SQLite is intended for a single worker process.

### Container notices and OCI labels

Images built from `docker/Dockerfile` include `/app/LICENSE`, `/app/NOTICE`,
`/app/THIRD_PARTY_NOTICES` (covering Python runtime packages including
`psycopg`, `psycopg-binary`, and `certifi`, plus bundled native libraries), and
`/app/third_party_licenses/` (verbatim upstream copyright and permission texts
for bundled libraries), and set `org.opencontainers.image.source` and
`org.opencontainers.image.licenses` labels.

## Backup policy worker (v0.3.0)

The policy worker requires PostgreSQL and migration `20270101_08`. The source
Compose stack starts `policy-worker` alongside the ordinary queue worker once
the web service has migrated the database and reported healthy. For the
quick-start Compose file, choose a compatible image tag and enable the
`backup-policies` profile. All replicas must share the same configuration and
database. The private CA overlay mounts the configured PEM in both workers.

The policy worker checks cron and notifications every `POLICY_WORKER_INTERVAL`
seconds and retention every `RETENTION_WORKER_INTERVAL` seconds. Inventory
and status reads run outside the cluster admission lock. Before a destructive
request the worker rechecks the local snapshot and uses a bounded Cinder call.
`RETENTION_DELETE_ENABLED` defaults to `0`. Keep it disabled to preview
retention decisions in the worker logs.

Set exact, comma-separated destination hosts in `NOTIFICATION_WEBHOOK_HOSTS`
and `NOTIFICATION_SMTP_HOSTS`. Empty lists deny outbound notifications.
Treat the host lists and their DNS as deployment configuration. Restrict worker
egress to the approved endpoints. Outbound webhook and Slack requests disable
HTTPS redirects (`allow_redirects=False`) and ignore environment HTTP/HTTPS
proxy settings (`session.trust_env = False`). SMTP uses implicit TLS. Channel
secrets use the existing `CLUSTER_CREDENTIALS_KEY`.

> **Operational warning:** Do not change a cluster's `auth_url`, project
> (`project_id` or `project_name`), or `region` while any row in
> `retention_deletions` has `deleted_at IS NULL`, regardless of
> `RETENTION_DELETE_ENABLED`. See
> [Editing cluster endpoints during pending deletions](operations.md#editing-cluster-endpoints-during-pending-deletions)
> for the SQL check query and impact details.

## Health checks

- `GET /healthz` reports that the web process is alive.
- `GET /readyz` verifies database connectivity and returns HTTP 503 when the
  application is not ready.

## PostgreSQL backups

```bash
scripts/backup_postgres.sh $OPS_DRAS_DIR
```

The default destination is `$OPS_DRAS_DIR/backups` with 14-day retention.
Protect database dumps together with `.env`; both are required to decrypt
cluster credentials.

## Private OpenStack CA (permanent mount)

Installing an internal CA on the Docker host does not automatically update the
Python `certifi` bundle inside existing containers. Use the optional
`docker-compose.ca.yml` override to mount a PEM CA bundle read-only into
`ops-dras`, `worker`, and `policy-worker` with `REQUESTS_CA_BUNDLE` set. The
mount survives image rebuilds, container recreates, and upgrades without
disabling TLS verification.

1. Place your CA bundle PEM file on the host with readable permissions (for
   example, mode `0644`):

   - **Private CA only:** use your internal CA PEM file directly.
   - **Mixed private and public CAs:** because `REQUESTS_CA_BUNDLE` replaces
     the default `certifi` trust store for `requests`, copy the host root
     bundle and append your private CA certificate on the host:

     ```bash
     cp /etc/ssl/certs/ca-certificates.crt /etc/ops-dras/ca-bundle.crt
     cat /path/to/openstack-private-ca.crt >> /etc/ops-dras/ca-bundle.crt
     chmod 0644 /etc/ops-dras/ca-bundle.crt
     ```

2. Set `OPENSTACK_CA_BUNDLE_HOST_PATH` in `.env`:

   ```bash
   OPENSTACK_CA_BUNDLE_HOST_PATH=/etc/ops-dras/ca-bundle.crt
   ```

3. Start or recreate the stack with `docker-compose.ca.yml` included:

   ```bash
   # Source deployment
   docker compose -f docker-compose.yml -f docker-compose.ca.yml up -d

   # Quick-start deployment
   docker compose -f docker-compose.quickstart.yml -f docker-compose.ca.yml up -d
   ```

   Always include `-f docker-compose.ca.yml` on subsequent upgrades, rebuilds,
   recreates, restarts, and `--scale` commands. Running plain
   `docker compose up` without it recreates `ops-dras`, `worker`, and
   `policy-worker` without the CA mount and `REQUESTS_CA_BUNDLE`, breaking
   OpenStack TLS. As an optional safeguard, set `COMPOSE_FILE` in `.env` so
   bare `docker compose` commands include the override automatically:

   ```bash
   # Source deployment
   COMPOSE_FILE=docker-compose.yml:docker-compose.ca.yml

   # Quick-start deployment
   COMPOSE_FILE=docker-compose.quickstart.yml:docker-compose.ca.yml
   ```

`docker-compose.ca.yml` sets `create_host_path: false`, so Docker refuses to
start instead of creating an empty directory if the host file is missing.
Starting in `0.3.0`, `OpenStackClient` also validates that
`REQUESTS_CA_BUNDLE` points to a readable file before making HTTPS calls and
reports `tls_ca_bundle_invalid` or `tls_verification_failed` without retrying.
(Earlier images relied on `requests`' default `REQUESTS_CA_BUNDLE` handling.)

Verify against your own Keystone URL (replace with your endpoint):

```bash
OPENSTACK_IDENTITY_URL=https://identity.example.internal/v3

# Source deployment
docker compose -f docker-compose.yml -f docker-compose.ca.yml exec -T ops-dras python -c \
  "import requests; print(requests.get('$OPENSTACK_IDENTITY_URL', timeout=15).status_code)"

# Quick-start deployment
docker compose -f docker-compose.quickstart.yml -f docker-compose.ca.yml exec -T ops-dras python -c \
  "import requests; print(requests.get('$OPENSTACK_IDENTITY_URL', timeout=15).status_code)"
```

Keep **Verify SSL** enabled on every cluster in production. Do not inject CA
certificates into running containers with `docker cp` or `docker commit`.

## SQLite migration

The Backup Policies screen is read-only on SQLite. The legacy SQLite import
copies users, clusters, and tasks. It warns that policy tables are excluded
when those tables exist and refuses the migration if they contain rows.
Reconcile and export any policy records before migrating, then recreate
the policies on PostgreSQL.

Legacy SQLite installations can be migrated to PostgreSQL:

```bash
alembic upgrade head
python scripts/migrate_sqlite_to_postgres.py \
  --source sqlite:////absolute/path/to/ops-dras.sqlite3 \
  --target "$DATABASE_URL"
```

Back up the SQLite file first and verify users, clusters, and task history
before retiring it.
