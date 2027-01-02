# Support Matrix

This matrix documents only what is available in `ops-dras` today (`v0.5.1`
released baseline at tag `v0.5.1`, commit `dcad19f`, building on `v0.5.0` PR
#44, `v0.5.1` PR #46, and `v0.4.0` PR #32, #34, #35, #36, #37, #38, #39, #40,
and #41).
Planned releases after `v0.5.1`, future platforms, and unmerged work are
excluded from the supported table; see [Roadmap](ROADMAP.md) for future plans.

## Status definitions

- **Tested (automated mocks):** Exercised by automated unit or integration
  tests in this repository against a mocked OpenStack service. It does not
  replace live lab verification.
- **Configuration-dependent:** Works only when the operator's environment
  meets the stated requirement or enables the setting.
- **Unverified:** Not verified in live lab evidence recorded in this
  repository, or not directly tested per backend product.

Do not infer direct storage support from upstream OpenStack capabilities.
`ops-dras` does not connect directly to storage backends and does not certify
individual storage products.

## Platform and storage support (v0.5.1)

| Platform and scope | Version / scope | Backup | Restore | Agent model | Source storage backend | Backup storage target | Restore destination | Cross-cluster requirements and limitations | Verification status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| OpenStack block volumes (single volume per task) | OpenStack Identity v3 and Block Storage v3 (`v0.5.1` released) | Full, Incremental (requires an available parent backup), and Automatic (default). Manual or UTC cron schedule | Same-cluster or cross-cluster volume restore to a new volume or an existing available volume with overwrite confirmation | Agentless (no in-guest agent; attached-volume backups are not application-quiesced) | Any volume storage managed by the cluster's OpenStack Block Storage service (not directly accessed or certified by `ops-dras`) | Whatever backup storage target the cluster's OpenStack Block Storage Backup service is configured to use (not directly accessed or certified by `ops-dras`) | Same cluster or another configured OpenStack cluster; existing target must be available and at least as large as the backup (unknown sizes block overwrite) | Uses public catalog endpoints only (internal and admin endpoints are ignored). Requests enforce `allow_redirects=False` and reject HTTP `3xx` redirects. Cross-cluster restore transfers backup metadata only, not data. Source and destination clusters must share or use a compatible backup storage target. Does not move whole VMs, ephemeral disks, or floating IPs | Tested (automated SQLite + PostgreSQL 16 + fake OpenStack CI); Configuration-dependent (public endpoint, final non-redirect URLs, incremental support, shared backup target, TLS CA); Unverified (live `v0.3.0` to `v0.5.1` OpenStack lab validation and specific backend products) |
| Direct storage backends (for example Swift, NFS, S3, LVM) | Not directly integrated | Not supported directly | Not supported directly | Not applicable | Not directly verified | Not directly verified | Not directly verified | Compatibility depends entirely on the operator's OpenStack Block Storage Backup configuration; do not assume support from upstream OpenStack | Unverified |

## Runtime, database, and operational support

| Area | Current support | Limitations and notes | Verification status |
| --- | --- | --- | --- |
| Application database | PostgreSQL 16 (production); SQLite (local tests and legacy migration only) | Multi-worker execution, backup schedules, retention policies, failure notifications, and manual backup deletion require PostgreSQL. On SQLite, Backup Policies are read-only (HTTP `409`) and manual Delete Backup fails closed (HTTP `503`). Application startup falls back to SQLite when `DATABASE_URL` is unset. `v0.4.0` migrations run `20270102_4b_user_account_center` then `20270102_5b_delete_intent`; `v0.5.0` and `v0.5.1` add no new migrations | Tested (automated tests, including PostgreSQL 16 CI) |
| Worker concurrency | One backup and one restore concurrently per worker; multiple workers supported on PostgreSQL | SQLite supports a single worker process only | Tested (automated tests) |
| OpenStack authentication and redirect handling | Password or Application Credential, encrypted at rest in the database; HTTP `3xx` redirects rejected (PR #39) | Requires `CLUSTER_CREDENTIALS_KEY` to save credentials. `REQUIRE_HTTPS_AUTH_URL` defaults to `0` in application config (`scripts/init_env.sh` generates `1`). TLS verification defaults to enabled and can be disabled per cluster. Keystone authentication and all Cinder requests enforce `allow_redirects=False` so credentials and tokens are never forwarded; Keystone auth URLs and Cinder service catalog endpoints must use final URLs (delete and restore treat `3xx` as ambiguous/unknown) | Tested (automated mocks); Configuration-dependent |
| TLS and private CA | Certificate verification enabled by default; optional read-only CA bundle mount | Setting `REQUESTS_CA_BUNDLE` replaces the default trust store; include public roots when mixing public and private CAs | Tested (automated unit tests for CA bundle handling; `docker-compose.ca.yml` is not validated in CI); Configuration-dependent |
| Cross-cluster Backup Catalog and `/tasks` split | Dedicated `/backups` catalog with async live status, separated from `/tasks` operation monitoring (PR #35, #38) | Server-side search, cluster filter, created-date filter/sort, pagination, and async live Cinder checks with failure cooldowns. `/tasks` keeps incident monitoring, active worker stages, and task history (legacy backup query parameters redirect cleanly) | Tested (automated SQLite + PostgreSQL 16 + fake OpenStack CI); Unverified (live `v0.4.0` OpenStack lab validation) |
| Manual Delete Backup (UI modal + backend) | Admin-only Delete Backup action in the `/backups` catalog detail panel opening a UUID-confirmation modal, backed by a fail-closed guard chain (PR #37, #38) | Distinct from local `Remove from history`. Requires PostgreSQL, admin role, CSRF, `session_version` re-check, exact UUID confirmation, shared cluster advisory lock, live sibling backup proof, scope-bound strict inventory verification, and committed deletion intent before HTTP `DELETE`. Ambiguous intents stay pending until absence is proven on the original `(cinder_endpoint, project_id)` scope (no time-based clear endpoint). Gateway `4xx` replay behavior, real 5-second timeout behavior, and proxy duplicate `X-CSRF-Token` handling remain deployment-dependent | Tested (automated SQLite + PostgreSQL 16 + fake OpenStack CI); Configuration-dependent; Unverified (live `v0.4.0` OpenStack lab validation) |
| Backup schedules and retention | UTC five-field cron schedules; age or copy-count limits for scheduled backups | Requires PostgreSQL, `policy-worker` (enable with `--profile backup-policies` in quick-start Compose), and valid volume UUIDs. Automatic deletion defaults to off (`RETENTION_DELETE_ENABLED=0`) and blocks deletion if the backend does not report dependency status. Manual backups, the newest copy per schedule, and active dependency chains are protected. Do not change a cluster endpoint, project, or region while any deletion marker (manual or retention) is pending | Tested (automated mocks); Configuration-dependent |
| Failure notifications | Webhook (HTTPS), Slack incoming webhook, and email (SMTP implicit TLS on port 465) | Requires PostgreSQL, `policy-worker`, and explicit host allowlists (`NOTIFICATION_WEBHOOK_HOSTS`, `NOTIFICATION_SMTP_HOSTS`). Empty allowlists deny outbound alerts. Webhook and Slack enforce HTTPS port 443, disable redirects, and ignore environment proxy settings (Slack allows `hooks.slack.com` or `hooks.slack-gov.com` incoming webhook paths). Email uses implicit TLS on port 465 only (no STARTTLS on port 587). Alerts cover terminal failed or unverified backup and restore tasks only | Tested (automated mocks); Configuration-dependent |
| Reverse-proxy rate-limit hardening | `TRUSTED_PROXIES` allowlist validates `X-Forwarded-For` right-to-left for login and account rate limits (PR #36) | Defaults to empty (fail-closed: ignores `X-Forwarded-For` and uses peer IP). Deployments behind Nginx, Caddy, or another proxy must set `TRUSTED_PROXIES` to the exact proxy peer IP(s) and bind Compose port `127.0.0.1:8080:8080` | Tested (automated tests); Configuration-dependent |
| Workspace navigation and shell | Collapsible desktop sidebar with tooltips and per-user preference (PR #32, #34) | Preference is persisted per user and applied across pages on desktop widths | Tested (automated tests) |
| Container deployment | Linux, Docker Engine 24+, `amd64` and `arm64` | Quick-start Compose pins published image tag `0.5.1`; `v0.5.1` runs `frontend-builder` on `BUILDPLATFORM` for multi-arch builds (PR #46); HTTPS reverse proxy templates are provided for Caddy and Nginx (3 MB request body limit); non-root container user remains a follow-up | Tested (CI Compose smoke on PR `amd64` only; release workflow builds `amd64` and `arm64` without `arm64` runtime smoke); Unverified (Docker Engine 24+ minimum version and external proxy deployments) |
| Volume Inventory, REST API v1, and React UI | Parallel all-cluster Volume Inventory (`/volumes`, `/app/volumes`), versioned `/api/v1` with OpenAPI 3.1 (`/api/v1/openapi.json`), and static React/TS/Vite view (PR #44) | Bounded shared executor (12 workers, 12 queued, 24 max inflight) with a single shared deadline, partial-failure isolation, and retry actions. Explicit `cluster_id` returns `404 cluster_not_found`. Auth-before-CSRF (`401` before `400`), server-side RBAC, and `get_client_ip()` audit logging. No Node.js runtime container; no per-user cluster ACL table | Tested (automated unit/integration tests against fake OpenStack); Unverified (live `v0.5.x` OpenStack lab validation) |
| HTTP session pooling and status clarity | Bounded lease-based credential- and CA-isolated `requests.Session` pool; `Deletion in progress` (5s poll) vs `Result unknown` separation; neutral login; unified **Add channel** modal (PR #44) | Atomic cap (`24` total, `6` idle per SHA-256 credential/CA key, `300s` TTL), `trust_env=False`, cookie rejection, redirects disabled, fork-safe reset, and eviction on TLS/CA/timeout/connection errors | Tested (automated unit/integration tests against fake OpenStack); Unverified (live `v0.5.x` OpenStack lab validation) |
| Access control and Account Center | `admin`, `operator`, and `viewer` roles with CSRF protection, audit logging, and Account Center (profile, avatar upload, password change, preferences) (PR #34) | Viewer is read-only. Operators can create backups and schedules and run restores, including confirmed overwrites of existing volumes. Deleting backups, removing task history, and changing clusters, retention policies, notification channels, or users require `admin`. Avatar uploads accept PNG, JPEG, or WebP up to 2 MiB (stored re-encoded up to 128 KiB, 256x256); default request body limit is 3 MiB (`MAX_CONTENT_LENGTH`). Password changes invalidate older sessions via `session_version` | Tested (automated tests) |

## Not supported today

The following are not available in `v0.5.1`:

- Whole VM recovery (boot-from-volume rebuilds) and automated DR boot drills.
- In-guest agents, file-level or database-level backups, and application-consistent quiescing.
- Ephemeral disk backup or restore, and floating IP migration.
- Direct storage replication or storage-level failover.
- Platforms other than OpenStack (for example Proxmox VE, Harvester HCI, or Apache CloudStack).
- Automated multi-platform failover or `3-2-1-1-0` compliance scoring.

See [Roadmap](ROADMAP.md) for planned work and deferred directions.

Cluster authorization note: `ops-dras` does not implement per-user or
per-tenant cluster ACL tables; all authenticated users can read registered
clusters and inventory, while RBAC restricts write actions (`viewer`,
`operator`, `admin`).

## Source evidence per claim

| Claim | Repository source |
| --- | --- |
| Released baseline `0.5.1` (quickstart pin `0.5.1`; `BUILDPLATFORM` fix PR #46) | `app/version.py`, `CHANGELOG.md`, `docker-compose.quickstart.yml`, `scripts/init_env.sh`, `docker/Dockerfile` |
| Volume Inventory, REST `/api/v1` (OpenAPI 3.1), static React/TS/Vite UI at `/app/volumes`, bounded session pool, neutral login, unified **Add channel** modal, and `Deletion in progress` vs `Result unknown` separation (PR #44) | `app/routes/api_v1.py`, `app/routes/volumes.py`, `app/services/volume_inventory.py`, `app/services/openstack.py`, `app/static/js/backup_catalog.js`, `app/templates/backup_policies.html`, `app/templates/login.html`, `frontend/`, `tests/unit/test_v050_pooling_and_api.py`, `tests/integration/test_volumes_ui.py` |
| OpenStack Identity v3 and Block Storage v3 only (public catalog endpoints; no compute/network/other hypervisor clients) | `app/services/openstack.py`, `app/routes/clusters.py`, `app/services/tasks.py` |
| HTTP `3xx` redirect rejection (`allow_redirects=False`) on Keystone auth and Cinder requests (PR #39) | `app/services/openstack.py`, `app/security/redaction.py`, `tests/unit/test_openstack_auth_redirects.py` |
| Full, Incremental, and Automatic volume backup modes (`incremental_parent_missing` guard) | `app/services/tasks.py`, `app/routes/volumes.py`, `tests/integration/test_backend.py`, `tests/integration/test_restore_worker.py` |
| Agentless operation; no guest quiescing; volumes only | `README.md` (Known limits), `app/services/openstack.py` (`force=True`) |
| Same-cluster and cross-cluster restore (metadata transfer only; compatible backup storage required) | `app/services/tasks.py`, `app/services/openstack.py`, `docs/operations.md`, `tests/integration/test_restore_worker.py` |
| Overwrite confirmation, available-state check, and backup/volume size checks | `app/routes/protection.py`, `app/routes/backups.py`, `docs/operations.md`, `tests/integration/test_restore_safety.py`, `tests/integration/test_protection_redesign.py` |
| Cross-cluster Backup Catalog (`/backups`), `/tasks` split, and async live status (PR #35, #38) | `app/routes/backup_catalog.py`, `app/templates/backup_catalog.html`, `app/templates/partials/backup_catalog_detail.html`, `app/static/js/backup_catalog.js`, `tests/integration/test_backup_catalog_phase5a.py`, `tests/integration/test_tasks_redesign.py` |
| Manual Delete Backup UI modal and fail-closed backend guard chain (PR #37, #38) | `app/services/backup_deletion.py`, `app/services/backup_safety.py`, `app/routes/backups.py`, `app/templates/backup_catalog.html`, `app/templates/partials/backup_catalog_detail.html`, `app/static/js/backup_catalog.js`, `migrations/versions/20270102_5b_delete_intent.py`, `tests/unit/test_backup_deletion_safety.py`, `tests/integration/test_manual_backup_deletion.py`, `tests/integration/test_delete_backup_ui_phase5b.py` |
| Direct storage backends not integrated or verified | `app/services/openstack.py`, `README.md` (Known limits) |
| PostgreSQL 16 production vs SQLite limits | `config.py`, `docker-compose.yml`, `docker-compose.quickstart.yml`, `app/routes/backup_policies.py`, `app/services/backup_deletion.py`, `.github/workflows/ci.yml` |
| Multi-worker concurrency on PostgreSQL; single worker on SQLite | `docs/operations.md`, `docs/deployment.md`, `tests/integration/test_worker_postgres.py` |
| Password and Application Credential authentication, encrypted credentials, HTTPS/SSL defaults | `app/routes/clusters.py`, `app/services/openstack.py`, `config.py`, `scripts/init_env.sh`, `app/db/schema.py`, `tests/unit/test_openstack_client.py` |
| Private CA mount and TLS validation (`REQUESTS_CA_BUNDLE`; Compose overlay not validated in CI) | `docker-compose.ca.yml`, `app/services/openstack.py`, `docs/deployment.md`, `tests/unit/test_openstack_client.py`, `.github/workflows/ci.yml` |
| UTC cron schedules, quick-start profile, retention safety, pending-deletion cluster warning | `app/services/backup_scheduler.py`, `app/services/backup_retention.py`, `app/routes/backup_policies.py`, `docker-compose.quickstart.yml`, `docs/operations.md`, `config.py`, `tests/integration/test_backup_policies.py` |
| Webhook, Slack, and email failure alerts with host allowlists | `app/services/failure_notifications.py`, `config.py`, `tests/unit/test_policy_security.py`, `tests/integration/test_backup_policies.py` |
| `TRUSTED_PROXIES` right-to-left `X-Forwarded-For` validation for rate limits (PR #36) | `app/security/network.py`, `app/routes/auth.py`, `app/routes/account.py`, `config.py`, `.env.example`, `tests/unit/test_client_ip.py`, `tests/integration/test_auth_trusted_proxy.py` |
| Collapsible desktop sidebar and per-user preference (PR #32, #34) | `app/templates/base.html`, `app/static/js/forms.js`, `app/static/css/style.css`, `tests/integration/test_sidebar_phase4a.py` |
| RBAC (`admin`, `operator`, `viewer`), CSRF, startup secret validation, Account Center, avatar limits, `session_version` invalidation (PR #34) | `app/security/auth.py`, `app/routes/account.py`, `app/__init__.py`, `config.py`, `migrations/versions/20270102_4b_user_account_center.py`, `tests/integration/test_security_p2.py`, `tests/integration/test_https_cookies.py`, `tests/integration/test_account_phase4b.py` |
| Container platform requirements (`amd64`/`arm64`, Docker Engine 24+, Caddy/Nginx 3 MB body templates, Pillow notice) | `README.md`, `docs/deployment.md`, `docs/templates/Caddyfile.example`, `docs/templates/nginx.conf.example`, `requirements.txt`, `THIRD_PARTY_NOTICES`, `third_party_licenses/pillow-LICENSE.txt`, `.github/workflows/ci.yml`, `.github/workflows/release-image.yml` |
| Automated SQLite + PostgreSQL 16 + fake OpenStack CI only (no live `v0.3.0` to `v0.5.1` lab report in repository) | `README.md` (Known limits), `.github/workflows/ci.yml`, `tests/unit/test_openstack_client.py`, `tests/integration/test_restore_worker.py` |

## Updating this matrix

Any change to supported platforms, storage assumptions, backup/restore
capabilities, agent requirements, cross-cluster constraints, or verification
status must update this file in the same Pull Request. See the
[Support Matrix update checklist](releases.md#support-matrix-update-checklist).
